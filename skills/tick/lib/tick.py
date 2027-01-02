"""PR-pipeline tick orchestrator.

Imported by the ``pr-pipeline:tick`` skill's thinned SKILL.md. A single
``tick.sh`` call replaces 25 bash ``Bash`` tool invocations with one long-lived
Python process that imports ``pipeline`` and ``process_control`` directly — no
subprocess round-trips for decision logic.

Stdlib only: the directory installs against a target repo it does not own, so
it takes no dependency on any target's toolchain and needs nothing but an
interpreter at or above the 3.11 floor. ``tick.sh`` resolves one; the guard
below is what an operator sees if something else did not.
"""

from __future__ import annotations

import sys

# Read-only commands must leave the install untouched, including import caches.
_IS_CONFIG_COMMAND = __name__ == "__main__" and sys.argv[1:2] == ["config"]
_IS_OBSERVER = __name__ == "__main__" and sys.argv[1:2] in (["engine-progress"], ["loop-status"])
if _IS_CONFIG_COMMAND or _IS_OBSERVER:
    sys.dont_write_bytecode = True

# Must precede `import tomllib` below, which is where a too-old interpreter
# actually breaks. `ModuleNotFoundError: tomllib` reads as a broken install and
# sends an operator to reinstall, but the cause is almost always PATH
# precedence — a 3.9 on `python3` while a 3.13 sits right there — and a
# reinstall cannot fix that. Name the requirement instead.
#
# The floor is a named constant rather than an inline tuple so a type checker
# configured for an older Python cannot fold the comparison to a constant and
# mark everything below as unreachable — which silently drops the whole module
# from analysis on exactly the misconfigured box this guard exists for.
_PYTHON_FLOOR = (3, 11)
if sys.version_info < _PYTHON_FLOOR:  # pragma: no cover - not reached above the floor
    raise SystemExit(
        "pr-pipeline requires Python >= 3.11 (tomllib); this interpreter is "
        f"{'.'.join(str(part) for part in sys.version_info[:3])} "
        f"at {sys.executable}.\n"
        "Run the tick through "
        "`bash $PR_PIPELINE_HOME/skills/tick/tick.sh`, which "
        "resolves one, or export PR_PIPELINE_PYTHON with the path to a "
        ">= 3.11 interpreter."
    )

import dataclasses
import datetime as dt
import fcntl
import hashlib
import json
import math
import os
import platform
import re
import shutil
import signal
import stat
import subprocess
import tempfile
import threading
import time
import tomllib
import traceback
import uuid
from collections.abc import Callable, Iterator, Mapping, Sequence
from pathlib import Path
from typing import Any, Literal, NamedTuple, TypedDict, cast, overload
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import claude_stream_wrapper
import codex_version
import discussion_context
import engine_usage
import labels
import native_skills
import codex_write_wrapper
import pipeline
import process_control
import publication
import reviewer_observability
import reviewer_sandbox
import review_workspace
from pipeline import resolve_target
from status_evidence import decode_artifact, entry_present, observe_envelope, timestamp

# --- Repo anchoring (must precede the constants that derive from it) ---


def git(*args: str, env: Mapping[str, str] | None = None) -> str:
    """Run a ``git`` command and return stripped stdout.

    Args:
        *args: Arguments to pass to ``git``.
        env: Optional process-only transport configuration for a remote command.

    Returns:
        The stripped stdout text.

    Raises:
        subprocess.CalledProcessError: On non-zero exit.
    """
    result = subprocess.run(
        ["git", *args],
        env=env,
        capture_output=True,
        encoding="utf-8",
        errors="replace",
        check=True,
    )
    return result.stdout.strip()


class _GitTransportConflict(ValueError):
    """A fixed, operator-safe diagnosis. Never include URLs or command values."""


class _GitTransport(NamedTuple):
    """The controller's checked Git route for fetches and publication."""

    target: pipeline.ResolvedTarget
    protocol: str

    def settings(self, cwd: str, env: Mapping[str, str]) -> dict[str, str]:
        target = self.target
        # Validate the original destinations first. A rewrite must never
        # repair a mismatch or grant an unrelated repository credentials.
        urls = pipeline.validate_target_context(target, cwd=cwd, env=env)

        # Git can still invoke an askpass program with terminal prompts off.
        settings = {"GIT_TERMINAL_PROMPT": "0", "GIT_ASKPASS": ""}
        count = int(env.get("GIT_CONFIG_COUNT") or "0")

        def append(key: str, value: str) -> None:
            nonlocal count
            settings[f"GIT_CONFIG_KEY_{count}"] = key
            settings[f"GIT_CONFIG_VALUE_{count}"] = value
            count += 1

        def require_inputs(*names: str) -> str:
            # Fail if the helper loses an account input. Keep credential
            # values out of the generated command and diagnostics.
            return "".join(f': "${{{name}:?}}" && ' for name in names if env.get(name))

        if self.protocol == "ssh":
            custom = subprocess.run(
                ["git", "config", "--get", "core.sshCommand"], cwd=cwd, env=env,
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            )
            if "GIT_SSH_COMMAND" in env or "GIT_SSH" in env or custom.returncode != 1:
                raise _GitTransportConflict(
                    "Cannot replace GIT_SSH_COMMAND, GIT_SSH or core.sshCommand. "
                    "Configure the SSH identity in ~/.ssh/config or use HTTPS."
                )
            settings["GIT_SSH_COMMAND"] = require_inputs("SSH_AUTH_SOCK") + "ssh -o BatchMode=yes"

        expected = set()
        for url in sorted(urls):
            # Keep spelling and the optional .git suffix. Only the scp form
            # lacks a scheme. In ssh:// URLs :22 belongs to the authority.
            path = (urlsplit(url).path.lstrip("/") if "://" in url
                    else url.removeprefix("git@github.com:"))
            if self.protocol == "https":
                destination = f"https://github.com/{path}"
                guard = require_inputs("GH_TOKEN", "GITHUB_TOKEN", "GH_CONFIG_DIR", "XDG_CONFIG_HOME")
                append(f"credential.{destination}.helper", "")
                append(f"credential.{destination}.helper", f"!{guard}gh auth git-credential")
            else:
                destination = (url if url.startswith(("git@", "ssh://"))
                               else f"git@github.com:{path}")
            expected.add(destination)
            if url != destination:
                append(f"url.{destination}.insteadOf", url)
        # Git applies a single longest-prefix rewrite to the saved URL. A
        # shorter host-wide rule may already have rewritten it to SSH. Pin
        # both directions to the validated destination for this process.
        for destination in sorted(expected):
            append(f"url.{destination}.insteadOf", destination)
            append(f"url.{destination}.pushInsteadOf", destination)
        settings["GIT_CONFIG_COUNT"] = str(count)
        context = {**env, **settings}
        if pipeline.validate_target_context(target, cwd=cwd, env=context) != expected:
            raise _GitTransportConflict("Check Git insteadOf and pushInsteadOf rules.")
        return settings

    def check(self) -> None:
        """Read HEAD through the same transport that will fetch the base."""
        env = {**os.environ, **self.settings(os.getcwd(), os.environ)}
        output = subprocess.check_output(
            ["git", "ls-remote", "--exit-code", self.target.remote, "HEAD"],
            stderr=subprocess.DEVNULL, env=env, timeout=30,
        )
        # Git also matches the pattern HEAD at the end of refs such as refs/tags/HEAD.
        head_count = 0
        for line in output.splitlines(keepends=True):
            record = re.fullmatch(rb"[0-9a-f]{40}\t((?:\S+/)?HEAD)\n", line)
            if record is None:
                raise ValueError("invalid remote HEAD")
            if record.group(1) == b"HEAD":
                head_count += 1
        if head_count != 1:
            raise ValueError("invalid remote HEAD")


def _remote_git(*args: str, cwd: str | None = None) -> str:
    """Apply the checked route only to Git processes that contact the remote."""
    command = ("-C", cwd, *args) if cwd else args
    if _checked_git is None:
        return git(*command)
    try:
        settings = _checked_git.settings(cwd or os.getcwd(), os.environ)
    except (ValueError, OSError) as exc:
        # Keep the caller's existing Git failure and evidence retention policy.
        raise subprocess.CalledProcessError(1, ["git", *command]) from exc
    return git(*command, env={**os.environ, **settings}) if settings else git(*command)


def _fetch(cwd: str, ref: str) -> None:
    _remote_git("fetch", "--quiet", TARGET_REMOTE, ref, cwd=cwd)


def _fetch_base(cwd: str, branch: str) -> str:
    """Track only the requested branch, even if a remote tag shares its name."""
    tracking = f"refs/remotes/{TARGET_REMOTE}/{branch}"
    _fetch(cwd, f"+refs/heads/{branch}:{tracking}")
    return git("-C", cwd, "show-ref", "--verify", "--hash", tracking)


def repo_root() -> str:
    """Return the absolute path of the *main* checkout's working tree.

    ``git rev-parse --show-toplevel`` answers "which tree am I in", which is
    the linked worktree when the tick is invoked from one. The control plane
    must always operate on the main checkout, so anchor on
    ``--git-common-dir`` — it names the main checkout's ``.git`` from every
    worktree — and take its parent.

    Returns:
        The absolute path to the main checkout's root directory.

    Raises:
        subprocess.CalledProcessError: When the cwd is not in a git
            repository.
        ValueError: When git reports an empty common dir.
    """
    common_dir = git("rev-parse", "--git-common-dir")
    if not common_dir:
        raise ValueError("git reported an empty --git-common-dir")
    # git reports the common dir relative to the cwd inside the main
    # checkout and absolutely from a linked worktree; abspath covers both.
    return os.path.dirname(os.path.abspath(common_dir))


def _resolve_wt_root() -> str:
    """Return the absolute marker root, anchored to the git common dir.

    Markers are the pipeline's local liveness accelerator, and every worktree
    on one machine must see the same marker space. A CWD-relative root
    resolves to ``<worktree>/.claude/worktrees`` when the tick is invoked
    from inside a linked worktree — an empty directory that makes every
    in-flight item in the repo look markerless. ``git rev-parse
    --git-common-dir`` returns the *main* checkout's ``.git`` from any
    worktree, so its parent is the one stable anchor.

    Anchoring is machine-local hygiene only. It gives every worktree on this
    machine one marker space; it establishes nothing about custody on other
    machines, whose markers this tick can never see.

    Returns:
        The absolute path to ``.claude/worktrees`` under the main checkout,
        falling back to the CWD-relative path resolved absolutely when the
        CWD is not inside a git repository.
    """
    try:
        root = repo_root()
    except (subprocess.CalledProcessError, ValueError, OSError):
        return os.path.abspath(os.path.join(".claude", "worktrees"))
    return os.path.join(root, ".claude", "worktrees")


# --- Constants (mirrors the bash Constants block) ---

# The marker space every path below derives from. Never bind it as a function
# default (``wt_root: str = WT_ROOT``): a default is evaluated once at import,
# so the binding keeps pointing at the operator's real marker root even after
# a test redirects this global — and the terminal harvest paths that would then
# run against it kill process groups, archive evidence, and remove scratch.
# Take ``wt_root: str | None = None`` and resolve it in the body instead.
WT_ROOT = _resolve_wt_root()
TICK_LOG_DIR = os.path.join(WT_ROOT, ".tick-log")
TICK_LOCK_PATH = os.path.join(WT_ROOT, ".tick.lock")
# An unhandled exception escaped the tick body; ``tick_crash`` has the
# traceback. The SOP stops on it, so ``--loop`` must not retry it either.
TICK_CRASH_EXIT_CODE = 4
LOCK_HELD_EXIT_CODE = 5
# The resolved target has no [repos."owner/name"] section: setup never ran for
# it. Distinct from 3 because the remedy is an interactive step, not a fix to a
# value the operator already wrote.
UNCONFIGURED_TARGET_EXIT_CODE = 6
# Stage deadlines, in seconds. These and the stall, cooldown and cadence values
# below are the shipped defaults from `pipeline`. The tick runs on the values
# its startup gate validated (ResolvedConfig) and passes them to every
# consumer; these names serve direct callers and tests.
REVIEW_TIMEOUT = pipeline.REVIEW_TIMEOUT_SECONDS
# Per-scope quiescent streaks survive worktree cleanup. The old shared
# quiescent-counter.txt has no known scope, so it is deliberately not migrated.
_QUIESCENT_COUNTER_FILE = os.path.join(
    WT_ROOT, ".tick-state", "quiescent-counters", "queue.txt",
)
# Edge-triggered wake channel for in-process --loop mode. The watcher scan and
# the wake-request file are advisory nudges only: they end the inter-tick sleep
# early, and the tick that follows re-reads full state as always.
WAKE_WATCH_POLL_SECONDS = 5
# Keep handles for children this tick process launched. Dropping a Popen leaves
# CPython to reap it only at a later spawn, which an idle loop may not do until
# its cadence timer fires. This registry owns wait status, never marker custody.
_ENGINE_CHILDREN: list[subprocess.Popen[bytes]] = []
_ENGINE_CHILDREN_LOCK = threading.Lock()
# Minimum spacing between a tick and a nudge-initiated successor, bounding the
# tick rate a nudge storm (buggy toucher, flapping marker) can force.
LOOP_NUDGE_FLOOR_SECONDS = 10
# External nudge interface: any transport (operator touch, webhook forwarder,
# stall detector) creates this file; the watcher consumes it by unlink.
WAKE_REQUEST_PATH = os.path.join(WT_ROOT, ".tick-state", "wake-request")
# The longest silence a *healthy* engine can produce, which is what the stall
# threshold has to clear. Engines run `claude -p --output-format stream-json`
# without `--include-partial-messages` (see `_launch_claude_engine`), so events
# land only at message boundaries: nothing is emitted while a tool call runs,
# so heartbeat silence is *at least* tool-call duration — the model turn that
# consumes the result and any internal 429/529 backoff land on top of it, which
# is part of why the threshold keeps a multiple rather than sitting at this
# bound. Claude Code caps a single Bash call at 600s, and the operator's
# verification commands are allowlisted (`_engine_verify_tools`) against suites
# that routinely outrun the harness's 120s default — so an engine that retries
# with a longer timeout, the obvious move, legitimately goes quiet for the full
# cap. Fixed, not configurable; the resolver refuses a configured stall
# threshold at or below it.
MAX_LEGITIMATE_ENGINE_SILENCE_SECONDS = pipeline.MAX_LEGITIMATE_ENGINE_SILENCE_SECONDS
# Progress-stall threshold. An engine that has emitted no engine
# output for this long is wedged rather than working — a network call that
# never returns, a permission wait, a silent retry loop. Set at 3x the bound
# above rather than at it: a threshold equal to the longest legal tool call
# reports a healthy engine, and a stall signal the operator learns to distrust
# is worse than no stall signal. Still well below the 60-min deadline, so a
# real stall surfaces with roughly half the engine's budget left to act on.
# Operator-configurable as `engine_stall_seconds`; dispatch records the value
# in the marker, and stall detection reads it from there.
ENGINE_STALL_SECONDS = pipeline.ENGINE_STALL_SECONDS
# Extra allowance when no heartbeat file exists yet. Two causes: an engine that
# has not reached its first output event, and a marker dispatched by a wrapper
# from before heartbeats existed. Neither is a stall, so the fallback clock
# (marker start_time) gets this on top of the threshold before classifying.
ENGINE_STALL_STARTUP_GRACE_SECONDS = pipeline.ENGINE_STALL_STARTUP_GRACE_SECONDS
# Stall episodes already reported, keyed by dispatch identity. Persisted for
# the same reason `_QUIESCENT_COUNTER_FILE` is: the two executable loop paths
# are separate processes. One-shot ticks scheduled from the `tick-cadence:`
# line are the operator's prescribed mode, so in-process memory would re-report
# a single wedge on every tick until its deadline. Lives beside the marker
# space rather than in it, so no engine worktree gains an untracked file.
_STALL_EPISODES_FILE = os.path.join(WT_ROOT, ".tick-state", "stall-episodes.json")
# Serializes the read-modify-write above. Under `--loop` the watcher thread and
# the tick body's own scan both reach it, and two callers reading the same map
# would both pass the already-evaluated gate and both report — the duplicate
# the episode memory exists to prevent. Separate from the file so the lock is
# never held by whatever is reading or replacing it.
_STALL_EPISODES_LOCK = os.path.join(WT_ROOT, ".tick-state", "stall-episodes.lock")
# Cap on the best-effort operator notification. `display notification` returns
# in milliseconds; this exists only so a wedged notifier cannot park its
# caller — which, since stall reporting, includes the wake-watcher thread.
OPERATOR_NOTIFICATION_TIMEOUT_SECONDS = 10
# Cap the first tick's total wait across target resolution, discovery and startup.
MISSION_CONTROL_TIMEOUT_SECONDS = 45
IMPLEMENTER_TIMEOUT = pipeline.IMPLEMENTER_TIMEOUT_SECONDS
FIXER_TIMEOUT = pipeline.FIXER_TIMEOUT_SECONDS
DEFAULT_TRANSIENT_COOLDOWN_SECONDS = pipeline.TRANSIENT_COOLDOWN_SECONDS
TRANSIENT_COOLDOWN_RESET_BUFFER_SECONDS = (
    pipeline.TRANSIENT_COOLDOWN_RESET_BUFFER_SECONDS
)
MIN_CODEX_VERSION = "codex-cli 0.142.5"

# Target and operator identity are bound at startup, before any GitHub access.
# The login remains fixed through the tick and its following loop observation;
# a config edit is adopted at the next successful startup, never mid-tick.
# Imports and read-only CLI helpers do not require a configured Git remote.
# The config command resolves once inside its sanitized error boundary instead.
_IMPORT_CONFIG = None if _IS_CONFIG_COMMAND or _IS_OBSERVER else pipeline.resolve_config()
# The shipped tuning, for direct callers of the tick body that pass no
# validated configuration. A tick never runs on it: _run_single_tick_locked
# always passes the configuration its startup gate validated.
_SHIPPED_CONFIG = pipeline.ResolvedConfig(
    login="", allow_touching=False, checklist_paths=(), verify_tools=(),
    base_ref="", permission_mode="auto", scan_repos=None, errors=(), warnings=(),
)
TRUSTED_HEAD_REPO = ""
TARGET_REMOTE = ""
_checked_git: _GitTransport | None = None
TRUSTED_REVIEW_AUTHOR = _IMPORT_CONFIG.login if _IMPORT_CONFIG is not None else ""
_PR_BODY_SOURCE_FILE = ".pr-body.md"
_PR_CREATE_BODY_FILE = ".pr-create-body.md"
# The fixer's optional replacement PR body, and the two-line envelope that binds
# it to the run it describes.
#
# The first line binds the file to the *dispatch*. The fixer worktree
# includes the full PR, so a file left behind by an earlier run —
# committed by a stray `git add -A`, or riding in the branch already — would
# otherwise read as this run's revision and could overwrite a body a human
# edited in between. The stamp is the same dispatch-binding `completion.json`
# uses, and dispatch substitutes the exact line into the prompt so the engine
# copies it rather than derives it.
#
# The second line binds it to the *commit*. A dispatch id alone cannot tell an
# engine's final head from an intermediate one. The writer stamps its local
# commit after verification. Harvest checks that OID against the published
# head before it replaces the PR body.
_PR_BODY_REVISION_FILE = ".pr-body-revision.md"
_PR_BODY_REVISION_STAMP = "pr-body-revision:"
_PR_BODY_REVISION_HEAD_STAMP = "pr-body-revision-head:"
# GitHub rejects a PR body past this length. Bounding here turns a runaway
# replacement into one published "left unchanged" reason instead of three failed
# `gh pr edit` attempts and an escalation to a human.
#
# Whether GitHub counts characters or UTF-8 bytes is not documented, so the
# limit is applied to *both* measures rather than guessed at. Picking wrong in
# one direction publishes a body GitHub refuses (three failed edits, custody
# retained, escalation); picking wrong in the other refuses a body GitHub would
# have taken. Enforcing the stricter reading costs only the second case, which
# is one published reason on a body no English-prose PR in this repo comes near.
_PR_BODY_MAX_CHARS = 65536
# How much of the revision file the classifier may pull into the tick process.
# The bound has to be applied to the *read*, not to what the read returned: a
# helper that consumes the file first and measures second can be exhausted by
# the runaway file it exists to reject. The headroom covers the two envelope
# lines, so a candidate at exactly the GitHub limit still classifies as valid
# rather than as oversized.
_PR_BODY_REVISION_READ_LIMIT = _PR_BODY_MAX_CHARS + 256
# GitHub's closing keywords and the issue references they bind, as they appear
# in a PR body. Merging closes every issue matched here, anywhere in the body —
# which is why a replacement body is held to the complete set and not only to
# the `Closes #N` under `## Summary`. Cross-repo and URL forms are included so a
# revision cannot smuggle a closure past the check by spelling it differently.
_CLOSING_DIRECTIVE_RE = re.compile(
    r"\b(?:close[sd]?|fix(?:e[sd])?|resolve[sd]?)\b\s*:?\s+"
    r"(#\d+|[\w.-]+/[\w.-]+#\d+|https?://\S+?/issues/\d+)",
    re.IGNORECASE,
)
_PR_BODY_REQUIRED_SECTIONS = (
    "## Summary",
    "## Why this approach",
    "## What changed",
    "## Test coverage",
    "## Test plan",
)
_PR_LAYOUT_NOTICE_PREFIX = (
    "> **Metadata/layout notice:** Authored report is missing template sections: "
)
_PR_LAYOUT_NOTICE_SUFFIX = (
    ". The authored content is preserved; this notice does not assess verification evidence."
)
_IMPLEMENTATION_EVIDENCE_WARNING = (
    "> **Implementation evidence missing:** `Test coverage` lacks the required "
    "definition-of-done evidence or an explicit `Definition of done: n/a` "
    "Scope exemption with a reason. Recover the author's evidence before approval. "
    "This notice checks presence only; it does not validate proof or approve the change."
)
_IMPLEMENTATION_EVIDENCE_FIELDS = frozenset({
    "phase a", "proved at", "entry point", "boundary swept",
    "disproof (static)", "disproof (execution)", "scope rechecked",
})
_TERMINAL_LABELS = frozenset({
    pipeline.LABEL_READY_FOR_HUMAN,
    pipeline.LABEL_NEEDS_HUMAN,
    pipeline.LABEL_MAX_ITERATIONS,
})

_PROMPTS_DIR = str(pipeline.PROMPTS_DIR)

# The bound-skill vocabulary lives in `pipeline` because the reviewer policy
# gate derives its own entries from it (see `_POLICY_PATH_SUFFIXES`): one
# definition, so a doc the install supplies to an engine cannot be bound here
# and left outside the gate there.
REVISION_HYGIENE_SKILL = pipeline.REVISION_HYGIENE_SKILL
DEFINITION_OF_DONE_SKILL = pipeline.DEFINITION_OF_DONE_SKILL

# The skills each engine stage resolves before launch, against the same
# resolver; `pipeline.BOUND_SKILLS` is the union every stage's tuple draws from.
FIXER_SKILLS: tuple[str, ...] = (REVISION_HYGIENE_SKILL, DEFINITION_OF_DONE_SKILL)
IMPLEMENTER_SKILLS: tuple[str, ...] = (DEFINITION_OF_DONE_SKILL,)

# Inline limit in UTF-8 bytes per reviewer or fixer prompt value.
# _write_pr_discussion supplies larger values in full through worktree files.
FIXER_CONTEXT_BUDGET = 20_000

_RESET_HINT_RE = re.compile(
    r"\bresets?\s+(\d{1,2})(?::(\d{2}))?\s*(am|pm)"
    r"(?:\s+([A-Za-z0-9_.+-]+(?:/[A-Za-z0-9_.+-]+)?))?",
    re.IGNORECASE,
)
_RAW_DEEPSEEK_TOKEN_RE = re.compile(r"sk-[A-Za-z0-9_-]{16,}")


class TickOutcome(NamedTuple):
    """Exit status and the exact cadence already reported by one tick.

    Startup refusal and crashes have no cadence. A completed body supplies
    its validated decision even on a recoverable failure (which stays warm).
    """

    exit_code: int
    cadence: pipeline.CadenceDecision | None = None
    held_items: tuple[str, ...] = ()


class LoopState(TypedDict):
    """Observed work state that drives loop cadence."""

    in_flight_count: int
    nearest_engine_deadline: float | None
    actionable_queue: bool
    at_cap: bool
    quiescent: bool
    held_items: tuple[str, ...]
    target_state: pipeline.TargetCadenceState | None


class StageTargets(TypedDict):
    """Per-stage scope derived from one optional CLI target."""

    reviewer: tuple[str, int] | None
    implementer: tuple[str, int] | None
    fixer: tuple[str, int] | None


class TickLock:
    """Non-blocking file lock for serializing tick invocations."""

    def __init__(self, path: str) -> None:
        """Bind the lock to a filesystem path.

        Args:
            path: Lock file path.
        """
        self.path = path
        self._fh: object | None = None

    def acquire(self) -> bool:
        """Acquire the lock without blocking.

        Returns:
            ``True`` when acquired, ``False`` when another process holds it.
        """
        os.makedirs(os.path.dirname(self.path), exist_ok=True)
        fh = open(self.path, "a+")
        try:
            fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            fh.close()
            return False
        self._fh = fh
        return True

    def release(self) -> None:
        """Release the lock if held."""
        if self._fh is None:
            return
        fh = self._fh
        self._fh = None
        try:
            fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
        finally:
            fh.close()

    def __enter__(self) -> "TickLock":
        """Acquire lock for context-manager use."""
        self.acquire()
        return self

    def __exit__(self, *_exc: object) -> None:
        """Release lock for context-manager use."""
        self.release()


def load_prompt_template(
    name: str,
    variables: dict[str, object],
    *,
    prompts_dir: str | None = None,
) -> str:
    """Load a prompt template file and substitute variables.

    The implementer, reviewer and fixer templates request the same installed
    report rules through ``{pr_body_contract}``. Only the template can request
    this include. Substituted issue and PR text stays literal.

    Args:
        name: Template name (without .txt extension).
        variables: Dict of placeholder names to values.
        prompts_dir: Override the default prompts directory (for testing).

    Returns:
        The rendered prompt string.

    Raises:
        FileNotFoundError: If the template file does not exist.
        KeyError: If a template placeholder has no matching variable.
    """
    directory = prompts_dir if prompts_dir is not None else _PROMPTS_DIR
    path = os.path.join(directory, f"{name}.txt")
    with open(path) as fh:
        template = fh.read()
    if "{pr_body_contract}" in template:
        with open(os.path.join(directory, "pr-body-contract.md"), encoding="utf-8") as fh:
            variables = {**variables, "pr_body_contract": fh.read()}
    return template.format_map({k: str(v) for k, v in variables.items()})


def skill_doc_path(name: str) -> str:
    """Return the absolute path of one installed skill's ``SKILL.md``.

    Thin alias for :func:`pipeline.skill_doc_path`, kept here because the
    binding is a dispatch concern and every call site is in this module.

    Args:
        name: The skill directory name (e.g. ``"review-response-hygiene"``).

    Returns:
        The absolute path inside the install.
    """
    return pipeline.skill_doc_path(name)


def unresolved_skill_docs(names: Sequence[str]) -> list[str]:
    """Return the skills whose installed doc is missing or unreadable.

    The docs ship with the pipeline, so the probe reads the install rather than
    the engine's worktree. The target checkout, including any staged PR
    changes, has no reason to carry a copy of the operator's guidance.
    What this catches is therefore a packaging defect — a doc bound by a prompt
    and absent from the install — rather than anything about the item being
    dispatched.

    A doc resolves only when it reads as non-blank UTF-8 text. That is the same
    bar the native loaders apply at launch (``native_skills.claude_plugin`` and
    ``native_skills.prepare_reviewer``), so a blank or undecodable doc is
    caught here rather than at a later per-item setup step.

    Args:
        names: Skill directory names to resolve.

    Returns:
        The subset of ``names`` with no readable, non-blank ``SKILL.md``, in
        input order. Empty means every doc resolved.
    """
    unresolved: list[str] = []
    for name in names:
        try:
            text = Path(skill_doc_path(name)).read_text(encoding="utf-8")
        except (OSError, ValueError):
            text = ""
        if not text.strip():
            unresolved.append(name)
    return unresolved


# The installed docs each DISPATCH stage binds, with the stage-target key and
# the entity kind that stage dispatches. The reviewer loads its whole catalog
# at launch, so its set is the catalog rather than a prompt binding.
_DISPATCH_STAGE_GUIDANCE: tuple[
    tuple[str, Literal["reviewer", "implementer", "fixer"], str, tuple[str, ...]], ...
] = (
    ("review", "reviewer", "pr", tuple(native_skills.REVIEW_SKILLS)),
    ("implement", "implementer", "issue", IMPLEMENTER_SKILLS),
    ("fix", "fixer", "pr", FIXER_SKILLS),
)


def _guidance_blocked_stages(
    stage_targets: StageTargets,
    tick_log: TickLog | None,
) -> frozenset[str]:
    """Check the installed guidance once for every stage this tick may dispatch.

    An unreadable doc is a defect in the install, shared by every item of the
    stage that binds it. The per-item guard (:func:`_bound_skills_resolve`)
    escalates the one item it is dispatching, so on its own a single
    packaging defect moves the eligible backlog to ``ai:needs-human-decision``
    one batch per tick. This check runs before any worktree, lease, label
    change or engine launch, and holds only the stages whose docs failed. The
    items stay at their eligible labels, so a repaired install resumes them
    on the next tick. The per-item guard stays as the backstop for an install
    that changes between this check and a launch.

    A stage whose target scope excludes it (an issue target has no review
    stage unless it has an open closing PR) is not checked.

    Args:
        stage_targets: The stage scopes this tick resolved.
        tick_log: Tick log handle, or ``None``.

    Returns:
        The stage-target keys (``"reviewer"``, ``"implementer"``,
        ``"fixer"``) whose dispatch is blocked this tick. Empty when every
        in-scope stage resolved its docs.
    """
    blocked: list[tuple[str, str]] = []
    unresolved: list[str] = []
    for stage, key, kind, skills in _DISPATCH_STAGE_GUIDANCE:
        target = stage_targets[key]
        if target is not None and target[0] != kind:
            continue
        missing = unresolved_skill_docs(skills)
        if missing:
            blocked.append((stage, key))
            unresolved.extend(name for name in missing if name not in unresolved)
    if not blocked:
        return frozenset()

    probe_paths = [skill_doc_path(name) for name in unresolved]
    stages = [stage for stage, _key in blocked]
    reason = (
        "prompt-bound skill docs unreadable in the pipeline install: "
        f"{', '.join(probe_paths)}"
    )
    print(
        f"tick: dispatch blocked for {', '.join(stages)}: {reason}",
        file=sys.stderr,
    )
    if tick_log:
        tick_log.log(
            pr=None,
            phase="dispatch",
            stage="all",
            action="skill_unresolved",
            reason=reason,
            details={
                "blocked_stages": stages,
                "skills": unresolved,
                "probe_paths": probe_paths,
            },
        )
    return frozenset(key for _stage, key in blocked)


# Terminal integrations can attach child hook events to the operator's pane.
# Match only routing identifiers. Prefix filters would also drop auth sockets
# and terminal settings that trusted writers need.
_TERMINAL_ROUTE_KEYS = frozenset({
    "ORCA_PANE_KEY", "ORCA_TAB_ID", "ORCA_TERMINAL_HANDLE",
    "CMUX_SURFACE_ID", "CMUX_WORKSPACE_ID", "CMUX_TAB_ID", "CMUX_PANEL_ID",
    "TMUX_PANE", "WEZTERM_PANE", "KITTY_WINDOW_ID", "ZELLIJ_PANE_ID",
    "ITERM_SESSION_ID", "TERM_SESSION_ID", "WT_SESSION",
})


def _engine_env() -> dict[str, str]:
    """Detach background writers and probes from the interactive terminal."""
    env = dict(os.environ)
    for key in _TERMINAL_ROUTE_KEYS:
        env.pop(key, None)
    # Custom notification hooks can recognize writers across terminal hosts.
    env["PR_PIPELINE_BACKGROUND_WRITER"] = "1"
    return env


def _resolve_engine(
    impl_engine: str, model: str = "", effort: str = "",
) -> tuple[str, dict[str, str]]:
    """Translate an engine name to a binary and extra env vars.

    ``"claude-ds"`` is a shell function that wraps ``claude`` with DeepSeek
    provider routing env vars. ``subprocess.Popen`` cannot invoke shell
    functions, so this resolves the function to ``("claude", {...})``.

    Args:
        impl_engine: ``"claude"`` or ``"claude-ds"``.
        model: Optional model override. When non-empty and impl_engine is
            ``"claude-ds"``, sets ``ANTHROPIC_MODEL`` to this value instead
            of the default ``deepseek-v4-pro[1m]``. Ignored for ``"claude"``
            (the model is passed directly to ``--model`` on the CLI).
        effort: Optional effort level, already validated against
            :data:`pipeline.ENGINE_EFFORT_LEVELS`. ``"claude-ds"`` sets
            ``CLAUDE_CODE_EFFORT_LEVEL`` to it, or to ``max`` when blank.
            ``"claude"`` sets it only when non-blank, so a blank effort keeps
            the inherited environment and Claude settings.

    Returns:
        ``(binary, extra_env)`` — the binary name and any additional env
        vars to merge into the Popen env.
    """
    if impl_engine == "codex":
        return "codex", {}
    if impl_engine != "claude-ds":
        return (
            impl_engine,
            {"CLAUDE_CODE_EFFORT_LEVEL": effort} if effort else {},
        )

    token = os.environ.get("DEEPSEEK_API_KEY", "")
    if not token:
        # KEYPATH names a file containing the key — an existing file always
        # wins, even when a relative filename matches the raw-token shape.
        # The legacy raw-token convention applies only when NOTHING exists
        # at the path AND the value has an unmistakable provider-token
        # shape; everything else fails closed instead of being sent as
        # credentials.
        keypath = os.environ.get("DEEPSEEK_API_KEYPATH", "")
        if keypath:
            if os.path.isfile(keypath):
                try:
                    with open(keypath) as fh:
                        token = fh.read().strip()
                except OSError:
                    # Never echo the configured value; the message may be
                    # retained in logs.
                    raise RuntimeError(
                        "claude-ds: cannot read DEEPSEEK_API_KEYPATH "
                        "(value not shown; file exists but is unreadable)"
                    ) from None
            elif (
                not os.path.lexists(keypath)
                and _RAW_DEEPSEEK_TOKEN_RE.fullmatch(keypath)
            ):
                token = keypath
            else:
                # Never echo the configured value: a legacy raw token that
                # misses the shape check lands here, as does any existing
                # filesystem object (directory, dangling symlink, special
                # file) that is not a readable regular file — and the
                # message may be retained in logs.
                raise RuntimeError(
                    "claude-ds: cannot read DEEPSEEK_API_KEYPATH "
                    "(value not shown; not a readable file)"
                ) from None
    if not token:
        raise RuntimeError(
            "claude-ds requires DEEPSEEK_API_KEY or DEEPSEEK_API_KEYPATH"
        )
    resolved_model = pipeline.effective_engine_model("claude-ds", model)
    extra: dict[str, str] = {
        "ANTHROPIC_BASE_URL": "https://api.deepseek.com/anthropic",
        "ANTHROPIC_AUTH_TOKEN": token,
        "ANTHROPIC_MODEL": resolved_model,
        "ANTHROPIC_DEFAULT_OPUS_MODEL": resolved_model,
        "ANTHROPIC_DEFAULT_SONNET_MODEL": resolved_model,
        "ANTHROPIC_DEFAULT_HAIKU_MODEL": "deepseek-v4-flash",
        "CLAUDE_CODE_SUBAGENT_MODEL": resolved_model,
        "CLAUDE_CODE_EFFORT_LEVEL": effort or pipeline.CLAUDE_DS_DEFAULT_EFFORT,
    }
    return ("claude", extra)


# Reviewer model settings. The reviewer runs under env -i isolation (HOME and
# CODEX_HOME point at a per-PR scrub dir) *and* --ignore-user-config, so the
# engine can never read the operator's own config itself. The tick — the
# trusted parent — reads it instead and forwards the resolved values as
# explicit flags. These fallbacks apply when the file is absent, unparseable,
# or the keys are missing/malformed; without them codex would silently drop to
# its own built-in review defaults.
#
# Only top-level keys are read, and that is complete rather than partial:
# codex rejects the legacy `profile = "..."` key outright (since 0.146), and
# profiles v2 layer $CODEX_HOME/<name>.config.toml only when --profile is
# passed per invocation, which the pipeline never does.
_REVIEWER_MODEL_FALLBACK = "gpt-5.5"
_REVIEWER_EFFORT_FALLBACK = "high"

# codex resolves its own config root from CODEX_HOME (`--profile` layers
# $CODEX_HOME/<name>.config.toml), so the tick must resolve it the same way —
# reading ~/.codex unconditionally would hand a relocated operator the pinned
# fallback while claiming their default in the provenance log.
_REVIEWER_CONFIG_HOME_DEFAULT = "~/.codex"
_REVIEWER_CONFIG_FILENAME = "config.toml"

# Each value is validated for the sink it actually reaches.
#
# Effort is interpolated into a -c model_reasoning_effort="<v>" TOML
# expression, so it must be a bare token: a quote or newline could close the
# string and append a second, unreviewed config key. The operator config's
# review_effort is validated against the same grammar at startup.
_REVIEWER_EFFORT_RE = pipeline.REVIEW_EFFORT_RE
# Model is its own argv element; see pipeline.ENGINE_MODEL_RE, which the
# resolver also applies to review_model, model and fix_model.
_REVIEWER_MODEL_RE = pipeline.ENGINE_MODEL_RE

_REVIEWER_VALUE_RE = {
    "model": _REVIEWER_MODEL_RE,
    "model_reasoning_effort": _REVIEWER_EFFORT_RE,
}

# Only these two keys are ever read from the operator config — derived from the
# grammar map above so a key can never be whitelisted without declaring the
# shape its sink accepts. Forwarding the file wholesale would hand the reviewer
# — the one engine whose entire input is attacker-controlled PR-head content —
# the operator's [mcp_servers] (a node REPL is arbitrary code execution),
# [projects.*] sandbox_mode/network_access, hooks, and notify hooks. Adding a
# key here widens that boundary: don't, unless the key provably cannot affect
# sandboxing, tool access, or execution.
_REVIEWER_CONFIG_KEYS = tuple(_REVIEWER_VALUE_RE)


def resolve_reviewer_model_settings(
    *,
    model_override: str = "",
    effort_override: str = "",
    config_path: str | None = None,
) -> tuple[str, str]:
    """Resolve the reviewer's model and reasoning effort.

    Precedence: explicit override → operator's codex config → pinned fallback.

    Args:
        model_override: Explicit model from ``--review-model``. Empty — or
            failing the shape check for its sink — falls through to the
            operator config.
        effort_override: Explicit effort from ``--review-effort``. Resolves
            the same way as ``model_override``.
        config_path: Path to the operator's codex config. ``None`` resolves
            it from ``CODEX_HOME`` (see :func:`_reviewer_config_path`).

    Returns:
        ``(model, effort)`` — the values to pass as ``--model`` and
        ``-c model_reasoning_effort=...``. Never empty.
    """
    # Overrides are shape-checked like config values: they reach the same two
    # sinks, and the resolver is the one point every entry path funnels
    # through. An unusable override falls through to config, then to the pin.
    model = _reviewer_safe_value("model", model_override, "--review-model")
    effort = _reviewer_safe_value(
        "model_reasoning_effort", effort_override, "--review-effort",
    )

    defaults = _codex_defaults(config_path) if not model or not effort else {}
    role = _codex_settings(model, effort, defaults, reviewer=True)
    return role.model, role.effort


def _codex_defaults(config_path: str | None = None, *, quiet: bool = False) -> dict[str, str]:
    """Read only the two safe scalars, together, from the operator's Codex file."""
    path = os.path.expanduser(config_path if config_path is not None else _reviewer_config_path())
    try:
        with open(path, "rb") as fh:
            config = tomllib.load(fh)
    except (OSError, ValueError, RecursionError):
        return {}
    return {key: _reviewer_config_str(config, key, quiet=quiet) for key in _REVIEWER_CONFIG_KEYS}


class RoleSettings(NamedTuple):
    """Controller choices. An empty value leaves the choice to the provider."""

    engine: str
    model: str
    effort: str
    model_source: str
    effort_source: str

    def sources(self) -> dict[str, str]:
        result = {"model_source": self.model_source, "effort_source": self.effort_source}
        if not self.model or not self.effort:
            result["limitation"] = "Provider defaults are unobserved and may change between launches."
        return result

    def preview(self) -> dict[str, str]:
        return {"engine": self.engine, "model": self.model, "effort": self.effort,
                **self.sources(), "cooldown_domain": _engine_quota_domain(self.engine)}


def _codex_settings(
    model: str, effort: str, defaults: Mapping[str, str], *, reviewer: bool,
    model_source: str = "cli", effort_source: str = "cli",
) -> RoleSettings:
    """Share top-level defaults. Only the isolated reviewer needs pinned fallbacks."""
    if not model:
        model = defaults.get("model", "")
        model_source = "codex_config" if model else "provider_default"
        if reviewer and not model:
            model, model_source = _REVIEWER_MODEL_FALLBACK, "pipeline_fallback"
    if not effort:
        candidate = defaults.get("model_reasoning_effort", "")
        if candidate and (reviewer or candidate in pipeline.CODEX_EFFORT_LEVELS):
            effort, effort_source = candidate, "codex_config"
        elif reviewer:
            effort, effort_source = _REVIEWER_EFFORT_FALLBACK, "pipeline_fallback"
        else:
            effort_source = "provider_default"
    return RoleSettings("codex", model, effort, model_source, effort_source)


def resolve_role_settings(
    config: pipeline.ResolvedConfig, *, quiet: bool = False,
) -> dict[str, RoleSettings]:
    """Complete validated pipeline routes once, without importing provider policy."""
    sources = dict(config.route_sources)
    codex = None
    roles = {}
    for stage, prefix, engine, model, effort in (
        ("implement", "impl", config.impl_engine, config.model, config.effort),
        ("fix", "fix", config.fix_engine, config.fix_model, config.fix_effort),
        ("review", "review", "codex", config.review_model, config.review_effort),
    ):
        # Inheritance precedes provider defaults. A fixer without its own
        # layer can only have a value from the compatible implementer.
        model_source = sources.get(prefix + "_model", "implementer" if model else "provider_default")
        effort_source = sources.get(prefix + "_effort", "implementer" if effort else "provider_default")
        if engine == "codex":
            if codex is None and (not model or not effort):
                codex = _codex_defaults(quiet=quiet)
            roles[stage] = _codex_settings(
                model, effort, codex or {}, reviewer=stage == "review",
                model_source=model_source, effort_source=effort_source,
            )
            continue
        if engine == "claude-ds":
            if not model:
                model, model_source = pipeline.effective_engine_model(engine, model), "pipeline_fallback"
            if not effort:
                effort, effort_source = pipeline.CLAUDE_DS_DEFAULT_EFFORT, "pipeline_fallback"
        roles[stage] = RoleSettings(engine, model, effort, model_source, effort_source)
    return roles


def role_preview(roles: Mapping[str, RoleSettings]) -> dict[str, dict[str, str]]:
    """One allowlist for setup, standalone config and the applied tick log."""
    return {stage: role.preview() for stage, role in roles.items()}


class InvocationSettings:
    """Retain only role choices and the identity needed to reuse them safely."""

    def __init__(self) -> None:
        self.repo = ""
        self.roles: dict[str, RoleSettings] = {}

    def apply(self, repo: str, config: pipeline.ResolvedConfig) -> pipeline.ResolvedConfig:
        """Overlay the first tick's choices on this tick's live policy."""
        if not self.roles:
            self.repo = repo
            self.roles = resolve_role_settings(config)
        impl, fix, review = self.roles["implement"], self.roles["fix"], self.roles["review"]
        if not pipeline.same_repository(repo, self.repo) or (
            config.impl_engine, config.fix_engine
        ) != (impl.engine, fix.engine):
            raise ValueError("target or writer engine changed during loop; restart to select new role settings")
        return dataclasses.replace(
            config, model=impl.model, effort=impl.effort, fix_model=fix.model,
            fix_effort=fix.effort, review_model=review.model, review_effort=review.effort,
        )


def _operator_codex_home() -> str:
    """Return the operator's codex home directory.

    Returns:
        ``$CODEX_HOME`` when set and non-empty, else the expanded
        ``~/.codex``. Both the model config and the auth.json the reviewer
        symlinks live here, so they must resolve through this one function.
    """
    return os.path.expanduser(
        os.environ.get("CODEX_HOME") or _REVIEWER_CONFIG_HOME_DEFAULT
    )


def _reviewer_config_path() -> str:
    """Return the path to the operator's codex config file.

    Returns:
        ``<codex home>/config.toml`` — see :func:`_operator_codex_home`.
    """
    return os.path.join(_operator_codex_home(), _REVIEWER_CONFIG_FILENAME)


def _reviewer_config_str(
    config: dict[str, Any], key: str, source: str = "operator config", *, quiet: bool = False,
) -> str:
    """Extract one whitelisted reviewer config key as a safe scalar string.

    Args:
        config: The parsed operator config.
        key: The key to read. Must be in :data:`_REVIEWER_CONFIG_KEYS`.
        source: Where the value came from, for the reject diagnostic.

    Returns:
        The value, or ``""`` when absent or unusable — see
        :func:`_reviewer_safe_value`.

    Raises:
        ValueError: If ``key`` is not whitelisted.
    """
    return _reviewer_safe_value(key, config.get(key), source, quiet=quiet)


def _reviewer_safe_value(key: str, value: object, source: str, *, quiet: bool = False) -> str:
    """Return ``value`` when it is a usable value for ``key``, else ``""``.

    A present-but-unusable value is reported on stderr rather than swapped
    silently: the reviewer would otherwise run a model the operator never
    chose, with nothing in the run explaining the difference.

    Args:
        key: The setting being resolved. Must be in
            :data:`_REVIEWER_CONFIG_KEYS`.
        value: The candidate value (any type — config is operator-edited
            TOML).
        source: Where the value came from (config path or flag name), used
            in the diagnostic.

    Returns:
        The value, or ``""`` when it is absent, not a string, or fails the
        shape check for its sink (:data:`_REVIEWER_VALUE_RE`).

    Raises:
        ValueError: If ``key`` is not whitelisted.
    """
    if key not in _REVIEWER_CONFIG_KEYS:
        raise ValueError(f"{key!r} is not a whitelisted reviewer config key")
    if value is None or value == "":
        return ""
    if isinstance(value, str) and _REVIEWER_VALUE_RE[key].fullmatch(value):
        return value
    if quiet:
        return ""
    print(
        f"tick: ignoring {key} from {source}: "
        f"not a usable {key} value, falling back",
        file=sys.stderr,
    )
    return ""


# Narrow pre-approved grants for headless Claude implementer/fixer engines.
# The default auto mode can approve additional calls through its classifier;
# this list is not a ceiling. dontAsk denies calls that would otherwise prompt.
# Neither mode bypasses operator settings: deny rules are needed to forbid
# force-push, remote-branch deletion, or arbitrary refspec push under auto.
# Writer dispatch supplies no push grant. Only the controller publishes.
_ENGINE_ALLOWED_TOOLS_BASE = (
    "Read Edit Write "
    "Bash(git add *) Bash(git commit *) Bash(git status) Bash(git diff *) "
    "Bash(git status *) Bash(git rev-parse *) Bash(git merge-base *) "
    "Bash(git log *)"
)

# The verification commands an engine is permitted to run are a *permission
# grant*, not an instruction: the engine prompts tell the engine to run the
# repository's own verification commands and follow its CLAUDE.md/AGENTS.md,
# because only the target repo knows what those are. Under dontAsk, undeclared
# commands needing approval are denied; under auto they reach the classifier.
# A denial can still prevent verification and completion in either mode.
#
# The packaged floor is empty. Grants come from operator-owned configuration;
# dispatch pins that choice for launch, completion and durable PR evidence.


def _engine_verify_tools(repo: str = "") -> tuple[str, ...]:
    """Return the engine's verification-command permissions, as `Bash(...)`.

    Reads the resolved ``verify_tools`` — the operator's per-repository value,
    else their default, else the packaged floor — and grants exactly that.
    There is no fallback beneath it: the floor *is* the fallback, and anything
    substituted here would be a grant the operator had already narrowed away.
    An empty resolved list therefore grants no verification command at all,
    which is what ``verify_tools = []`` says.

    Production dispatch validates the resolved configuration and passes its
    own pinned tuple to the launcher. This helper serves callers without that
    snapshot; the body check prevents them from serializing an unsafe grant.
    It does not turn malformed configuration into a dispatchable empty grant:
    startup and dispatch reject resolver errors before publishing custody.

    Args:
        repo: The resolved target as ``owner/name``, for its config layer.

    Returns:
        The permission entries, each already wrapped in ``Bash(...)``.
    """
    return tuple(
        f"Bash({entry})"
        for entry in pipeline.resolve_config(repo).verify_tools
        if pipeline.VERIFY_TOOL_BODY_RE.match(entry)
    )


def _valid_pr_base(ref: object) -> bool:
    """Check a literal target branch without expanding previous-checkout syntax."""
    if not isinstance(ref, str) or not ref or "@{" in ref:
        return False
    try:
        git("check-ref-format", "--branch", ref)
    except (OSError, ValueError, subprocess.CalledProcessError):
        return False
    return True


# Keep the separate restrictions on branches the controller can push.
_PUSH_HEAD_REF_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._/-]{0,254}")


def _valid_push_head_ref(head_ref: str) -> bool:
    """Reject ambiguous Git arguments, refspecs and revision expressions."""
    if not _PUSH_HEAD_REF_RE.fullmatch(head_ref):
        return False
    if ".." in head_ref or "//" in head_ref or "@{" in head_ref:
        return False
    if head_ref.endswith((".", "/", ".lock")):
        return False
    return True


def _verification_prompt(unconfigured: bool, engine: str = "claude") -> str:
    """Supply the engine's dispatch-bound completion obligation."""
    if not unconfigured:
        if engine == "codex":
            return "Operator verification commands are configured. Run required checks under the Codex approval policy."
        return (
            "Operator verification grants are configured; "
            "grants are not evidence of execution."
        )
    return (
        pipeline.VERIFICATION_WARNING + "\n"
        "Immediately before your successful completion sentinel, output the exact "
        f"line {pipeline.VERIFICATION_WAIVER}. This acknowledges missing grants "
        "only: still run every check prescribed by the target repository. Never "
        "report absent, denied, or failed checks as passing. A denied or failed "
        "required check still requires NEEDS_HUMAN_DECISION."
    )


def _engine_allowed_tools(verify_tools: tuple[str, ...] | None = None) -> str:
    """Compose writer grants for local work and verification.

    Args:
        verify_tools: Dispatch-pinned grants, already wrapped in Bash(...).
            None resolves config for callers outside dispatch; () grants nothing.

    Returns:
        The full ``--allowedTools`` string for the engine launch.
    """
    # The tick drives one canonical target, so the per-repository layer of the
    # operator's config is TRUSTED_HEAD_REPO's — passing nothing here would
    # silently ignore a `[repos."owner/name"] verify_tools` override.
    # An operator who granted no verification command gets no empty slot in the
    # argv for it: `--allowedTools` is whitespace-separated, and a stray double
    # space is a difference in the security boundary's serialization that no
    # test of the resolved list would catch.
    if verify_tools is None:
        verify_tools = _engine_verify_tools(TRUSTED_HEAD_REPO)
    return " ".join((_ENGINE_ALLOWED_TOOLS_BASE, *verify_tools))


_CLAUDE_STREAM_WRAPPER = os.path.join(
    os.path.dirname(os.path.abspath(__file__)), "claude_stream_wrapper.py",
)


def _heartbeat_path(wt_dir: str) -> str:
    """Return the progress-heartbeat path for one engine worktree.

    Absolute, always. The wrapper that writes this file runs with ``cwd`` set
    to ``wt_dir``, so a relative worktree would resolve a second time
    underneath itself, into a directory that does not exist.
    ``ProgressHeartbeat`` swallows that ``OSError`` by design, so the failure
    is silent: the engine exits 0, the result is valid, and the detector then
    reads a heartbeat nothing ever writes.

    :func:`_resolve_wt_root` makes ``WT_ROOT`` absolute on both its branches,
    so production callers already pass an absolute ``wt_dir`` — this
    resolution is the guard that keeps that a property of the path, not of
    every call site. Resolving here rather than at the launch site also keeps
    the producer and the reader on one definition of the path.

    Args:
        wt_dir: The engine's worktree directory.

    Returns:
        The absolute heartbeat file path, alongside the stage's result file.
    """
    return os.path.abspath(
        os.path.join(wt_dir, claude_stream_wrapper.HEARTBEAT_FILENAME),
    )


def claude_engine_argv(
    engine_bin: str,
    *,
    permission_mode: str,
    allowed_tools: str,
    model: str = "",
    settings: str = "",
    skill_plugin: str = "",
    json_schema: str = "",
) -> list[str]:
    """Return the headless Claude argv every implementer and fixer runs.

    One definition shared with setup's route probe, which must launch the way
    dispatch does — the same flags, the same settings, and no
    ``--permission-prompt-tool`` — or it measures a different permission path
    than the one engines take.

    Without ``settings`` the engine loads the operator's Claude settings
    hierarchy, which is written for interactive sessions. ``--settings`` layers
    above the user, project and local files, so it can override a scalar such
    as ``sandbox.enabled``. Permission rule lists merge across sources instead:
    it can add deny rules but cannot remove a user allow rule.

    Args:
        engine_bin: The engine binary (``"claude"``).
        permission_mode: ``"auto"`` or ``"dontAsk"``.
        allowed_tools: The complete ``--allowedTools`` value.
        model: ``--model`` value; empty omits the flag.
        settings: ``--settings`` value (the resolved ``engine_settings``);
            empty omits the flag.
        json_schema: ``--json-schema`` value; empty omits the flag. Only the
            fixer passes one (``fixer_reports.schema()``): Claude Code then
            returns the report in the result's ``structured_output``.

    Returns:
        The argv, without the stream wrapper dispatch places in front of it.
    """
    argv = [
        engine_bin, "-p",
        "--permission-mode", permission_mode,
        "--allowedTools", allowed_tools,
        "--output-format", "stream-json",
        "--verbose",
    ]
    if model:
        argv += ["--model", model]
    if settings:
        argv += ["--settings", settings]
    if skill_plugin:
        argv += ["--plugin-dir", skill_plugin]
    if json_schema:
        argv += ["--json-schema", json_schema]
    return argv


def _launch_write_engine(*, engine_bin: str, effort: str = "", **kwargs) -> subprocess.Popen[bytes] | None:
    """Select native transport without sharing engine-specific CLI settings."""
    if engine_bin != "codex":
        return _launch_claude_engine(engine_bin=engine_bin, **kwargs)
    return _launch_codex_engine(effort=effort, **kwargs)


def _launch_codex_engine(
    *, prompt: str, wt_dir: str, result_path: str, env: dict[str, str],
    model: str = "", effort: str = "",
    permission_mode: str = "auto", verify_tools: tuple[str, ...] | None = None,
    engine_settings: str = "", skills: Sequence[str] = (),
    fix_report_protocol_version: int | None = None,
) -> subprocess.Popen[bytes] | None:
    """Launch a writer with inherited auth and Codex's automatic approval review.

    Strict Claude policies are refused. Verification grants have no Codex flag.
    The shared prompt requires local commits and reserves publication for harvest.
    Codex policy decides whether each command
    may execute. Denial must be reported, never retried with broader policy.
    """
    handles = []
    try:
        problem = pipeline.codex_policy_problem(permission_mode, engine_settings)
        if problem:
            raise ValueError(problem)
        pipeline.validate_target_context(
            pipeline.ResolvedTarget(TRUSTED_HEAD_REPO, TARGET_REMOTE), cwd=wt_dir, env=env,
        )
        paths = native_skills.prepare_writer(
            install_root=pipeline.INSTALL_SKILLS_ROOT, worktree=Path(wt_dir), skills=skills,
        )
        prompt += ("\n\nController-owned native skill links (do not commit or replace):\n"
                   + "\n".join(f"- {name}: {path}" for name, path in paths.items())
                   + "\nUse the exact installed source named above even if the target has a same-named skill. "
                   "Skill discovery is not compliance evidence. Request approval through the configured "
                   "automatic reviewer for protected Git metadata and authenticated networking when needed. "
                   "If the reviewer denies a required action, report NEEDS_HUMAN_DECISION and the denied "
                   "command; do not change the sandbox/approval policy.\n")
        Path(wt_dir, "prompt.txt").write_text(prompt)
        for path, mode in ((Path(wt_dir, "prompt.txt"), "rb"),
                           (Path(result_path), "wb"), (Path(wt_dir, "stderr.log"), "wb")):
            handles.append(path.open(mode))
        proc = subprocess.Popen(
            [sys.executable, str(Path(__file__).with_name("codex_write_wrapper.py")),
             "--heartbeat", _heartbeat_path(wt_dir),
             *(["--fix-report-protocol-version", str(fix_report_protocol_version)]
               if fix_report_protocol_version is not None else []),
             "--", *codex_write_wrapper.engine_argv(model=model, effort=effort)],
            stdin=handles[0], stdout=handles[1], stderr=handles[2], cwd=wt_dir,
            start_new_session=True, env=env,
        )
        _track_engine_child(proc)
        return proc
    except (OSError, ValueError) as exc:
        print(f"tick: refusing Codex write launch: {exc}", file=sys.stderr)
        return None
    finally:
        for handle in handles:
            handle.close()


def _launch_claude_engine(
    *,
    engine_bin: str,
    prompt: str,
    wt_dir: str,
    result_path: str,
    env: dict[str, str],
    model: str = "",
    permission_mode: str = "auto",
    verify_tools: tuple[str, ...] | None = None,
    engine_settings: str = "",
    skills: Sequence[str] = (),
    fix_report_protocol_version: int | None = None,
    json_schema: str = "",
) -> subprocess.Popen[bytes] | None:
    """Launch headless ``claude -p`` with narrow pre-approved tool grants.

    ``claude`` has no ``-o`` output flag: the prompt is fed via stdin from
    ``prompt.txt`` and the result JSON is captured by redirecting stdout to
    ``result_path`` (stderr to ``stderr.log``). The prompt travels via stdin
    rather than argv because argv is visible in ``ps`` and size-capped.
    The engine runs in its own process group (``start_new_session``) so a
    later kill targets only the engine's tree, not the tick's.

    The wrapper is also told where to write its progress heartbeat. Both
    wrapperless stages launch through here, so implementer and fixer get the
    heartbeat from one place rather than two call sites that can drift.

    Args:
        engine_bin: The engine binary (``"claude"``).
        prompt: The full prompt text.
        wt_dir: The engine's worktree directory (also the Popen cwd).
        result_path: Path stdout is redirected to (``result.json``).
        env: The environment for the engine process.
        model: The model to pass to ``--model``. Empty (the default) omits
            the flag entirely so the CLI resolves the operator's own
            configured model — passing a value here overrides it.
        verify_tools: Dispatch-pinned verification grants; never re-resolve a
            provided empty tuple after recording the warning state.
        permission_mode: The ``--permission-mode`` value for the engine:
            ``"auto"`` (default) or ``"dontAsk"``. ``auto`` routes
            non-allowlisted tool calls through the auto-mode classifier while
            the bounded ``--allowedTools`` allowlist still resolves first.
        engine_settings: The target's resolved ``engine_settings``, passed as
            ``--settings``; empty (the default) omits the flag.
        json_schema: The fixer report schema, passed as ``--json-schema``;
            empty (the default) omits the flag.

    Returns:
        The Popen handle, or ``None`` when target validation, prompt/result
        file setup or spawn failed (the caller cleans up the worktree and logs).

    Raises:
        ValueError: When ``permission_mode`` is not one of the supported
            modes — the engine must never launch with an unknown mode.
    """
    if permission_mode not in ("dontAsk", "auto"):
        raise ValueError(
            f"permission_mode must be 'dontAsk' or 'auto', "
            f"got {permission_mode!r}"
        )
    try:
        pipeline.validate_target_context(
            pipeline.ResolvedTarget(TRUSTED_HEAD_REPO, TARGET_REMOTE),
            cwd=wt_dir, env=env,
        )
    except (OSError, ValueError) as exc:
        print(f"tick: refusing engine launch: target validation failed: {exc}", file=sys.stderr)
        return None

    skill_plugin = ""
    skill_grants = ""
    if skills:
        try:
            skill_plugin = native_skills.claude_plugin(pipeline.INSTALL_SKILLS_ROOT, skills)
            skill_grants = " " + " ".join(
                f"Skill({native_skills.CLAUDE_NAMESPACE}:{name})" for name in skills
            )
        except (OSError, ValueError):
            print("tick: refusing engine launch: native skill setup failed", file=sys.stderr)
            return None
    prompt_path = os.path.join(wt_dir, "prompt.txt")
    stderr_path = os.path.join(wt_dir, "stderr.log")
    engine_cmd = claude_engine_argv(
        engine_bin,
        permission_mode=permission_mode,
        allowed_tools=_engine_allowed_tools(verify_tools) + skill_grants,
        model=model,
        settings=engine_settings,
        skill_plugin=skill_plugin,
        json_schema=json_schema,
    )
    prompt_fh = result_fh = stderr_fh = None
    try:
        with open(prompt_path, "w") as fh:
            fh.write(prompt)
        prompt_fh = open(prompt_path, "rb")
        result_fh = open(result_path, "wb")
        stderr_fh = open(stderr_path, "wb")
        proc = subprocess.Popen(
            [
                sys.executable, _CLAUDE_STREAM_WRAPPER,
                "--heartbeat", _heartbeat_path(wt_dir),
                *(["--fix-report-protocol-version", str(fix_report_protocol_version)]
                  if fix_report_protocol_version is not None else []),
                "--", *engine_cmd,
            ],
            stdin=prompt_fh,
            stdout=result_fh,
            stderr=stderr_fh,
            cwd=wt_dir,
            start_new_session=True,
            env=env,
        )
        _track_engine_child(proc)
        return proc
    except OSError:
        return None
    finally:
        # The child holds its own copies of the descriptors; close the
        # parent's so the tick does not leak fds across dispatches.
        for handle in (prompt_fh, result_fh, stderr_fh):
            if handle is not None:
                try:
                    handle.close()
                except OSError:
                    pass


_HISTORY_QUERY = """query(
    $owner: String!, $name: String!, $number: Int!, $endCursor: String
) {
    repository(owner: $owner, name: $name) {
        pullRequest(number: $number) {
            %s(first: 100, after: $endCursor) {
                totalCount
                nodes { %s }
                pageInfo { hasNextPage endCursor }
            }
        }
    }
}"""


# Read identical records through the discussion and controller connections.
_COMMENT_HISTORY_QUERY = _HISTORY_QUERY % ("comments", discussion_context.COMMENT_FIELDS)
_REVIEW_INPUT_QUERY = _HISTORY_QUERY % ("reviews", discussion_context.REVIEW_FIELDS)


def _comment_history_snapshot(number: int, *, reviews: bool = False) -> list[dict]:
    """Read a cursor traversal with consistent counts and unique records.

    GraphQL supplies edit provenance, which REST authorship/timestamps cannot
    establish. Cardinality checks detect deletion during traversal even if a
    cursor implementation were to skip a shifted record.
    """
    field = "reviews" if reviews else "comments"
    query = _REVIEW_INPUT_QUERY if reviews else _COMMENT_HISTORY_QUERY
    owner, name = TRUSTED_HEAD_REPO.split("/", 1)
    pages = gh_json(
        "api", "graphql", "--hostname", "github.com", "--paginate", "--slurp",
        "-f", f"query={query}", "-f", f"owner={owner}",
        "-f", f"name={name}", "-F", f"number={number}",
    )
    if not isinstance(pages, list) or not pages:
        raise ValueError("comment pagination returned no page array")
    comments: list[dict] = []
    seen: set[str] = set()
    cursors: set[str] = set()
    total: int | None = None
    for index, page in enumerate(pages):
        try:
            if page.get("errors"):
                raise ValueError("comment query returned GraphQL errors")
            connection = page["data"]["repository"]["pullRequest"][field]
            nodes = connection["nodes"]
            count = connection["totalCount"]
            info = connection["pageInfo"]
            more, cursor = info["hasNextPage"], info["endCursor"]
        except (AttributeError, KeyError, TypeError) as exc:
            raise ValueError("comment pagination returned a malformed page") from exc
        if not isinstance(nodes, list) or len(nodes) > 100:
            raise ValueError("comment pagination returned malformed nodes")
        if type(count) is not int or count < 0 or (total is not None and count != total):
            raise ValueError("comment count changed during pagination or is invalid")
        total = count
        if type(more) is not bool or more != (index < len(pages) - 1):
            raise ValueError("comment pagination ended before the final page")
        if more and len(nodes) != 100:
            raise ValueError("comment pagination returned an incomplete page")
        if nodes:
            if not isinstance(cursor, str) or not cursor or cursor in cursors:
                raise ValueError("comment pagination has an invalid or repeated cursor")
            cursors.add(cursor)
        elif cursor is not None or len(pages) != 1:
            raise ValueError("comment pagination returned an unexpected empty page")
        for entry in nodes:
            if not isinstance(entry, dict):
                raise ValueError("comment pagination contains a malformed entry")
            comment_id = entry.get("id")
            if not isinstance(comment_id, str) or not comment_id or comment_id in seen:
                raise ValueError("comment pagination contains an invalid or repeated id")
            seen.add(comment_id)
            comments.append(entry)
    if len(comments) != total:
        raise ValueError("comment pagination did not return the declared total")
    return comments


def _ordered_fixer_inputs(comments: list[dict], reviews: list[dict]) -> list[dict]:
    """Merge by publication time without modifying the source records."""
    if not reviews:
        return comments
    entries = list(comments)
    for review in reviews:
        state = review.get("state")
        if not isinstance(state, str) or state not in {
            "PENDING", "DISMISSED", "APPROVED", "COMMENTED", "CHANGES_REQUESTED",
        }:
            raise ValueError("submitted review has unknown state")
        if state == "PENDING":
            continue
        entries.append({**review, "_input_source": "review", "createdAt": review.get("submittedAt")})
    # At equal timestamps a controller comment wins: an ambiguous same-second
    # submitted review must not release a hold. Within each connection keep order.
    def order(entry: dict) -> tuple:
        value = entry.get("createdAt")
        try:
            if not isinstance(value, str):
                raise ValueError
            timestamp = dt.datetime.fromisoformat(value.replace("Z", "+00:00"))
            if timestamp.tzinfo is None:
                raise ValueError
        except ValueError as exc:
            raise ValueError("fixer input has unknown publication time") from exc
        return timestamp, entry.get("_input_source") != "review"
    return sorted(entries, key=order)


def _read_comment_history(
    number: int, *, phase: str, stage: str, tick_log: TickLog | None,
    trusted_author: str | None = None,
    include_reviews: bool = False, approved_reviewers: Sequence[str] = (),
    discussion_pr: dict | None = None,
) -> list[object] | None:
    """Require two matching complete traversals before trusting comment history.

    A changing history is retained for a later tick, never retried until it
    happens to permit progress. This detects observed races; GitHub supplies no
    atomic snapshot spanning reads and subsequent dispatch/publication.
    """
    author = TRUSTED_REVIEW_AUTHOR if trusted_author is None else trusted_author

    def snapshot() -> tuple[dict[str, list[dict]], list[dict], int]:
        records = {"comments": _comment_history_snapshot(number)}
        inputs = records["comments"]
        if include_reviews:
            reviews = _comment_history_snapshot(number, reviews=True)
            inputs = _ordered_fixer_inputs(inputs, reviews)
            records["reviews"] = [r for r in reviews if r["state"] != "PENDING"]
        trusted = pipeline.trusted_comment_history(inputs, trusted_author=author)
        if include_reviews:
            pipeline.fixer_input_comment(inputs, trusted_author=author, approved_reviewers=approved_reviewers)
        return records, inputs, len(trusted)

    def matches(left: list[dict], right: list[dict]) -> bool:
        # Compare one record at a time even for oversized histories. Typed JSON
        # distinguishes invalid edit provenance such as 0 from false.
        canonical = pipeline.review_reports.canonical
        return len(left) == len(right) and all(
            canonical(a) == canonical(b) for a, b in zip(left, right)
        )

    try:
        records, comments, trusted_count = snapshot()
        confirmed, confirmed_inputs, _ = snapshot()
        # Also check the connection order and draft creation times the merge can hide.
        if confirmed_inputs != comments or any(
            not matches(entries, confirmed[field]) for field, entries in records.items()
        ):
            raise ValueError("comment history changed between complete reads")
        if discussion_pr is not None and any(
            not matches(entries, discussion_pr[field]) for field, entries in records.items()
        ):
            raise ValueError("comment history changed since discussion acquisition")
    except (subprocess.CalledProcessError, ValueError) as exc:
        reason = f"comment history unavailable or untrusted: {exc} — retained for retry"
        print(f"tick: PR #{number}: {reason}", file=sys.stderr)
        if tick_log:
            tick_log.log(pr=number, phase=phase, stage=stage,
                         action="comment_history_refused", reason=reason)
        return None
    if trusted_count != len(comments) and tick_log:
        tick_log.log(pr=number, phase=phase, stage=stage,
                     action="comment_authors_ignored",
                     reason=f"ignored {len(comments) - trusted_count} comments from other authors")
    return comments


# --- gh / git helpers ---


def _gh_repo_args(args: tuple[str, ...], repo: str | None) -> tuple[str, ...]:
    """Bind commands without interpreting user content as repository flags."""
    if args and args[0] in {"pr", "issue"}:
        target_repo = TRUSTED_HEAD_REPO if repo is None else repo
        if not target_repo:
            raise ValueError("target repository has not been resolved")
        # The resolver accepts github.com remotes. Pin the host as well so
        # GH_HOST or local gh configuration cannot redirect this identity.
        return (*args, "--repo", f"github.com/{target_repo}")
    return args


def gh(
    *args: str, check: bool = True, repo: str | None = None,
) -> subprocess.CompletedProcess:
    """Run a ``gh`` command and return the completed process.

    ``encoding="utf-8", errors="replace"`` prevents ``UnicodeDecodeError`` on
    non-UTF-8 bytes (CJK, emoji, smart quotes in issue bodies). The ``gh``
    CLI always emits UTF-8; ``errors="replace"`` is a safety net.

    Args:
        *args: Arguments to pass to ``gh``.
        check: If True (default), raise on non-zero exit.
        repo: Explicit ``owner/name`` for qualified reads, such as a linked issue
            in another repository. Defaults to the canonical target. Use this
            keyword instead of embedding ``--repo`` in ``args``.

    Returns:
        The completed process with captured stdout/stderr.

    Raises:
        subprocess.CalledProcessError: If ``check`` is True and exit != 0.
    """
    return subprocess.run(
        ["gh", *_gh_repo_args(args, repo)],
        capture_output=True,
        encoding="utf-8",
        errors="replace",
        check=check,
    )


def gh_json(*args: str, repo: str | None = None) -> Any:
    """Run ``gh --json ...`` and return parsed JSON.

    Args:
        *args: Arguments to pass to ``gh`` (typically ``--json`` queries).
        repo: Optional explicit ``owner/name`` for qualified issue reads.

    Returns:
        The parsed JSON value.

    Raises:
        subprocess.CalledProcessError: On non-zero exit.
    """
    result = gh(*args, check=True, repo=repo)
    return json.loads(result.stdout)


def gh_text(*args: str, repo: str | None = None) -> str:
    """Run ``gh ...`` and return stripped stdout text.

    Args:
        *args: Arguments to pass to ``gh``.
        repo: Optional explicit ``owner/name`` for qualified issue reads.

    Returns:
        The stripped stdout text.

    Raises:
        subprocess.CalledProcessError: On non-zero exit.
    """
    result = gh(*args, check=True, repo=repo)
    return result.stdout.strip()


# --- relabel ---


def relabel(
    entity: str,
    number: int,
    from_label: str,
    to_label: str,
    *,
    tick_log: "TickLog | None" = None,
    phase: str = "",
    stage: str = "",
) -> None:
    """Transition a PR/issue's pipeline label on GitHub.

    Handles the ``gh pr edit`` or ``gh issue edit`` label mutation. Empty
    ``from_label`` omits ``--remove-label``. ``from_label == to_label`` is a
    no-op. When ``to_label`` is terminal, emits best-effort operator
    notifications after the GitHub edit succeeds.

    Args:
        entity: ``"pr"`` or ``"issue"`` — the GitHub entity type.
        number: The PR or issue number.
        from_label: The label to remove (empty string = no removal).
        to_label: The label to add.
        tick_log: Optional structured tick log for notification entries.
        phase: Tick phase for the notification entry.
        stage: Pipeline stage for the notification entry.
    """
    if from_label == to_label:
        return
    try:
        if from_label:
            gh(
                entity, "edit", str(number),
                "--add-label", to_label,
                "--remove-label", from_label,
            )
        else:
            gh(entity, "edit", str(number), "--add-label", to_label)
    except subprocess.CalledProcessError:
        if to_label in _TERMINAL_LABELS:
            _log_terminal_label_failure(
                entity, number, to_label, tick_log, phase, stage, "label edit failed",
            )
        raise
    if to_label in _TERMINAL_LABELS and tick_log is not None:
        _notify_terminal_label(entity, number, to_label, tick_log, phase, stage)


def _notify_terminal_label(
    entity: str,
    number: int,
    label: str,
    tick_log: "TickLog | None",
    phase: str,
    stage: str,
    *,
    rounds: int | None = None,
    max_iterations: int | None = None,
) -> None:
    """Emit best-effort operator signals for terminal label transitions."""
    reason = f"{entity} #{number} reached terminal label {label}"
    print(f"tick: {reason}", file=sys.stderr)
    if tick_log is not None:
        details = {"entity": entity, "label": label}
        if label == pipeline.LABEL_MAX_ITERATIONS:
            details.update(rounds=rounds, max_iterations=max_iterations)
        tick_log.log(
            pr=number,
            phase=phase,
            stage=stage,
            action="notify_terminal_label",
            reason=reason,
            details=details,
        )
    _emit_operator_notification(
        title="PR pipeline terminal label",
        message=reason,
    )


def _log_terminal_label_failure(
    entity: str,
    number: int,
    label: str,
    tick_log: "TickLog | None",
    phase: str,
    stage: str,
    failure: str,
) -> None:
    """Record a terminal label that did not land, for the operator event feed.

    The success path logs ``notify_terminal_label``; without this record a
    failed transition leaves the feed silent while the item keeps its earlier
    label. The record changes no retry state: each caller keeps its own
    custody and retries on a later tick. The reason is stable across those
    retries so that the feed reports one unchanged failure once.
    """
    if tick_log is None:
        return
    tick_log.log(
        pr=number,
        phase=phase,
        stage=stage,
        action="terminal_label_failed",
        reason=f"{entity} #{number} could not move to {label}",
        details={"entity": entity, "label": label, "failure": failure},
    )


def _relabel_with_context(
    entity: str,
    number: int,
    from_label: str,
    to_label: str,
    *,
    tick_log: "TickLog | None",
    phase: str,
    stage: str,
) -> None:
    """Relabel with notification context only when a tick log exists."""
    if tick_log is None:
        relabel(entity, number, from_label, to_label)
        return
    relabel(
        entity,
        number,
        from_label,
        to_label,
        tick_log=tick_log,
        phase=phase,
        stage=stage,
    )


def _restore_released_in_flight_label(
    entity: str, number: int, label: str, *, observed: list[str] | None,
) -> bool | None:
    """Re-add an in-flight label whose release lost its justification.

    A release is only ever justified by a hold that outranks the pipeline's
    own custody. When that hold turns out to be gone, the removal has to be
    undone or the item can be left carrying no workflow label at all — a state
    no later tick can route, because the marker is then outside pipeline
    custody and gets archived as ordinary cleanup.

    That is the whole justification, so it does not extend to an item some
    other workflow label already owns: the release runs only under a hold, and
    nothing later removes an in-flight label re-added beside a human's
    transition, so the item would sit at a pipeline label no tick will ever
    clear and no dispatcher will ever pick up. It costs no admission
    slot — the cap counts markers — but the item is stranded until a person
    strips the label by hand. An unreadable observation names no owner and is
    restored like an empty one.

    Args:
        entity: ``"pr"`` or ``"issue"`` — the GitHub entity type.
        number: The PR or issue number.
        label: The in-flight label to restore.
        observed: The pipeline labels read after the release landed, or
            ``None`` when that read failed.

    Returns:
        ``None`` when no restore was owed because another workflow label
        already owns the item; otherwise whether a read-back confirms the
        label is back on it.
    """
    if observed:
        return None
    try:
        gh(entity, "edit", str(number), "--add-label", label)
        labels = _pipeline_labels(
            gh_json(entity, "view", str(number), "--json", "labels"),
        )
    except (subprocess.CalledProcessError, ValueError):
        return False
    return labels is not None and label in labels


def _restore_outcome_note(restored: bool | None) -> str:
    """Render the restore half of a release-refusal log reason."""
    if restored is None:
        return "another workflow label owns the item"
    if restored:
        return "restored in-flight custody"
    return "could not confirm restored in-flight custody"


def _release_in_flight_label(
    entity: str,
    number: int,
    label: str,
    *,
    tick_log: "TickLog | None",
    phase: str,
    stage: str,
    required_hold_label: str,
) -> bool:
    """Remove the pipeline's own in-flight label without adding anything.

    Used when proven engine death ends a dispatch whose item is under a human
    hold. ``relabel`` always adds a target label, which would be a custody
    mutation here; this emits a pure ``--remove-label`` so the operator's hold
    survives untouched.

    Args:
        entity: ``"pr"`` or ``"issue"`` — the GitHub entity type.
        number: The PR or issue number.
        label: The in-flight label to release. Must not be a human hold.
        tick_log: Tick log handle, or ``None``.
        phase: Tick phase for the log entry.
        stage: Pipeline stage for the log entry.
        required_hold_label: Exact workflow hold that justifies this release
            and must survive it. Required rather than defaulted: the hold is
            the *only* thing that makes removing the pipeline's own label
            legitimate, so a caller with none to name has lost that provenance
            and the release fails closed. A default would let a later decision
            path opt out of the guard by omission — which is how this helper's
            two call sites came to disagree in the first place.

    The removal is confirmed by a read-back before returning success. A plain
    relabel elsewhere can skip that, but here the caller destroys the marker
    immediately afterwards — and the marker is the only thing that can re-prove
    death. An unconfirmed release would leave the in-flight label standing over
    a destroyed marker: a markerless in-flight item, which no tick clears
    and no dispatcher picks up. It spends nothing — the cap counts
    markers, so the slot is freed by the very destruction that stranded it —
    but the item is stuck at a pipeline label until a person strips it, with
    the one artifact that could have re-proved death already gone.

    Returns:
        ``True`` when the removal landed and was confirmed absent (or was
        refused as a no-op because ``label`` is not a pipeline in-flight
        label), ``False`` when the mutation or its confirmation failed and the
        caller must retain custody.
    """
    if label in pipeline.HOLD_LABELS or label not in _STAGE_IN_FLIGHT_LABELS.values():
        # Defense in depth: this path exists only to drop an automation
        # receipt. Anything else is human custody and is never mutated here.
        return True
    if required_hold_label not in pipeline.HOLD_LABELS:
        if tick_log:
            tick_log.log(
                pr=number, phase=phase, stage=stage,
                action="label_release_failed",
                reason=(
                    "refusing a release with no known workflow hold to "
                    "justify it"
                ),
                details={
                    "release_label": label,
                    "required_hold_label": required_hold_label,
                },
            )
        return False
    try:
        before = _pipeline_labels(
            gh_json(entity, "view", str(number), "--json", "labels"),
        )
    except (subprocess.CalledProcessError, ValueError):
        before = None
    if before is None or required_hold_label not in before:
        if tick_log:
            tick_log.log(
                pr=number, phase=phase, stage=stage,
                action="label_release_failed",
                reason="observed workflow hold changed before release",
                details={
                    "release_label": label,
                    "required_hold_label": required_hold_label,
                },
            )
        return False
    try:
        gh(entity, "edit", str(number), "--remove-label", label)
        confirmed = _pipeline_labels(
            gh_json(entity, "view", str(number), "--json", "labels"),
        )
    except (subprocess.CalledProcessError, ValueError):
        # ValueError covers malformed/truncated JSON on a zero-exit gh. The
        # removal has already landed here, so raising would escape to the
        # tick_crash handler and stop the loop instead of retaining custody.
        confirmed = None
    if confirmed is None or label in confirmed:
        if tick_log:
            tick_log.log(
                pr=number, phase=phase, stage=stage,
                action="label_release_failed",
                reason="retaining scratch until the in-flight label is released",
                details={"release_label": label},
            )
        return False
    if required_hold_label not in confirmed:
        restored = _restore_released_in_flight_label(
            entity, number, label, observed=confirmed,
        )
        if tick_log:
            tick_log.log(
                pr=number, phase=phase, stage=stage,
                action="label_release_failed",
                reason=(
                    "observed workflow hold changed during release; "
                    + _restore_outcome_note(restored)
                ),
                details={
                    "release_label": label,
                    "required_hold_label": required_hold_label,
                    "in_flight_restored": restored,
                },
            )
        return False
    if tick_log:
        tick_log.log(
            pr=number, phase=phase, stage=stage,
            action="in_flight_label_released",
            reason="proven engine death under a human hold freed the slot",
            details={"release_label": label},
        )
    return True


def _pipeline_labels(payload: object) -> list[str] | None:
    """Extract the complete ai:* label set from a gh labels payload."""
    if not isinstance(payload, dict):
        return None
    raw_labels = payload.get("labels")
    if not isinstance(raw_labels, list):
        return None
    labels: list[str] = []
    for label in raw_labels:
        if not isinstance(label, dict) or not isinstance(label.get("name"), str):
            return None
        name = label["name"]
        if name.startswith("ai:"):
            labels.append(name)
    return labels


def _converge_pipeline_labels(
    entity: str,
    number: int,
    target_label: str,
    *,
    tick_log: "TickLog | None",
    phase: str,
    stage: str,
    verify_fixer: Callable[[], set[str] | None] | None = None,
    rounds: int | None = None,
    max_iterations: int | None = None,
    review_labels: list[str] | None = None,
) -> bool:
    """Converge all remote pipeline labels to one target, or none.

    The add and every removal are combined into a single ``gh edit`` mutation
    followed by a verification read, so the window for a partially applied
    transition is one API call, not one per label. A failed mutation, a
    verified mismatch, or an unreadable verification read all return ``False``
    so the dispatch marker and scratch remain durable for the next tick to
    retry: the retained marker keeps the item in the reconcile set, and a
    transition that actually landed completes its bookkeeping through the
    already-converged early return on that retry.

    ``ai:needs-human-decision`` is the human hold: when it is present,
    convergence refuses to touch the labels and fails closed, even for an
    escalation to that same label. The operator's current label set is the
    durable custody authority.

    Hold targets are the one exception to the already-converged contract above.
    When the remote already sits at exactly the hold this call wanted to set,
    ``False`` is returned rather than ``True``: automation cannot prove it
    created that hold, and reporting success would let a caller continue into
    scratch cleanup on a human's label. Bookkeeping is not resumed by a later
    escalation either — the hold gate in ``_reconcile_one`` leaves held items
    alone — so it is instead completed by the group-death cleanup path, which
    archives the scratch, clears the attempt counter, and releases the
    in-flight label once the engine is provably gone. A pending terminal
    intent is the exception: its resume re-runs before the hold gate and
    classifies the live label set itself (:func:`_terminal_relabel_state`), so
    an exact hold reads as its own landed relabel and finishes local custody,
    while a different hold sitting beside the stage's in-flight label reads as
    ``held`` — the resume never calls this function there, because it could
    only refuse, and instead releases the in-flight label so the label set
    stops claiming pipeline custody the hold has already taken authority over.
    The admission slot is freed by the custody move that destroys the marker,
    not by that release; the cap counts markers, never labels.
    """
    # Review harvest checks identity and labels together immediately before
    # this call. A separate label read could authorize removing a new owner.
    labels = review_labels
    if labels is None:
        try:
            labels = _pipeline_labels(
                gh_json(entity, "view", str(number), "--json", "labels"),
            )
        except (subprocess.CalledProcessError, ValueError):
            # ValueError covers malformed/truncated JSON from a zero-exit gh.
            labels = None

    def terminal_failed(failure: str) -> bool:
        if target_label in _TERMINAL_LABELS:
            _log_terminal_label_failure(
                entity, number, target_label, tick_log, phase, stage, failure,
            )
        return False

    if labels is None:
        return terminal_failed("label read failed")

    expected = [target_label] if target_label else []
    if sorted(set(labels)) == expected:
        # A pre-existing hold is human custody.  Treating it as our own
        # already-landed mutation would let callers continue into scratch
        # cleanup without any causal proof that automation created the hold.
        if target_label in pipeline.HOLD_LABELS:
            if tick_log:
                tick_log.log(
                    pr=number, phase=phase, stage=stage,
                    action="human_hold_retained",
                    reason=(
                        "target human hold already present; refusing to "
                        "claim automation ownership"
                    ),
                    details={"target_label": target_label},
                )
            return False
        if target_label in _TERMINAL_LABELS:
            _notify_terminal_label(
                entity, number, target_label, tick_log, phase, stage,
                rounds=rounds, max_iterations=max_iterations,
            )
        return True

    holds_present = pipeline.HOLD_LABELS & set(labels)
    if holds_present:
        if tick_log:
            tick_log.log(
                pr=number, phase=phase, stage=stage,
                action="human_hold_retained",
                reason="human hold label present; refusing to converge",
                details={
                    "target_label": target_label,
                    "hold_labels": sorted(holds_present),
                },
            )
        return False

    if stage == "fix" and not publication.fixer_custody(
        labels, allow_handoff=target_label == pipeline.LABEL_REVISED,
    ):
        return False
    if verify_fixer is not None:
        # Only the final PR identity check can authorize a pending fixer
        # response. Base every removal on the labels from that same read.
        verified = verify_fixer()
        if verified is None:
            return False
        labels = sorted(verified)

    mutation_args: list[str] = []
    if target_label and target_label not in labels:
        mutation_args += ["--add-label", target_label]
    for label in dict.fromkeys(labels):
        if label != target_label:
            mutation_args += ["--remove-label", label]
    try:
        gh(entity, "edit", str(number), *mutation_args)
    except subprocess.CalledProcessError:
        return terminal_failed("label edit failed")

    try:
        final_labels = _pipeline_labels(
            gh_json(entity, "view", str(number), "--json", "labels"),
        )
    except (subprocess.CalledProcessError, ValueError):
        final_labels = None
    if final_labels is None:
        # The mutation reported success but the confirmation read failed.
        # Fail closed anyway: a hold added concurrently between the initial
        # read and the mutation could still be present alongside the target,
        # and only a verified read can rule that out. The retained marker
        # keeps the item in the reconcile set, so the next tick re-enters
        # this helper, hits the already-converged early return, and completes
        # the interrupted bookkeeping idempotently.
        if tick_log:
            tick_log.log(
                pr=number, phase=phase, stage=stage,
                action="label_convergence_unverified",
                reason=(
                    "mutation succeeded; verification read failed — "
                    "retaining custody for an idempotent retry"
                ),
                details={"target_label": target_label},
            )
        return False
    if sorted(set(final_labels)) != expected:
        return terminal_failed("label set did not converge")

    if target_label in _TERMINAL_LABELS:
        _notify_terminal_label(
            entity, number, target_label, tick_log, phase, stage,
            rounds=rounds, max_iterations=max_iterations,
        )
    return True


def _resolve_dispatchable_pickup_label(
    entity: str,
    number: int,
    *,
    stage: str,
    authoritative_in_flight: list[pipeline.InFlightRef],
    tick_log: "TickLog | None",
) -> str | None:
    """Return the pickup label this candidate may be dispatched from.

    The pickup queries are label *filters*, not eligibility proofs: they select
    every open item carrying a pickup label, including one that also carries an
    in-flight label or a human hold. Since then a markerless in-flight item is
    never converged, so a partial transition on another machine — in-flight
    label added, pickup label not yet removed — is a state that persists for
    the life of that engine and keeps matching the query. The local marker
    scan cannot disprove it, because that engine's marker is on the other
    machine's disk.

    So dispatch proves eligibility from the item's own complete label set,
    read at the point of decision, before any mutating step, and judges it with
    :func:`pipeline.resolve_pickup_eligibility` — the same rule every cadence
    probe applies, so dispatch and cadence cannot disagree about what counts as
    work. Every branch fails closed: the candidate simply waits for a tick that
    can prove it is free.

    Skips when:

    - the identity is already in the authoritative in-flight set (this tick has
      seen its in-flight label, or already dispatched it at *any* stage) —
      free, no read;
    - the label set is unreadable;
    - for an issue, :func:`_issue_pickup` refuses its live evidence;
    - :func:`pipeline.resolve_pickup_eligibility` refuses it: an in-flight
      label, a human hold, or anything but exactly one pickup label across all
      of the entity's stages.

    Args:
        entity: ``"issue"`` or ``"pr"``.
        number: The issue or PR number to check.
        stage: The pipeline stage asking, used for eligibility and log entries.
        authoritative_in_flight: In-flight refs known to this tick, including
            engines it launched earlier in the same DISPATCH phase — at any
            stage, since all three dispatchers share one list.
        tick_log: Tick log handle, or ``None``.

    Returns:
        The single pickup label the item currently carries, or ``None`` when
        dispatch must skip it.
    """
    def skip(reason: str, details: dict[str, object] | None = None) -> None:
        if tick_log:
            tick_log.log(
                pr=number, phase="dispatch", stage=stage,
                action="skip", reason=reason, details=details,
            )

    kind = "issue" if entity == "issue" else "pr"
    held_by = [
        ref for ref in authoritative_in_flight
        if ref.kind == kind and ref.number == number
    ]
    if held_by:
        skip(
            "already in-flight this tick",
            {"in_flight_labels": sorted({ref.label for ref in held_by})},
        )
        return None

    if kind == "issue":
        return pipeline.LABEL_AVAILABLE if _issue_pickup_admitted(number, tick_log) else None

    try:
        lines = gh_text(
            entity, "view", str(number),
            "--json", "labels", "-q", ".labels[].name",
        )
    except subprocess.CalledProcessError:
        skip("label read failed; cannot prove dispatch eligibility")
        return None

    labels = {line.strip() for line in lines.splitlines() if line.strip()}

    verdict = pipeline.resolve_pickup_eligibility(labels, entity=kind, stage=stage)
    if not verdict.label:
        skip(verdict.reason, {"blocking_labels": list(verdict.blocking)})
        return None

    return verdict.label


# GitHub's ``totalCount`` ignores ``itemTypes``. ``filteredCount`` counts the
# label events after the cursor, so it is the count that proves completeness.
_PR_PICKUP_QUERY = """query(
    $owner: String!, $name: String!, $number: Int!, $endCursor: String
) {
    repository(owner: $owner, name: $name) {
        pullRequest(number: $number) {
            number state
            labels(first: 100) { totalCount nodes { name } }
            timelineItems(first: 100, after: $endCursor, itemTypes: [LABELED_EVENT]) {
                filteredCount
                nodes {
                    __typename
                    ... on LabeledEvent {
                        id createdAt actor { __typename login } label { name }
                    }
                }
                pageInfo { hasNextPage endCursor }
            }
        }
    }
}"""


class Pickup(NamedTuple):
    """Whether one item may start an engine from its pickup label now.

    Attributes:
        admitted: ``True`` only when the item passes all live pickup checks.
        reason: Empty when ``admitted``; otherwise why it is refused.
        details: The labels or the label actor behind ``reason``, for the log.
    """

    admitted: bool
    reason: str = ""
    details: dict[str, object] | None = None


_ISSUE_PICKUP_QUERY = """query IssuePickup(
    $owner: String!, $name: String!, $number: Int!, $blockers: String, $events: String
) {
    repository(owner: $owner, name: $name) {
        issue(number: $number) {
            number state repository { nameWithOwner } author { login }
            labels(first: 100) { totalCount nodes { name } }
            subIssuesSummary { total }
            closedByPullRequestsReferences(first: 100, includeClosedPrs: false) {
                totalCount nodes { number state repository { nameWithOwner } }
            }
            issueDependenciesSummary { totalBlockedBy }
            blockedBy(first: 100, after: $blockers) {
                totalCount pageInfo { hasNextPage endCursor }
                nodes { number state stateReason repository { nameWithOwner } }
            }
            timelineItems(first: 100, after: $events, itemTypes: [LABELED_EVENT]) {
                filteredCount pageInfo { hasNextPage endCursor }
                nodes {
                    __typename
                    ... on LabeledEvent {
                        id createdAt actor { __typename login } label { name }
                    }
                }
            }
        }
    }
}"""


def _read_issue_pickup(number: int) -> tuple[dict, list[dict], str]:
    """Fetch both connections together, advancing their cursors independently.

    A finished connection repeats its final page while the other advances.
    Refuse a changed page, a repeated cursor or an incomplete event history.
    The dependency classifier checks the blocker totals after the last page.
    """
    owner, name = TRUSTED_HEAD_REPO.split("/", 1)
    args = ("api", "graphql", "--hostname", "github.com", "-f", f"query={_ISSUE_PICKUP_QUERY}",
            "-f", f"owner={owner}", "-f", f"name={name}", "-F", f"number={number}")
    cursors: dict[str, str] = {}
    seen: set[tuple[str, str]] = set()
    finished: dict[str, dict] = {}
    pages: list[dict] = []
    events: list[dict] = []
    remaining: int | None = None
    total_blockers = None
    while True:
        after = [arg for key, cursor in cursors.items() for arg in ("-f", f"{key}={cursor}")]
        try:
            page = gh_json(*args, *after)
        except subprocess.CalledProcessError as exc:
            # gh exits nonzero even for GraphQL field errors with partial data.
            page = json.loads(exc.stdout or "null")
            if not isinstance(page, dict) or not page.get("errors"):
                raise
        issue = page["data"]["repository"]["issue"]
        if pipeline.github_item_identity(issue) != (TRUSTED_HEAD_REPO.casefold(), number):
            raise ValueError("issue identity changed")
        if page.get("errors"):
            pages.append(page)
            break
        summary = issue["issueDependenciesSummary"]["totalBlockedBy"]
        if "blockers" in finished:
            if summary != total_blockers:
                raise ValueError("dependency summary changed during pagination")
        else:
            total_blockers = summary
            pages.append(page)
        for key, field in (("blockers", "blockedBy"), ("events", "timelineItems")):
            connection = issue[field]
            if key in finished:
                if connection != finished[key]:
                    raise ValueError("issue changed during pagination")
                continue
            nodes, info = connection["nodes"], connection["pageInfo"]
            if not isinstance(nodes, list) or type(info["hasNextPage"]) is not bool:
                raise ValueError("invalid issue page")
            if key == "events":
                count = connection["filteredCount"]
                if (type(count) is not int or count < len(nodes)
                        or (remaining is not None and count != remaining)):
                    raise ValueError("label event count changed")
                remaining = count - len(nodes)
                events.extend(nodes)
            if not info["hasNextPage"]:
                finished[key] = connection
                continue
            cursor = info["endCursor"]
            if not nodes or not isinstance(cursor, str) or not cursor or (key, cursor) in seen:
                raise ValueError("invalid issue cursor")
            seen.add((key, cursor))
            cursors[key] = cursor
        if len(finished) == 2:
            break

    verdict = pipeline.dependency_verdict(pages)
    if verdict == "unknown":
        raise ValueError("incomplete dependency read")
    if not page.get("errors") and (
        remaining != 0 or len({event["id"] for event in events}) != len(events)
        or any(event["__typename"] != "LabeledEvent" or not isinstance(event["id"], str)
               or not event["id"] for event in events)
    ):
        raise ValueError("incomplete label events")
    return issue, events, verdict


def _issue_pickup(number: int) -> Pickup:
    """One live issue decision for dispatch, launch and all cadence probes.

    Raise ValueError for unknown reads. Dispatch then refuses without writing
    and cadence cannot count this observation toward a quiet streak.
    """
    try:
        issue, events, verdict = _read_issue_pickup(number)
        state = issue["state"]
        trusted = _issue_author_trust(issue)
        connection = issue["labels"]
        labels = _pipeline_labels({"labels": connection["nodes"]})
        children = issue["subIssuesSummary"]["total"]
        closing = issue["closedByPullRequestsReferences"]
        prs = closing["nodes"]
        if (state not in ("OPEN", "CLOSED") or trusted is None or labels is None
                or type(connection["totalCount"]) is not int
                or connection["totalCount"] != len(connection["nodes"])
                or type(children) is not int or children < 0
                or not isinstance(prs, list) or type(closing["totalCount"]) is not int
                or closing["totalCount"] != len(prs)
                or any(pr["state"] != "OPEN" for pr in prs)):
            raise ValueError("incomplete issue metadata")
        refs = [pipeline.github_item_identity(pr) for pr in prs]
    except (AttributeError, KeyError, TypeError, OSError, subprocess.SubprocessError) as exc:
        raise ValueError("issue pickup read failed") from exc
    if state != "OPEN" or not trusted:
        return Pickup(False, "issue closed or author not trusted")
    pickup = pipeline.resolve_pickup_eligibility(labels, entity="issue", stage="implement")
    if not pickup.label:
        return Pickup(False, pickup.reason, {"blocking_labels": list(pickup.blocking)})
    actor = pipeline.resolve_pickup_label_actor(
        events, label=pickup.label, operator_login=TRUSTED_REVIEW_AUTHOR,
    )
    if actor.unreadable:
        raise ValueError(actor.reason)
    if verdict == "unresolvable":
        return Pickup(False, "unresolvable blocker")
    if not actor.allowed:
        return Pickup(False, actor.reason, {"label": pickup.label, "actor": actor.actor})
    if children:
        return Pickup(False, "Goal with sub-issues")
    if refs:
        repo, pr = refs[0]
        return Pickup(False, f"open PR {repo}#{pr} closes issue")
    if verdict == "waiting":
        return Pickup(False, "waiting for open blocker")
    return Pickup(True)


def _issue_pickup_admitted(
    number: int, tick_log: TickLog | None, *, engine: str = "", action: str = "skip",
) -> bool:
    try:
        pickup = _issue_pickup(number)
    except ValueError as exc:
        pickup = Pickup(False, f"issue pickup unknown: {exc}")
    if not pickup.admitted and tick_log:
        tick_log.log(pr=number, phase="dispatch", stage="implement", action=action,
                     reason=pickup.reason, engine=engine, details=pickup.details)
    return pickup.admitted


def _read_pr_pickup(number: int) -> tuple[str, list[str], list[dict]]:
    """Read one PR's state, labels, and every label event.

    Returns:
        ``(state, labels, events)``. State and labels come from the last page,
        so they are not older than the events.

    Raises:
        subprocess.CalledProcessError: When ``gh`` exits with an error.
        ValueError: When the query cannot run or the pages cannot prove
            the complete current state.
    """
    owner, name = TRUSTED_HEAD_REPO.split("/", 1)
    try:
        pages = gh_json(
            "api", "graphql", "--hostname", "github.com", "--paginate", "--slurp",
            "-f", f"query={_PR_PICKUP_QUERY}", "-f", f"owner={owner}",
            "-f", f"name={name}", "-F", f"number={number}",
        )
    except OSError as exc:
        raise ValueError("could not run gh to read PR label events") from exc
    if not isinstance(pages, list) or not pages:
        raise ValueError("label event read returned no pages")
    events: list[dict] = []
    remaining: int | None = None
    try:
        for index, page in enumerate(pages):
            pr = page["data"]["repository"]["pullRequest"]
            state, labels, timeline = pr["state"], pr["labels"], pr["timelineItems"]
            nodes, count = timeline["nodes"], timeline["filteredCount"]
            if (
                page.get("errors") or pr["number"] != number
                or state not in ("OPEN", "CLOSED", "MERGED")
                or labels["totalCount"] != len(labels["nodes"])
                or type(count) is not int
                or (remaining is not None and count != remaining)
                or timeline["pageInfo"]["hasNextPage"] is not (index < len(pages) - 1)
            ):
                raise ValueError("label event read is incomplete or changed")
            if any(
                node["__typename"] != "LabeledEvent" or not node["label"]["name"]
                for node in nodes
            ):
                raise ValueError("label event read returned a malformed event")
            events.extend(nodes)
            remaining = count - len(nodes)
        names = _pipeline_labels({"labels": labels["nodes"]})
        unique = len({node["id"] for node in events}) == len(events)
    except (AttributeError, KeyError, TypeError) as exc:
        raise ValueError("label event read returned a malformed page") from exc
    if remaining != 0 or not unique or names is None:
        raise ValueError("label event read is incomplete")
    return state, names, events


def _pr_pickup(number: int, *, stage: str = "", pre_label: str = "") -> Pickup:
    """Decide from one live read whether a PR may start an engine.

    Reviewer and fixer admission, the final check before launch, and every
    cadence probe call this one function, so they cannot disagree about which
    PR is work. It applies :func:`pipeline.resolve_pickup_eligibility` and then
    the D18 policy, :func:`pipeline.resolve_pickup_label_actor`.

    Args:
        number: The PR number.
        stage: The stage that asks, or ``""`` for any stage.
        pre_label: The pickup label the caller prepared for. Another current
            pickup label refuses, because the stage inputs depend on it.

    Raises:
        subprocess.CalledProcessError: When the ``gh`` read fails.
        ValueError: When the read cannot prove the current state. Dispatch
            refuses; cadence stays warm.
    """
    state, labels, events = _read_pr_pickup(number)
    if state != "OPEN":
        return Pickup(False, f"PR is {state}")
    verdict = pipeline.resolve_pickup_eligibility(labels, entity="pr", stage=stage)
    if not verdict.label:
        return Pickup(False, verdict.reason, {"blocking_labels": list(verdict.blocking)})
    if pre_label and verdict.label != pre_label:
        return Pickup(False, "pickup label changed during dispatch",
                        {"blocking_labels": [verdict.label]})
    actor = pipeline.resolve_pickup_label_actor(
        events, label=verdict.label, operator_login=TRUSTED_REVIEW_AUTHOR,
    )
    if actor.unreadable:
        raise ValueError(actor.reason)
    if not actor.allowed:
        return Pickup(False, actor.reason, {"label": verdict.label, "actor": actor.actor})
    return Pickup(True)


def _pr_pickup_admitted(
    number: int, *, stage: str, pre_label: str, engine: str,
    tick_log: "TickLog | None", action: str = "skip",
) -> bool:
    """Apply :func:`_pr_pickup` for dispatch and log a refusal.

    A refusal writes no label. A failed read refuses too: the next tick reads
    the PR again.
    """
    try:
        verdict = _pr_pickup(number, stage=stage, pre_label=pre_label)
    except (subprocess.CalledProcessError, ValueError) as exc:
        cause = "GitHub read failed" if isinstance(exc, subprocess.CalledProcessError) else str(exc)
        verdict = Pickup(False, f"cannot prove who added the pickup label: {cause}")
    if not verdict.admitted and tick_log:
        tick_log.log(
            pr=number, phase="dispatch", stage=stage, action=action,
            reason=verdict.reason, engine=engine, details=verdict.details,
        )
    return verdict.admitted


def _pr_launch_allowed(
    number: int, *, stage: str, pre_label: str, engine: str, wt_dir: str,
    tick_log: "TickLog | None",
) -> bool:
    """Check the PR again just before its engine starts (design §5.4).

    Worktree setup takes time, and the operator can hold, replan, or close the
    PR during it. A refusal removes the prepared worktree with any lease
    marker in it and writes no label. It is not a launch failure, so it never
    escalates. The caller must not record a receipt before this check passes.
    """
    if _pr_pickup_admitted(
        number, stage=stage, pre_label=pre_label, engine=engine,
        tick_log=tick_log, action="launch_refused",
    ):
        return True
    cleanup_scratch(wt_dir)
    return False


# --- cleanup_scratch ---


def cleanup_scratch(wt_path: str) -> None:
    """Remove the engine's worktree scratch directory.

    Deletes markers, result files, and completion envelopes so a later
    dispatch does not mistake a stale result for a fresh one. The worktree
    directory itself is also removed.

    Also removes the corresponding reviewer scrub directory (``pr-{N}-scrub``
    under the same parent), which lives outside the worktree.

    Args:
        wt_path: Path to the worktree directory (e.g. ``.claude/worktrees/pr-42``).
    """
    if os.path.isdir(wt_path):
        shutil.rmtree(wt_path, ignore_errors=True)
    # Scrub dir for reviewers lives alongside the worktree, not inside it.
    scrub_dir = os.path.join(os.path.dirname(wt_path),
                             os.path.basename(wt_path) + "-scrub")
    if os.path.isdir(scrub_dir):
        try:
            try:
                shutil.rmtree(scrub_dir)
            except PermissionError:
                # A test can leave nonempty read-only directories. Only
                # change opened directories in this scrub tree, never the
                # targets of links to credentials, installed skills or tools.
                for _, _, _, fd in os.fwalk(scrub_dir, follow_symlinks=False):
                    mode = stat.S_IMODE(os.fstat(fd).st_mode)
                    if mode & 0o700 != 0o700:
                        os.fchmod(fd, mode | 0o700)
                shutil.rmtree(scrub_dir)
        except OSError as exc:
            print(f"tick: could not remove reviewer scratch {scrub_dir}: {exc}", file=sys.stderr)


def _surface_retained_scratch_dirs(
    wt_root: str,
    tick_log: "TickLog | None",
) -> None:
    """Emit a log entry for each retained scratch dir with no live engine.

    Runs at the start of each tick so orphaned directories (from
    ``kill_escalate``, failed relabel custody, or interrupted harvests)
    are impossible to miss in the tick log.

    Args:
        wt_root: Worktree root directory.
        tick_log: Tick log handle, or ``None`` to skip.
    """
    if tick_log is None:
        return
    try:
        entries = os.listdir(wt_root)
    except OSError:
        return
    for entry in sorted(entries):
        if not (entry.startswith("pr-") or entry.startswith("issue-")):
            continue
        wt_dir = os.path.join(wt_root, entry)
        if not os.path.isdir(wt_dir):
            continue
        marker_path = Path(wt_dir, "dispatch.json")
        # Use the same observation for the read and its diagnostic. A second
        # lookup could fail again or describe a replacement dispatch.
        marker = None
        reason = "no dispatch marker"
        try:
            if stat.S_ISREG(marker_path.stat().st_mode):
                marker = publication.read(marker_path)
                reason = "corrupt dispatch marker"
        except FileNotFoundError:
            pass
        except OSError:
            reason = "unreadable dispatch marker"
        if not isinstance(marker, dict):
            if tick_log:
                tick_log.log(
                    pr=None, phase="startup", stage="", action="retained_scratch",
                    reason=reason,
                    details={"wt_dir": wt_dir, "entry": entry},
                )
            continue
        try:
            classify_state, _identity, _pid_alive = _classify_marker(
                wt_dir, marker, result_file=None,
            )
        except Exception:  # noqa: BLE001
            tick_log.log(
                pr=None,
                phase="startup",
                stage="",
                action="retained_scratch",
                reason="classify failed",
                details={"wt_dir": wt_dir, "entry": entry},
            )
            continue
        if classify_state not in ("live", "launching"):
            dispatch_id = marker.get("dispatch_id")
            tick_log.log(
                pr=marker.get("pr_number") if isinstance(marker.get("pr_number"), int) else None,
                phase="startup",
                stage=str(marker.get("stage", "")),
                action="retained_scratch",
                reason=f"classify={classify_state}",
                dispatch_id=dispatch_id if isinstance(dispatch_id, str) else "",
                details={"wt_dir": wt_dir, "entry": entry,
                         "classify_state": classify_state},
            )


def _result_excerpt(value: object, *, limit: int = 500) -> str:
    """Return a bounded single-line excerpt for engine result text."""
    if not isinstance(value, str):
        return ""
    excerpt = value.replace("\n", "\\n")
    if len(excerpt) <= limit:
        return excerpt
    return f"{excerpt[:limit]}..."


def _engine_result_summary(
    *,
    result_raw: str,
    harvest_result: dict[str, object],
    harvest_action: str,
    harvest_label: str,
) -> dict[str, object]:
    """Build a redaction-safe summary of a harvested engine result."""
    try:
        result_obj: object = json.loads(result_raw)
    except (ValueError, RecursionError):
        result_obj = None

    details: dict[str, object] = {
        "valid_json": isinstance(result_obj, dict),
        "result_bytes": len(result_raw.encode("utf-8", errors="replace")),
        "harvest_action": harvest_action,
        "harvest_label": harvest_label,
        "sentinel": harvest_result.get("sentinel"),
        "usage": (engine_usage.codex_usage(result_obj.get("usage"), partial=result_obj.get("is_error") is not False)
                  if isinstance(result_obj, dict) and result_obj.get("engine") == "codex"
                  else engine_usage.claude_usage(result_obj)),
        "reported_models": engine_usage.claude_models(result_obj),
    }
    details["skills_used"], details["skill_usage_status"] = _skill_usage_summary(result_obj)
    if not isinstance(result_obj, dict):
        return details

    permission_denials = result_obj.get("permission_denials")
    denial_tools: list[str] = []
    if isinstance(permission_denials, list):
        for denial in permission_denials:
            if isinstance(denial, dict):
                tool_name = denial.get("tool_name")
                if isinstance(tool_name, str):
                    denial_tools.append(tool_name)

    for key in ("is_error", "api_error_status", "stop_reason", "duration_ms"):
        value = result_obj.get(key)
        if isinstance(value, (str, int, float, bool)) or value is None:
            details[key] = value

    turns = result_obj.get("num_turns")
    details["num_turns"] = turns if type(turns) is int and 0 <= turns <= 2**63 - 1 else None

    # The wrapper sums usage, turns and duration across the CLI's per-segment
    # result events when a background task re-entered the session; this count
    # marks that aggregation (1 means a single result event; absent is legacy).
    result_events = result_obj.get("result_events")
    details["result_events"] = (
        result_events if type(result_events) is int and 1 <= result_events <= 2**63 - 1 else None
    )

    details["result_excerpt"] = _result_excerpt(result_obj.get("result"))
    details["permission_denial_count"] = (
        len(permission_denials) if isinstance(permission_denials, list) else 0
    )
    details["permission_denial_tools"] = denial_tools
    return details


def _replace_evidence_file(
    archive_dir: str,
    filename: str,
    write: Callable[[str], object],
) -> bool:
    """Write one archive file through a temporary sibling, then replace it.

    A published report can already name the archive, so its files must stay
    whole: a crash or failed write leaves the previous complete file, or no
    file, never a partial one. A later attempt overwrites a leftover sibling.

    Args:
        archive_dir: The archive directory.
        filename: The destination file name inside ``archive_dir``.
        write: Writes the complete content to the path it receives.

    Returns:
        ``True`` once the complete file is in place.
    """
    partial = os.path.join(archive_dir, f".{filename}.partial")
    try:
        write(partial)
        os.replace(partial, os.path.join(archive_dir, filename))
    except OSError:
        try:
            os.unlink(partial)
        except OSError:
            pass
        return False
    return True


def _copy_regular_evidence(source: str, partial: str, *, metadata: bool = False) -> None:
    """Stream evidence without trusting an earlier file-type check."""
    with (
        open(source, "rb", opener=publication.regular_opener) as src,
        open(partial, "wb", opener=publication.regular_opener) as dst,
    ):
        shutil.copyfileobj(src, dst)
    if metadata:
        shutil.copystat(source, partial)


def _copy_evidence_file(wt_dir: str, archive_dir: str, filename: str, *, required: bool = False) -> bool:
    """Copy one harvest evidence file.

    Returns:
        ``True`` when the copy succeeds or an optional source is absent.
    """
    source = os.path.join(wt_dir, filename)
    if not required and entry_present(source) is False:
        return True
    return _replace_evidence_file(
        archive_dir, filename, lambda partial: _copy_regular_evidence(source, partial, metadata=True),
    )


def _write_git_snapshot(
    wt_dir: str,
    archive_dir: str,
    filename: str,
    *args: str,
) -> bool:
    """Write a git diagnostic snapshot for a harvest archive."""
    try:
        output = git("-C", wt_dir, *args)
    except subprocess.CalledProcessError as exc:
        output = f"<unavailable: git {' '.join(args)} exited {exc.returncode}>"

    def write(partial: str) -> None:
        with open(partial, "w", encoding="utf-8", opener=publication.regular_opener) as fh:
            fh.write(f"{output}\n")

    return _replace_evidence_file(archive_dir, filename, write)


def _harvest_evidence_path(wt_root: str, kind: str, number: int, dispatch_id: str) -> str:
    """Return the stable evidence location used by a terminal intent and its report."""
    safe_dispatch_id = "".join(
        ch if ch.isalnum() or ch in ("-", "_") else "_" for ch in dispatch_id
    ) or "unknown"
    return os.path.join(wt_root, ".harvest-evidence", f"{kind}-{number}-{safe_dispatch_id}")


# Written last by _archive_harvest_evidence. A reused archive without it was
# interrupted during preparation and is completed before anything names it.
_ARCHIVE_PREPARED_MARKER = ".prepared"


def _archive_harvest_evidence(
    *,
    wt_root: str,
    wt_dir: str,
    kind: str,
    number: int,
    dispatch_id: str,
    tick_log: "TickLog | None",
    stage: str = "",
    phase: str = "harvest",
    required_files: tuple[str, ...] = (),
    reuse_existing: bool = False,
) -> str:
    """Preserve engine harvest evidence before scratch cleanup.

    Escalation cleanup deletes ``result.json`` and siblings. This archive keeps a
    local forensic bundle so operators can distinguish model errors, permission
    denials, missing sentinels, and side-effect failures after the label changes.

    With ``reuse_existing`` a retry reuses the prepared directory its own
    earlier attempt left behind instead of creating a suffixed copy: a
    retained prepared archive (e.g. after a failed release or final move) must
    not accumulate one directory per retry tick. The base name embeds the
    dispatch id, which is unique per dispatch, so an existing base directory
    can only belong to this same transition's earlier attempt. Only a
    directory with the prepared marker is returned as is. An earlier attempt
    that stopped during preparation is completed in place from the retained
    source, and is kept when that repair fails: a report may already name it.
    Each file is replaced atomically (see :func:`_replace_evidence_file`), so
    repairing a complete legacy archive never leaves a published file partial.

    Args:
        wt_root: The worktree root holding controller-owned state.
        wt_dir: The item's worktree directory.
        kind: ``"pr"`` or ``"issue"``.
        number: The PR or issue number.
        dispatch_id: The dispatch whose evidence is archived.
        tick_log: Optional tick log.
        stage: The pipeline stage.
        phase: ``"harvest"`` or ``"dispatch"``.
        required_files: Files that must exist in ``wt_dir`` or the archive is
            discarded.
        reuse_existing: When the base directory for this dispatch already
            exists, return it without re-copying once it is marked prepared,
            or complete it in place otherwise.

    Returns:
        The archive directory path, or ``""`` when evidence could not be
        preserved.
    """
    archive_base = _harvest_evidence_path(wt_root, kind, number, dispatch_id)
    archive_root = os.path.dirname(archive_base)
    repairing = reuse_existing and os.path.isdir(archive_base)
    if repairing:
        if os.path.isfile(os.path.join(archive_base, _ARCHIVE_PREPARED_MARKER)):
            return archive_base
        archive_dir = archive_base
    else:
        try:
            os.makedirs(archive_root, exist_ok=True)
        except OSError:
            return ""
        archive_dir = archive_base
        suffix = 2
        while True:
            try:
                os.mkdir(archive_dir)
            except FileExistsError:
                archive_dir = f"{archive_base}-{suffix}"
                suffix += 1
                continue
            except OSError:
                return ""
            break

    archive_ok = all(
        os.path.isfile(os.path.join(wt_dir, filename))
        for filename in required_files
    )
    for filename in (
        "dispatch.json",
        "result.json",
        "review.json",
        "completion.json",
        "stderr.log",
        "prompt.txt",
        "review-comment-body.txt",
        "review-rendered.md",
        "review-manifest.json",
        "review-rejected.json",
        "fix-rendered.md",
        "fix-manifest.json",
        _PR_BODY_SOURCE_FILE,
        _PR_BODY_REVISION_FILE,
        ".pr-metadata-decision.json",
    ):
        if not _copy_evidence_file(wt_dir, archive_dir, filename, required=filename in required_files):
            archive_ok = False
    if not _write_git_snapshot(
        wt_dir, archive_dir, "git-status.txt", "status", "--short",
    ):
        archive_ok = False
    if not _write_git_snapshot(
        wt_dir, archive_dir, "git-diff-stat.txt", "diff", "--stat",
    ):
        archive_ok = False
    if archive_ok:
        try:
            with open(
                os.path.join(archive_dir, _ARCHIVE_PREPARED_MARKER),
                "w",
                encoding="utf-8",
                opener=publication.regular_opener,
            ):
                pass
        except OSError:
            archive_ok = False
    if not archive_ok:
        if not repairing:
            shutil.rmtree(archive_dir, ignore_errors=True)
        return ""

    if tick_log:
        tick_log.log(
            pr=number,
            phase=phase,
            stage=stage or ("implement" if kind == "issue" else "fix"),
            action="harvest_evidence",
            reason="archived result before cleanup",
            engine="",
            dispatch_id=dispatch_id,
            details={"archive_dir": archive_dir},
        )
    return archive_dir


def _discard_prepared_archive(archive_dir: str) -> None:
    """Remove a prepared evidence archive after a failed terminal transition.

    Use only where no published report can reference this directory. The
    caller retains source scratch so a retry can archive it again. Transitions
    that may have published the path must retain it and use ``reuse_existing``
    to avoid creating one directory per retry during a GitHub outage.

    Args:
        archive_dir: The archive directory created by
            :func:`_archive_harvest_evidence`, or ``""``.
    """
    if archive_dir:
        shutil.rmtree(archive_dir, ignore_errors=True)


def _finalize_harvest_archive(
    wt_dir: str,
    archive_dir: str,
    *,
    number: int,
    stage: str,
    phase: str,
    dispatch_id: str,
    tick_log: "TickLog | None",
) -> bool:
    """Move complete scratch into evidence custody and reclaim git metadata.

    The root-level evidence copies are convenient for incident inspection, but
    they are not a complete recovery bundle. Moving the original directory under
    ``scratch/`` preserves untracked and otherwise unknown files before cleanup.
    The move makes a linked git worktree's metadata prunable, so reclamation is
    part of this shared boundary rather than any one caller's cleanup path.

    Args:
        wt_dir: Source scratch directory.
        archive_dir: Prepared archive directory.
        number: Issue or PR number for failure logging.
        stage: Pipeline stage that owns the archive.
        phase: ``"harvest"`` or ``"dispatch"``.
        dispatch_id: Dispatch correlation id.
        tick_log: Tick log handle, or ``None``.

    Returns:
        ``True`` after archive custody moves successfully. Metadata-prune failure
        is logged but does not undo archive custody; the next dispatch retries it.
    """
    scratch_dir = os.path.join(archive_dir, "scratch")
    if not os.path.isdir(wt_dir) or os.path.lexists(scratch_dir):
        return False
    # Terminal reconciliation can bypass ordinary reviewer harvest. Log before
    # the move removes the marker from the next tick's reconciliation set.
    if stage == "review":
        _log_reviewer_skill_observation(
            tick_log=tick_log, number=number, wt_dir=wt_dir, dispatch_id=dispatch_id,
            phase=phase, check_completion=True,
        )
    try:
        os.rename(wt_dir, scratch_dir)
    except OSError:
        return False
    if not _prune_worktree_metadata(os.path.dirname(wt_dir)) and tick_log:
        tick_log.log(
            pr=number,
            phase=phase,
            stage=stage,
            action="worktree_prune_failed",
            reason="git worktree prune failed; stale metadata until next dispatch",
            dispatch_id=dispatch_id,
        )
    return True


def _finalize_terminal_archive(
    *,
    wt_dir: str,
    archive_dir: str,
    number: int,
    stage: str,
    dispatch_id: str,
    reason: str,
    tick_log: "TickLog | None",
) -> bool:
    """Retire terminal recovery evidence only after the scratch move succeeds."""
    if _finalize_harvest_archive(
        wt_dir,
        archive_dir,
        number=number,
        stage=stage,
        phase="harvest",
        dispatch_id=dispatch_id,
        tick_log=tick_log,
    ):
        if stage == "review":
            _clear_review_edit(os.path.dirname(wt_dir), number)
        return True
    if tick_log:
        tick_log.log(
            pr=number,
            phase="harvest",
            stage=stage,
            action="archive_failed",
            reason=reason,
            dispatch_id=dispatch_id,
        )
    return False


def _archive_and_cleanup_scratch(
    *,
    wt_root: str,
    wt_dir: str,
    kind: str,
    number: int,
    dispatch_id: str,
    tick_log: "TickLog | None",
    stage: str,
    phase: str,
    failure_reason: str,
) -> bool:
    """Archive a full scratch tree, then remove its remaining sidecar state.

    Args:
        wt_root: Worktree root containing the evidence directory.
        wt_dir: Scratch directory to archive and clean.
        kind: ``"issue"`` or ``"pr"``.
        number: Issue or PR number.
        dispatch_id: Dispatch correlation id.
        tick_log: Tick log handle, or ``None``.
        stage: Pipeline stage.
        phase: ``"harvest"`` or ``"dispatch"``.
        failure_reason: Operator-facing reason when archival cannot complete.

    Returns:
        ``True`` after cleanup is safe, ``False`` when scratch custody is retained.
    """
    if not os.path.isdir(wt_dir):
        if kind == "pr" and entry_present(wt_dir) is not False:
            return False
        cleanup_scratch(wt_dir)
        return True
    archive_dir = _archive_harvest_evidence(
        wt_root=wt_root,
        wt_dir=wt_dir,
        kind=kind,
        number=number,
        dispatch_id=dispatch_id,
        tick_log=tick_log,
        stage=stage,
        phase=phase,
    )
    archive_ok = bool(archive_dir) and _finalize_harvest_archive(
        wt_dir,
        archive_dir,
        number=number,
        stage=stage,
        phase=phase,
        dispatch_id=dispatch_id,
        tick_log=tick_log,
    )
    if not archive_ok:
        if tick_log:
            tick_log.log(
                pr=number,
                phase=phase,
                stage=stage,
                action="archive_failed",
                reason=failure_reason,
                dispatch_id=dispatch_id,
            )
        return False
    cleanup_scratch(wt_dir)
    return True


def _skill_usage_summary(result: object) -> tuple[list[str], str]:
    """Read wrapper telemetry from the already decoded result."""
    skills = result.get("skills_used") if isinstance(result, dict) else None
    status = result.get("skill_usage_status") if isinstance(result, dict) else None
    if not isinstance(skills, list) or not all(isinstance(s, str) for s in skills):
        return [], "unavailable"
    return skills, "active" if status == "active" else "unavailable"


def _log_skill_context(
    *, tick_log: "TickLog | None", number: int, stage: str,
    dispatch_id: str, engine: str,
) -> None:
    """Record the requested names separately from the existing observation rows."""
    if tick_log:
        requested = IMPLEMENTER_SKILLS if stage == "implement" else FIXER_SKILLS if stage == "fix" else ()
        tick_log.log(
            pr=number, phase="dispatch", stage=stage, action="skill_context",
            reason="installed skills available; use not yet observed",
            engine=engine, dispatch_id=dispatch_id,
            details={"requested_skills": list(requested),
                     "available_skills": list(native_skills.REVIEW_SKILLS if stage == "review" else requested)},
        )


def _completed_review_dispatch(wt_dir: str, number: int, dispatch_id: str) -> bool:
    """Bind telemetry to a finished wrapper even when no verdict is harvested."""
    try:
        marker = publication.read(Path(wt_dir, "dispatch.json"))
        if (not isinstance(marker, dict) or marker.get("dispatch_id") != dispatch_id
                or not pipeline.valid_marker(marker, expected_pr=number, expected_stage="review")):
            return False
        envelope = publication.read(Path(wt_dir, "completion.json"))
        version = marker.get("report_protocol_version")
        return pipeline.validate_envelope(
            envelope=envelope, dispatch_id=dispatch_id, report_protocol_version=version,
        ) or pipeline.validate_failure_envelope(
            envelope, expected_dispatch_id=dispatch_id, report_protocol_version=version,
        )
    except (OSError, ValueError, OverflowError):
        return False  # Unavailable telemetry cannot prevent archival.


def _log_reviewer_skill_observation(
    *,
    tick_log: "TickLog | None",
    number: int,
    wt_dir: str,
    dispatch_id: str,
    phase: str = "harvest",
    check_completion: bool = False,
) -> None:
    """Report one sanitized observation per review in this tick.

    Ordinary harvest already established completion. Generic archive paths
    also move stale or unstarted scratch, so they must check the binding.
    """
    if not tick_log or (number, dispatch_id) in tick_log.observed_reviews:
        return
    if check_completion and not _completed_review_dispatch(wt_dir, number, dispatch_id):
        return
    observation = reviewer_observability.load_observation(
        os.path.join(wt_dir, "review-observation.json"),
    )
    # Version 1 artifacts retain their skill evidence and honestly lack usage.
    observation.setdefault("usage", engine_usage.codex_usage(None))
    if observation["schema_version"] == 1:
        observation["schema_version"] = 2
    tick_log.log(
        pr=number,
        phase=phase,
        stage="review",
        action="reviewer_skill_observation",
        reason=f"observation_status={observation['status']}",
        engine="codex",
        dispatch_id=dispatch_id,
        details=observation,
    )
    tick_log.observed_reviews.add((number, dispatch_id))


def _log_engine_result_summary(
    *,
    tick_log: "TickLog | None",
    number: int,
    stage: str,
    dispatch_id: str,
    result_raw: str,
    harvest_result: dict[str, object],
    harvest_action: str,
    harvest_label: str,
    engine: str = "",
) -> None:
    """Emit structured harvest result metadata without raw tool payloads."""
    if not tick_log:
        return
    details = _engine_result_summary(
        result_raw=result_raw,
        harvest_result=harvest_result,
        harvest_action=harvest_action,
        harvest_label=harvest_label,
    )
    tick_log.log(
        pr=number,
        phase="harvest",
        stage=stage,
        action="engine_result_summary",
        reason=f"action={harvest_action}",
        engine=engine,
        dispatch_id=dispatch_id,
        details=details,
    )


def _log_side_effect_failure(
    *,
    tick_log: "TickLog | None",
    number: int,
    stage: str,
    dispatch_id: str,
    operation: str,
    exc: subprocess.CalledProcessError,
) -> None:
    """Log a bounded side-effect failure without dropping scratch evidence."""
    if not tick_log:
        return
    stderr = exc.stderr if isinstance(exc.stderr, str) else ""
    stdout = exc.stdout if isinstance(exc.stdout, str) else ""
    tick_log.log(
        pr=number,
        phase="harvest",
        stage=stage,
        action="side_effect_failed",
        reason=operation,
        engine="",
        dispatch_id=dispatch_id,
        details={
            "operation": operation,
            "returncode": exc.returncode,
            "stderr_excerpt": _result_excerpt(stderr),
            "stdout_excerpt": _result_excerpt(stdout),
        },
    )


def _remove_worktree(wt_path: str) -> bool:
    """Remove a git worktree and its metadata from the main repo.

    ``cleanup_scratch`` removes the directory contents, but the worktree
    metadata in ``.git/worktrees/`` survives until ``git worktree remove``
    (or ``git worktree prune``) is called. Without this, ``git worktree list``
    accumulates stale entries that pin SHAs and prevent garbage collection.

    Args:
        wt_path: Absolute or relative path to the worktree directory.

    Returns:
        ``True`` if the worktree was successfully removed, ``False`` if the
        directory does not exist or ``git worktree remove`` failed.
    """
    if not os.path.isdir(wt_path):
        return False
    try:
        result = subprocess.run(
            ["git", "worktree", "remove", "--force", wt_path],
            capture_output=True, timeout=15,
        )
        return result.returncode == 0
    except subprocess.SubprocessError:
        return False


def _prune_worktree_metadata(cwd: str) -> bool:
    """Reclaim ``.git/worktrees/`` entries whose directory no longer exists.

    ``git worktree remove`` cannot be used once a scratch tree has been *moved*
    into the evidence archive: it takes the original path, which no longer
    exists, so it can never succeed. Git marks such an entry ``prunable``
    instead, and ``git worktree prune`` is the operation that reclaims it.

    Failure is not a custody risk. Evidence already lives in the archive by
    this point, and every ``git worktree add`` site prunes before adding, so a
    surviving entry is reclaimed by the next dispatch at the latest. The return
    value is reported so callers can log the delay rather than assume it.

    Args:
        cwd: Any directory inside the repository whose worktree metadata should
            be pruned. Passed to ``git -C`` so the prune never depends on the
            process-wide working directory — the same shape the three
            ``git worktree add`` sites already use.

    Returns:
        ``True`` when the prune completed, ``False`` when git failed.
    """
    try:
        git("-C", cwd, "worktree", "prune")
    except (subprocess.SubprocessError, OSError):
        return False
    return True


# --- verify_codex_bin ---


def _parse_codex_version(version_str: str) -> tuple[int, ...]:
    """Parse ``"codex-cli X.Y.Z"`` into a comparable integer tuple.

    Pre-release suffixes (e.g. ``0.141.0-beta.1``) are stripped.
    Exactly 3 numeric components are required.
    """
    parts = version_str.strip().split()
    if len(parts) != 2 or parts[0] != "codex-cli":
        raise ValueError(f"unexpected codex version format: {version_str!r}")
    # Strip pre-release suffix before dot-split (e.g. "0.141.0-beta.1" → "0.141.0")
    base_version = parts[1].split("-", 1)[0]
    segments = base_version.split(".")
    if len(segments) != 3:
        raise ValueError(
            f"expected exactly 3 version components, got {len(segments)}: "
            f"{version_str!r}"
        )
    try:
        return tuple(int(x) for x in segments)
    except ValueError:
        raise ValueError(f"non-numeric version component in {version_str!r}") from None


def verify_codex_bin(
    min_version: str = MIN_CODEX_VERSION,
) -> str:
    """Resolve and verify the Codex binary meets the minimum version.

    Args:
        min_version: The minimum acceptable ``codex --version`` output
            (e.g. ``"codex-cli 0.141.0"``).

    Returns:
        Absolute path to the verified ``codex`` binary.

    Raises:
        RuntimeError: If ``codex`` is not found on PATH or its version
            is below ``min_version``.
    """
    bin_path = shutil.which("codex")
    if not bin_path:
        raise RuntimeError("codex not found on PATH")

    version = codex_version.probe(bin_path)
    try:
        installed = _parse_codex_version(version)
        minimum = _parse_codex_version(min_version)
    except ValueError:
        raise RuntimeError(
            f"codex version parse error: got {version!r}, "
            f"minimum {min_version!r}"
        ) from None

    if installed < minimum:
        raise RuntimeError(
            f"codex version {version!r} is below minimum {min_version!r}"
        )
    return bin_path


# --- Engine cooldowns ---


def transient_cooldown_until(
    result_obj: object,
    *,
    now: float,
    cooldown_seconds: int = DEFAULT_TRANSIENT_COOLDOWN_SECONDS,
    reset_buffer_seconds: int = TRANSIENT_COOLDOWN_RESET_BUFFER_SECONDS,
) -> float:
    """Return the provider cooldown deadline for a transient engine result.

    Args:
        result_obj: Parsed engine result; reset hints may refine the deadline.
        now: Current epoch time.
        cooldown_seconds: Cooldown when the result names no reset time.
        reset_buffer_seconds: Margin added to a reset time the result names.

    Returns:
        Epoch time after which the provider may be dispatched again.
    """
    fallback = now + cooldown_seconds
    if not isinstance(result_obj, dict):
        return fallback
    result_text = result_obj.get("result")
    if not isinstance(result_text, str):
        return fallback
    match = _RESET_HINT_RE.search(result_text)
    if match is None:
        return fallback

    hour = int(match.group(1))
    minute = int(match.group(2) or "0")
    if not 1 <= hour <= 12 or not 0 <= minute <= 59:
        return fallback
    if match.group(3).casefold() == "pm" and hour != 12:
        hour += 12
    elif match.group(3).casefold() == "am" and hour == 12:
        hour = 0

    timezone_name = match.group(4)
    try:
        timezone = (
            ZoneInfo(timezone_name)
            if timezone_name is not None
            else dt.datetime.fromtimestamp(now).astimezone().tzinfo
        )
    except ZoneInfoNotFoundError:
        return fallback
    if timezone is None:
        return fallback

    current = dt.datetime.fromtimestamp(now, timezone)
    reset = current.replace(hour=hour, minute=minute, second=0, microsecond=0)
    deadline = reset + dt.timedelta(seconds=reset_buffer_seconds)
    if deadline.timestamp() <= now:
        deadline += dt.timedelta(days=1)
    return deadline.timestamp()


def _engine_quota_domain(engine: str) -> str:
    """Return the account-level quota domain shared across engine stages."""
    if engine not in pipeline.ENGINE_ROUTES:
        raise ValueError(f"unsupported engine quota domain: {engine!r}")
    return engine


class EngineCooldowns:
    """Durable provider-domain cooldown state shared across engine stages."""

    def __init__(self, wt_root: str) -> None:
        """Bind cooldown state to a pipeline worktree root.

        Args:
            wt_root: Root containing engine worktrees and durable tick state.
        """
        self._directory = os.path.join(wt_root, ".engine-cooldowns")

    def _path(self, domain: str) -> str:
        safe_domain = "".join(
            char if char.isalnum() or char in ("-", "_", ".") else "_"
            for char in domain
        )
        return os.path.join(self._directory, f"{safe_domain}.json")

    @staticmethod
    def _validated_deadline(state: object, domain: str) -> float:
        """Return the deadline from one exact, domain-bound cooldown payload."""
        if (
            not isinstance(state, dict)
            or set(state) != {"domain", "until", "reason"}
            or state.get("domain") != domain
            or not isinstance(state.get("reason"), str)
            or not state.get("reason")
        ):
            raise ValueError("invalid engine cooldown state")
        until = state.get("until")
        if isinstance(until, bool) or not isinstance(until, (int, float)):
            raise ValueError("invalid engine cooldown state")
        deadline = float(until)
        if not math.isfinite(deadline):
            raise ValueError("invalid engine cooldown deadline")
        return deadline

    def start(self, domain: str, *, until: float, reason: str) -> None:
        """Persist a cooldown deadline for one provider domain.

        Args:
            domain: Provider quota domain shared across dispatch stages.
            until: Epoch time after which dispatch may resume.
            reason: Bounded classification reason for operator diagnostics.
        """
        if domain not in pipeline.ENGINE_ROUTES or not math.isfinite(until):
            raise ValueError("cooldown domain and deadline must be valid")
        if not isinstance(reason, str) or not reason:
            raise ValueError("cooldown reason must be a non-empty string")
        os.makedirs(self._directory, exist_ok=True)
        path = self._path(domain)
        try:
            with open(path, opener=publication.regular_opener) as fh:
                existing = json.load(fh)
        except FileNotFoundError:
            existing = None
        except json.JSONDecodeError as exc:
            raise ValueError("invalid engine cooldown state") from exc
        if existing is not None:
            until = max(until, self._validated_deadline(existing, domain))
        pipeline.atomic_write(
            path,
            json.dumps({"domain": domain, "until": until, "reason": reason}),
        )

    def read_active(self, domain: str, *, now: float) -> float | None:
        """Return an active deadline, or ``None`` when absent or expired.

        Args:
            domain: Provider quota domain to inspect.
            now: Current epoch time.

        Returns:
            Active cooldown deadline, or ``None``.
        """
        path = self._path(domain)
        try:
            with open(path, opener=publication.regular_opener) as fh:
                state = json.load(fh)
        except FileNotFoundError:
            return None
        except json.JSONDecodeError as exc:
            raise ValueError("invalid engine cooldown state") from exc
        deadline = self._validated_deadline(state, domain)
        if deadline <= now:
            try:
                os.unlink(path)
            except OSError:
                pass
            return None
        return deadline


def _provider_cooldown_blocks_dispatch(
    *,
    number: int,
    stage: str,
    engine: str,
    tick_log: "TickLog | None",
) -> bool:
    """Return whether provider cooldown state must block a paid dispatch."""
    try:
        domain = _engine_quota_domain(engine)
        cooldown_until = EngineCooldowns(WT_ROOT).read_active(
            domain, now=time.time(),
        )
    except (OSError, ValueError):
        if tick_log:
            tick_log.log(
                pr=number, phase="dispatch", stage=stage,
                action="cooldown_state_error",
                reason="provider cooldown state is unreadable",
                engine=engine,
                details={"domain": engine},
            )
        return True
    if cooldown_until is None:
        return False
    if tick_log:
        tick_log.log(
            pr=number, phase="dispatch", stage=stage,
            action="cooldown_skip",
            reason="provider quota cooldown is active",
            engine=engine,
            details={
                "domain": domain,
                "cooldown_until": cooldown_until,
            },
        )
    return True


# --- Attempts (durable dispatch-attempt counter) ---


class Attempts:
    """Durable counter for resultless dispatch failures.

    Mirrors the bash ``read_attempts`` / ``incr_attempts`` / ``clear_attempts``
    pattern. Each PR's count lives in ``<root>/<key_prefix><N>-attempts`` so
    it survives worktree cleanup. The comment-based round cap never counts
    resultless failures; this separate cap stops a repeatable infrastructure
    failure from re-dispatching forever.
    """

    def __init__(self, root: str, key_prefix: str = "") -> None:
        """Args:
            root: Directory where attempt-counter files are stored.
            key_prefix: Prefix for counter filenames (``""`` for PR,
                ``"issue-"`` for issue).
        """
        self._root = root
        self._key_prefix = key_prefix

    def _path(self, n: int) -> str:
        return os.path.join(self._root, f"{self._key_prefix}{n}-attempts")

    def read(self, n: int) -> int:
        """Return the attempt count for PR/issue ``n``, or 0."""
        try:
            with open(self._path(n), opener=publication.regular_opener) as fh:
                return int(fh.read().strip())
        except (OSError, ValueError):
            return 0

    def incr(self, n: int) -> None:
        """Increment the attempt count for PR/issue ``n``."""
        current = self.read(n)
        os.makedirs(self._root, exist_ok=True)
        pipeline.atomic_write(self._path(n), str(current + 1))

    def clear(self, n: int) -> None:
        """Delete the attempt counter for PR/issue ``n``."""
        try:
            os.unlink(self._path(n))
        except OSError:
            pass


# --- TickLog ---


class TickLog:
    """Per-tick audit trail logging.

    Wraps ``pipeline.open_tick_log`` / ``pipeline.append_tick_entry`` /
    ``pipeline.read_tick_log`` with a convenience interface. Logging
    is non-fatal: a write failure must never abort a tick or leave a PR in
    an inconsistent state.
    """

    def __init__(self, path: str) -> None:
        """Bind to an already-opened tick log file.

        Args:
            path: Absolute path to the ``*.jsonl`` log file.
        """
        self.path = path
        self.roles: Mapping[str, RoleSettings] = {}
        self.observed_reviews: set[tuple[int, str]] = set()

    @staticmethod
    def open(log_dir: str, keep: int = 50) -> "TickLog":
        """Create a new tick log file, prune old ones, and return a handle.

        Args:
            log_dir: Directory for tick log files.
            keep: Max existing log files to retain.

        Returns:
            A TickLog instance bound to the new log file.
        """
        path = pipeline.tick_log_open(log_dir=log_dir, keep=keep)
        return TickLog(path)

    def log(
        self,
        *,
        pr: int | None,
        phase: str,
        stage: str,
        action: str,
        reason: str,
        engine: str = "",
        dispatch_id: str = "",
        details: dict[str, object] | None = None,
    ) -> None:
        """Append one entry to the tick log. Never raises.

        Args:
            pr: PR/issue number, or ``None`` for summary entries.
            phase: ``"harvest"`` or ``"dispatch"``.
            stage: ``"review"``, ``"implement"``, ``"fix"``, or ``"goal"``.
            action: The reconcile/harvest/dispatch action taken.
            reason: Human-readable explanation.
            engine: The engine value (``"claude"``, ``"claude-ds"``,
                ``"codex"``), or ``""`` for harvest entries.
            dispatch_id: The dispatch identifier that links a dispatch log
                entry to its harvest entry across ticks; empty string when
                not associated with a specific engine dispatch.
            details: Optional structured detail dict (e.g. admission counts,
                SHAs, classify state). Omitted from the entry when ``None``.
        """
        entry: dict[str, object] = {
            "ts": int(time.time()),
            "pr": pr,
            "phase": phase,
            "stage": stage,
            "action": action,
            "reason": reason,
            "engine": engine,
            "dispatch_id": dispatch_id,
        }
        # A first review can override both effort and its source for this launch.
        if action in ("launch", "model_resolved") and stage in self.roles:
            details = {**self.roles[stage].sources(), **(details or {})}
        if details is not None:
            entry["details"] = details
        try:
            pipeline.tick_log_write(log_path=self.path, entry=entry)
        except Exception:  # noqa: BLE001
            pass

    def tail(self) -> list[dict[str, object]]:
        """Return parsed entries from this log file."""
        # Another invocation can open a later log before it tries TickLock.
        # Its actions must never contribute to this tick's summary.
        try:
            return pipeline.read_tick_log(self.path)
        except FileNotFoundError:
            return []  # The bound log was pruned.

    @staticmethod
    def tail_dir(log_dir: str) -> list[dict[str, object]]:
        """Return parsed entries from the newest log in ``log_dir``."""
        return pipeline.tick_log_tail(log_dir=log_dir)


# --- Authoritative in-flight label read (Step 6) ---


def _authoritative_in_flight_numbers(payload: object) -> list[int]:
    """Validate one GitHub in-flight query payload and return its numbers.

    Args:
        payload: Parsed ``gh ... --json number`` output.

    Returns:
        Positive, non-boolean item numbers.

    Raises:
        ValueError: If the top-level shape or any row is malformed.
    """
    if not isinstance(payload, list):
        raise ValueError("authoritative in-flight payload must be a list")
    numbers: list[int] = []
    for item in payload:
        if not isinstance(item, dict):
            raise ValueError("authoritative in-flight payload row must be an object")
        number = item.get("number")
        if (
            not isinstance(number, int)
            or isinstance(number, bool)
            or number <= 0
        ):
            raise ValueError(
                "authoritative in-flight payload number must be a positive integer",
            )
        numbers.append(number)
    return numbers


def read_authoritative_in_flight_labels() -> list[pipeline.InFlightRef]:
    """Query GitHub for every item currently carrying an in-flight label.

    Reads three label sets independently:
    - ``issue:ai:implementing`` (open issues)
    - ``pr:ai:reviewing`` (open PRs)
    - ``pr:ai:fixing`` (open PRs)

    Every transport or payload-validation failure propagates (fail-closed):
    a transient API error or malformed successful response must never be
    mistaken for "zero in-flight items" and let the admission cap over-admit.

    Returns:
        A list of ``InFlightRef`` records for all in-flight items.
    """
    refs: list[pipeline.InFlightRef] = []

    implementing = gh_json(
        "issue", "list", "--label", "ai:implementing", "--state", "open",
        "--json", "number",
    )
    for n in _authoritative_in_flight_numbers(implementing):
        refs.append(pipeline.InFlightRef(
            kind="issue", number=n, label="ai:implementing",
        ))

    reviewing = gh_json(
        "pr", "list", "--label", "ai:reviewing", "--state", "open",
        "--json", "number",
    )
    for n in _authoritative_in_flight_numbers(reviewing):
        refs.append(pipeline.InFlightRef(
            kind="pr", number=n, label="ai:reviewing",
        ))

    fixing = gh_json(
        "pr", "list", "--label", "ai:fixing", "--state", "open",
        "--json", "number",
    )
    for n in _authoritative_in_flight_numbers(fixing):
        refs.append(pipeline.InFlightRef(
            kind="pr", number=n, label="ai:fixing",
        ))

    return refs


def read_authoritative_human_holds(
    occupied: set[tuple[str, int, str]],
) -> dict[tuple[str, int], frozenset[str]]:
    """Read durable human custody from GitHub for the occupied items.

    The remote hold label is the source of truth; no local receipt is needed.
    Only occupied identities can be discounted from cadence, so only those are
    read: one call per distinct ``(kind, number)`` currently holding a slot,
    rather than a scan of the repository's entire history of held items.
    ``gh view`` resolves an item in any state, so open, closed, and merged
    items share one contract without a ``--state all`` scan that would
    eventually truncate and silently drop a hold.

    The cost tracks occupancy, and occupancy is this machine's dispatch
    markers alone — a markerless in-flight label is a deliberate no-op that
    no tick clears and consumes no slot. Admission gates new markers at the
    configured ``max_in_flight``, so the read count is bounded by the live
    marker set rather than by ``gh list``'s page size across the in-flight
    labels. A backlog of human-held or stranded labels no longer shows up here
    as tick latency, because those items are never read.

    Args:
        occupied: The ``(kind, number, label)`` identities currently holding an
            admission slot.

    Returns:
        A mapping of ``(kind, number)`` to the hold labels present on it.
        Items with no hold are omitted.

    Raises:
        ValueError: If an identity has an unknown kind, or GitHub returns a
            label payload that cannot be validated.
        subprocess.CalledProcessError: If a ``gh`` read fails. Propagating
            keeps an unavailable control plane from being mistaken for
            "nothing is held", which would let cadence claim quiescence over
            an engine a human still owns.
    """
    holds: dict[tuple[str, int], frozenset[str]] = {}
    for kind, number in sorted({(k, n) for k, n, _label in occupied}):
        if kind not in {"issue", "pr"}:
            raise ValueError(f"unknown item kind: {kind}")
        labels = _pipeline_labels(
            gh_json(kind, "view", str(number), "--json", "labels"),
        )
        if labels is None:
            raise ValueError("malformed human-hold label payload")
        held = pipeline.HOLD_LABELS & set(labels)
        if held:
            holds[(kind, number)] = frozenset(held)
    return holds


def _supervisable_occupancy(
    occupied: set[tuple[str, int, str]],
    human_holds: Mapping[tuple[str, int], frozenset[str]],
    actionable: frozenset[tuple[str, int]] = frozenset(),
) -> tuple[int, tuple[str, ...]]:
    """Exclude operator-owned items from cadence, never from admission.

    A hold alone is not enough to discount an item: the pipeline may still owe
    it a harvest or a kill. Only a held item with no pending pipeline action is
    genuinely unsupervisable — see :func:`_pipeline_actionable`.

    Args:
        occupied: The ``(kind, number, label)`` identities holding a slot.
        human_holds: Hold labels per item, from
            :func:`read_authoritative_human_holds`.
        actionable: Items the pipeline still has work on, which are never
            discounted however they are labelled.

    Returns:
        ``(supervisable_count, held_slot_names)`` where the names are
        operator-facing and stable-ordered. One name per *discounted slot*,
        not per item: admission is keyed ``(kind, number, label)`` so that an
        accidentally overlapping reviewer and fixer dispatch on one PR are two
        paid slots, and collapsing them here would stop
        ``supervisable + held`` from reconstructing occupancy in exactly the
        case that keying exists for.
    """
    held_slots = {
        ref for ref in occupied
        if (ref[0], ref[1]) in human_holds and (ref[0], ref[1]) not in actionable
    }
    supervisable = occupied - held_slots
    names: list[str] = []
    for kind, number, label in sorted(held_slots):
        labels = human_holds[(kind, number)]
        preferred = (
            pipeline.LABEL_NEEDS_HUMAN
            if pipeline.LABEL_NEEDS_HUMAN in labels
            else sorted(labels)[0]
        )
        names.append(f"{kind} #{number} {label} ({preferred})")
    return len(supervisable), tuple(names)


# --- can_dispatch_now (Step 7) ---


def _artifact_stat(
    path: str, source: str, health: dict[str, str] | None,
) -> os.stat_result | None:
    """Keep absence distinct from a failed stat at the point of observation."""
    try:
        info = os.stat(path)
    except OSError as exc:
        if health is not None:
            missing = isinstance(exc, FileNotFoundError) and entry_present(path) is False
            health[source] = "absent" if missing else "unreadable"
        return None
    if health is not None:
        health[source] = "ok" if stat.S_ISREG(info.st_mode) else "malformed"
    return info


def _nonempty_file(path: str, health: dict[str, str] | None = None) -> bool:
    """Use the same size observation for the result verdict and its health."""
    info = _artifact_stat(path, "result", health)
    return info is not None and info.st_size > 0


def _engine_start_time(pid: int) -> float:
    """Return the start time to record in a published engine marker.

    Identity verification compares the recorded value with
    :func:`process_control.get_process_start_time`, so record that same OS
    value. macOS ``ps -o lstart=`` reports whole seconds: a wall-clock stamp
    taken after spawn sits up to one second plus the launch delay later, and
    on a slow host that exceeds the 1s tolerance. The live engine then reads
    as PID reuse, so the tick stops counting it and can harvest it as gone.

    Args:
        pid: The spawned engine's process identifier.

    Returns:
        The OS-reported start time, or the current wall-clock time when the
        OS value is unreadable.
    """
    start = process_control.get_process_start_time(pid)
    return time.time() if start is None else start


def _is_positive_marker_pid(marker: Mapping[str, object]) -> bool:
    """Return whether a marker names a process at all.

    ``valid_marker`` makes the two ownership groups mutually exclusive: a
    published marker carries ``pid``/``start_time``/``pgid``, a pre-spawn lease
    carries only ``state``. A ``False`` here therefore means the marker is a
    lease — there is no process identity to probe, signal, or prove dead.

    Args:
        marker: A validated dispatch marker.

    Returns:
        ``True`` when the marker records a usable positive PID.
    """
    pid = marker.get("pid")
    return isinstance(pid, int) and not isinstance(pid, bool) and pid > 0


def _marker_process_group_is_alive(marker: Mapping[str, object]) -> bool:
    """Return whether a marker's validated positive process group is alive."""
    pgid = marker.get("pgid")
    return bool(
        isinstance(pgid, int)
        and not isinstance(pgid, bool)
        and pgid > 0
        and process_control.pgid_is_alive(pgid)
    )


def _terminate_marker_engine(
    marker: Mapping[str, object],
    number: int,
    *,
    tick_log: "TickLog | None",
    stage: str,
    reason: str,
    dispatch_id: str = "",
) -> bool:
    """Terminate a marker's engine, preferring its whole process group.

    Only ever called once identity is proven ``matched`` (Invariant 4): the
    recorded PID is the process this pipeline spawned, not a reused number.

    Args:
        marker: The validated dispatch marker naming the process.
        number: The PR or issue number, for logging.
        tick_log: Tick log handle, or ``None``.
        stage: Pipeline stage for the log entry.
        reason: Why the termination fired, for the ``kill_failed`` entry.
        dispatch_id: Marker dispatch id for the log entry.

    Returns:
        ``True`` when the process (or its whole group) is confirmed stopped,
        ``False`` when it survived SIGKILL — callers must then retain the
        marker so a later tick can re-attempt the kill.
    """
    pid = marker.get("pid")
    if not (isinstance(pid, int) and not isinstance(pid, bool) and pid > 0):
        return True
    pgid = marker.get("pgid")
    if isinstance(pgid, int) and not isinstance(pgid, bool) and pgid > 0:
        killed = process_control.terminate_process_group(
            pgid, grace_seconds=5, kill_grace_seconds=2, poll_interval=0.5,
        )
    else:
        killed = process_control.terminate_process(
            pid, grace_seconds=5, kill_grace_seconds=2, poll_interval=0.5,
        )
    if not killed and tick_log:
        tick_log.log(
            pr=number, phase="harvest", stage=stage,
            action="kill_failed",
            reason=reason,
            dispatch_id=dispatch_id,
        )
    return killed


# The only stages whose engine runs under `engine_wrapper.py`, which is the
# sole legitimate author of `completion.json`. Dispatch passes
# `--envelope-path` for review and for nothing else, so an envelope in any
# other stage's worktree had no legitimate writer — and the party that *could*
# have written it is the engine the envelope claims to speak for. Implementers
# and fixers hold an unrestricted `Write` tool with the worktree as their cwd
# (`_ENGINE_ALLOWED_TOOLS_BASE`, `_launch_claude_engine`), `dispatch.json` sits
# in that cwd carrying the one value an envelope must match, and
# `validate_completion_envelope` binds an envelope to nothing else — not the
# real wrapper pid, not the stage, not the writer. Reading one for those stages
# lets a running engine declare its own completion, suppress its own liveness,
# and publish the result it wrote for itself. Their completion evidence is
# proven process death instead (`wrapperless_result_complete`), which the
# engine cannot forge.
#
# This repo already drew this conclusion twice and skipped this artifact.
# `.receipts` and `_TERMINAL_INTENT_DIR` both live under WT_ROOT rather than in
# the item's scratch precisely because scratch-resident proof is forgeable —
# see their comments below. `completion.json` is the one durable proof artifact
# that stayed behind. Relocating it the same way would subsume this gate and
# cover review as well; that is a change to archive ordering and custody, so it
# is a follow-up rather than a line here. Until then the gate is what holds,
# and the default reviewer command profiles give no write access to this
# file. Explicit automatic approval can permit actions outside the sandbox.
_WRAPPER_ENVELOPE_STAGES = frozenset({"review"})


class _UnreadableCompletion(RuntimeError):
    """The reviewer completion cannot establish a classification or a free slot."""


@overload
def _classify_marker(
    wt_dir: str, marker: dict[str, object], *, result_file: str | None = None,
    health: None = None,
) -> tuple[str, str, bool]: ...


@overload
def _classify_marker(
    wt_dir: str, marker: dict[str, object], *, result_file: str | None = None,
    health: dict[str, str],
) -> tuple[str | None, str, bool]: ...


def _classify_marker(
    wt_dir: str,
    marker: dict[str, object],
    *,
    result_file: str | None = None,
    health: dict[str, str] | None = None,
) -> tuple[str | None, str, bool]:
    """Classify a dispatch marker's state from its liveness facts.

    Performs identity-verified liveness, envelope validation, deadline
    coercion, and classify_dispatch. Shared by ``_scan_marker_identities`` and
    ``_reconcile_one`` to avoid duplicated logic.

    Args:
        wt_dir: Path to the worktree directory.
        marker: The parsed ``dispatch.json`` dict.
        result_file: Stage-specific result filename, or ``None`` to check
            the stage's completion evidence for admission scanning.
        health: Optional snapshot sink for the actual reads behind the verdict.

    Returns:
        A tuple of ``(classify_state, identity, engine_alive_bool)`` where
        ``engine_alive_bool`` is true when the recorded PID or its process
        group remains alive. Only a snapshot can return a null state when
        parsing would have stopped harvest before it reached a verdict.
    """
    pid = marker.get("pid")
    recorded_start = marker.get("start_time")
    pid_alive = False
    identity = "unknown"
    if isinstance(pid, int) and not isinstance(pid, bool) and pid > 0:
        live_start = process_control.get_process_start_time(pid)
        if isinstance(recorded_start, (int, float)) and not isinstance(recorded_start, bool):
            identity = pipeline.verify_identity(
                recorded_start=float(recorded_start),
                live_start=live_start,
            )
            pid_alive = identity in ("matched", "unknown")
            # verify_identity conflates "dead" with "unreadable" ("unknown"
            # for both). A signal-zero probe distinguishes them, but wrapper
            # death alone does not release custody: a paid child can remain
            # alive in the recorded process group. Without the PID probe,
            # a finished wrapper-less engine (implementer/fixer — no
            # completion envelope) classifies "live" until its deadline and
            # its result is never harvested; without the group probe, a
            # crashed wrapper can permit duplicate dispatch.
            if identity == "unknown" and not process_control.pid_is_alive(pid):
                pid_alive = _marker_process_group_is_alive(marker)
                if not pid_alive:
                    # Published markers always carry a validated positive
                    # process group.  Two negative probes therefore prove
                    # that neither the wrapper nor a paid child still owns
                    # custody; make that proof available to reconciliation.
                    identity = "dead"

    # Envelope check. Gated on the stage, not just on the file existing: see
    # _WRAPPER_ENVELOPE_STAGES for why a wrapperless stage's envelope is
    # untrusted input rather than evidence.
    stage = marker.get("stage")
    envelope_valid = False
    failure_envelope_valid = False
    classification_available = True
    completion_path = os.path.join(wt_dir, "completion.json")
    dispatch_id = marker.get("dispatch_id")
    if stage in _WRAPPER_ENVELOPE_STAGES and isinstance(dispatch_id, str):
        info = _artifact_stat(completion_path, "completion", health)
        if info is not None and stat.S_ISREG(info.st_mode):
            try:
                with open(completion_path, encoding="utf-8", opener=publication.regular_opener) as fh:
                    if health is None:
                        envelope = json.load(fh)
                    else:
                        envelope, damaged = observe_envelope(fh.read())
                        if damaged:
                            health["completion"] = "malformed"
                envelope_valid = pipeline.validate_envelope(
                    envelope=envelope,
                    dispatch_id=dispatch_id,
                    report_protocol_version=marker.get("report_protocol_version"),
                )
                failure_envelope_valid = pipeline.validate_failure_envelope(
                    envelope,
                    expected_dispatch_id=dispatch_id,
                    report_protocol_version=marker.get("report_protocol_version"),
                )
            except OSError:
                if health is not None:
                    health["completion"] = "unreadable"
            except (ValueError, RecursionError, OverflowError) as exc:
                # A syntax error follows the existing invalid-envelope path.
                # Other decoder failures leave the classification unknown.
                if not isinstance(exc, json.JSONDecodeError):
                    if health is None:
                        raise _UnreadableCompletion(f"cannot decode {completion_path}") from exc
                    classification_available = False
                if health is not None:
                    health["completion"] = "malformed"
            else:
                if health is not None and not (envelope_valid or failure_envelope_valid):
                    health["completion"] = "malformed"
    elif health is not None:
        health["completion"] = "not_checked" if stage in _WRAPPER_ENVELOPE_STAGES else "not_applicable"

    # A zero-byte stdout redirect exists at spawn, but a versioned reviewer
    # envelope proves capture even of an empty report.
    review_path = os.path.join(wt_dir, "review.json")
    write_path = os.path.join(wt_dir, "result.json")
    write_result = None
    if stage in ("implement", "fix"):
        write_result = _nonempty_file(write_path, health)
    if envelope_valid and marker.get("report_protocol_version") == pipeline.review_reports.VERSION:
        info = _artifact_stat(review_path, "result", health)
        result_exists = info is not None and stat.S_ISREG(info.st_mode)
    elif write_result is not None and result_file in (None, "result.json"):
        result_exists = write_result
    elif result_file is not None:
        result_exists = _nonempty_file(os.path.join(wt_dir, result_file), health)
    else:
        result_exists = _nonempty_file(review_path) or _nonempty_file(write_path)

    if not classification_available:
        # The result stat and identity above are still useful on their own.
        return None, identity, pid_alive

    # Implementers and fixers run wrapperless and therefore have no verified
    # process exit status. Proven process death plus a non-empty result is enough
    # to enter harvest, where the result contract is parsed and classified. Keep
    # this fact in memory: persisting a synthetic completion envelope would falsely
    # claim that a wrapper observed exit_status=0 and validated the result.
    wrapperless_result_complete = (
        write_result is True
        and not pid_alive
        and isinstance(dispatch_id, str)
        and bool(dispatch_id)
    )

    # Deadline coercion (matches _cmd_classify_dispatch: coerce to +inf, never 0.0)
    raw_deadline = marker.get("deadline", float("inf"))
    if isinstance(raw_deadline, bool):
        deadline = float("inf")
    else:
        try:
            deadline = float(raw_deadline)  # type: ignore[arg-type]
        except (TypeError, ValueError):
            deadline = float("inf")

    marker_state = str(marker.get("state", ""))
    # A validated wrapper envelope is terminal authority. In particular, a
    # startup-failure envelope can be published before the wrapper leaves its
    # process group, so observed group liveness must not override that durable
    # result. Group custody protects only the no-envelope wrapper-death path.
    # This is safe only because the envelope really is the wrapper's: the read
    # above is gated on _WRAPPER_ENVELOPE_STAGES, so a stage whose engine could
    # have written the file itself never reaches this suppression.
    classification_pid_alive = (
        pid_alive and not (envelope_valid or failure_envelope_valid)
    )
    classify_state = pipeline.classify_dispatch(
        now=time.time(),
        deadline=deadline,
        pid_alive=classification_pid_alive,
        result_exists=result_exists,
        state=marker_state,
        envelope_valid=envelope_valid or wrapperless_result_complete,
        failure_envelope_valid=failure_envelope_valid,
    )
    return classify_state, identity, pid_alive


_STAGE_IN_FLIGHT_LABELS = pipeline.STAGE_IN_FLIGHT_LABELS


def _admission_mode(path: str) -> int | None:
    """Return None only for a missing entry, never for a failed lookup."""
    try:
        return os.stat(path).st_mode
    except OSError as exc:
        if isinstance(exc, FileNotFoundError) and entry_present(path) is False:
            return None
        raise RuntimeError(f"cannot inspect dispatch path: {path}") from exc


def _scan_marker_identities() -> list[tuple[str, int, str, str, str, bool]]:
    """Scan local worktree markers with item identity and classify state.

    Scans ``pr-*/dispatch.json`` and ``issue-*/dispatch.json`` under
    ``WT_ROOT``. For each marker, performs identity-verified liveness check
    and returns item kind, number, in-flight label, classify state, the
    verified process identity, and whether the recorded process or its group is
    still alive. Fail-closed: any corrupt marker or
    classify crash causes the caller (can_dispatch_now) to return
    ``admission_error``. An unreadable WT_ROOT also raises (fail-closed).

    Liveness and identity together separate an engine the pipeline will still
    act on from one it has given up on (see :func:`_pipeline_actionable`).
    Admission consumes only the first of the two: identity does not change
    whether a slot is spent, but liveness does, because a marker can leave the
    engine-occupied classify states while its process group is still running
    (see :func:`_admission_states`).
    """
    states: list[tuple[str, int, str, str, str, bool]] = []
    try:
        entries = os.listdir(WT_ROOT)
    except OSError as exc:
        raise RuntimeError(f"cannot list worktree root: {WT_ROOT}") from exc

    for entry in entries:
        if not entry.startswith(("pr-", "issue-")):
            continue
        kind = entry.partition("-")[0]
        wt_dir = os.path.join(WT_ROOT, entry)
        mode = _admission_mode(wt_dir)
        if mode is None or not stat.S_ISDIR(mode):
            continue

        marker_path = os.path.join(wt_dir, "dispatch.json")
        mode = _admission_mode(marker_path)
        if mode is None:
            continue
        if not stat.S_ISREG(mode):
            raise RuntimeError(f"corrupt marker: {marker_path}")

        try:
            marker = publication.read(Path(marker_path))
        except OSError:
            marker = None
        if not isinstance(marker, dict):
            raise RuntimeError(f"corrupt marker: {marker_path}")

        pr_number = marker.get("pr_number")
        if not isinstance(pr_number, int) or isinstance(pr_number, bool):
            raise RuntimeError(f"corrupt marker: {marker_path}")

        # Full structural validation before classifying for admission.
        # A marker with a non-finite deadline (Infinity/NaN) or missing
        # required fields must fail closed — admission must never count
        # an unvalidated marker as "live" and free a slot.
        if not pipeline.valid_marker(marker, expected_pr=pr_number):
            raise RuntimeError(f"corrupt marker: {marker_path}")

        stage = marker.get("stage")
        in_flight_label = _STAGE_IN_FLIGHT_LABELS.get(str(stage))
        if in_flight_label is None:
            raise RuntimeError(f"corrupt marker: {marker_path}")

        state, identity, pid_alive = _classify_marker(
            wt_dir, marker, result_file=None,
        )
        states.append(
            (kind, pr_number, in_flight_label, state, identity, pid_alive),
        )

    return states


def _admission_states(
    marker_states: list[tuple[str, int, str, str, str, bool]],
) -> list[tuple[str, int, str, str, bool]]:
    """Project markers onto the fields admission judges occupancy by.

    Identity is dropped — a slot is spent whoever owns the process — but
    liveness is not. Occupancy must not depend on the classify enum being
    right about whether an engine has stopped: a marker outside
    ``ENGINE_OCCUPIED_STATES`` whose process group is still alive still owes
    the pipeline an archive or a kill, and it used to survive that case only
    because the item's in-flight label was unioned in. Now that the cap counts
    this machine's engines alone, the marker has to carry it.

    That is a second line, not the first. The way a running engine reached
    ``complete`` was by writing its own ``completion.json`` — see
    :data:`_WRAPPER_ENVELOPE_STAGES`, which closes it at the classification
    boundary. This keeps the accounting honest if a future stage, writer, or
    validator relaxation puts a live process behind a terminal state again.

    Note the reason is *not* the one the label-union rule gave. A reviewer
    wrapper cannot
    publish an envelope with a live paid child: it writes the success envelope
    only after ``proc.wait()`` returns, and the startup-failure envelope only
    from an ``except`` whose ``try`` ends at ``Popen``, so no child exists. That
    holds for every version of ``engine_wrapper.py`` since its creation.

    What *is* real on the reviewer side, and is probably what that sentence was
    reaching for, is a read-skew window: ``atomic_write`` publishes the envelope
    while the wrapper itself is still alive, so a scan landing in between reads
    a valid envelope with ``matched`` identity and a live group. It is
    sub-millisecond, it happens on every successful review, and nothing is
    spending through it.
    """
    return [
        (k, n, label, state, alive)
        for k, n, label, state, _identity, alive in marker_states
    ]


def _pipeline_actionable(
    marker_states: list[tuple[str, int, str, str, str, bool]],
) -> set[tuple[str, int]]:
    """Return items the pipeline itself still has a pending action on.

    This is the question cadence must ask before discounting a held item. A
    hold moves *workflow* custody to the operator, but process custody never
    moves, so an engine the pipeline will still touch keeps the loop awake even
    under a hold. What "still touch" means is decided by *liveness*, not by the
    classify state: while the recorded process or its group is alive, the
    pipeline still owes the item a harvest, an archive, or a kill, and it is
    the only party that can perform any of them.

    That covers the state the classify enum hides. A validated envelope forces
    ``classification_pid_alive`` False in :func:`_classify_marker`, so a
    terminal classify state can sit over a group that is still alive — and the
    hold gate will not archive it until death is proven, so the loop must stay
    to do it. Liveness, not the enum, is what says the pipeline still owes the
    item something.

    This predicate *is* the bound the docs read off: an item counts while its
    recorded process or group is alive and — for a ``hung`` marker — only when
    identity proved ``matched``. Every held shape outside that is discounted, so
    an unactionable shape added later needs no new rule here. The ones that
    exist today:

    - ``hung`` with unprovable identity is alive but *not* actionable. That is
      the escalate-and-leave shape: the pipeline may not signal a PID
      it cannot prove, so it has decided never to act on it again.
    - A pre-spawn lease is not alive and never becomes so. It records no PID, so
      there is nothing to harvest or signal, and ``classify_dispatch`` pins it
      at ``launching`` without consulting the deadline. Counting it would keep
      the loop awake permanently.
    - A markerless hold has no marker, so there is no process to reach at all.

    Args:
        marker_states: Output of :func:`_scan_marker_identities`.

    Returns:
        The ``(kind, number)`` items with pipeline work still pending.
    """
    return {
        (kind, number)
        for kind, number, _label, state, identity, engine_alive in marker_states
        if engine_alive and (state != "hung" or identity == "matched")
    }


def can_dispatch_now(
    *,
    max_in_flight: int,
) -> pipeline.AdmissionResult:
    """Determine whether another engine may be launched.

    Iterates local worktree markers and performs identity-verified liveness
    checks. Occupancy is the engines *this* machine launched and can still
    see — see :func:`pipeline.in_flight_refs` for why a shared ``ai:``
    workflow label is not proof of a paid engine. Fail-closed: any single
    corrupt marker or classify crash blocks ALL dispatch for this tick, and
    an unreadable marker root raises rather than reading as "nothing runs".

    In-tick accounting needs no help from the caller: every stage writes its
    lease marker (``state: "launching"``, an engine-occupied state) *before*
    spawning, and aborts the dispatch outright if that write fails — so no
    engine ever runs unmarked. This scan re-reads the marker root on each
    call, so engines launched earlier in the same DISPATCH phase are already
    counted.

    Args:
        max_in_flight: The configured ceiling: the ``max_in_flight`` value
            this tick's startup gate resolved and validated.

    Returns:
        An ``AdmissionResult`` with the admission decision.
    """
    try:
        marker_states = _scan_marker_identities()
    except RuntimeError as exc:
        return pipeline.AdmissionResult(
            can_dispatch=False,
            detail=str(exc),
            reason="admission_error",
            in_flight_count=0,
            max_in_flight=max_in_flight,
        )

    try:
        occupied = pipeline.in_flight_refs(_admission_states(marker_states))
    except ValueError:
        return pipeline.AdmissionResult(
            can_dispatch=False,
            reason="admission_error",
            in_flight_count=0,
            max_in_flight=max_in_flight,
        )

    total_in_flight = len(occupied)
    can_disp = pipeline.can_dispatch(
        in_flight=total_in_flight, max_in_flight=max_in_flight
    )

    reason = ""
    if not can_disp:
        reason = "max_in_flight"
    return pipeline.AdmissionResult(
        can_dispatch=can_disp,
        reason=reason,
        in_flight_count=total_in_flight,
        max_in_flight=max_in_flight,
    )


# --- reconcile_engine (Step 8) ---


def _gh_entity(config: pipeline.StageConfig) -> str:
    """Return ``"pr"`` or ``"issue"`` for the stage's GitHub entity type."""
    return "issue" if config.worktree_prefix == "issue" else "pr"


def _observed_hold_label(labels: Sequence[str]) -> str:
    """Return the one workflow hold this item is actually carrying.

    The executor re-reads this exact label before it releases the in-flight
    label, so it has to be a hold the item demonstrably has. Inferring it from
    the one member :data:`pipeline.HOLD_LABELS` holds today would name a label
    the item does not carry the moment a second hold is added, and the release
    would then fail its pre-check on every tick — stranding the completion
    behind a permanently pinned admission slot. Deriving it from the
    intersection keeps that impossible by construction.

    ``ai:needs-human-decision`` wins a tie because it is the terminal escalation
    label; the remainder is ordered only to keep the choice deterministic.

    Args:
        labels: The item's complete ``ai:`` label set.

    Returns:
        The observed hold label, or ``""`` when the item carries none.
    """
    held = pipeline.HOLD_LABELS & set(labels)
    if not held:
        return ""
    if pipeline.LABEL_NEEDS_HUMAN in held:
        return pipeline.LABEL_NEEDS_HUMAN
    return sorted(held)[0]


def _held_result_outcome(
    wt_dir: str,
    config: pipeline.StageConfig,
    reconciled_marker: dict | None = None,
) -> str:
    """Read one completed held result through its stage protocol.

    Args:
        wt_dir: Worktree containing the stage result file.
        config: Stage configuration naming the result file and parser protocol.
        reconciled_marker: Validated snapshot that selected this completion.

    Returns:
        The validated engine outcome, or
        :data:`pipeline.OUTCOME_UNRECOGNIZED` when the payload cannot be read or
        parsed.
    """
    try:
        marker = publication.read(Path(wt_dir, "dispatch.json"))
        if not isinstance(marker, dict):
            return pipeline.OUTCOME_UNRECOGNIZED
        if (reconciled_marker is not None
                and pipeline.review_reports.canonical(marker) != pipeline.review_reports.canonical(reconciled_marker)):
            return pipeline.OUTCOME_UNRECOGNIZED
        version = marker.get("report_protocol_version")
        with open(Path(wt_dir, config.result_file), encoding="utf-8", opener=publication.regular_opener) as fh:
            raw = fh.read()
        if config.stage == "implement" or version is not None:
            result_obj = pipeline.review_reports.loads(raw)
        else:
            result_obj = json.loads(raw)
    except (OSError, ValueError, RecursionError):
        return pipeline.OUTCOME_UNRECOGNIZED
    return pipeline.held_completion_outcome(
        config.stage, result_obj, report_protocol_version=version, fix_marker=marker,
        engine=marker.get("engine", ""),
    )


def _require_issue_lease(wt_dir: str, lease: dict) -> None:
    """A changed lease cannot authorize launch or removal of this worktree."""
    canonical = pipeline.review_reports.canonical
    if canonical(publication.read(Path(wt_dir, "dispatch.json"))) != canonical(lease):
        raise ValueError("implementer lease changed during the launch check")


def _remove_unstarted_issue(
    wt_dir: str, lease: dict, tick_log: TickLog | None, *, phase: str,
) -> None:
    """Remove only this lease. Failed deletion leaves the controller proof intact."""
    try:
        _require_issue_lease(wt_dir, lease)
        try:
            removed = _remove_worktree(wt_dir)
        except OSError:
            removed = False
        if not removed:
            # Git can leave a partially removed tree. Never fall back to
            # deleting a replacement dispatch or suppress a filesystem error.
            if os.path.isdir(wt_dir):
                _require_issue_lease(wt_dir, lease)
                shutil.rmtree(wt_dir)
            if not _prune_worktree_metadata(os.path.dirname(wt_dir)):
                raise OSError("git worktree prune failed")
        try:
            os.lstat(wt_dir)
        except FileNotFoundError:
            return
        raise OSError("unstarted worktree still exists")
    except (OSError, ValueError) as exc:
        if tick_log:
            tick_log.log(
                pr=lease["pr_number"], phase=phase, stage="implement",
                action="launch_cleanup_failed", reason=str(exc),
                dispatch_id=lease["dispatch_id"], engine=lease["engine"],
            )


def _unstarted_issue_lease(n: int, wt_dir: str) -> dict | None:
    """Return the lease only while the controller proves launch was forbidden."""
    lease = publication.read(Path(wt_dir, "dispatch.json"))
    if (isinstance(lease, dict) and lease.get("state") == "launching"
            and "publication" in lease
            and pipeline.valid_marker(lease, expected_pr=n, expected_stage="implement")
            and publication.matches_issue_check(os.path.dirname(wt_dir), lease)):
        return lease
    return None


def _recover_unstarted_issue(n: int, wt_dir: str, tick_log: TickLog | None) -> bool:
    """Retry a refused or interrupted check before ordinary launch recovery."""
    try:
        lease = _unstarted_issue_lease(n, wt_dir)
        if lease is None:
            return False
    except OSError as exc:
        # A transient read failure cannot establish whether spawn was possible.
        if tick_log:
            tick_log.log(pr=n, phase="harvest", stage="implement",
                         action="launch_cleanup_failed", reason=str(exc))
        return True
    _remove_unstarted_issue(wt_dir, lease, tick_log, phase="harvest")
    return True


def _reconcile_one(
    n: int,
    wt_dir: str,
    config: pipeline.StageConfig,
    tick_log: TickLog | None,
    *,
    attempts: Attempts | None = None,
) -> dict[str, object]:
    """Reconcile a single PR/issue by label + marker.

    Performs the per-item reconciliation loop: lifecycle check, dual-label
    escalation, marker validation, identity-verified liveness, classify,
    and reconcile_dispatch call. Returns the reconcile decision dict.
    Does NOT perform stage-specific side effects (those are the caller's
    responsibility).

    Writer harvest also receives the validated marker as canonical
    JSON in ``reconciled_marker`` for comparison before parsing the result.
    The returned decision includes the ``identity`` key so callers can gate
    ``os.kill()`` on proven identity without re-deriving it. A ``cleanup``
    decision may also carry ``release_label``: the pipeline's own in-flight
    label, to be removed before the scratch is archived. It is set only when
    proven engine death ends a dispatch on an item under a human hold, so the
    freed admission slot is returned without touching the hold. That same
    decision also carries ``held_result_outcome`` when the engine finished, so
    the executor can publish the validated outcome before it releases pipeline
    custody and archives the unharvested result.

    One side effect runs here rather than in the executor: a pending terminal
    intent is completed before any fresh decision is computed (see
    :func:`_resume_terminal_escalation`), returning a ``noop`` decision so the
    executor does not double-apply the transition.
    """
    entity = _gh_entity(config)
    # A pending terminal intent means this dispatch's terminal transition was
    # decided and may already have been published. Complete it (archive, comment, relabel,
    # final move) before any fresh decision — the generic hold branch would
    # otherwise republish this item's completed outcome under a second,
    # contradictory comment attributing the pipeline's own terminal label to a
    # workflow hold.
    if _resume_terminal_escalation(n, entity, wt_dir, attempts, tick_log, config.stage):
        return {
            "action": "noop", "label": "", "kill": False,
            "identity": "unknown", "pr_number": n,
        }

    if config.stage == "implement" and _recover_unstarted_issue(n, wt_dir, tick_log):
        return {
            "action": "noop", "label": "", "kill": False,
            "identity": "unknown", "pr_number": n,
        }

    # Lifecycle check
    try:
        item_state = gh_text(entity, "view", str(n), "--json", "state", "-q", ".state")
    except subprocess.CalledProcessError:
        if tick_log:
            tick_log.log(
                pr=n, phase="harvest", stage=config.stage,
                action="gh_failed",
                reason="lifecycle check: gh view state failed",
            )
        return {"action": "noop", "label": "", "kill": False, "identity": "unknown",
                "pr_number": n}

    if item_state not in {"OPEN", "CLOSED", "MERGED"}:
        if tick_log:
            tick_log.log(
                pr=n, phase="harvest", stage=config.stage,
                action="gh_failed",
                reason="lifecycle check returned an unknown state",
                details={"state": item_state},
            )
        return {
            "action": "noop", "label": "", "kill": False,
            "identity": "unknown", "pr_number": n,
        }

    if item_state in {"CLOSED", "MERGED"}:
        # A GitHub human-hold label is the durable custody authority. Resolve
        # it before any terminal-item kill or cleanup: closing or merging an
        # item does not implicitly hand a possibly live engine back to the
        # controller. A missing/corrupt marker under a hold also fails closed.
        try:
            terminal_labels = _pipeline_labels(
                gh_json(entity, "view", str(n), "--json", "labels"),
            )
        except (subprocess.CalledProcessError, ValueError):
            terminal_labels = None
        if terminal_labels is None:
            return {
                "action": "noop", "label": "", "kill": False,
                "identity": "unknown", "pr_number": n,
            }
        terminal_hold_label = _observed_hold_label(terminal_labels)
        terminal_human_hold = bool(terminal_hold_label)
        terminal_marker_path = os.path.join(wt_dir, "dispatch.json")
        if terminal_human_hold and not os.path.isfile(terminal_marker_path):
            if tick_log:
                tick_log.log(
                    pr=n, phase="harvest", stage=config.stage,
                    action="workflow_hold_retained",
                    reason="terminal markerless scratch remains under a human hold",
                )
            return {
                "action": "leave", "label": "", "kill": False,
                "identity": "markerless", "pr_number": n,
            }
        if terminal_human_hold and os.path.isfile(terminal_marker_path):
            try:
                held_marker = publication.read(Path(terminal_marker_path))
            except OSError:
                held_marker = None
            if not pipeline.validate_marker(
                dispatch=held_marker, pr=n, stage=config.stage,
            ):
                return {
                    "action": "leave", "label": "", "kill": False,
                    "identity": "corrupt", "pr_number": n,
                }
            assert isinstance(held_marker, dict)
            held_state, held_identity, held_alive = _classify_marker(
                wt_dir, held_marker, result_file=config.result_file,
            )
            if not held_alive and held_identity == "dead":
                # Terminal lifecycle does not change the held-death boundary.
                # Return the same decision as the OPEN path so the executor
                # verifies release of the pipeline's in-flight label before
                # archival, propagates either failure, and emits result
                # telemetry only after the archive lands.
                held_result_outcome = (
                    _held_result_outcome(wt_dir, config, held_marker)
                    if held_state == "complete" else ""
                )
                return {
                    "action": "cleanup", "label": "", "kill": False,
                    "identity": held_identity, "pr_number": n,
                    "release_label": (
                        config.in_flight_label
                        if config.in_flight_label in terminal_labels else ""
                    ),
                    "held_result_outcome": held_result_outcome,
                    "hold_label": terminal_hold_label,
                }
            if held_alive or held_identity != "dead":
                # Process custody is independent of the item's lifecycle, so
                # this applies the same rule as the open path: an overdue
                # engine with proven identity is a runaway and is terminated.
                # Closing or merging the item does not grant it a reprieve —
                # if anything its output is now unusable. Labels and scratch
                # still stay exactly as the operator left them.
                held_killed = False
                if held_state == "hung" and held_identity == "matched":
                    held_killed = _terminate_marker_engine(
                        held_marker, n, tick_log=tick_log, stage=config.stage,
                        reason=(
                            "hung engine on a held terminal item survived SIGKILL"
                        ),
                        dispatch_id=str(held_marker.get("dispatch_id", "")),
                    )
                if tick_log:
                    tick_log.log(
                        pr=n, phase="harvest", stage=config.stage,
                        action=(
                            "hung_engine_killed_under_hold" if held_killed
                            else "workflow_hold_retained"
                        ),
                        reason="terminal item remains under a human hold",
                        dispatch_id=str(held_marker.get("dispatch_id", "")),
                    )
                return {
                    "action": "leave", "label": "", "kill": held_killed,
                    "identity": held_identity, "pr_number": n,
                }

        # Terminal item — kill engine if identity matched, then cleanup.
        # On "unknown" identity, retain custody: do NOT delete the marker
        # (the engine may still be alive and the marker is the only link).
        identity = "unknown"
        killed = False
        _term_dispatch_id = ""
        marker_path = os.path.join(wt_dir, "dispatch.json")
        marker_exists = os.path.isfile(marker_path)
        if not marker_exists and entity == "pr" and _unresolved_fixer_evidence(
            wt_dir, n, missing_marker=True,
        ):
            return {"action": "leave", "label": "", "kill": False,
                    "identity": "unknown", "pr_number": n}
        marker_corrupt = False
        if marker_exists:
            try:
                term_marker = publication.read(Path(marker_path))
            except OSError:
                term_marker = None
                marker_corrupt = True
            if isinstance(term_marker, dict) and pipeline.validate_marker(
                dispatch=term_marker, pr=n, stage=config.stage,
            ):
                _term_did = term_marker.get("dispatch_id")
                _term_dispatch_id = _term_did if isinstance(_term_did, str) else ""
                pid = term_marker.get("pid")
                if isinstance(pid, int) and not isinstance(pid, bool) and pid > 0:
                    marker_start = term_marker.get("start_time")
                    if isinstance(marker_start, (int, float)):
                        live_start = process_control.get_process_start_time(pid)
                        identity = pipeline.verify_identity(
                            recorded_start=float(marker_start),
                            live_start=live_start,
                        )
                        if identity == "unknown" and not process_control.pid_is_alive(pid):
                            if not _marker_process_group_is_alive(term_marker):
                                identity = "dead"
                        if identity == "matched":
                            pgid = term_marker.get("pgid")
                            if isinstance(pgid, int) and not isinstance(pgid, bool) and pgid > 0:
                                killed = process_control.terminate_process_group(
                                    pgid, grace_seconds=5, kill_grace_seconds=2,
                                    poll_interval=0.5,
                                )
                            else:
                                killed = process_control.terminate_process(
                                    pid, grace_seconds=5, kill_grace_seconds=2,
                                    poll_interval=0.5,
                                )
                            if not killed and tick_log:
                                tick_log.log(
                                    pr=n, phase="harvest", stage=config.stage,
                                    action="kill_failed",
                                    reason="terminate_process returned False",
                                    dispatch_id=_term_dispatch_id,
                                )
            elif isinstance(term_marker, dict) and pipeline.valid_marker(
                term_marker, expected_pr=n,
            ):
                identity = "sibling_stage"
            else:
                marker_corrupt = True
                if isinstance(term_marker, dict):
                    corrupt_did = term_marker.get("dispatch_id")
                    if isinstance(corrupt_did, str):
                        _term_dispatch_id = corrupt_did
                    corrupt_pid = term_marker.get("pid")
                    corrupt_start = term_marker.get("start_time")
                    if (
                        pipeline.valid_marker_process_fields(term_marker)
                        and isinstance(corrupt_pid, int)
                        and isinstance(corrupt_start, (int, float))
                    ):
                        live_start = process_control.get_process_start_time(corrupt_pid)
                        corrupt_identity = pipeline.verify_identity(
                            recorded_start=float(corrupt_start),
                            live_start=live_start,
                        )
                        if (
                            corrupt_identity == "unknown"
                            and not process_control.pid_is_alive(corrupt_pid)
                        ):
                            if not _marker_process_group_is_alive(term_marker):
                                identity = "dead"
        # Only cleanup on proven (matched) identity.
        # On "mismatched", confirmed PID reuse but can't prove result was
        # harvested — retain scratch for audit (Invariant 4).
        # On "unknown", retain the marker so a future tick can re-identify.
        # Gate cleanup on successful kill: a zombie engine with no marker
        # cannot be tracked or re-killed by a future tick.
        if identity == "matched" and killed:
            if _archive_and_cleanup_scratch(
                wt_root=os.path.dirname(wt_dir),
                wt_dir=wt_dir,
                kind="issue" if entity == "issue" else "pr",
                number=n,
                dispatch_id=_term_dispatch_id or "unknown",
                tick_log=tick_log,
                stage=config.stage,
                phase="harvest",
                failure_reason="retaining terminal scratch after engine kill",
            ):
                if attempts is not None and config.worktree_prefix == "pr":
                    attempts.clear(n)
        elif identity == "dead":
            if _archive_and_cleanup_scratch(
                wt_root=os.path.dirname(wt_dir),
                wt_dir=wt_dir,
                kind="issue" if entity == "issue" else "pr",
                number=n,
                dispatch_id=_term_dispatch_id or "unknown",
                tick_log=tick_log,
                stage=config.stage,
                phase="harvest",
                failure_reason="retaining terminal scratch for dead engine",
            ):
                if attempts is not None and config.worktree_prefix == "pr":
                    attempts.clear(n)
        elif marker_corrupt:
            identity = "corrupt"
            if tick_log:
                tick_log.log(
                    pr=n, phase="harvest", stage=config.stage,
                    action="corrupt_marker_escalate",
                    reason=(
                        "marker cannot prove engine death; retaining custody "
                        "for operator recovery"
                    ),
                )
        elif identity == "matched" and not killed and tick_log:
            tick_log.log(
                pr=n, phase="harvest", stage=config.stage,
                action="cleanup_skipped",
                reason="kill failed, retaining marker for re-kill",
                dispatch_id=_term_dispatch_id,
            )
        elif identity == "mismatched" and tick_log:
            tick_log.log(
                pr=n, phase="harvest", stage=config.stage,
                action="mismatched_retain",
                reason="PID reuse confirmed, retaining scratch for audit",
                dispatch_id=_term_dispatch_id,
            )
        elif identity == "sibling_stage":
            if tick_log:
                tick_log.log(
                    pr=n, phase="harvest", stage=config.stage,
                    action="sibling_stage_retain",
                    reason="marker belongs to another stage, retaining custody",
                )
        elif marker_exists:
            # Unknown identity retains custody: the marker may be the only
            # durable link to a live engine, so do not delete or clear attempts.
            if tick_log:
                tick_log.log(
                    pr=n, phase="harvest", stage=config.stage,
                    action="unknown_identity_retain",
                    reason="identity unknown, retaining marker for custody",
                    dispatch_id=_term_dispatch_id,
                )
        else:
            # Markerless terminal scratch has no live custody link. Remove git
            # metadata when present; fall back to plain directory cleanup for
            # renamed implementer/fixer scratch that is no longer a worktree.
            identity = "markerless"
            if not _remove_worktree(wt_dir):
                cleanup_scratch(wt_dir)
            if attempts is not None and config.worktree_prefix == "pr":
                attempts.clear(n)
        return {"action": "noop", "label": "", "kill": False, "identity": identity,
                "pr_number": n}

    # Resolve pipeline labels
    try:
        labels_raw = gh_json(entity, "view", str(n), "--json", "labels")
    except (subprocess.CalledProcessError, ValueError):
        if tick_log:
            tick_log.log(
                pr=n, phase="harvest", stage=config.stage,
                action="gh_failed",
                reason="label resolution: gh view labels failed",
            )
        return {"action": "noop", "label": "", "kill": False, "identity": "unknown",
                "pr_number": n}

    if not isinstance(labels_raw, dict):
        return {"action": "noop", "label": "", "kill": False, "identity": "unknown",
                "pr_number": n}

    ai_labels = _pipeline_labels(labels_raw)
    if ai_labels is None:
        return {"action": "noop", "label": "", "kill": False,
                "identity": "unknown", "pr_number": n}

    # Marker validation + classify + reconcile
    marker_path = os.path.join(wt_dir, "dispatch.json")
    marker_valid = False
    marker: dict[str, object] | None = None
    classify_state = ""
    identity = "unknown"
    engine_alive = False

    if os.path.isfile(marker_path):
        try:
            marker = publication.read(Path(marker_path))
        except OSError:
            marker = None

        marker_valid = pipeline.validate_marker(
            dispatch=marker, pr=n, stage=config.stage,
        )

        if marker_valid and isinstance(marker, dict):
            classify_state, identity, engine_alive = _classify_marker(
                wt_dir, marker, result_file=config.result_file,
            )

    # The marker's recorded pre_label is the authority for custody and stale
    # reverts — the config default is only a fallback. Resolve it before the
    # dual-label decision so GitHub's arbitrary label ordering never chooses
    # custody for us.
    dispatch_pre_label: str = config.pre_label
    if marker_valid and isinstance(marker, dict):
        mp = marker.get("pre_label")
        if isinstance(mp, str):
            dispatch_pre_label = mp

    marker_owned_label = ""
    if config.in_flight_label in ai_labels:
        marker_owned_label = config.in_flight_label
    elif dispatch_pre_label in ai_labels:
        marker_owned_label = dispatch_pre_label

    # A live or completed marker may legitimately coexist with a second label
    # after a partially applied GitHub transition — in every stage, because
    # every stage's harvest routes label transitions through convergence.
    # Retain/harvest through the marker-owned label, then let harvest converge
    # the complete remote set. Exception: the tick only pairs
    # ai:needs-human-decision with an in-flight label when its own harvest
    # target is that label, so the hold coexisting with pipeline custody is
    # treated as human-set — it outranks a completed marker, and the hold gate
    # below returns before any convergence or harvest can run.
    #
    # "Treated as" rather than "is": a dispatched implementer or fixer inherits
    # the operator's credentials and can reach `gh pr edit`, so it
    # can label its own item mid-run. Nothing here can tell that apart from a
    # human hold — engines share the tick's token, so even the timeline actor
    # matches. Prompts and pr-guidelines.md ("Pipeline label authority") forbid
    # engines from touching ai:* labels for exactly this reason. When one does
    # anyway, the hold still wins and its completed result is not harvested;
    # only the validated outcome is published before local archival. The rule
    # stays fail closed toward the human deliberately: a human racing to stop a
    # bad run must win.
    hold_label = _observed_hold_label(ai_labels)
    human_hold = bool(hold_label)
    if human_hold:
        # A hold moves *workflow* custody to the human: the pipeline may not
        # escalate, replace the hold, advance the stage, or destroy evidence.
        #
        # It does not move *process* custody, which never transfers at all —
        # the operator cannot see the PID, signal it, or inspect it, so a hold
        # is a statement about the work, not an offer to manage a Unix process.
        # The dispatch deadline is therefore still owned by this pipeline, and
        # an overdue engine whose identity is *proven* is a runaway that keeps
        # spending. Terminate it. Doing so advances no decision: the hold and
        # the scratch are untouched, so the operator keeps every piece of
        # evidence and the pending choice stays exactly where they left it.
        #
        # Unprovable identity still escalates-and-leaves: a PID whose
        # start time cannot be read may have been reused, and signalling it
        # could hit an unrelated process.
        if marker_valid and isinstance(marker, dict):
            # A lease is the second way the pipeline can hold no process
            # custody, and it is not reachable by proving death. ``valid_marker``
            # makes the two ownership groups mutually exclusive, so a marker
            # with no ``pid`` carries no process identity at all: there is
            # nothing to probe, nothing to signal, and ``classify_dispatch``
            # pins it at ``launching`` without ever consulting the deadline, so
            # ``identity`` stays ``unknown`` for as long as the file exists.
            # Waiting for proven death here strands the scratch and its
            # admission slot permanently — and the pipeline reaches this state
            # by escalating onto its own hold, so it is self-inflicted.
            no_process_recorded = not _is_positive_marker_pid(marker)
            if (not engine_alive and identity == "dead") or no_process_recorded:
                # Proven death is the release condition. It frees the scratch
                # and the pipeline's own in-flight label — an automation
                # receipt, not the human's writing. The admission slot is
                # freed by destroying the marker, never by removing the label;
                # the receipt is dropped so the item does not sit at a
                # pipeline label no tick will ever clear.
                held_result_outcome = (
                    _held_result_outcome(wt_dir, config, marker)
                    if classify_state == "complete" else ""
                )
                return {
                    "action": "cleanup", "label": "", "kill": False,
                    "identity": identity, "pr_number": n,
                    "release_label": (
                        config.in_flight_label
                        if config.in_flight_label in ai_labels else ""
                    ),
                    # The hold forbids advancing the stage, so carry the
                    # finished engine outcome to the publish-and-archive
                    # executor. The release entry alone is
                    # indistinguishable from reclaiming a slot off an empty
                    # scratch, and the operator deciding the hold needs to
                    # know a usable result is waiting in the archive.
                    "held_result_outcome": held_result_outcome,
                    "hold_label": hold_label,
                }
            killed = False
            if classify_state == "hung" and identity == "matched":
                killed = _terminate_marker_engine(
                    marker, n, tick_log=tick_log, stage=config.stage,
                    reason="hung engine under a human hold survived SIGKILL",
                    dispatch_id=str(marker.get("dispatch_id", "")),
                )
            if tick_log:
                tick_log.log(
                    pr=n, phase="harvest", stage=config.stage,
                    action=(
                        "hung_engine_killed_under_hold" if killed
                        else "workflow_hold_retained"
                    ),
                    reason=classify_state or "marker state unknown",
                    dispatch_id=str(marker.get("dispatch_id", "")),
                )
            return {
                "action": "leave", "label": "", "kill": killed,
                "identity": identity, "pr_number": n,
            }
        return {
            "action": "leave", "label": "", "kill": False,
            "identity": "corrupt" if os.path.isfile(marker_path) else "unknown",
            "pr_number": n,
        }

    # Every held item returned above, so only hold-free dual labels reach here.
    recoverable_dual_label = (
        bool(marker_owned_label)
        and classify_state in ("live", "hung", "complete", "failed")
    )
    # Convergence is a destructive mutation, so it needs the same proof of
    # custody every other destructive path needs: a valid marker for this
    # stage. Without one, a contradictory remote state is not ours to resolve
    # — it is the normal reading of another machine's dispatch caught between
    # its own two label writes, or of a human hold placed on live work. Acting
    # on it would reintroduce the markerless escalation through
    # a second door, ahead of the reconcile_dispatch no-op that exists to stop
    # exactly that.

    # A partial pickup or handoff must not escalate ahead of the
    # missing-report decision for a push that may already have landed.
    missing_fixer_report = config.stage == "fix" and marker_valid and classify_state == "stale"
    _dual_label_needs_escalation = (
        marker_valid
        and not missing_fixer_report
        and len(ai_labels) > 1
        and not recoverable_dual_label
        # A partial pickup by the next stage can itself have two labels.
        # Without a review source, reconcile only the local process and files.
        and (config.stage != "review" or bool(marker_owned_label))
    )
    if _dual_label_needs_escalation:
        if config.strict_dual_label:
            # Single-mutation convergence. The helper refuses *any* pre-existing
            # hold, so this only proceeds because the hold gate above already
            # proved the item was hold-free; if a human sets one in the race
            # between the two reads, convergence returns False and the scratch
            # and marker stay durable for the next tick to retry.
            checked = {}
            target_label = pipeline.LABEL_NEEDS_HUMAN
            if config.stage == "review":
                review = _review_recovery_state(wt_dir, n, marker["dispatch_id"], identity)
                if review.review_labels is None:
                    return {"action": "leave", "label": "", "kill": False,
                            "identity": identity, "pr_number": n}
                target_label = review.discard_to or target_label
                checked["review_labels"] = review.review_labels
            if _converge_pipeline_labels(
                entity, n, target_label, **checked,
                tick_log=tick_log, phase="harvest", stage=config.stage,
            ):
                # Terminal label landed: clear the counter before the archive
                # move deletes the marker (see _handle_transient_engine_result).
                if attempts is not None:
                    attempts.clear(n)
                _archive_and_cleanup_scratch(
                    wt_root=os.path.dirname(wt_dir),
                    wt_dir=wt_dir,
                    kind="issue" if entity == "issue" else "pr",
                    number=n,
                    dispatch_id=_read_dispatch_id(wt_dir),
                    tick_log=tick_log,
                    stage=config.stage,
                    phase="harvest",
                    failure_reason=(
                        "retaining scratch after dual-label escalation"
                    ),
                )

        return {"action": "noop", "label": "", "kill": False, "identity": "unknown",
                "pr_number": n}

    current_label = marker_owned_label or (ai_labels[0] if ai_labels else "")

    # Wire the durable attempt counter so stale-revert is bounded
    dispatch_attempts = 0
    if attempts is not None:
        dispatch_attempts = attempts.read(n)

    decision = pipeline.reconcile_dispatch(
        current_label=current_label,
        marker_valid=marker_valid,
        classify_state=classify_state,
        pre_label=dispatch_pre_label,
        in_flight_label=config.in_flight_label,
        dispatch_attempts=dispatch_attempts,
    )
    if missing_fixer_report and marker_owned_label:
        # Retain a conflicting claim until the labels settle. When both
        # fixer labels are gone, ordinary transfer cleanup applies.
        can_report = identity == "dead" and publication.fixer_custody(ai_labels, allow_handoff=False)
        decision = {"action": "report_missing" if can_report else "leave",
                    "kill": False, "label": ""}

    reason = classify_state
    # A dead wrapper can leave a paid child alive in its recorded process
    # group. That retains custody but cannot prove process identity strongly
    # enough to signal the group after the deadline. Escalate once while the
    # pipeline still owns the label, then keep leaving the marker and scratch
    # in place on later human-held ticks. Once the group actually dies,
    # classification becomes stale and the normal cleanup path can proceed.
    unverified_live_custody = identity == "unknown" and engine_alive
    if decision.get("kill") and unverified_live_custody:
        in_custody = current_label in (
            config.in_flight_label,
            dispatch_pre_label,
        )
        if in_custody:
            decision = {
                "action": "escalate",
                "kill": False,
                "label": pipeline.LABEL_NEEDS_HUMAN,
            }
        else:
            decision = {"action": "leave", "kill": False, "label": ""}

    # Extract dispatch_id from the validated marker so harvest log entries
    # carry the same correlation id as the dispatch launch entry.
    _marker_dispatch_id = ""
    if marker_valid and isinstance(marker, dict):
        _mdid = marker.get("dispatch_id")
        if isinstance(_mdid, str):
            _marker_dispatch_id = _mdid

    if tick_log:
        tick_log.log(
            pr=n, phase="harvest", stage=config.stage,
            action=str(decision.get("action", "")),
            reason=reason,
            dispatch_id=_marker_dispatch_id,
            details={
                "classify_state": classify_state,
                "identity": identity,
            },
        )

    # Execute kill for hung engines on proven identity (Invariant 4).
    # reconcile_dispatch returns kill=True for hung processes regardless
    # of custody; the kill must fire so the stuck engine stops spending.
    kill_ok = True
    if decision.get("kill") and identity == "matched":
        if marker_valid and isinstance(marker, dict):
            kill_ok = _terminate_marker_engine(
                marker, n, tick_log=tick_log, stage=config.stage,
                reason="hung engine: terminate_process returned False",
                dispatch_id=_marker_dispatch_id,
            )

    # Downgrade destructive actions when kill failed (zombie guard).
    # A running engine with no marker is untrackable — retain custody.
    if not kill_ok:
        action = str(decision.get("action", ""))
        if action in ("kill_escalate", "kill_cleanup"):
            decision = {"action": "leave", "kill": False, "label": ""}

    # Attach identity so callers can gate os.kill() on proven identity
    result: dict[str, object] = dict(decision)
    result["identity"] = identity
    result["pr_number"] = n
    if config.stage == "review" and result["action"] in ("escalate", "kill_escalate", "fail"):
        result["dispatch_id"] = _marker_dispatch_id
    if (marker_valid and config.stage in ("implement", "fix")
            and result["action"] in ("harvest", "report_missing")):
        # The completion and liveness checks apply only to this dispatch.
        result["reconciled_marker"] = pipeline.review_reports.canonical(marker)
    if result["action"] == "revert":
        result["from_label"] = current_label
        result["dispatch_id"] = _marker_dispatch_id
        result["reason"] = classify_state
    return result


def reconcile_engine(
    config: pipeline.StageConfig,
    tick_log: TickLog | None,
    target: tuple[str, int] | None,
    *,
    wt_root: str | None = None,
    attempts: Attempts | None = None,
) -> tuple[list[dict[str, object]], bool]:
    """Run the HARVEST reconciliation loop for one pipeline stage.

    Builds the reconcile set from the union of authoritative label queries
    and local worktree markers, then iterates each item through the
    per-item reconciliation logic.

    Args:
        config: Parameterisation for this stage.
        tick_log: Tick log handle, or ``None`` to skip logging.
        target: Optional ``(type, number)`` tuple to restrict to a single
            item (``("pr", 42)`` or ``("issue", 42)``).
        wt_root: Worktree root directory, or ``None`` to resolve
            :data:`WT_ROOT` at call time.
        attempts: Durable attempt counter, or ``None`` to skip counting.

    Returns:
        A tuple of ``(decisions, reconcile_ok)``. ``reconcile_ok`` is False
        when the authoritative label enumeration failed and
        ``tick_abort_on_enum_failure`` is False (caller should gate DISPATCH).
    """
    if wt_root is None:
        wt_root = WT_ROOT
    reconcile_ok = True
    entity = _gh_entity(config)

    # Build reconcile set: authoritative label query
    try:
        label_items = gh_text(
            entity, "list",
            "--label", config.in_flight_label,
            "--state", "open",
            "--json", "number",
            "-q", ".[].number",
        )
    except subprocess.CalledProcessError:
        if config.tick_abort_on_enum_failure:
            raise
        # Enumeration failed but we continue with local markers only.
        # The caller must gate DISPATCH on this failure.
        label_items = ""
        reconcile_ok = False

    recon_nums: set[int] = set()
    for line in label_items.splitlines():
        line = line.strip()
        if line.isdigit():
            recon_nums.add(int(line))

    # Add local marker PRs (union with authoritative labels)
    try:
        entries = os.listdir(wt_root)
    except OSError:
        entries = []
    for entry in entries:
        full = os.path.join(wt_root, entry)
        if not os.path.isdir(full):
            continue
        if entry.startswith(f"{config.worktree_prefix}-"):
            marker_path = os.path.join(full, "dispatch.json")
            if os.path.isfile(marker_path):
                try:
                    n = int(entry.split("-", 1)[1])
                    recon_nums.add(n)
                except ValueError:
                    pass

    # Targeted mode filtering
    if target is not None:
        target_type, target_num = target
        expected_prefix = "pr" if target_type == "pr" else "issue"
        if config.worktree_prefix == expected_prefix:
            if target_num in recon_nums:
                recon_nums = {target_num}
            else:
                recon_nums = set()
        else:
            recon_nums = set()

    results: list[dict[str, object]] = []
    for n in sorted(recon_nums):
        wt_dir = os.path.join(wt_root, f"{config.worktree_prefix}-{n}")
        try:
            decision = _reconcile_one(n, wt_dir, config, tick_log, attempts=attempts)
        except _UnreadableCompletion as exc:
            # Keep the original marker and attempts. Admission independently
            # scans all markers and refuses new launches while this persists.
            if tick_log:
                tick_log.log(pr=n, phase="harvest", stage=config.stage,
                             action="leave", reason=str(exc))
            decision = {"action": "leave", "label": "", "kill": False,
                        "identity": "unknown", "pr_number": n}
        results.append(decision)

    return results, reconcile_ok


# --- Stage configs ---

_REVIEWER_CONFIG = pipeline.StageConfig(
    stage="review",
    worktree_prefix="pr",
    attempts_key_prefix="",
    result_file="review.json",
    in_flight_label=pipeline.LABEL_REVIEWING,
    pre_label=pipeline.LABEL_IMPLEMENTED,
    strict_dual_label=True,
    tick_abort_on_enum_failure=True,
)

_IMPLEMENTER_CONFIG = pipeline.StageConfig(
    stage="implement",
    worktree_prefix="issue",
    attempts_key_prefix="issue-",
    result_file="result.json",
    in_flight_label=pipeline.LABEL_IMPLEMENTING,
    pre_label=pipeline.LABEL_AVAILABLE,
    strict_dual_label=True,
    tick_abort_on_enum_failure=False,
)

_FIXER_CONFIG = pipeline.StageConfig(
    stage="fix",
    worktree_prefix="pr",
    attempts_key_prefix="",
    result_file="result.json",
    in_flight_label=pipeline.LABEL_FIXING,
    pre_label=pipeline.LABEL_CHANGES_REQUESTED,
    strict_dual_label=True,
    tick_abort_on_enum_failure=False,
)


_STAGE_RESULT_FILES: dict[str, str] = {
    _REVIEWER_CONFIG.stage: _REVIEWER_CONFIG.result_file,
    _IMPLEMENTER_CONFIG.stage: _IMPLEMENTER_CONFIG.result_file,
    _FIXER_CONFIG.stage: _FIXER_CONFIG.result_file,
}


def _stage_result_file(stage: str) -> str:
    """Return the filename a stage's engine writes its result envelope to.

    The terminal completions are shared across stages and receive a stage name
    rather than a :class:`pipeline.StageConfig`, so the file they must find
    before archiving evidence has to be derived from it. The reviewer writes
    ``review.json`` while the other two write ``result.json``; hardcoding the
    majority spelling made a shared helper silently discard the reviewer's
    archive and refuse its transition.

    Args:
        stage: One of the pipeline stage names.

    Returns:
        The stage's result filename. An unknown stage falls back to
        ``result.json`` — the completions only ever receive a stage bound to
        the closed set, so this is the value that keeps an unreachable branch
        from being a crash rather than a decision.
    """
    return _STAGE_RESULT_FILES.get(stage, "result.json")


# --- HARVEST phases (Step 9) ---


def _hold_still_observed(
    entity: str,
    number: int,
    hold_label: str,
    *,
    dispatch_id: str,
    tick_log: TickLog | None,
    stage: str,
    reason: str,
) -> bool:
    """Point-read the item's labels and require the decision's exact hold.

    The reconcile decision's hold observation can be a tick old by the time
    the executor acts on it. Publishing under, or finalizing custody from, a
    hold that has since been removed would misattribute the pipeline's own
    outcome to a human hold that is no longer there — so the mutation-time
    paths re-read the live label set. Reads that fail or return junk fail
    closed: custody is retained for the next tick to re-decide.

    Args:
        entity: ``"pr"`` or ``"issue"`` — the GitHub entity type.
        number: The PR or issue number.
        hold_label: The exact workflow hold the decision observed.
        dispatch_id: Dispatch correlation id for the refusal log entry.
        tick_log: Tick log handle, or ``None``.
        stage: Pipeline stage for the log entry.
        reason: Operator-facing reason naming the gate that refused.

    Returns:
        ``True`` when the exact hold is still on the item, ``False`` when it
        is gone or unreadable.
    """
    try:
        labels = _pipeline_labels(
            gh_json(entity, "view", str(number), "--json", "labels"),
        )
    except (subprocess.CalledProcessError, ValueError):
        labels = None
    if labels is None or hold_label not in labels:
        if tick_log:
            tick_log.log(
                pr=number, phase="harvest", stage=stage,
                action="label_release_failed",
                reason=reason,
                dispatch_id=dispatch_id,
                details={"required_hold_label": hold_label},
            )
        return False
    return True


def _hold_survived_custody_move(
    entity: str,
    number: int,
    hold_label: str,
    *,
    released_label: str,
    dispatch_id: str,
    tick_log: TickLog | None,
    stage: str,
) -> bool:
    """Require the decision's hold one last time, undoing a stale release.

    This is :func:`_hold_still_observed` with the one asymmetry that matters
    after a release has landed. Before the release, refusing costs nothing —
    no remote state has changed. After it, the pipeline's own in-flight label
    is already gone, so a bare refusal can leave the item carrying no workflow
    label: the operator lifted the hold in the same window, and the next tick
    then finds a marker outside pipeline custody and cleans it up silently.
    The removal is therefore handed to :func:`_restore_released_in_flight_label`
    on the same terms the release itself uses.

    Args:
        entity: ``"pr"`` or ``"issue"`` — the GitHub entity type.
        number: The PR or issue number.
        hold_label: The exact workflow hold the decision observed.
        released_label: The in-flight label this publication already removed,
            or empty when no release was needed.
        dispatch_id: Dispatch correlation id for the refusal log entry.
        tick_log: Tick log handle, or ``None``.
        stage: Pipeline stage for the log entry.

    Returns:
        ``True`` when the exact hold is still on the item, ``False`` otherwise
        — with the released label restored where that was needed.
    """
    try:
        labels = _pipeline_labels(
            gh_json(entity, "view", str(number), "--json", "labels"),
        )
    except (subprocess.CalledProcessError, ValueError):
        labels = None
    if labels is not None and hold_label in labels:
        return True
    restored: bool | None = None
    if released_label:
        restored = _restore_released_in_flight_label(
            entity, number, released_label, observed=labels,
        )
    if tick_log:
        reason = "observed workflow hold changed before local custody move"
        if released_label:
            reason += f"; {_restore_outcome_note(restored)}"
        tick_log.log(
            pr=number, phase="harvest", stage=stage,
            action="label_release_failed",
            reason=reason,
            dispatch_id=dispatch_id,
            details={
                "required_hold_label": hold_label,
                "release_label": released_label,
                "in_flight_restored": restored,
            },
        )
    return False


def _publish_held_result_and_archive(
    *,
    decision: Mapping[str, object],
    config: pipeline.StageConfig,
    wt_root: str,
    entity: str,
    number: int,
    tick_log: TickLog | None,
    attempts: Attempts | None,
) -> bool:
    """Publish one held completion before releasing and archiving custody.

    Args:
        decision: Reconcile decision carrying the held outcome and labels.
        config: Stage configuration for result and worktree paths.
        wt_root: Controller-owned worktree root.
        entity: ``"pr"`` or ``"issue"``.
        number: PR or issue number.
        tick_log: Tick log handle, or ``None``.
        attempts: Durable attempt counter, or ``None``.

    Returns:
        ``True`` once the comment, remote release, and archive all land;
        ``False`` with source custody retained when any gate fails.
    """
    outcome = str(decision.get("held_result_outcome", ""))
    hold_label = str(
        decision.get("hold_label", pipeline.LABEL_NEEDS_HUMAN)
    )
    release_label = str(decision.get("release_label", ""))
    wt_dir = os.path.join(wt_root, f"{config.worktree_prefix}-{number}")
    dispatch_id = _read_dispatch_id(wt_dir)
    # The decision's hold observation is from reconciliation time. Revalidate
    # the exact hold before anything is published: a hold removed in that
    # window means the item is no longer held, and a comment claiming the hold
    # "remains authoritative" would misstate the live state. Refusals retain
    # every source of custody for the next tick to re-decide the item fresh.
    if not _hold_still_observed(
        entity, number, hold_label,
        dispatch_id=dispatch_id, tick_log=tick_log, stage=config.stage,
        reason="observed workflow hold changed before publish",
    ):
        return False
    archive_dir = _archive_harvest_evidence(
        wt_root=wt_root,
        wt_dir=wt_dir,
        kind="issue" if entity == "issue" else "pr",
        number=number,
        dispatch_id=dispatch_id,
        tick_log=tick_log,
        stage=config.stage,
        phase="harvest",
        required_files=(config.result_file,),
        reuse_existing=True,
    )
    if not archive_dir:
        if tick_log:
            tick_log.log(
                pr=number, phase="harvest", stage=config.stage,
                action="archive_failed",
                reason="retaining held completion until evidence is prepared",
                dispatch_id=dispatch_id,
            )
        return False
    posted = _post_harvest_comment(
        entity=entity,
        number=number,
        wt_root=wt_root,
        dispatch_id=dispatch_id,
        comment_body=pipeline.render_held_completion_comment(
            stage=config.stage,
            outcome=outcome,
        ),
        kind=_ESCALATION_COMMENT_KIND,
        target_label=hold_label,
    )
    if not posted:
        _discard_prepared_archive(archive_dir)
        if tick_log:
            tick_log.log(
                pr=number, phase="harvest", stage=config.stage,
                action="held_result_comment_failed",
                reason="retaining custody until the held result is published",
                dispatch_id=dispatch_id,
                details={"outcome": outcome},
            )
        return False
    if release_label and not _release_in_flight_label(
        entity, number, release_label,
        tick_log=tick_log, phase="harvest", stage=config.stage,
        required_hold_label=hold_label,
    ):
        # The post landed and promised the operator that the output is
        # retained in the harvest-evidence archive. Keeping that promise true
        # takes precedence over the one-directory leak the discard avoids: the
        # comment is live and must not point at nothing. Source scratch stays
        # for the next tick, which either completes the release or re-decides
        # the item fresh.
        return False
    # Revalidate the hold again before the terminal local custody move —
    # whether or not an in-flight label needed removal. With an empty
    # ``release_label`` the release path above never runs, so without this
    # check a departed hold would still be finalized as a "hold won" sequence
    # from a stale observation. Past the release the refusal is no longer
    # free, so the helper restores the label it removed.
    if not _hold_survived_custody_move(
        entity, number, hold_label,
        released_label=release_label,
        dispatch_id=dispatch_id, tick_log=tick_log, stage=config.stage,
    ):
        return False

    # The remote transition landed. Clear attempts before the archive move
    # deletes the marker, otherwise a crash in that window strands a stale
    # counter with no dispatch artifact left to reconcile it.
    if attempts is not None:
        attempts.clear(number)
    if not _finalize_terminal_archive(
        wt_dir=wt_dir,
        archive_dir=archive_dir,
        number=number,
        stage=config.stage,
        dispatch_id=dispatch_id,
        reason="retaining scratch after publishing a held completion",
        tick_log=tick_log,
    ):
        return False
    cleanup_scratch(wt_dir)
    _discard_comment_receipts(wt_root, entity, number)
    if tick_log:
        tick_log.log(
            pr=number, phase="harvest", stage=config.stage,
            action="held_result_published",
            reason="workflow hold won over a completed engine result",
            dispatch_id=dispatch_id,
            details={"outcome": outcome},
        )
    return True


def _log_confirmed_revert(
    tick_log: TickLog,
    config: pipeline.StageConfig,
    number: int,
    label: str,
    decision: Mapping[str, object],
) -> None:
    """Observe the label swap without changing reconciliation or retry policy."""
    # A stale marker still permits a retry when the pickup label never changed.
    from_label = decision.get("from_label")
    if from_label != config.in_flight_label:
        return
    entity = _gh_entity(config)
    try:
        labels = _pipeline_labels(gh_json(entity, "view", str(number), "--json", "labels"))
    except (OSError, subprocess.CalledProcessError, ValueError):
        return
    if labels is None or label not in labels or from_label in labels:
        return
    tick_log.log(
        pr=number, phase="harvest", stage=config.stage, action="revert_confirmed",
        reason=str(decision.get("reason", "")),
        dispatch_id=str(decision.get("dispatch_id", "")),
        details={"entity": entity, "from_label": from_label, "to_label": label},
    )


def _execute_reconcile_actions(
    decisions: list[dict[str, object]],
    config: pipeline.StageConfig,
    wt_root: str,
    tick_log: TickLog | None = None,
    attempts: Attempts | None = None,
) -> bool:
    """Execute label transitions, kills, and cleanups from reconcile decisions.

    Returns True if all remote transitions succeeded (reconcile_ok).
    A failed label edit sets reconcile_ok = False so DISPATCH is gated.
    """
    reconcile_ok = True
    entity = _gh_entity(config)
    for decision in decisions:
        action = str(decision.get("action", ""))
        label = str(decision.get("label", ""))
        n = decision.get("pr_number")

        # Kill is handled in _reconcile_one for both closed/merged and OPEN
        # hung items (Invariant 4: kill only on proven identity).

        held_result_outcome = str(decision.get("held_result_outcome", ""))
        if (
            action in ("cleanup", "kill_cleanup")
            and held_result_outcome
            and isinstance(n, int)
        ):
            if not _publish_held_result_and_archive(
                decision=decision,
                config=config,
                wt_root=wt_root,
                entity=entity,
                number=n,
                tick_log=tick_log,
                attempts=attempts,
            ):
                reconcile_ok = False
            continue

        # Label transitions (escalate, revert)
        if action in ("escalate", "revert", "kill_escalate"):
            if label and isinstance(n, int):
                checked = {}
                if config.stage == "review":
                    review = _review_recovery_state(
                        os.path.join(wt_root, f"pr-{n}"), n, str(decision.get("dispatch_id", "")),
                        str(decision.get("identity", "")),
                    )
                    if review.review_labels is None:
                        if review.state == _RELABEL_UNREADABLE:
                            reconcile_ok = False
                        continue
                    label = review.discard_to or label
                    checked["review_labels"] = review.review_labels
                if action != "revert":
                    # Escalations converge the full remote set in one mutation.
                    # The helper refuses any pre-existing human hold, so this
                    # can never replace operator custody.
                    if not _converge_pipeline_labels(
                        entity, n, label, **checked,
                        tick_log=tick_log, phase="harvest", stage=config.stage,
                    ):
                        reconcile_ok = False
                        continue
                else:
                    # Reverts restore an automation label and must not touch
                    # any coexisting hold — the plain transition keeps it.
                    try:
                        _relabel_with_context(
                            entity, n, config.in_flight_label, label,
                            tick_log=tick_log, phase="harvest", stage=config.stage,
                        )
                    except subprocess.CalledProcessError:
                        reconcile_ok = False
                        continue
                # Update attempt counter
                if attempts is not None:
                    if action == "revert":
                        attempts.incr(n)
                    else:
                        attempts.clear(n)
                if action == "revert" and tick_log is not None:
                    _log_confirmed_revert(tick_log, config, n, label, decision)

        # A held item whose engine is provably dead releases the pipeline's
        # own in-flight label. Do it BEFORE the archive/delete below: if the
        # remote removal does not land, the marker is the only thing that can
        # re-prove death next tick, so it has to outlive the failure.
        #
        # The hold is what justifies the removal, and the decision observed it
        # a tick ago, so it is revalidated at mutation time on the same terms
        # the held-result path uses: this branch is the same decision without
        # a completed result to publish first, and it ends in the same place —
        # a removal that outlives its justification strips the item's last
        # workflow label, and the cleanup below then destroys the marker that
        # could have routed it.
        release_label = str(decision.get("release_label", ""))
        if (
            action in ("cleanup", "kill_cleanup")
            and release_label
            and isinstance(n, int)
        ):
            hold_label = str(decision.get("hold_label", ""))
            held_wt_dir = os.path.join(
                wt_root, f"{config.worktree_prefix}-{n}",
            )
            if not _release_in_flight_label(
                entity, n, release_label,
                tick_log=tick_log, phase="harvest", stage=config.stage,
                required_hold_label=hold_label,
            ):
                reconcile_ok = False
                continue
            # Read the hold once more before the cleanup below destroys the
            # marker. The release's own read-back proves the hold outlived the
            # removal, not that it outlives the local custody move that
            # follows — and past the release a bare refusal is no longer free,
            # because the in-flight label is already gone. Same gate, same
            # restore, as the completed-result path: the harm they prevent is
            # identical, and only the presence of a result to publish first
            # separates the two branches.
            if not _hold_survived_custody_move(
                entity, n, hold_label,
                released_label=release_label,
                dispatch_id=_read_dispatch_id(held_wt_dir),
                tick_log=tick_log, stage=config.stage,
            ):
                reconcile_ok = False
                continue

        # Scratch cleanup for cleanup/kill_cleanup actions.
        # Gate on identity: skip cleanup on "mismatched" to retain the
        # audit trail when PID reuse is confirmed (matches _reconcile_one).
        if action in ("cleanup", "kill_cleanup") and isinstance(n, int):
            identity = str(decision.get("identity", "unknown"))
            if identity != "mismatched":
                wt_dir = os.path.join(wt_root, f"{config.worktree_prefix}-{n}")
                dispatch_id = _read_dispatch_id(wt_dir)
                if not _archive_and_cleanup_scratch(
                    wt_root=wt_root,
                    wt_dir=wt_dir,
                    kind="issue" if entity == "issue" else "pr",
                    number=n,
                    dispatch_id=dispatch_id,
                    tick_log=tick_log,
                    stage=config.stage,
                    phase="harvest",
                    failure_reason="retaining scratch before cleanup",
                ):
                    reconcile_ok = False
                elif attempts is not None:
                    # Cleanup ends dispatch custody: clear the durable attempt
                    # counter so a stale count (e.g. from a landed-but-
                    # unverified transition that left custody) cannot carry
                    # into the item's next dispatch cycle and hit the cap early.
                    attempts.clear(n)

    return reconcile_ok


def harvest_reviewers(
    tick_log: TickLog | None = None,
    target: tuple[str, int] | None = None,
    *,
    wt_root: str | None = None,
    max_iterations: int = pipeline.MAX_ITERATIONS,
    approved_reviewers: Sequence[str] = (),
) -> bool:
    """Harvest finished reviewer engines.

    Calls ``reconcile_engine`` with the reviewer ``StageConfig``, then
    processes decisions that require stage-specific side effects: label
    transitions, kills, cleanups, and (for harvest actions) review posting.

    Args:
        tick_log: Tick log handle, or ``None``.
        target: Optional ``(type, number)`` to restrict to a single item.
        wt_root: Worktree root directory, or ``None`` to resolve
            :data:`WT_ROOT` at call time.
        max_iterations: Review/fix rounds before ``ai:max-iterations``. The
            tick passes its validated value; the default serves direct callers.
        approved_reviewers: Additional logins whose requests can supersede an approval.

    Returns:
        ``True`` if reconciliation succeeded (reconcile_ok), ``False`` if
        enumeration or convergence failed and DISPATCH should be skipped.
    """
    if wt_root is None:
        wt_root = WT_ROOT
    attempts = Attempts(wt_root, _REVIEWER_CONFIG.attempts_key_prefix)
    try:
        decisions, enum_ok = reconcile_engine(
            _REVIEWER_CONFIG, tick_log, target,
            wt_root=wt_root, attempts=attempts,
        )
    except subprocess.CalledProcessError:
        return False

    # Execute label transitions, kills, cleanups
    transition_ok = _execute_reconcile_actions(
        decisions, _REVIEWER_CONFIG, wt_root, tick_log, attempts,
    )

    # For harvest actions: post review comment, handle drift, count iterations.
    failed_ok = True
    for decision in decisions:
        action = str(decision.get("action", ""))
        if action == "harvest":
            _harvest_one_reviewer(
                decision, wt_root, tick_log, attempts,
                max_iterations=max_iterations, approved_reviewers=approved_reviewers,
            )
        elif action == "fail":
            n = decision.get("pr_number")
            if isinstance(n, int):
                failed_ok = _harvest_failed_reviewer(
                    n, wt_root, tick_log=tick_log, attempts=attempts,
                    expected_dispatch_id=str(decision.get("dispatch_id", "")),
                ) and failed_ok

    return enum_ok and transition_ok and failed_ok


def _harvest_failed_reviewer(
    number: int,
    wt_root: str,
    *,
    tick_log: TickLog | None = None,
    attempts: Attempts | None = None,
    expected_dispatch_id: str | None = None,
) -> bool:
    """Archive a wrapper-confirmed reviewer failure and escalate terminally."""
    wt_dir = os.path.join(wt_root, f"pr-{number}")
    dispatch_id = _read_dispatch_id(wt_dir)
    if expected_dispatch_id is not None and dispatch_id != expected_dispatch_id:
        return False
    archive_dir = _archive_harvest_evidence(
        wt_root=wt_root,
        wt_dir=wt_dir,
        kind="pr",
        number=number,
        dispatch_id=dispatch_id,
        tick_log=tick_log,
        stage=_REVIEWER_CONFIG.stage,
        required_files=("completion.json",),
    )
    if not archive_dir:
        if tick_log:
            tick_log.log(
                pr=number, phase="harvest", stage=_REVIEWER_CONFIG.stage,
                action="archive_failed",
                reason="retaining failed reviewer scratch and in-flight label",
                dispatch_id=dispatch_id,
            )
        return False

    review = _review_terminal_state(wt_dir, number, dispatch_id)
    if review.review_labels is None:
        # A transfer or a hold needs no edit. Keep the marker so ordinary
        # reconciliation can release custody on its next observation.
        _discard_prepared_archive(archive_dir)
        return review.state != _RELABEL_UNREADABLE
    target_label = review.discard_to or pipeline.LABEL_NEEDS_HUMAN
    if not _converge_pipeline_labels(
        "pr", number, target_label, review_labels=review.review_labels,
        tick_log=tick_log, phase="harvest", stage=_REVIEWER_CONFIG.stage,
    ):
        _discard_prepared_archive(archive_dir)
        if tick_log:
            tick_log.log(
                pr=number, phase="harvest", stage=_REVIEWER_CONFIG.stage,
                action="label_convergence_failed",
                reason="retaining failed reviewer scratch for retry",
                dispatch_id=dispatch_id,
            )
        return False

    # Terminal label landed: clear the counter before the archive move
    # deletes the marker (see _handle_transient_engine_result).
    if attempts is not None:
        attempts.clear(number)
    if not _finalize_harvest_archive(
        wt_dir,
        archive_dir,
        number=number,
        stage=_REVIEWER_CONFIG.stage,
        phase="harvest",
        dispatch_id=dispatch_id,
        tick_log=tick_log,
    ):
        if tick_log:
            tick_log.log(
                pr=number, phase="harvest", stage=_REVIEWER_CONFIG.stage,
                action="archive_failed",
                reason="terminal relabel landed; retaining failed reviewer scratch",
                dispatch_id=dispatch_id,
                details={"archive_dir": archive_dir},
            )
        return False
    _log_reviewer_skill_observation(
        tick_log=tick_log,
        number=number,
        wt_dir=os.path.join(archive_dir, "scratch"),
        dispatch_id=dispatch_id,
    )
    if tick_log:
        tick_log.log(
            pr=number, phase="harvest", stage=_REVIEWER_CONFIG.stage,
            action="discard" if review.discard_to else "escalate",
            reason="review inputs changed" if review.discard_to else "wrapper-confirmed reviewer failure",
            dispatch_id=dispatch_id,
            details={
                "archive_dir": archive_dir,
                "from_label": _REVIEWER_CONFIG.in_flight_label,
                "to_label": target_label,
                "failure_kind": "wrapper_failure_envelope",
            },
        )
    return True


def _read_dispatch_id(wt_dir: str) -> str:
    """Read a dispatch id for archive correlation, falling back safely."""
    try:
        marker = publication.read(Path(wt_dir, "dispatch.json"))
    except OSError:
        return "unknown"
    if isinstance(marker, dict):
        dispatch_id = marker.get("dispatch_id")
        if isinstance(dispatch_id, str) and dispatch_id:
            return dispatch_id
    return "unknown"


# Controller-owned record of a terminal transition. The controller writes
# it before the first post or label edit. The cap's
# comment states that `ai:needs-human-decision` supersedes whatever the run
# itself concluded; if the relabel then fails, the decision has to outlive the
# tick. Without it the next tick re-enters ordinary harvest logic and a
# recovered relabel lands the run's own (now superseded) label under the cap's
# comment — two contradictory terminal claims for one dispatch.
#
# It lives beside `.receipts` under WT_ROOT for the same reason: the item's
# scratch can contain tracked PR files and is therefore
# author-controlled, and a forged intent could pin an item at
# `ai:needs-human-decision`.
_TERMINAL_INTENT_DIR = ".terminal"


def _terminal_intent_path(wt_root: str, entity: str, number: int) -> str:
    """Return the controller-owned path recording a pending terminal transition.

    Args:
        wt_root: The worktree root (controller-owned state lives here).
        entity: ``"pr"`` or ``"issue"``.
        number: The PR or issue number.

    Returns:
        Absolute path to the terminal-intent file.
    """
    return os.path.join(
        wt_root, _TERMINAL_INTENT_DIR, f"{entity}-{number}.json",
    )


def _record_terminal_intent(
    wt_root: str, entity: str, number: int, dispatch_id: str, stage: str,
    *, kind: str = "cap", **extra: object,
) -> bool:
    """Record that a terminal transition was decided for this dispatch.

    Written before the transition it describes, so a failed or interrupted
    relabel or archive move leaves the decision recoverable. The write is a
    required gate: a caller that cannot durably record its decision must not
    start the transition, because a transition that proceeds without a record
    and then fails its archive move leaves the next tick with nothing to
    resume — it would re-enter ordinary harvest and republish the completed
    outcome as a held completion contradicting the already-posted escalation.

    Args:
        wt_root: The worktree root holding controller-owned state.
        entity: ``"pr"`` or ``"issue"``.
        number: The PR or issue number.
        dispatch_id: The dispatch whose harvest decided the transition.
        stage: The pipeline stage that decided it.
        kind: Which terminal transition was decided: ``"cap"`` (the attempt
            cap), ``"transient_exhausted"``, or ``"escalate"`` (a result-driven
            stage escalation).
        extra: Kind-specific payload the resume needs to reproduce the
            original action (comment body, failure class, labels).

    Returns:
        ``True`` when the decision was durably recorded; ``False`` when the
        record could not be written and the caller must not proceed.
    """
    record: dict[str, object] = {
        "dispatch_id": dispatch_id,
        "label": pipeline.LABEL_NEEDS_HUMAN,
        "stage": stage,
        "kind": kind,
        **extra,
    }
    # Writer and reader agree by construction: a record the resume would later
    # reject is not durable at all, and writing one would trade a gate the
    # caller handles now for a transition that can never be completed.
    if _parse_terminal_intent(record) is None:
        return False
    path = _terminal_intent_path(wt_root, entity, number)
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        tmp = f"{path}.tmp"
        with open(tmp, "w", opener=publication.regular_opener) as fh:
            json.dump(record, fh)
        os.replace(tmp, path)
    except OSError:
        return False
    return True


class TerminalIntent(NamedTuple):
    """A validated record of a terminal transition awaiting completion.

    Attributes:
        dispatch_id: The dispatch whose harvest decided the transition.
        stage: The deciding pipeline stage; always a known stage.
        kind: The decided transition; always in :data:`_TERMINAL_INTENT_KINDS`.
        target_label: The label the transition converges to; always in
            :data:`_TERMINAL_LABELS`.
        relabeled: Whether the converged relabel is recorded as landed.
        failures: The failure count the cap comment reports (``cap``).
        failure_class: The engine failure classification behind the retries
            (``transient_exhausted``).
        attempt: The attempt the exhaustion ends on (``transient_exhausted``).
        comment_body: Exact stage escalation or fixer cap comment to replay.
            Empty for silent stages and caps rendered from the count alone.
    """

    dispatch_id: str
    stage: str
    kind: str
    target_label: str
    relabeled: bool
    failures: int | None = None
    failure_class: str = ""
    attempt: int = 0
    comment_body: str = ""


# The closed set of terminal transitions an intent may record, and the only
# phase one may carry beyond "decided, relabel not yet landed".
_TERMINAL_INTENT_KINDS = frozenset({"cap", "transient_exhausted", "escalate"})
_TERMINAL_INTENT_RELABELED = "relabeled"

# The exact key set the previous writer produced. It recorded no kind, and the
# attempt cap was the only transition it wrote — so this shape is a cap intent
# with an underived count, not corruption. It is matched exactly rather than by
# an absent-field default: a kind-less record carrying anything else has no
# provenance, and defaulting it would be the guess this schema exists to refuse.
_LEGACY_TERMINAL_INTENT_KEYS = frozenset({"dispatch_id", "label", "stage"})


def _parse_terminal_intent(raw: object) -> TerminalIntent | None:
    """Validate a persisted terminal-intent record against its closed schema.

    The intent owns recovery for a transition whose comment may already
    be live on GitHub, and the resume reproduces that transition from it —
    including the label it converges to and the comment body whose hash keys
    the replay-suppressing receipt. Every field is therefore required, typed,
    and bounded to its closed set: a defaulted or coerced value would let a
    corrupted record drive a remote mutation nobody decided.

    The one exception is :data:`_LEGACY_TERMINAL_INTENT_KEYS`, the exact shape
    the previous writer produced. Rejecting it would retain custody forever on
    an item whose cap comment may already be live — no fresh harvest runs
    while an intent is pending, so nothing else could ever retire it.

    Args:
        raw: The parsed JSON value read from the intent path.

    Returns:
        The validated record, or ``None`` when any field is missing, mistyped,
        or outside its closed set.
    """
    if not isinstance(raw, dict):
        return None
    record = cast("dict[str, object]", raw)
    dispatch_id = record.get("dispatch_id")
    stage = record.get("stage")
    kind = record.get("kind")
    phase = record.get("phase", "")
    if not isinstance(dispatch_id, str) or not dispatch_id:
        return None
    if not isinstance(stage, str) or stage not in pipeline.STAGE_IN_FLIGHT_LABELS:
        return None
    # Every kind records the escalation terminal as its decided label; the
    # escalate kind additionally names the label it converges to.
    if record.get("label") != pipeline.LABEL_NEEDS_HUMAN:
        return None
    if phase not in ("", _TERMINAL_INTENT_RELABELED):
        return None
    relabeled = phase == _TERMINAL_INTENT_RELABELED
    if kind is None and frozenset(record) - {"phase"} == _LEGACY_TERMINAL_INTENT_KEYS:
        # Pre-upgrade cap intent. Its count is absent rather than lost: the
        # completion derives it from the attempt counter, which this
        # transition has not yet cleared. ``phase`` is excused from the key
        # match because *this* code adds it once the relabel lands — a record
        # rejected on the shape its own resume gave it would strand the item
        # one step after the acceptance saved it.
        return TerminalIntent(
            dispatch_id=dispatch_id,
            stage=stage,
            kind="cap",
            target_label=pipeline.LABEL_NEEDS_HUMAN,
            relabeled=relabeled,
        )
    if not isinstance(kind, str) or kind not in _TERMINAL_INTENT_KINDS:
        return None
    common = {
        "dispatch_id": dispatch_id,
        "stage": stage,
        "kind": kind,
        "relabeled": relabeled,
    }
    if kind == "cap":
        failures = record.get("failures")
        if not _is_positive_int(failures):
            return None
        comment_body = record.get("comment_body", "")
        if "comment_body" in record:
            if (stage != "fix" or not isinstance(comment_body, str)
                    or not comment_body.startswith(pipeline.ESCALATION_MARKER + "\n")):
                return None
            try:
                if not pipeline.review_reports.within_limit(comment_body):
                    return None
            except UnicodeError:
                return None
        return TerminalIntent(
            target_label=pipeline.LABEL_NEEDS_HUMAN,
            failures=cast("int", failures),
            comment_body=comment_body,
            **common,
        )
    if kind == "transient_exhausted":
        failure_class = record.get("failure_class")
        attempt = record.get("attempt")
        if not isinstance(failure_class, str) or not failure_class:
            return None
        if not _is_positive_int(attempt):
            return None
        return TerminalIntent(
            target_label=pipeline.LABEL_NEEDS_HUMAN,
            failure_class=failure_class,
            attempt=cast("int", attempt),
            **common,
        )
    harvest_label = record.get("harvest_label")
    comment_body = record.get("comment_body")
    if not isinstance(harvest_label, str) or harvest_label not in _TERMINAL_LABELS:
        return None
    if not isinstance(comment_body, str):
        return None
    return TerminalIntent(
        target_label=harvest_label, comment_body=comment_body, **common,
    )


def _is_positive_int(value: object) -> bool:
    """Return whether a persisted value is a genuine positive integer.

    ``bool`` is an ``int`` subclass, so a serialized ``true`` would otherwise
    pass as the count ``1``.
    """
    return isinstance(value, int) and not isinstance(value, bool) and value >= 1


def _read_terminal_intent_record(
    wt_root: str, entity: str, number: int,
) -> tuple[bool, object]:
    """Read the persisted terminal-intent JSON as one snapshot.

    One read: re-reading the same path for a second field can disagree with
    the first read, and a resume that fell back to a default on that
    disagreement would execute a transition nobody decided. The record is
    never retired here — the resume path decides retirement only once the
    transition it describes has completed or been proven stale.

    Args:
        wt_root: The worktree root holding controller-owned state.
        entity: ``"pr"`` or ``"issue"``.
        number: The PR or issue number.

    Returns:
        ``(False, None)`` when no intent is recorded, else ``(True, raw)`` with
        the parsed JSON value — ``None`` when the file exists but could not be
        read or decoded, which :func:`_parse_terminal_intent` rejects.
    """
    try:
        path = _terminal_intent_path(wt_root, entity, number)
        with open(path, encoding="utf-8", opener=publication.regular_opener) as fh:
            raw: object = json.load(fh)
    except FileNotFoundError:
        return False, None
    except (OSError, ValueError, RecursionError):
        return True, None
    return True, raw


def _terminal_intent_is_stale(raw: object, dispatch_id: str) -> bool:
    """Return whether a persisted intent provably names a different dispatch.

    Checked before the record is validated, and only against a provable marker
    id. An intent whose dispatch was superseded can never be resumed no matter
    how well formed it is, and one written before the current schema is
    exactly that case on an item that has since been re-dispatched — leaving it
    on disk would deadlock the item forever.

    Args:
        raw: The parsed JSON value read from the intent path.
        dispatch_id: The marker's dispatch id, or ``"unknown"`` when the marker
            could not be read.

    Returns:
        ``True`` only when both ids are known and they differ.
    """
    if dispatch_id == "unknown" or not isinstance(raw, dict):
        return False
    recorded = cast("dict[str, object]", raw).get("dispatch_id")
    return isinstance(recorded, str) and bool(recorded) and recorded != dispatch_id


def _verified_fixer_successor(wt_dir: str, number: int, dispatch_id: str) -> bool:
    """A changed writer-controlled ID alone cannot retire a pending decision."""
    try:
        marker = publication.read(Path(wt_dir, "dispatch.json"))
        if (not isinstance(marker, dict) or not pipeline.valid_marker(marker, expected_pr=number)
                or marker["dispatch_id"] != dispatch_id):
            return False
        if marker["stage"] != "fix":
            return marker["stage"] == "review"
        # A new fixer must have its own controller pin. This proves only
        # successor identity. Its harvest still checks publication authority.
        record = publication.read(publication.dispatch_path(os.path.dirname(wt_dir), marker))
        canonical = pipeline.review_reports.canonical
        return (isinstance(record, dict) and record.get("status") in ("pending", "prepared", "published")
                and canonical(record.get("dispatch")) == canonical(publication.binding(marker)))
    except (OSError, ValueError, RecursionError):
        return False


def _clear_terminal_intent(wt_root: str, entity: str, number: int) -> None:
    """Retire a terminal intent once its transition has landed.

    Args:
        wt_root: The worktree root holding controller-owned state.
        entity: ``"pr"`` or ``"issue"``.
        number: The PR or issue number.
    """
    try:
        os.unlink(_terminal_intent_path(wt_root, entity, number))
    except OSError:
        pass


def _update_terminal_intent(
    wt_root: str, entity: str, number: int, **fields: object,
) -> bool:
    """Merge fields into a recorded terminal intent, atomically.

    Read-modify-write against the same path the resume reads, so the merged
    record replaces the old one in a single ``os.replace``. Callers own what a
    failure means; nothing here decides that.

    Args:
        wt_root: The worktree root holding controller-owned state.
        entity: ``"pr"`` or ``"issue"``.
        number: The PR or issue number.
        **fields: Keys to set on the record.

    Returns:
        ``True`` when the merged record landed on disk.
    """
    path = _terminal_intent_path(wt_root, entity, number)
    try:
        _, intent = _read_terminal_intent_record(wt_root, entity, number)
        if not isinstance(intent, dict):
            return False
        record = cast("dict[str, object]", intent)
        record.update(fields)
        tmp = f"{path}.tmp"
        with open(tmp, "w", opener=publication.regular_opener) as fh:
            json.dump(record, fh)
        os.replace(tmp, path)
    except (OSError, ValueError):
        return False
    return True


def _mark_terminal_intent_relabeled(
    wt_root: str,
    entity: str,
    number: int,
    *,
    tick_log: TickLog | None = None,
    stage: str = "",
    dispatch_id: str = "",
) -> None:
    """Record that the terminal relabel landed, before the archive move starts.

    Written between the converged relabel and the final archive move, so a
    crash in that window resumes with the relabel known-landed: the resume
    then skips convergence — and with it any chance of re-applying the
    terminal label over a later human transition — and finishes local custody
    only.

    A failed write is not fatal, because it is an accelerator rather than the
    proof: :func:`_terminal_relabel_state` classifies the live label set on
    its own and refuses the mutation for anything that is not provably the
    transition's source. It is still logged — a persistent failure means every
    resume pays an extra point-read to reach the same conclusion.

    Args:
        wt_root: The worktree root holding controller-owned state.
        entity: ``"pr"`` or ``"issue"``.
        number: The PR or issue number.
        tick_log: Tick log handle, or ``None``.
        stage: Pipeline stage for the log entry.
        dispatch_id: Dispatch correlation id for the log entry.
    """
    if not _update_terminal_intent(
        wt_root, entity, number, phase=_TERMINAL_INTENT_RELABELED,
    ) and tick_log:
        tick_log.log(
            pr=number, phase="harvest", stage=stage,
            action="terminal_intent_phase_unrecorded",
            reason=(
                "relabel landed but the phase could not be recorded; "
                "the resume falls back to a live label read"
            ),
            dispatch_id=dispatch_id,
        )


class _ReviewSnapshot(NamedTuple):
    head: str
    base_ref: str
    labels: list[str]
    open_here: bool


def _review_snapshot(number: int) -> _ReviewSnapshot:
    item = gh_json("pr", "view", str(number), "--json",
                   "number,state,labels,baseRefName,headRefOid,isCrossRepository")
    labels = _pipeline_labels(item)
    if (labels is None or type(item.get("number")) is not int or item["number"] != number
            or item.get("state") not in ("OPEN", "CLOSED", "MERGED")
            or type(item.get("isCrossRepository")) is not bool
            or not isinstance(item.get("baseRefName"), str) or not item["baseRefName"]
            or not isinstance(item.get("headRefOid"), str)
            or not re.fullmatch("[a-f0-9]{40}", item["headRefOid"])):
        raise ValueError("unconfirmed review identity or labels")
    return _ReviewSnapshot(item["headRefOid"], item["baseRefName"], labels,
                           item["state"] == "OPEN" and not item["isCrossRepository"])


_REVIEW_DESTINATIONS = {
    pipeline.LABEL_READY_FOR_HUMAN, pipeline.LABEL_CHANGES_REQUESTED, pipeline.LABEL_MAX_ITERATIONS,
}


def _review_dispatch_tip(marker: dict) -> str | None:
    """Legacy dispatches used the diff base for both anchors."""
    tip = marker.get("base_tip_sha", marker.get("base_sha"))
    return tip if isinstance(tip, str) else None


def _review_edit_path(wt_root: str, number: int) -> Path:
    return Path(wt_root, ".tick-state", "review-labels", f"pr-{number}.json")


def _clear_review_edit(wt_root: str, number: int) -> None:
    try:
        _review_edit_path(wt_root, number).unlink(missing_ok=True)
    except OSError:
        pass  # The next dispatch has a different binding.


def _check_review_custody(
    live: _ReviewSnapshot, wt_root: str, number: int, marker: dict, pre_label: str,
    *, destination: str = "", editing: bool = False,
) -> bool:
    """Reject transfers and require proof of any other partial review edit.

    A source beside an unconfirmed destination is inconclusive. Keep the
    dispatch for retry even when a terminal intent has replaced the verdict.
    """
    # A failed pickup can leave the pre-label. A destination by itself
    # never gives a completed dispatch authority to take back the PR.
    source = {pipeline.LABEL_REVIEWING, pre_label}
    if (not live.open_here or pre_label not in pipeline.STAGE_PICKUP_LABELS["review"]
            or not source.intersection(live.labels) or pipeline.HOLD_LABELS.intersection(live.labels)):
        return False
    extras = set(live.labels) - source - {destination}
    if not extras <= _REVIEW_DESTINATIONS:
        return False
    path = _review_edit_path(wt_root, number)
    dispatch_id = marker.get("dispatch_id")
    tip = _review_dispatch_tip(marker)
    binding = dict(repo=TRUSTED_HEAD_REPO, pr=number, dispatch_id=dispatch_id,
                   head=marker.get("head_sha"), base_ref=marker.get("base_ref"),
                   base_tip=tip, pre_label=pre_label)
    if extras:
        record = publication.read(path)
        previous = record.get("destinations") if isinstance(record, dict) else None
        if (not isinstance(dispatch_id, str) or not dispatch_id or dispatch_id == "unknown"
                or not tip or not isinstance(previous, list)
                or not all(isinstance(s, str) for s in previous)
                or not extras <= set(previous) <= _REVIEW_DESTINATIONS
                or record != dict(binding, destinations=sorted(set(previous)))):
            raise ValueError("cannot confirm the previous review label edit")
    if editing and destination in _REVIEW_DESTINATIONS:
        # An interrupted replacement can leave both destinations visible.
        publication.write(path, dict(binding, destinations=sorted(extras | {destination})))
    return True


# How the remote label set relates to a terminal transition whose intent
# carries no phase record. Each decided state permits one action — converge,
# discard a stale review, release an in-flight label, or finish locally.
_RELABEL_PENDING = "pending"  # source still present, no hold: the relabel never ran
_RELABEL_LANDED = "landed"  # remote is exactly the decided target
_RELABEL_HELD = "held"  # source still present, but a hold owns the label
_RELABEL_AMBIGUOUS = "ambiguous"  # neither: a later actor owns the label
_RELABEL_UNREADABLE = "unreadable"  # label state could not be read at all
_RELABEL_DISCARD = "discard"  # the reviewer still owns a different PR revision


class TerminalRelabelState(NamedTuple):
    """How a pending terminal relabel stands against the live label set.

    Attributes:
        state: One of the ``_RELABEL_*`` classifications.
        hold_label: The exact workflow hold observed in the same read, set only
            for :data:`_RELABEL_HELD`. It comes from that read rather than a
            later one because it is what the release revalidates against, and a
            second read could name a different hold than the one classified.
        review_labels: Labels checked together with the PR identity for a review edit.
        discard_to: Original pickup label for a review of superseded inputs.
    """

    state: str
    hold_label: str = ""
    review_labels: list[str] | None = None
    discard_to: str = ""


def _review_terminal_state(wt_dir: str, number: int, dispatch_id: str) -> TerminalRelabelState:
    """Re-establish review authority from the dispatch even on intent recovery."""
    try:
        marker = publication.read(Path(wt_dir, "dispatch.json"))
        live = _review_snapshot(number)
        if not live.open_here:
            return TerminalRelabelState(_RELABEL_AMBIGUOUS)
        if set(live.labels) == {pipeline.LABEL_NEEDS_HUMAN}:
            return TerminalRelabelState(_RELABEL_LANDED)
        hold = _observed_hold_label(live.labels)
        if hold and pipeline.LABEL_REVIEWING in live.labels:
            return TerminalRelabelState(_RELABEL_HELD, hold)
        if (not isinstance(marker, dict) or marker.get("dispatch_id") != dispatch_id
                or marker.get("stage") != "review" or marker.get("pr_number") != number
                or marker.get("pre_label") not in pipeline.STAGE_PICKUP_LABELS["review"]
                or not isinstance(marker.get("head_sha"), str)
                or not re.fullmatch("[a-f0-9]{40}", marker["head_sha"])
                or not _valid_pr_base(marker.get("base_ref"))):
            return TerminalRelabelState(_RELABEL_UNREADABLE)
        pre = marker["pre_label"]
        if not _check_review_custody(live, os.path.dirname(wt_dir), number, marker, pre):
            return TerminalRelabelState(_RELABEL_AMBIGUOUS)
        if live.head != marker["head_sha"] or live.base_ref != marker["base_ref"]:
            if not _valid_pr_base(live.base_ref):
                return TerminalRelabelState(_RELABEL_UNREADABLE)
            return TerminalRelabelState(_RELABEL_DISCARD, review_labels=live.labels, discard_to=pre)
        return TerminalRelabelState(_RELABEL_PENDING, review_labels=live.labels)
    except (OSError, ValueError, subprocess.CalledProcessError):
        return TerminalRelabelState(_RELABEL_UNREADABLE)


def _review_recovery_state(
    wt_dir: str, number: int, dispatch_id: str, identity: str,
) -> TerminalRelabelState:
    """Recheck reviewer custody before a resultless escalation or revert."""
    review = _review_terminal_state(wt_dir, number, dispatch_id)
    if review.discard_to and identity != "dead":
        # A push does not release a possibly running process or launch lease.
        return TerminalRelabelState(_RELABEL_AMBIGUOUS)
    return review


def _terminal_relabel_state(
    entity: str, number: int, *, target_label: str, source_label: str,
) -> TerminalRelabelState:
    """Classify a pending terminal relabel against the live label set.

    The resume path uses this when the intent carries no phase record, which
    is exactly the crash window between the converged relabel and the phase
    write. Only three states are provable from one point-read, and each admits
    exactly one mutation:

    * the remote sits exactly at the decided target — the relabel landed, and
      converging again could only re-apply it;
    * the stage still owns the source. A fixer can own the pickup label
      before the in-flight relabel lands, including a partial handoff.
      Publication must still verify that ownership before any write;
    * the source is still present *beside a hold* — convergence refuses a hold
      by design (see :func:`_converge_pipeline_labels`), so this transition can
      never converge while it stands. Retrying it every tick would leave the
      in-flight label on the item forever, and no tick clears a markerless
      in-flight label, so the pipeline drops its own in-flight receipt
      instead and leaves the human's hold to own the item. That release costs
      and reclaims no admission slot — the cap counts markers — it stops the
      label set from claiming a pipeline custody that has already moved.

    Anything else is ambiguous: the item is at neither end of the transition,
    so some later actor moved it and automation must not convert that into a
    re-application of a superseded decision.

    Args:
        entity: ``"pr"`` or ``"issue"``.
        number: The PR or issue number.
        target_label: The decided terminal label.
        source_label: The stage's in-flight label, which the transition
            converges away from.

    Returns:
        The classification and, for :data:`_RELABEL_HELD`, the observed hold.
    """
    try:
        labels = _pipeline_labels(
            gh_json(entity, "view", str(number), "--json", "labels"),
        )
    except (subprocess.CalledProcessError, ValueError):
        return TerminalRelabelState(_RELABEL_UNREADABLE)
    if labels is None:
        return TerminalRelabelState(_RELABEL_UNREADABLE)
    expected = [target_label] if target_label else []
    if sorted(set(labels)) == expected:
        # Checked first, so a target that is itself a hold reads as this
        # transition's own landed relabel rather than as a held source.
        return TerminalRelabelState(_RELABEL_LANDED)
    # A fixer marker can reach harvest before the dispatch relabel lands.
    # Only the actual in-flight label can be released under a human hold.
    # Count a partial handoff as pending so the final authority check can
    # retain the decision without retiring it as a transfer.
    if source_label == pipeline.LABEL_FIXING and publication.fixer_custody(labels, allow_handoff=True):
        return TerminalRelabelState(_RELABEL_PENDING)
    if source_label and source_label in labels:
        hold_label = _observed_hold_label(labels)
        if hold_label:
            return TerminalRelabelState(_RELABEL_HELD, hold_label)
        return TerminalRelabelState(_RELABEL_PENDING)
    return TerminalRelabelState(_RELABEL_AMBIGUOUS)


def _land_terminal_transition(
    *,
    entity: str,
    number: int,
    wt_root: str,
    stage: str,
    dispatch_id: str,
    target_label: str,
    tick_log: TickLog | None,
    skip_relabel: bool,
    release_label: str,
    hold_label: str,
    verify_fixer: Callable[[], set[str] | None] | None = None,
) -> bool:
    """Apply the one remote label mutation a terminal transition is owed.

    Shared by all three terminal completions so the choice between converging,
    releasing, and doing nothing is made in one place: a transition that
    converged on one path and released on another would be two contracts
    wearing one name.

    Args:
        entity: ``"pr"`` or ``"issue"``.
        number: The PR or issue number.
        wt_root: The worktree root holding controller-owned state.
        stage: The pipeline stage that decided the transition.
        dispatch_id: The dispatch being completed.
        target_label: The terminal label the transition converges to.
        tick_log: Optional tick log.
        skip_relabel: True when the resume proved no mutation may run — the
            relabel already landed, or a later actor owns the label.
        release_label: The stage's in-flight label to release instead of
            converging, set only when a hold owns the item's label.
        hold_label: The hold that justifies that release; revalidated at
            mutation time by :func:`_release_in_flight_label`.
        verify_fixer: Return current authorized labels before applying a
            saved fixer response, or ``None`` to block the edit.

    Returns:
        ``True`` when the transition may proceed to its local custody move,
        ``False`` when the mutation failed and custody must be retained.
    """
    if skip_relabel:
        return True
    if release_label:
        # The hold is the workflow authority, so the only mutation left is
        # dropping the pipeline's own in-flight receipt. No phase is recorded:
        # the release removes the source label, so the next read classifies as
        # landed or ambiguous on its own and never re-attempts a mutation.
        if not _release_in_flight_label(
            entity, number, release_label,
            tick_log=tick_log, phase="harvest", stage=stage,
            required_hold_label=hold_label,
        ):
            return False
        # Same second gate the two cleanup releases carry, for the same
        # reason: the read-back proves the hold outlived the removal, not the
        # archive move the caller makes next — and that move destroys the
        # marker. A hold lifted in this window would leave the item with no
        # workflow label under a comment naming a terminal label it never
        # received. Restoring the in-flight label is also what lets the next
        # tick finish the job properly: with the hold gone the state reads as
        # pending again, and the transition converges as originally decided.
        return _hold_survived_custody_move(
            entity, number, hold_label,
            released_label=release_label,
            dispatch_id=dispatch_id, tick_log=tick_log, stage=stage,
        )
    checked = {}
    if stage == "review":
        review = _review_terminal_state(os.path.join(wt_root, f"pr-{number}"), number, dispatch_id)
        if review.state != _RELABEL_PENDING or review.review_labels is None:
            return False
        checked["review_labels"] = review.review_labels
    if not _converge_pipeline_labels(
        entity, number, target_label,
        tick_log=tick_log, phase="harvest", stage=stage, verify_fixer=verify_fixer,
        **checked,
    ):
        return False
    # The relabel landed: record it in the intent before the archive move, so
    # a crash in this window resumes with the relabel known-landed and never
    # re-converges (which could re-apply the terminal label over a later human
    # transition).
    _mark_terminal_intent_relabeled(
        wt_root, entity, number,
        tick_log=tick_log, stage=stage, dispatch_id=dispatch_id,
    )
    return True


def _resume_terminal_escalation(
    n: int,
    entity: str,
    wt_dir: str,
    attempts: Attempts | None,
    tick_log: TickLog | None,
    caller_stage: str,
) -> bool:
    """Complete a terminal transition this dispatch already decided.

    Called before any harvester computes a fresh decision — including the
    generic hold branch of :func:`_reconcile_one`. A pending intent records
    the outcome before publication. Recomputing it could contradict a
    comment that already landed or change a pending response. The recorded
    kind selects the attempt cap, transient exhaustion, or a result-driven
    stage escalation.

    Args:
        n: The PR or issue number.
        entity: ``"pr"`` or ``"issue"``.
        wt_dir: The item's worktree directory.
        attempts: Durable attempt counter, or ``None``.
        tick_log: Optional tick log.
        caller_stage: Stage currently reconciling this worktree.

    Returns:
        ``True`` when a pending intent was found and this tick belongs to it,
        or when a recorded intent could not be resolved — either way the caller
        must not run its ordinary harvest. ``False`` when there is nothing to
        resume.
    """
    if attempts is None:
        return False
    wt_root = os.path.dirname(wt_dir)
    present, raw = _read_terminal_intent_record(wt_root, entity, n)
    if not present:
        return False
    dispatch_id = _read_dispatch_id(wt_dir)
    if _terminal_intent_is_stale(raw, dispatch_id):
        prior = _parse_terminal_intent(raw)
        if (prior and prior.stage == "fix" and prior.kind in ("cap", "escalate")
                and not prior.relabeled and not _verified_fixer_successor(wt_dir, n, dispatch_id)):
            if tick_log:
                tick_log.log(
                    pr=n, phase="harvest", stage="fix", action="terminal_intent_unresolved",
                    reason="Cannot verify a successor to the pending fixer decision.",
                    dispatch_id=prior.dispatch_id,
                )
            return True
        # A different dispatch: the item was re-dispatched after this
        # transition was decided, so the record can never be resumed.
        _clear_terminal_intent(wt_root, entity, n)
        return False
    intent = _parse_terminal_intent(raw)
    if intent is None:
        # Unreadable or malformed controller state. The transition it records
        # may already have published a comment, so ordinary harvest must not run —
        # but nothing here proves *which* transition, so nothing is executed
        # and nothing is retired. The record stays for operator inspection.
        if tick_log:
            tick_log.log(
                pr=n, phase="harvest", stage="",
                action="terminal_intent_unresolved",
                reason=(
                    "terminal intent unreadable or malformed; "
                    "retaining custody for inspection"
                ),
                dispatch_id=dispatch_id,
            )
        return True
    if dispatch_id == "unknown":
        # The marker could not be read, so this intent can be proven neither
        # to belong to the live dispatch nor to be stale. Retiring it on an
        # unprovable read would destroy the recovery owner for a published
        # transition; retain it and re-decide once the marker reads again.
        if tick_log:
            tick_log.log(
                pr=n, phase="harvest", stage=intent.stage,
                action="terminal_intent_unresolved",
                reason=(
                    "dispatch identity unprovable; "
                    "retaining the terminal intent"
                ),
                dispatch_id=intent.dispatch_id,
                details={"kind": intent.kind},
            )
        return True
    # Both PR stages enumerate the same worktrees. Leave a pending review
    # for reviewer reconciliation instead of retrying it in this tick's fixer pass.
    if caller_stage == "fix" and intent.stage == "review":
        return True
    if intent.kind == "cap" and intent.failures is None:
        # First sight of a pre-upgrade record: rewrite it in the current
        # schema before anything else runs. The count has to be pinned here
        # because the completion derives it from a counter it clears before
        # the archive move — a re-entry after a failed move would otherwise
        # derive a different number and publish a second cap comment stating a
        # failure count that never happened. Writing `kind` with it is what
        # ends the record's legacy status; a failed write simply leaves the
        # record as it was, and the next tick tries again.
        #
        # The pin is best-effort against one window it cannot see through: the
        # pre-upgrade writer cleared the counter two statements before it
        # cleared the intent, so a record left behind from inside that window
        # reads 0 here and pins 1. The legacy shape stores no count, so the
        # original is unrecoverable and 1 is the only value available. What the
        # pin does guarantee is that the number stops moving — every later
        # re-entry publishes the same one instead of a different one per tick.
        pinned = attempts.read(n) + 1
        if _update_terminal_intent(
            wt_root, entity, n, kind="cap", failures=pinned,
        ):
            intent = intent._replace(failures=pinned)
    stage = intent.stage
    source_label = pipeline.STAGE_IN_FLIGHT_LABELS[stage]
    # The relabel is only re-attempted from a state that proves it never ran.
    # The intent's phase record is the cheap proof it already landed; without
    # one, the live label set is classified, and anything that is neither the
    # source nor the target belongs to a later actor.
    if intent.relabeled:
        relabel = TerminalRelabelState(_RELABEL_LANDED)
    elif stage == "review":
        relabel = _review_terminal_state(wt_dir, n, dispatch_id)
        if relabel.state == _RELABEL_DISCARD:
            # Only the pickup label may be restored for the new inputs.
            if not _converge_pipeline_labels(
                entity, n, relabel.discard_to, tick_log=tick_log, phase="harvest",
                stage=stage, review_labels=relabel.review_labels,
            ):
                return True
            _mark_terminal_intent_relabeled(
                wt_root, entity, n, tick_log=tick_log, stage=stage, dispatch_id=dispatch_id,
            )
            relabel = TerminalRelabelState(_RELABEL_LANDED)
    else:
        relabel = _terminal_relabel_state(
            entity, n,
            target_label=intent.target_label,
            source_label=source_label,
        )
    relabel_state = relabel.state
    if relabel_state == _RELABEL_UNREADABLE:
        # No proof either way. Retain the intent and every source of custody;
        # returning True keeps ordinary harvest from computing a decision that
        # would contradict the saved one.
        if tick_log:
            tick_log.log(
                pr=n, phase="harvest", stage=stage,
                action="terminal_intent_unresolved",
                reason="cannot confirm terminal transition inputs; retaining the terminal intent",
                dispatch_id=dispatch_id,
                details={
                    "kind": intent.kind, "target_label": intent.target_label,
                },
            )
        return True
    if relabel_state == _RELABEL_AMBIGUOUS and tick_log:
        tick_log.log(
            pr=n, phase="harvest", stage=stage,
            action="terminal_relabel_ambiguous",
            reason=(
                "remote is at neither the transition's source nor its target; "
                "finishing local custody without touching the labels"
            ),
            dispatch_id=dispatch_id,
            details={"kind": intent.kind, "target_label": intent.target_label},
        )
    if relabel_state == _RELABEL_HELD and tick_log:
        tick_log.log(
            pr=n, phase="harvest", stage=stage,
            action="terminal_relabel_held",
            reason=(
                "a workflow hold owns the label this transition wanted; "
                "releasing only the pipeline's own in-flight label"
            ),
            dispatch_id=dispatch_id,
            details={
                "kind": intent.kind,
                "target_label": intent.target_label,
                "release_label": source_label,
                "hold_label": relabel.hold_label,
            },
        )
    # Both LANDED and AMBIGUOUS forbid the mutation: the first because it
    # already happened, the second because someone else now owns the label.
    # HELD permits one — the release, which the completions apply in place of
    # the converge the hold makes impossible.
    skip_relabel = relabel_state in (_RELABEL_LANDED, _RELABEL_AMBIGUOUS)
    release_label = source_label if relabel_state == _RELABEL_HELD else ""
    hold_label = relabel.hold_label
    if intent.kind == "transient_exhausted":
        _complete_transient_exhaustion(
            n=n,
            entity=entity,
            wt_dir=wt_dir,
            wt_root=wt_root,
            dispatch_id=dispatch_id,
            stage=stage,
            failure_class=intent.failure_class,
            attempt=intent.attempt,
            attempts=attempts,
            tick_log=tick_log,
            skip_relabel=skip_relabel,
            release_label=release_label,
            hold_label=hold_label,
        )
    elif intent.kind == "escalate":
        _complete_escalate_transition(
            n=n,
            entity=entity,
            wt_dir=wt_dir,
            wt_root=wt_root,
            dispatch_id=dispatch_id,
            stage=stage,
            harvest_label=intent.target_label,
            comment_body=intent.comment_body,
            attempts=attempts,
            tick_log=tick_log,
            skip_relabel=skip_relabel,
            release_label=release_label,
            hold_label=hold_label,
        )
    else:
        _complete_terminal_escalation(
            n=n,
            entity=entity,
            wt_dir=wt_dir,
            wt_root=wt_root,
            dispatch_id=dispatch_id,
            stage=stage,
            attempts=attempts,
            tick_log=tick_log,
            failures=intent.failures,
            comment_body=intent.comment_body,
            skip_relabel=skip_relabel,
            release_label=release_label,
            hold_label=hold_label,
        )
    return True


def _verified_fixer_terminal_labels(
    wt_dir: str, archive_dir: str, n: int, dispatch_id: str, tick_log: TickLog | None,
) -> set[str] | None:
    """Verify the archived decision and return its current authorized labels."""
    try:
        root = os.path.dirname(wt_dir)
        marker_path = Path(wt_dir, "dispatch.json")
        marker = publication.read(marker_path)
        archived = publication.read(Path(archive_dir, "dispatch.json"))
        manifest = publication.read(Path(archive_dir, "fix-manifest.json"))
        canonical = pipeline.review_reports.canonical
        if (not isinstance(marker, dict) or not pipeline.valid_marker(marker, expected_pr=n, expected_stage="fix")
                or marker["dispatch_id"] != dispatch_id
                or canonical(archived) != canonical(marker)
                or not isinstance(manifest, dict) or manifest.get("dispatch_id") != dispatch_id
                or not isinstance(manifest.get("published_head"), str)
                or not re.fullmatch("[a-f0-9]{40}", manifest["published_head"])):
            raise publication.Refused("Cannot bind the saved fixer decision to the current dispatch.")
        head = manifest["published_head"]
        legacy = "authority_sha256" not in manifest
        digest = publication.fixer_authority_digest(root, marker, head)
        if not legacy and manifest["authority_sha256"] != digest:
            raise publication.Refused("The fixer's publication record or ownership changed.")
        try:
            publisher = writer_publication(root, wt_dir, marker)
        except publication.UnboundReceipt as refusal:
            # Use the same PR read that confirmed the Git ref and ownership.
            if legacy or refusal.head != head:
                raise
            labels = refusal.labels
        else:
            labels = publisher.check_fixer_terminal(head, legacy=legacy)
        if not publication.fixer_custody(labels, allow_handoff=False):
            raise publication.Refused("A competing claim blocks the saved fixer escalation.")
        # A Git or GitHub read can outlive local dispatch authority.
        if (canonical(publication.read(marker_path)) != canonical(marker)
                or publication.fixer_authority_digest(root, marker, head) != digest):
            raise publication.Refused("The fixer's publication authority changed during verification.")
        return labels
    except (OSError, ValueError, RecursionError, subprocess.CalledProcessError) as exc:
        if tick_log:
            tick_log.log(
                pr=n, phase="harvest", stage="fix", action="terminal_intent_unresolved",
                reason=str(exc) if isinstance(exc, publication.Refused)
                else "Cannot verify the fixer's saved publication authority.",
                dispatch_id=dispatch_id,
            )
        return None


def _terminal_response_archive(
    *, n: int, entity: str, wt_dir: str, wt_root: str, dispatch_id: str,
    stage: str, tick_log: TickLog | None, pending: bool,
) -> str:
    """Require the original prepared evidence for a pending fixer write."""
    if stage == "fix" and pending:
        # The controller saved this archive before the intent. Rebuilding
        # it from current scratch could authorize a different decision.
        archive_dir = _harvest_evidence_path(wt_root, entity, n, dispatch_id)
        if not os.path.isfile(os.path.join(archive_dir, _ARCHIVE_PREPARED_MARKER)):
            archive_dir = ""
    else:
        archive_dir = _archive_harvest_evidence(
            wt_root=wt_root, wt_dir=wt_dir, kind=entity, number=n,
            dispatch_id=dispatch_id, tick_log=tick_log, stage=stage,
            required_files=(_stage_result_file(stage),), reuse_existing=True,
        )
    if not archive_dir and tick_log:
        tick_log.log(
            pr=n, phase="harvest", stage=stage, action="archive_failed",
            reason="retaining scratch and in-flight label", dispatch_id=dispatch_id,
        )
    return archive_dir


def _publish_terminal_response(
    *, n: int, entity: str, wt_dir: str, wt_root: str, archive_dir: str, dispatch_id: str,
    stage: str, comment_body: str, target_label: str, attempts: Attempts | None,
    tick_log: TickLog | None, cap: bool, skip_relabel: bool, release_label: str, hold_label: str,
) -> bool:
    """Post the saved response and land its independently authorized label."""
    def verify_fixer() -> set[str] | None:
        return _verified_fixer_terminal_labels(wt_dir, archive_dir, n, dispatch_id, tick_log)

    def post() -> bool:
        args = dict(entity=entity, number=n, wt_root=wt_root, dispatch_id=dispatch_id,
                    comment_body=comment_body, target_label=target_label)
        if cap:
            return _post_harvest_comment(kind=_CAP_COMMENT_KIND, **args)
        return _post_harvest_comment(kind=_FIX_COMMENT_KIND, **args)

    if stage in ("review", "fix") and (skip_relabel or release_label):
        # A completed handoff or a hold permits only local cleanup
        # or the separately guarded release of the in-flight label.
        comment_body = ""
    elif stage == "fix" and verify_fixer() is None:
        return False

    # The last attempt is best effort. A failed post alone must not
    # prevent the human-decision label when authority remains current.
    if comment_body and not post():
        posted = False
        if not cap:
            if stage != "fix":
                _bound_failed_harvest(
                    n, entity, _STAGE_IN_FLIGHT_LABELS.get(stage, ""), wt_dir,
                    attempts, tick_log, stage,
                )
                return False
            # A failed post can race a transfer. Verify authority before
            # spending a retry or making the final post with the same receipt.
            if attempts is None or verify_fixer() is None:
                return False
            if attempts.read(n) < pipeline.MAX_DISPATCH_ATTEMPTS:
                attempts.incr(n)
                return False
            posted = post()
        if not posted and tick_log:
            tick_log.log(
                pr=n, phase="harvest", stage=stage, action="escalation_comment_failed",
                reason="escalating to the terminal label without an explanation",
                dispatch_id=dispatch_id,
            )
    # A successful post, a matching receipt and a failed final post all
    # leave a separate pending label mutation.
    return _land_terminal_transition(
        entity=entity, number=n, wt_root=wt_root, stage=stage,
        dispatch_id=dispatch_id, target_label=target_label, tick_log=tick_log,
        skip_relabel=skip_relabel, release_label=release_label, hold_label=hold_label,
        verify_fixer=verify_fixer if stage == "fix" else None,
    )


def _complete_terminal_escalation(
    *,
    n: int,
    entity: str,
    wt_dir: str,
    wt_root: str,
    dispatch_id: str,
    stage: str,
    attempts: Attempts,
    tick_log: TickLog | None,
    failures: int | None = None,
    comment_body: str = "",
    skip_relabel: bool = False,
    release_label: str = "",
    hold_label: str = "",
) -> None:
    """Archive, publish, and land the cap's terminal transition.

    Every step is idempotent, so a tick that fails partway can be re-entered by
    :func:`_resume_terminal_escalation` until the archive move lands: the
    original fixer archive remains authoritative, a comment receipt
    suppresses a duplicate post, and the relabel converges to the same target.

    Args:
        n: The PR or issue number.
        entity: ``"pr"`` or ``"issue"``.
        wt_dir: The item's worktree directory.
        wt_root: The worktree root holding controller-owned state.
        dispatch_id: The dispatch being escalated.
        stage: The pipeline stage that tripped the cap.
        attempts: Durable attempt counter.
        tick_log: Optional tick log.
        failures: The failure count the cap comment reports. ``None`` reads
            the counter as ``attempts.read(n) + 1``; the resume path passes
            the recorded count so the republished comment body — and therefore
            the receipt's decision key — matches the original.
        comment_body: Exact fixer escalation saved before the first post.
        skip_relabel: True when the resume path has proven the terminal
            relabel must not be attempted — it already landed (intent phase or
            remote point-read), or a later actor owns the label. The
            transition then finishes local custody without converging.
        release_label: The stage's in-flight label to release in place of the
            converge, set by the resume when a hold owns the item's label.
        hold_label: The hold justifying that release.
    """
    archive_dir = _terminal_response_archive(
        n=n, entity=entity, wt_dir=wt_dir, wt_root=wt_root,
        dispatch_id=dispatch_id, stage=stage, tick_log=tick_log,
        pending=not skip_relabel and not release_label,
    )
    if not archive_dir:
        return
    if failures is None:
        # The counter is read before it is incremented, so the harvest that
        # trips the cap is itself an uncounted failure.
        failures = attempts.read(n) + 1
    local_only = stage == "review" and (skip_relabel or bool(release_label))
    if (stage == "review" and not local_only
            and _review_terminal_state(wt_dir, n, dispatch_id).state != _RELABEL_PENDING):
        return
    if not _publish_terminal_response(
        n=n, entity=entity, wt_dir=wt_dir, wt_root=wt_root, archive_dir=archive_dir,
        dispatch_id=dispatch_id, stage=stage, attempts=attempts, tick_log=tick_log,
        cap=True, skip_relabel=skip_relabel, release_label=release_label, hold_label=hold_label,
        comment_body=comment_body or pipeline.render_cap_escalation_comment(
            stage=stage, failures=failures,
        ),
        target_label=pipeline.LABEL_NEEDS_HUMAN,
    ):
        # The cap can inherit an archive referenced by an earlier report,
        # including an unreceipted post. Retain it with the intent until the
        # relabel or hold release recovers; retries reuse this same directory.
        return
    # Terminal label landed: clear the counter before the archive move
    # deletes the marker (see _handle_transient_engine_result).
    attempts.clear(n)
    if not _finalize_terminal_archive(
        wt_dir=wt_dir,
        archive_dir=archive_dir,
        number=n,
        stage=stage,
        dispatch_id=dispatch_id,
        reason="retaining scratch after attempt-cap escalation",
        tick_log=tick_log,
    ):
        # The recorded intent and the comment receipt stay on disk: a failed
        # move resumes this same escalation next tick, and the receipt keeps
        # the retry from republishing the explanation. Clearing them here
        # would let the next tick's generic hold branch republish the
        # completed outcome as a held result under the pipeline's own terminal
        # label, contradicting the saved decision.
        return
    _discard_comment_receipts(wt_root, entity, n)
    _clear_terminal_intent(wt_root, entity, n)
    cleanup_scratch(wt_dir)


def _complete_transient_exhaustion(
    *,
    n: int,
    entity: str,
    wt_dir: str,
    wt_root: str,
    dispatch_id: str,
    stage: str,
    failure_class: str,
    attempt: int | None,
    attempts: Attempts | None,
    tick_log: TickLog | None,
    skip_relabel: bool = False,
    release_label: str = "",
    hold_label: str = "",
) -> bool:
    """Complete the transient-exhaustion terminal transition for one dispatch.

    Reached by the exhaustion branch of :func:`_handle_transient_engine_result`
    and re-entered by :func:`_resume_terminal_escalation` after a failed
    archive move. Every step is idempotent: the archive is re-prepared, the
    comment is suppressed by its receipt, and the relabel converges to the
    same target.

    Args:
        n: The PR or issue number.
        entity: ``"pr"`` or ``"issue"``.
        wt_dir: The item's worktree directory.
        wt_root: The worktree root holding controller-owned state.
        dispatch_id: The dispatch being escalated.
        stage: The pipeline stage that tripped the exhaustion.
        failure_class: The engine failure classification behind the retries.
        attempt: The attempt number the exhaustion ends on, or ``None`` when
            the recorded intent predates the payload.
        attempts: Durable attempt counter, or ``None``.
        tick_log: Optional tick log.
        skip_relabel: True when the resume path has proven the terminal
            relabel must not be attempted — it already landed (intent phase or
            remote point-read), or a later actor owns the label. The
            transition then finishes local custody without converging.
        release_label: The stage's in-flight label to release in place of the
            converge, set by the resume when a hold owns the item's label.
        hold_label: The hold justifying that release.

    Returns:
        ``True`` once the comment, relabel, and final archive move all land;
        ``False`` with the recorded intent still pending and custody retained.
    """
    archive_dir = _archive_harvest_evidence(
        wt_root=wt_root,
        wt_dir=wt_dir,
        kind=entity,
        number=n,
        dispatch_id=dispatch_id,
        tick_log=tick_log,
        stage=stage,
        required_files=(_stage_result_file(stage),),
        reuse_existing=True,
    )
    if not archive_dir:
        if tick_log:
            tick_log.log(
                pr=n, phase="harvest", stage=stage,
                action="archive_failed",
                reason="retaining scratch and in-flight label",
                dispatch_id=dispatch_id,
            )
        return False
    if not _post_harvest_comment(
        entity=entity,
        number=n,
        wt_root=wt_root,
        dispatch_id=dispatch_id,
        comment_body=pipeline.render_transient_escalation_comment(
            stage=stage,
            outcome=pipeline.OUTCOME_TRANSIENT_EXHAUSTED,
            failure_class=failure_class,
            attempts=attempt,
            evidence_archived=True,
        ),
        kind=_ESCALATION_COMMENT_KIND,
        target_label=pipeline.LABEL_NEEDS_HUMAN,
    ):
        _discard_prepared_archive(archive_dir)
        _bound_failed_harvest(
            n, entity, _STAGE_IN_FLIGHT_LABELS.get(stage, ""), wt_dir,
            attempts, tick_log, stage,
        )
        return False
    if not _land_terminal_transition(
        entity=entity,
        number=n,
        wt_root=wt_root,
        stage=stage,
        dispatch_id=dispatch_id,
        target_label=pipeline.LABEL_NEEDS_HUMAN,
        tick_log=tick_log,
        skip_relabel=skip_relabel,
        release_label=release_label,
        hold_label=hold_label,
    ):
        _discard_prepared_archive(archive_dir)
        return False
    # Terminal label landed: clear the counter before the archive move
    # deletes the marker (see _handle_transient_engine_result).
    if attempts is not None:
        attempts.clear(n)
    if not _finalize_terminal_archive(
        wt_dir=wt_dir,
        archive_dir=archive_dir,
        number=n,
        stage=stage,
        dispatch_id=dispatch_id,
        reason="retaining scratch after transient exhaustion escalation",
        tick_log=tick_log,
    ):
        # The recorded intent and the comment receipt stay on disk: a failed
        # move resumes this same exhaustion next tick, and the receipt keeps
        # the retry from republishing the explanation.
        return False
    _discard_comment_receipts(wt_root, entity, n)
    _clear_terminal_intent(wt_root, entity, n)
    if tick_log:
        tick_log.log(
            pr=n, phase="harvest", stage=stage,
            action="transient_exhausted",
            reason=failure_class,
            dispatch_id=dispatch_id,
            details={
                "attempt": attempt,
                "failure_class": failure_class,
            },
        )
    return True


def _complete_escalate_transition(
    *,
    n: int,
    entity: str,
    wt_dir: str,
    wt_root: str,
    dispatch_id: str,
    stage: str,
    harvest_label: str,
    comment_body: str,
    attempts: Attempts | None,
    tick_log: TickLog | None,
    skip_relabel: bool = False,
    release_label: str = "",
    hold_label: str = "",
    review_history: list[object] | None = None,
) -> bool:
    """Complete a result-driven stage escalation for one dispatch.

    Shared by the implementer, fixer, and reviewer escalate branches, and
    re-entered by :func:`_resume_terminal_escalation` after interruption.
    A pending fixer write requires the original archive. A matching receipt
    suppresses a duplicate post. The relabel converges to the same target.

    Args:
        n: The PR or issue number.
        entity: ``"pr"`` or ``"issue"``.
        wt_dir: The item's worktree directory.
        wt_root: The worktree root holding controller-owned state.
        dispatch_id: The dispatch being escalated.
        stage: The pipeline stage.
        harvest_label: The terminal label the harvest decided.
        comment_body: The rendered stage comment; empty for silent stages.
        attempts: Durable attempt counter, or ``None``.
        tick_log: Optional tick log.
        skip_relabel: True when the resume path has proven the terminal
            relabel must not be attempted — it already landed (intent phase or
            remote point-read), or a later actor owns the label. The
            transition then finishes local custody without converging.
        release_label: The stage's in-flight label to release in place of the
            converge, set by the resume when a hold owns the item's label.
        hold_label: The hold justifying that release.
        review_history: Authenticated history from review harvest. Recovery reads it again.

    Returns:
        ``True`` once the archive, (optional) comment, relabel, and final move
        all land; ``False`` with the recorded intent still pending and custody
        retained.
    """
    archive_dir = _terminal_response_archive(
        n=n, entity=entity, wt_dir=wt_dir, wt_root=wt_root,
        dispatch_id=dispatch_id, stage=stage, tick_log=tick_log,
        pending=not skip_relabel and not release_label,
    )
    if not archive_dir:
        return False
    publish = bool(comment_body)
    if stage == "review" and publish:
        # A landed transition or a later owner leaves only local cleanup
        # (or release of our in-flight label beside a hold).
        receipt = _comment_receipt_path(wt_root, entity, n, _FIX_COMMENT_KIND)
        publish = not (skip_relabel or release_label or _comment_already_posted(
            receipt, dispatch_id, _decision_key(harvest_label, comment_body),
        ))
        if publish:
            # A lost reply leaves no receipt. The report identity or archive
            # path in the exact notice binds this proof to the dispatch.
            if review_history is None:
                review_history = _read_comment_history(n, phase="harvest", stage=stage, tick_log=tick_log)
            if review_history is None:
                return False
            history = pipeline.trusted_marker_comments(
                review_history, pipeline.ESCALATION_MARKER, trusted_author=TRUSTED_REVIEW_AUTHOR,
            )
            expected = comment_body.replace("\r\n", "\n").strip()
            publish = not any(c["body"].replace("\r\n", "\n").strip() == expected for c in history)
            if publish and _review_terminal_state(wt_dir, n, dispatch_id).state != _RELABEL_PENDING:
                return False
    if not _publish_terminal_response(
        n=n, entity=entity, wt_dir=wt_dir, wt_root=wt_root, archive_dir=archive_dir,
        dispatch_id=dispatch_id, stage=stage, attempts=attempts, tick_log=tick_log,
        cap=False, skip_relabel=skip_relabel, release_label=release_label, hold_label=hold_label,
        comment_body=comment_body if publish else "", target_label=harvest_label,
    ):
        # A published report can point at this archive. Keep that path readable
        # while retrying the relabel or hold release. Silent escalations
        # publish no path.
        if not comment_body and stage != "fix":
            _discard_prepared_archive(archive_dir)
        return False
    # Terminal label landed: clear the counter before the archive move
    # deletes the marker (see _handle_transient_engine_result).
    if attempts is not None:
        attempts.clear(n)
    if not _finalize_terminal_archive(
        wt_dir=wt_dir,
        archive_dir=archive_dir,
        number=n,
        stage=stage,
        dispatch_id=dispatch_id,
        reason="retaining scratch after stage escalation",
        tick_log=tick_log,
    ):
        # The recorded intent and any comment receipt stay on disk:
        # a failed move resumes this same escalation next tick instead of
        # letting the generic hold branch republish the completed outcome as a
        # held result under the pipeline's own terminal label.
        return False
    if comment_body:
        _discard_comment_receipts(wt_root, entity, n)
    _clear_terminal_intent(wt_root, entity, n)
    cleanup_scratch(wt_dir)
    return True


def _bound_failed_harvest(
    n: int,
    entity: str,
    in_flight_label: str,
    wt_dir: str,
    attempts: Attempts | None,
    tick_log: TickLog | None = None,
    stage: str = "",
    *,
    fixer_cap: Callable[[int], str | None] | None = None,
) -> None:
    """Bound retries of a failing harvest side effect.

    A permanently failing side effect (``gh pr create`` against a branch
    that already has an open PR, a review comment exceeding GitHub's size
    limit) would otherwise retry every tick forever while the item's retained
    marker pins an admission slot — three such items halt all dispatch. The
    item's in-flight label is retained alongside it and costs nothing; the
    marker is what spends. Below the cap, bump the durable attempt counter
    and retain the marker for retry; at the cap, escalate to
    ``ai:needs-human-decision`` and clean up. When the escalation relabel
    itself fails, everything is retained and the next tick retries the
    escalation.

    Args:
        n: The PR or issue number.
        entity: ``"pr"`` or ``"issue"``.
        in_flight_label: The stage's in-flight label, removed on escalation.
        wt_dir: The item's worktree directory.
        attempts: Durable attempt counter, or ``None`` to skip bounding.
        fixer_cap: Render and archive the withheld response at the cap.
            A failed archive retains custody for retry.
    """
    if attempts is None:
        return
    if attempts.read(n) >= pipeline.MAX_DISPATCH_ATTEMPTS:
        dispatch_id = _read_dispatch_id(wt_dir)
        wt_root = os.path.dirname(wt_dir)
        failures = attempts.read(n) + 1
        comment_body = fixer_cap(failures) if fixer_cap else ""
        if comment_body is None:
            return
        # Record the decision before anything remote is attempted, so a failed
        # or interrupted relabel is resumed next tick rather than re-decided.
        # The failure count is captured with it: the resume republishes the
        # exact comment body, and the counter will have been cleared by then,
        # so a recomputed count would change the receipt's decision key and
        # defeat the suppression. The record is a required gate: without it a
        # failed archive move would resume as a held-completion replay.
        if not _record_terminal_intent(
            wt_root, entity, n, dispatch_id, stage,
            kind="cap",
            failures=failures,
            **({"comment_body": comment_body} if comment_body else {}),
        ):
            if tick_log:
                tick_log.log(
                    pr=n, phase="harvest", stage=stage,
                    action="terminal_intent_failed",
                    reason=(
                        "cap decision not durably recorded; "
                        "transition not started"
                    ),
                    dispatch_id=dispatch_id,
                )
            return
        _complete_terminal_escalation(
            n=n,
            entity=entity,
            wt_dir=wt_dir,
            wt_root=wt_root,
            dispatch_id=dispatch_id,
            stage=stage,
            attempts=attempts,
            tick_log=tick_log,
            failures=failures,
            comment_body=comment_body,
        )
    else:
        attempts.incr(n)


def _post_review_comment(number: int, body: str) -> None:
    """Post a report or limit notice whose replay proof is the PR conversation."""
    with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8") as comment:
        comment.write(body)
        comment.flush()
        gh("pr", "comment", str(number), "--body-file", comment.name)


def _publish_iteration_limit(
    number: int, comments: list[object], *, stage: str, source: str, rounds: int, limit: int,
) -> None:
    """Require the notice before relabeling. Replay uses the authenticated PR history."""
    body = pipeline.render_iteration_limit_notice(
        stage=stage, source=source, rounds=rounds, limit=limit,
    )
    notices = pipeline.trusted_marker_comments(
        comments, pipeline.ITERATION_LIMIT_MARKER, trusted_author=TRUSTED_REVIEW_AUTHOR,
    )
    if any(entry["body"].replace("\r\n", "\n") == body for entry in notices):
        return
    _post_review_comment(number, body)


def _merge_paths(cwd: str, base: str, head: str, *, squash: bool = False) -> list[str]:
    """Git returns 1 *and* a tree followed by paths for a conflicted merge."""
    if not all(re.fullmatch("[a-f0-9]{40}", oid) for oid in (base, head)):
        raise ValueError("invalid merge input")
    if squash:
        # Git uses the revision spelling in displaced file names. The
        # squash used HEAD on the left. Prove it denotes the pinned commit
        # before spelling it the same way in the independent check.
        symbolic = subprocess.run(["git", "-C", cwd, "symbolic-ref", "-q", "HEAD"], capture_output=True)
        if symbolic.returncode != 1 or git("-C", cwd, "rev-parse", "--verify", "HEAD") != base:
            raise ValueError("squash checkout is not detached at the fetched target")
    result = subprocess.run(
        ["git", "-C", cwd, "merge-tree", "--write-tree", "--name-only", "--no-messages",
         "-z", "HEAD" if squash else base, head], capture_output=True,
    )
    fields = result.stdout.decode().split("\0")
    paths = fields[1:-1]
    if (not re.fullmatch("[a-f0-9]{40}", fields[0]) or fields[-1] or not all(paths)
            or result.returncode != int(bool(paths))):
        raise ValueError(f"unconfirmed git merge-tree result (exit {result.returncode})")
    return sorted(set(paths))


def _check_selection(root: str, number: int, pair: tuple[str, str] | None = None,
                     *, ready: tuple[str, dict | None] | None = None) -> bool:
    """Compare the exact fetched commits before accepting a new selection."""
    def compare(base: str, head: str) -> bool:
        try:
            return bool(_merge_paths(os.getcwd(), base, head))
        except ValueError as exc:
            # Keep the pair and the current label for a retry.
            raise OSError(f"Cannot confirm the saved merge comparison: {exc}") from exc

    return publication.check_selection(root, number, compare, pair=pair, ready=ready)


def _clean_pair(wt_root: str, number: int, base_ref: str, base: str, head: str) -> tuple[Path, dict]:
    path = Path(wt_root, ".tick-state", "mergeability", f"pr-{number}.json")
    return path, {"repo": TRUSTED_HEAD_REPO, "pr": number, "base_ref": base_ref,
                  "base_sha": base, "head_sha": head, "result": "clean"}


def _cached_clean(path: Path, clean: dict) -> bool:
    canonical = pipeline.review_reports.canonical
    return canonical(publication.read(path)) == canonical(clean)


def _check_merge(wt_root: str, cwd: str, number: int, base_ref: str, base: str, head: str,
                 tick_log: TickLog | None, *, phase: str) -> list[str]:
    """Cache only a confirmed clean pair. A conflict always needs live admission."""
    path, clean = _clean_pair(wt_root, number, base_ref, base, head)
    if phase == "dispatch" and _cached_clean(path, clean):
        return []
    paths = _merge_paths(cwd, base, head)
    if not paths:
        publication.write(path, clean)
        return []
    evidence = {**clean, "result": "conflict", "paths": paths}
    publication.write(path, evidence)
    if tick_log:
        tick_log.log(pr=number, phase=phase, stage="review", action="merge_conflict",
                     reason="PR head conflicts with the fetched target branch", details=evidence)
    return paths


def _merge_pr(number: int, expected_label: str, *additional: str) -> tuple[str, str, str] | None:
    item = gh_json("pr", "view", str(number), "--json",
                   "number,state,labels,baseRefName,headRefName,headRefOid,isCrossRepository")
    labels = _pipeline_labels(item)
    if (labels is None or item.get("number") != number
            or item.get("state") not in ("OPEN", "CLOSED", "MERGED")):
        raise ValueError("cannot confirm PR state")
    if item["state"] != "OPEN" or sorted(labels) != sorted((expected_label, *additional)):
        return None
    base, branch, head = (item.get(k) for k in ("baseRefName", "headRefName", "headRefOid"))
    if (not all(isinstance(s, str) and s for s in (base, branch, head))
            or not _valid_pr_base(base) or not re.fullmatch("[a-f0-9]{40}", head)
            or type(item.get("isCrossRepository")) is not bool):
        raise ValueError("cannot confirm merge inputs")
    if item["isCrossRepository"]:
        return None
    return base, branch, head


_CODEX_LAUNCH_FAILURE = "Codex launch setup failed; inspect target validation and installed skill catalog"


def _approved_request(comments: list, approved_reviewers: Sequence[str]) -> dict | None:
    """Return the approved request that the next fixer would receive, if any."""
    selected = pipeline.fixer_input_comment(
        comments, trusted_author=TRUSTED_REVIEW_AUTHOR, approved_reviewers=approved_reviewers,
    )
    return selected["comment"] if selected and selected["kind"] == "approved" else None


def _current_review(pair: _ConflictRefusal, approved_reviewers: Sequence[str]) -> str:
    """A later fix, changed head or retarget invalidates the conflict authority."""
    number, comments, head, base_ref = pair.number, pair.history, pair.head, pair.base_ref
    review = pipeline.latest_pipeline_review(comments, trusted_author=TRUSTED_REVIEW_AUTHOR)
    token, summary = pipeline.latest_fixer_context(comments, trusted_author=TRUSTED_REVIEW_AUTHOR)
    original = pipeline.fixer_original_review(
        comments, summary, trusted_author=TRUSTED_REVIEW_AUTHOR, approved_reviewers=approved_reviewers,
    )
    if (token and not original) or not pipeline.reviewed_head(review, head, base_ref, token):
        raise publication.Refused("No trusted review and revision history for this PR head and base. "
                                  "Run a new review before another fix.")
    fixes = pipeline.trusted_marker_comments(comments, pipeline.FIX_MARKER, trusted_author=TRUSTED_REVIEW_AUTHOR)
    publication.fixer_handoff(
        WT_ROOT, number, head, token, original, retry_review=review,
        last_fix=fixes[-1]["body"] if fixes else "", retry_setup=pair.confirms_unstarted,
        retry_approved=_approved_request(comments, approved_reviewers),
    )
    return review


def _save_fix_inputs(number: int, history: list, request: dict | None, *,
                     conflict: bool = False, root: str | None = None) -> bool:
    """Save the inputs selected for a fix before any step can consume or drop them.

    Return whether a conflict already binds them. ``conflict`` records that Git
    has just confirmed one. Otherwise the record remains an ordinary selection
    for the merge check to compare.
    """
    root = WT_ROOT if root is None else root
    _check_selection(root, number)
    reviews = pipeline.pipeline_reviews(history, trusted_author=TRUSTED_REVIEW_AUTHOR)
    owed = publication.owes_conflict_inputs(root, number, reviews) or conflict
    if pipeline.outstanding_review(history, trusted_author=TRUSTED_REVIEW_AUTHOR):
        earlier = history[:history.index(request)] if request else []
        publication.record_conflict(root, number, reviews, request, confirmed=owed, notices=[
            entry["body"] for entry in pipeline.trusted_marker_comments(
                earlier, pipeline.ESCALATION_MARKER, trusted_author=TRUSTED_REVIEW_AUTHOR)
        ])
    return owed


def _confirm_conflict_inputs(marker: dict, *, phase: str, tick_log: TickLog | None,
                             approved_reviewers: Sequence[str]) -> None:
    """Check live history for the exact inputs a conflict fix answers.

    Call this last before each step that cannot be undone. The paths can clear
    while the review and the request remain due.
    """
    conflict = marker.get("review_handoff", {}).get("conflict")
    if conflict is None:
        return
    approved = marker.get("approved_input_sha256")
    history = _read_comment_history(
        marker["pr_number"], phase=phase, stage="fix", tick_log=tick_log,
        include_reviews=True, approved_reviewers=approved_reviewers,
    )
    if history is None:
        raise publication.InputsUnavailable("Cannot read the inputs of the merge conflict fix.")
    review = pipeline.latest_pipeline_review(history, trusted_author=TRUSTED_REVIEW_AUTHOR)
    if not review or pipeline.review_reports.digest(review) != conflict["review_sha256"]:
        raise publication.Refused("The review authorizing the conflict fix is missing or stale.")
    # A no-change response consumes the request it answers. On readback,
    # exclude only this dispatch's own response so an intervening request
    # remains visible on either side of that post.
    if phase == "harvest":
        token = pipeline.review_reports.digest(marker["dispatch_id"])
        history = [entry for entry in history if pipeline.latest_fixer_context(
            [entry], trusted_author=TRUSTED_REVIEW_AUTHOR,
        )[0] != token]
    request = _approved_request(history, approved_reviewers)
    if (request is None) != (approved is None) or (request and (
        pipeline.approved_input_identity(request) != approved
        or pipeline.review_reports.digest(request["body"]) != marker["review_sha256"]
    )):
        raise publication.Refused("The approved conflict request is missing, changed or ineligible.")


def _request_pin(selected: dict | None) -> dict | None:
    if not selected or selected["kind"] != "approved":
        return None
    comment = selected["comment"]
    return {"source": pipeline.approved_input_identity(comment),
            "body": pipeline.review_reports.digest(comment["body"])}


def _retain_conflict_answer(root: str, number: int, history: list, selected: dict | None) -> None:
    """Check the selected request before continuing a partial label edit."""
    reviews = pipeline.pipeline_reviews(history, trusted_author=TRUSTED_REVIEW_AUTHOR)
    request = selected["comment"] if selected and selected["kind"] == "approved" else None
    if request or publication.owes_conflict_inputs(root, number, reviews):
        if not reviews:
            raise publication.Refused("The review that accompanied the merge conflict is missing.")
        _save_fix_inputs(number, history, request, root=root)


def _conflict_receipt(number: int) -> Path:
    return Path(_comment_receipt_path(WT_ROOT, "pr", number, "merge-setup"))


class _ConflictRefusal(NamedTuple):
    """Bind a ready or fixer setup decision to this exact PR and target."""

    number: int
    label: str
    base_ref: str
    base: str
    branch: str
    head: str
    history: list
    failed_dispatch: str = ""

    def current(self) -> bool:
        try:
            return (_fetch_base(os.getcwd(), self.base_ref) == self.base
                    and _merge_pr(self.number, self.label) == (self.base_ref, self.branch, self.head))
        except (OSError, ValueError, subprocess.CalledProcessError):
            return False

    def decision(self, body: str) -> str:
        # A retry may have only the published explanation, not the input that
        # caused it. Bind the exact text to the independently observed pair.
        identity = [self.number, self.branch, self.head, self.base_ref, self.base, body.strip()]
        return _decision_key(self.label, json.dumps(identity))

    def pending(self) -> dict | None:
        missing = object()
        saved = publication.read(_conflict_receipt(self.number), missing=missing)
        if saved is missing:
            return None
        if (
            not isinstance(saved, dict) or set(saved) != {"decision", "episode"}
            or not isinstance(saved["episode"], str) or not re.fullmatch("[a-f0-9]{32}", saved["episode"])
            or not isinstance(saved["decision"], str) or not re.fullmatch("[a-f0-9]{64}", saved["decision"])
        ):
            raise ValueError("Invalid pending conflict setup record.")
        return saved

    def posted(self, saved: dict | None = None) -> bool:
        if saved is None:
            saved = self.pending()
        if saved is None:
            return False
        tag = f"<!-- pr-pipeline:conflict-setup {saved['episode']} -->"
        for entry in pipeline.trusted_marker_comments(
            self.history, pipeline.ESCALATION_MARKER, trusted_author=TRUSTED_REVIEW_AUTHOR,
        ):
            previous = entry["body"].replace("\r\n", "\n")
            if tag in previous.partition("\n\n")[0].splitlines():
                untagged = previous.replace("\n" + tag + "\n\n", "\n\n", 1)
                if self.decision(untagged) != saved["decision"]:
                    raise ValueError("Mismatched conflict setup explanation or PR inputs.")
                return True
        return False

    def finish_hold(self, engine: str, tick_log: TickLog | None) -> bool:
        """Finish a verified notice before re-evaluating the cause of the refusal."""
        if not self.posted():
            return False
        if not _escalate_dispatch_setup_failure(
            entity="pr", number=self.number, pre_label=self.label, stage="fix",
            reason="Retrying the hold for a confirmed conflict setup notice.",
            engine=engine, tick_log=tick_log, posted_conflict=self,
        ):
            raise ValueError("merge conflict escalation pending")
        return True

    @staticmethod
    def notice(body: str, episode: str) -> str:
        tag = f"<!-- pr-pipeline:conflict-setup {episode} -->"
        return body.replace("\n\n", f"\n{tag}\n\n", 1)

    @staticmethod
    def launch_episode(dispatch_id: str) -> str:
        # Keep the existing 32-character episode format. The exact unstarted
        # receipt can reproduce it after the hold retires the retry file.
        return pipeline.review_reports.digest(dispatch_id)[:32]

    def confirms_unstarted(self, marker: dict) -> bool:
        """Match a new answer to the trusted setup notice for this launch."""
        target = marker["publication"]
        if (marker["engine"] != "codex" or marker["base_ref"] != self.base_ref
                or marker["base_sha"] != self.base or target["branch"] != self.branch
                or target["repo"] != TRUSTED_HEAD_REPO or target["remote"] != TARGET_REMOTE):
            return False
        notices = pipeline.trusted_marker_comments(
            self.history, pipeline.ESCALATION_MARKER, trusted_author=TRUSTED_REVIEW_AUTHOR,
        )
        body = pipeline.render_dispatch_escalation_comment(
            stage="fix", outcome=pipeline.OUTCOME_DISPATCH_SETUP_FAILED,
            reason=_CODEX_LAUNCH_FAILURE, engine="codex",
        )
        expected = self.notice(body, self.launch_episode(marker["dispatch_id"]))
        # A later setup notice can hold a withdrawn answer. It cannot start a
        # worker, so the receipt and its own notice still prove this launch.
        return any(entry["body"].replace("\r\n", "\n").strip() == expected for entry in notices)

    def prepare(self, body: str) -> tuple[str, bool]:
        """Keep one episode across lost replies. A later owner reset starts a new one."""
        key = self.decision(body)
        saved = self.pending()
        episode = self.launch_episode(self.failed_dispatch) if self.failed_dispatch else ""
        if saved is None or saved["decision"] != key or (episode and saved["episode"] != episode):
            saved = {"decision": key, "episode": episode or uuid.uuid4().hex}
            publication.write(_conflict_receipt(self.number), saved)
        notice = self.notice(body, saved["episode"])
        # This notice consumes a selected request. Only its answer can replace one.
        publication.record_conflict_notice(WT_ROOT, self.number, notice)
        return notice, self.posted(saved)


class _ReadyPair(NamedTuple):
    head: str
    base_ref: str
    base: str


def _confirm_target_tip(base_ref: str, base: str) -> None:
    """GitHub's PR baseRefOid can retain an earlier commit after a clean advance."""
    ref = f"refs/heads/{base_ref}"
    # Git can also return refs whose names end in the requested pattern.
    rows = _remote_git("ls-remote", "--refs", TARGET_REMOTE, ref).splitlines()
    exact = [row for row in rows if row.endswith(f"\t{ref}")]
    if exact != [f"{base}\t{ref}"]:
        raise ValueError("cannot confirm the checked target tip")


def _conflict_handoff_path(root: str, number: int) -> Path:
    return Path(root, ".tick-state", "conflict-handoffs", f"pr-{number}.json")


def _handoff_review(number: int, head: str, base_ref: str, review: str) -> dict:
    return dict(repo=TRUSTED_HEAD_REPO, pr=number, head=head, base_ref=base_ref,
                review_sha256=pipeline.review_reports.digest(review))


def _conflict_handoff(
    number: int, head: str, base_ref: str, review: str, events: list[dict], *, restoring: bool = False,
) -> dict:
    """Bind the next changes-requested label addition to this exact report.

    Record the preceding event IDs before the edit so a lost response does
    not lose the handoff. A removal and re-addition creates another event,
    even when the operator applies the same label to the same head.
    """
    requests = [event["id"] for event in events
                if event["label"]["name"] == pipeline.LABEL_CHANGES_REQUESTED]
    if not all(isinstance(item, str) and item for item in requests) or (restoring and not requests):
        raise ValueError("cannot identify the conflict pickup event")
    return {**_handoff_review(number, head, base_ref, review),
            "previous_requests": requests[:-1] if restoring else requests}


_CONFLICT_LABELS = (pipeline.LABEL_READY_FOR_HUMAN, pipeline.LABEL_CHANGES_REQUESTED)


def _conflict_edit(events: list[dict], source: str) -> dict:
    """Identify the exact label history before a ready/request transition."""
    prior = [[event["label"]["name"], event["id"]] for event in events
             if event["label"]["name"] in _CONFLICT_LABELS]
    if (not prior or not any(name == source for name, _ in prior)
            or not all(isinstance(key, str) and key for _, key in prior)):
        raise ValueError("cannot identify the conflict label edit")
    return {"source": source, "prior": prior}


def _record_conflict_handoff(
    root: str, number: int, head: str, base_ref: str, review: str, events: list[dict], *, source: str,
    request: dict | None = None,
) -> None:
    """Bind the label edit to a conflict or to the exact superseding request."""
    handoff = _conflict_handoff(
        number, head, base_ref, review, events, restoring=source == pipeline.LABEL_CHANGES_REQUESTED,
    )
    if source in _CONFLICT_LABELS:
        handoff["edit"] = _conflict_edit(events, source)
    if request is not None:
        handoff["approved_request"] = request
    publication.write(_conflict_handoff_path(root, number), handoff)


def _confirm_conflict_request(
    root: str, number: int, head: str, base_ref: str, review: str, labels: list[str],
    *, request: dict | None = None,
) -> list[dict]:
    """A request-driven edit can finish, but cannot reverse as a clean conflict."""
    state, current, events = _read_pr_pickup(number)
    actor = pipeline.resolve_pickup_label_actor(
        events, label=pipeline.LABEL_CHANGES_REQUESTED, operator_login=TRUSTED_REVIEW_AUTHOR,
    )
    if state != "OPEN" or set(current) != set(labels) or not actor.allowed:
        raise ValueError("cannot confirm conflict pickup ownership")
    expected = _conflict_handoff(number, head, base_ref, review, events, restoring=True)
    path = _conflict_handoff_path(root, number)
    original = saved = publication.read(path)
    if isinstance(saved, dict) and "approved_request" in saved:
        if request is None:
            raise ValueError("cannot confirm the superseding request")
        expected["approved_request"] = request
    if pipeline.LABEL_READY_FOR_HUMAN in labels:
        # A partial edit must have added exactly its destination since we
        # recorded the source. Never infer the direction from label order.
        timeline = [event for event in events if event["label"]["name"] in _CONFLICT_LABELS]
        ready = pipeline.LABEL_READY_FOR_HUMAN
        if not pipeline.resolve_pickup_label_actor(
            events, label=ready, operator_login=TRUSTED_REVIEW_AUTHOR,
        ).allowed:
            raise ValueError("cannot confirm the ready label owner")
        if not isinstance(timeline[-1]["id"], str) or not timeline[-1]["id"]:
            raise ValueError("cannot identify the destination label event")
        destination = timeline[-1]["label"]["name"]
        source = pipeline.LABEL_CHANGES_REQUESTED if destination == ready else ready
        expected["edit"] = _conflict_edit(timeline[:-1], source)
    elif isinstance(saved, dict):
        # A completed handoff needs only the request proof. Earlier controllers
        # wrote that same proof without the additional partial-edit record.
        saved = {k: v for k, v in saved.items() if k != "edit"}
    canonical = pipeline.review_reports.canonical
    if canonical(saved) != canonical(expected):
        raise ValueError("cannot confirm the original conflict handoff")
    if request is not None and "approved_request" not in original:
        # A request can arrive after the destination landed. Preserve the
        # original event IDs and direction before retrying the removal.
        publication.write(path, {**original, "approved_request": request})
    return events


def _check_pending_request(root: str, number: int, head: str, base_ref: str,
                           review: str, request: dict | None, *, answering: Sequence[str] = ()) -> None:
    """Keep the request until a proven answer or a fixer receipt replaces it."""
    saved = publication.read(_conflict_handoff_path(root, number), missing={})
    if not isinstance(saved, dict):
        raise ValueError("cannot read the previous conflict handoff")
    if "approved_request" not in saved:
        return
    expected = _handoff_review(number, head, base_ref, review)
    if (all(saved.get(key) == value for key, value in expected.items())
            and (request is None or request != saved["approved_request"])):
        if request and answering and publication.answers_setup(root, number, review, answering):
            publication.write(_conflict_handoff_path(root, number), {**saved, "approved_request": request})
            return
        raise ValueError("The approved request selected at handoff is missing or changed.")


def _live_fixer_input(
    number: int, approved_reviewers: Sequence[str], tick_log: TickLog | None, *, phase: str,
) -> tuple[list, dict]:
    history = _read_comment_history(
        number, phase=phase, stage="review" if phase == "harvest" else "fix", tick_log=tick_log,
        include_reviews=True, approved_reviewers=approved_reviewers,
    )
    selected = history and pipeline.fixer_input_comment(
        history, trusted_author=TRUSTED_REVIEW_AUTHOR, approved_reviewers=approved_reviewers,
    )
    if not selected:
        raise ValueError("cannot confirm the current fixer input")
    return history, selected


def _restore_ready(
    pair: _ConflictRefusal, selected: dict, approved_reviewers: Sequence[str], tick_log: TickLog | None,
) -> None:
    """A clean merge may undo only the controller's own conflict request."""
    number = pair.number
    history, current = _live_fixer_input(number, approved_reviewers, tick_log, phase="dispatch")
    if current != selected:
        raise ValueError("cannot confirm the same review is still the latest fixer input")
    review = _current_review(pair._replace(history=history), approved_reviewers)
    events = _confirm_conflict_request(WT_ROOT, number, pair.head, pair.base_ref, review, [pair.label])
    if not pair.current():
        raise ValueError("cannot confirm current merge inputs")
    _record_conflict_handoff(WT_ROOT, number, pair.head, pair.base_ref, review, events, source=pair.label)
    publication.clear_conflict(WT_ROOT, number)
    relabel("pr", number, pair.label, pipeline.LABEL_READY_FOR_HUMAN)


def _ensure_merge_head(cwd: str, number: int, head: str) -> None:
    if not re.fullmatch("[a-f0-9]{40}", head):
        raise ValueError("invalid PR head")
    # A new controller checkout may have neither the PR branch nor the reviewed object.
    if subprocess.run(["git", "-C", cwd, "cat-file", "-e", head + "^{commit}"], capture_output=True).returncode:
        _fetch(cwd, f"pull/{number}/head")


def _refresh_ready(
    number: int, tick_log: TickLog | None, approved_reviewers: Sequence[str],
) -> _ReadyPair | None:
    ready = pipeline.LABEL_READY_FOR_HUMAN
    identity = _merge_pr(number, ready)
    partial = identity is None
    if partial:
        if not _conflict_handoff_path(WT_ROOT, number).exists():
            return
        identity = _merge_pr(number, *_CONFLICT_LABELS)
        if identity is None:
            return
    base_ref, branch, head = identity
    cwd = os.getcwd()
    base = _fetch_base(cwd, base_ref)
    _ensure_merge_head(cwd, number, head)
    if partial:
        conflicts = _check_merge(WT_ROOT, cwd, number, base_ref, base, head, tick_log, phase="dispatch")
        history, selected = _live_fixer_input(number, approved_reviewers, tick_log, phase="dispatch")
        pair = _ConflictRefusal(number, ready, base_ref, base, branch, head, history)
        review = _current_review(pair, approved_reviewers)
        request = _request_pin(selected)
        _confirm_conflict_request(WT_ROOT, number, head, base_ref, review, list(_CONFLICT_LABELS),
                                  request=request)
        _retain_conflict_answer(WT_ROOT, number, history, selected)
        keep_request = (bool(conflicts) or selected["kind"] == "approved"
                        or not pipeline.review_reports.ready_outcome(review))
        _confirm_target_tip(base_ref, base)
        if _merge_pr(number, *_CONFLICT_LABELS) != identity:
            raise ValueError("conflict handoff inputs changed")
        # Both destinations are already present. Remove only the obsolete one.
        if not keep_request:
            publication.clear_conflict(WT_ROOT, number)
        gh("pr", "edit", str(number), "--remove-label",
           ready if keep_request else pipeline.LABEL_CHANGES_REQUESTED)
        return None if keep_request else _ReadyPair(head, base_ref, base)
    recovering = (entry_present(_conflict_receipt(number)) is not False
                  or publication.needs_conflict_history(WT_ROOT, number))
    if not recovering and (base == head or _cached_clean(*_clean_pair(WT_ROOT, number, base_ref, base, head))):
        return _ReadyPair(head, base_ref, base)

    def compare(target: str, tip: str) -> bool:
        return bool(_check_merge(WT_ROOT, cwd, number, base_ref, target, tip, tick_log, phase="dispatch"))

    try:
        comments = _read_comment_history(number, phase="dispatch", stage="fix", tick_log=tick_log,
                                         include_reviews=True, approved_reviewers=approved_reviewers)
        if comments is None:
            raise ValueError("review history unavailable")
        state, labels, events = _read_pr_pickup(number)
        if state != "OPEN" or labels != [ready]:
            return
        actor = pipeline.resolve_pickup_label_actor(events, label=ready, operator_login=TRUSTED_REVIEW_AUTHOR)
        if actor.unreadable:
            raise ValueError(actor.reason)
    except (OSError, ValueError, subprocess.CalledProcessError):
        # A plain clean result starts no worker. Recovery must still check
        # the saved inputs, even if the current pair merges cleanly.
        if not recovering and not compare(base, head):
            return _ReadyPair(head, base_ref, base)
        raise
    if not actor.allowed:
        return _ReadyPair(head, base_ref, base) if not recovering and not compare(base, head) else None
    pair = _ConflictRefusal(number, ready, base_ref, base, branch, head, comments)
    if pair.finish_hold("", tick_log):
        return

    conflicts = False
    try:
        outstanding = pipeline.outstanding_review(comments, trusted_author=TRUSTED_REVIEW_AUTHOR)
        selected = pipeline.fixer_input_comment(
            comments, trusted_author=TRUSTED_REVIEW_AUTHOR, approved_reviewers=approved_reviewers,
        )
        request = selected["comment"] if selected and selected["kind"] == "approved" else None
        selection = (outstanding, request)
        confirmed = _check_selection(WT_ROOT, number, ready=selection)
        if outstanding and not confirmed:
            conflicts = publication.check_selection(
                WT_ROOT, number, compare, pair=(base, head), ready=selection,
            )
        else:
            conflicts = compare(base, head)
        if not conflicts:
            if not recovering:
                return _ReadyPair(head, base_ref, base)
            reviews = pipeline.pipeline_reviews(comments, trusted_author=TRUSTED_REVIEW_AUTHOR)
            if not publication.owes_conflict_inputs(WT_ROOT, number, reviews):
                # Only a current review can supersede earlier work.
                _current_review(pair, approved_reviewers)
                return _ReadyPair(head, base_ref, base)
        # Any refusal below leaves the ready label, and a failed label edit
        # repeats this scan. Save the inputs first and never replace earlier
        # ones without proof.
        _save_fix_inputs(number, comments, request, conflict=True)
        review = _current_review(pair, approved_reviewers)
        # A minor observation belongs with any requested fix, but a ready
        # verdict alone needs no label edit once the conflict has cleared.
        if not conflicts and request is None and pipeline.review_reports.ready_outcome(review):
            publication.clear_conflict(WT_ROOT, number)
            return _ReadyPair(head, base_ref, base)
        _check_fixer_target(number, branch, base_ref, head)
    except publication.Refused as exc:
        context = "Merge conflict" if conflicts else "Unfinished merge conflict recovery"
        if not _escalate_dispatch_setup_failure(
            entity="pr", number=number, pre_label=ready, stage="fix", engine="",
            reason=f"{context} at {head} on {base_ref} ({base}). {exc}", tick_log=tick_log,
            conflict=pair,
        ):
            raise ValueError("merge conflict escalation pending") from exc
        return
    if (_fetch_base(cwd, base_ref) != base
            or _merge_pr(number, ready) != identity):
        raise ValueError("merge inputs changed")
    _record_conflict_handoff(WT_ROOT, number, head, base_ref, review, events, source=ready,
                             request=_request_pin(selected))
    relabel("pr", number, ready, pipeline.LABEL_CHANGES_REQUESTED)


def _refresh_ready_queue(
    target: tuple[str, int] | None, only: Sequence[tuple[str, int]] | None,
    in_flight: list[pipeline.InFlightRef], tick_log: TickLog | None,
    approved_reviewers: Sequence[str],
) -> dict[int, _ReadyPair] | None:
    """Return this tick's clean pairs, or None if any check or transition failed."""
    errors = (OSError, ValueError, subprocess.CalledProcessError)
    if target is not None or only is not None:
        numbers = [n for kind, n in (only if only is not None else [target]) if kind == "pr"]
    else:
        try:
            rows = gh_text("pr", "list", "--label", pipeline.LABEL_READY_FOR_HUMAN,
                           "--state", "open", "--limit", "1000000", "--json", "number",
                           "-q", ".[].number")
            numbers = [int(line) for line in rows.splitlines()]
        except errors:
            return None
    complete = True
    checked = {}
    for number in dict.fromkeys(numbers):
        if (any(ref.kind == "pr" and ref.number == number for ref in in_flight)
                or os.path.lexists(Path(WT_ROOT, f"pr-{number}", "dispatch.json"))):
            continue
        try:
            pair = _refresh_ready(number, tick_log, approved_reviewers)
            if pair is not None:
                checked[number] = pair
        except errors as exc:
            complete = False
            if tick_log:
                tick_log.log(pr=number, phase="dispatch", stage="fix", action="merge_check_retry",
                             reason=f"Cannot confirm ready PR mergeability: {exc}")
    return checked if complete else None


def _harvest_one_reviewer(
    decision: dict[str, object],
    wt_root: str,
    tick_log: TickLog | None = None,
    attempts: Attempts | None = None,
    *,
    max_iterations: int = pipeline.MAX_ITERATIONS,
    approved_reviewers: Sequence[str] = (),
) -> None:
    """Process a completed reviewer harvest: read review, detect drift, post
    comment, flip label.

    Reads ``review.json`` and ``dispatch.json`` from the PR's worktree,
    point-reads the live base ref name + head OID (retarget/head-drift
    authority), resolves the current base tip and comments, calls
    ``pipeline.harvest_review``, posts the rendered comment (when
    ``post_comment`` is True), and transitions the PR label.

    On any ``gh``/``git`` read failure, the function returns without side effects
    so the marker survives for the next tick. Comment posting is the gate for
    relabel: if ``post_comment`` is True and the ``gh pr comment`` call fails,
    the label is NOT flipped and the marker is retained.
    """
    n = decision.get("pr_number")
    if not isinstance(n, int):
        return

    wt_dir = os.path.join(wt_root, f"pr-{n}")
    # See _harvest_one_fixer: a published cap escalation owns the outcome.
    if _resume_terminal_escalation(n, "pr", wt_dir, attempts, tick_log, "review"):
        return

    # Read dispatch marker for provenance fields
    try:
        marker = publication.read(Path(wt_dir, "dispatch.json"))
    except OSError:
        return
    if not isinstance(marker, dict):
        return

    base_ref = marker.get("base_ref")
    pinned_head = marker.get("head_sha")
    mp_pre_label = marker.get("pre_label")
    # Keep both the dispatch tip and diff base for audit and replay. Legacy
    # markers used base_sha for both. Mergeability uses the fetched tip.
    _marker_base_sha = marker.get("base_sha")
    pinned_base = _review_dispatch_tip(marker)
    if not isinstance(base_ref, str) or not isinstance(pinned_base, str):
        return
    diff_base_sha: str = (
        _marker_base_sha if isinstance(_marker_base_sha, str) else ""
    )

    pre_label: str = (
        mp_pre_label if isinstance(mp_pre_label, str)
        else _REVIEWER_CONFIG.pre_label
    )
    pinned_head_str: str = pinned_head if isinstance(pinned_head, str) else ""

    # Read review.json BEFORE network calls — fail fast on missing result
    review_path = os.path.join(wt_dir, "review.json")
    try:
        with open(review_path, "rb", opener=publication.regular_opener) as fh:
            review_bytes = fh.read()
    except OSError:
        return
    try:
        review_raw = review_bytes.decode("utf-8")
    except UnicodeError:
        review_raw = ""  # Retain original bytes; a replacement decode cannot validate them.

    # Live PR identity point-read: base ref name + head OID in one snapshot
    # (authority for retarget and head drift). The marker's base_ref is
    # dispatch-time provenance only: a PR retargeted to a different base
    # while the review ran is invisible to the SHA drift checks (the old
    # ref's tip and the head can both be unchanged), so the live base name
    # must be re-read here. Failed or malformed reads retain the marker.
    try:
        live_identity = gh_json("pr", "view", str(n),
                                "--json", "baseRefName,headRefOid")
    except (OSError, subprocess.CalledProcessError, ValueError):
        return
    if not isinstance(live_identity, dict):
        return
    _live_base_ref = live_identity.get("baseRefName")
    _live_head = live_identity.get("headRefOid")
    if not isinstance(_live_base_ref, str) or not _valid_pr_base(_live_base_ref):
        return
    if not isinstance(_live_head, str) or not re.fullmatch("[a-f0-9]{40}", _live_head):
        return
    current_base_ref: str = _live_base_ref
    current_head: str = _live_head

    # Resolve current base tip (git fetch + rev-parse). Skipped on retarget:
    # the old ref may no longer exist (e.g. deleted after its own merge), and
    # the retarget discard in decide_review_harvest does not need its tip.
    current_base = ""
    if current_base_ref == base_ref:
        try:
            pipeline.validate_target_context(
                pipeline.ResolvedTarget(TRUSTED_HEAD_REPO, TARGET_REMOTE),
                cwd=wt_dir,
            )
        except (OSError, ValueError) as exc:
            print(f"tick: retaining reviewer harvest: target validation failed: {exc}", file=sys.stderr)
            if tick_log:
                tick_log.log(
                    pr=n, phase="harvest", stage="review",
                    action="target_context_invalid", reason=str(exc),
                )
            return
        try:
            current_base = _fetch_base(wt_dir, base_ref)
        except (OSError, subprocess.CalledProcessError):
            return
        if not current_base:
            return

    # A failed or incomplete history must never reset the spend valve.
    comments = _read_comment_history(n, phase="harvest", stage="review", tick_log=tick_log)
    if comments is None:
        return

    try:
        reservations = _approved_input_reservations(n, wt_root=wt_root)
    except ValueError as exc:
        if tick_log:
            tick_log.log(pr=n, phase="harvest", stage="review", action="hold_retained",
                         reason=f"review round accounting refused: {exc} — retained for retry")
        return

    # Decide outcome
    try:
        harvest_result = pipeline.harvest_review(
            trusted_author=TRUSTED_REVIEW_AUTHOR,
            review=review_raw,
            comments=json.dumps(comments),
            pinned_base=pinned_base,
            current_base=current_base,
            pinned_head=pinned_head_str,
            current_head=current_head,
            pre_label=pre_label,
            diff_base_sha=diff_base_sha,
            pinned_base_ref=base_ref,
            current_base_ref=current_base_ref,
            fix_round=marker.get("fix_round", ""),
            threshold=max_iterations,
            report_protocol_version=marker.get("report_protocol_version"),
            review_identity=marker.get("dispatch_id", ""),
            approved_input_reservations=reservations,
        )
    except Exception:
        # A persistent parse error in harvest_review would loop
        # forever without this cap. Track attempts and escalate
        # after MAX_DISPATCH_ATTEMPTS consecutive failures.
        if attempts is not None:
            _bound_failed_harvest(
                n,
                "pr",
                _REVIEWER_CONFIG.in_flight_label,
                wt_dir,
                attempts,
                tick_log,
                _REVIEWER_CONFIG.stage,
            )
        return

    harvest_label = str(harvest_result.get("label", ""))
    paths: list[str] = []
    conflicted_approval = capped = False
    if harvest_label in _REVIEW_DESTINATIONS:
        try:
            paths = _check_merge(wt_root, wt_dir, n, base_ref, current_base, current_head,
                                 tick_log, phase="harvest")
        except (OSError, ValueError, subprocess.CalledProcessError) as exc:
            if tick_log:
                tick_log.log(pr=n, phase="harvest", stage="review", action="merge_check_retry",
                             reason=f"Cannot confirm review mergeability: {exc}")
            return
        if paths and harvest_label == pipeline.LABEL_READY_FOR_HUMAN:
            capped = pipeline.at_max_iterations(harvest_result["rounds_after"], max_iterations)
            conflicted_approval = True
            harvest_label = pipeline.LABEL_MAX_ITERATIONS if capped else pipeline.LABEL_CHANGES_REQUESTED
            harvest_result.update(label=harvest_label, sentinel=pipeline.SENTINEL_BLOCKERS,
                                  action="max_iterations" if capped else "request_changes")
    post_comment = harvest_result.get("post_comment") is True
    marker_dispatch_id = marker.get("dispatch_id")
    dispatch_id = (
        marker_dispatch_id if isinstance(marker_dispatch_id, str)
        else "unknown"
    )

    archive_dir = ""
    if "report_protocol_version" not in marker:
        # Legacy reports can go straight to cleanup, including on drift.
        # Preserve the completed start before releasing the pickup label.
        try:
            with pipeline.reserve_review_launch(_review_start_path(wt_root, n), dispatch_id, delegate=False):
                pass
        except OSError:
            return  # Keep the original marker and result for the next harvest.
    if "report_protocol_version" in marker or harvest_result.get("rendered_report"):
        rendered = str(harvest_result.get("rendered_report") or harvest_result.get("comment_body", ""))
        try:
            pipeline.atomic_write(os.path.join(wt_dir, "review-rendered.md"), rendered)
            pipeline.atomic_write(os.path.join(wt_dir, "review-manifest.json"), json.dumps({
                "report_protocol_version": marker.get("report_protocol_version", 1),
                "dispatch_id": dispatch_id,
                "source_sha256": hashlib.sha256(review_bytes).hexdigest(),
                "rendered_sha256": pipeline.review_reports.digest(rendered),
                "validation_reason": harvest_result.get("validation_reason", ""),
                "outcome": harvest_result.get("action"),
            }))
        except (OSError, UnicodeError):
            return
        archive_dir = _archive_harvest_evidence(
            wt_root=wt_root, wt_dir=wt_dir, kind="pr", number=n, dispatch_id=dispatch_id,
            tick_log=tick_log, stage="review", reuse_existing=True,
            required_files=("review.json", "review-rendered.md", "review-manifest.json"),
        )
        if not archive_dir:
            return

    if harvest_label == pipeline.LABEL_NEEDS_HUMAN:
        escalation_body = str(harvest_result.get("comment_body", ""))
        if archive_dir and harvest_result.get("validation_reason"):
            escalation_body += f"\n\nComplete source and validation record: `{archive_dir}`."
        # Escalation uses terminal-intent/receipt recovery, not review-round
        # identity. Persist the exact notice before remote writes so a landed
        # relabel followed by interruption cannot be mistaken for a human hold.
        # Only pre-upgrade invalid reports retain the legacy silent path.
        if not _record_terminal_intent(
            wt_root, "pr", n, dispatch_id, _REVIEWER_CONFIG.stage,
            kind="escalate",
            harvest_label=harvest_label,
            # Written explicitly: the resume validates the record against a
            # closed schema, where an absent field cannot be told apart from a
            # corrupted one.
            comment_body=escalation_body,
        ):
            if tick_log:
                tick_log.log(
                    pr=n, phase="harvest", stage=_REVIEWER_CONFIG.stage,
                    action="terminal_intent_failed",
                    reason=(
                        "escalation decision not durably recorded; "
                        "transition not started"
                    ),
                    dispatch_id=dispatch_id,
                )
            return
        # Logged before the transition rather than after it, because the
        # completion owns the scratch from here and deletes it. A transition
        # that fails and retries next tick re-logs the same observation under
        # the same dispatch id; duplicate telemetry is the cheaper half of
        # that trade against losing the evidence with the scratch.
        _log_reviewer_skill_observation(
            tick_log=tick_log,
            number=n,
            wt_dir=wt_dir,
            dispatch_id=dispatch_id,
        )
        _complete_escalate_transition(
            n=n,
            entity="pr",
            wt_dir=wt_dir,
            wt_root=wt_root,
            dispatch_id=dispatch_id,
            stage=_REVIEWER_CONFIG.stage,
            harvest_label=harvest_label,
            comment_body=escalation_body,
            attempts=attempts,
            tick_log=tick_log,
            review_history=comments,
        )
        return

    def publication_labels(*, editing: bool = False, confirming_restore: bool = False) -> list[str] | None:
        """Check the decision's inputs and review custody together before each write."""
        nonlocal harvest_label
        try:
            review = harvest_result["comment_body"]
            check_discussion = confirming_restore or (editing and (
                harvest_label == pipeline.LABEL_READY_FOR_HUMAN or conflicted_approval
            ))
            if check_discussion:
                # Another reviewer can speak after a successful post or a lost reply.
                history, selected = _live_fixer_input(n, approved_reviewers, tick_log, phase="harvest")
                # Older posts can predate the legacy note. Compare with GitHub
                # line endings normalized, but pin the exact authenticated post.
                expected = review.replace("\r\n", "\n")
                accepted = {expected}
                if "report_protocol_version" not in marker:
                    accepted.add(expected.removesuffix("\n\n" + pipeline.review_reports.LEGACY_NOTE))
                review = pipeline.latest_pipeline_review(history, trusted_author=TRUSTED_REVIEW_AUTHOR)
                token, _ = pipeline.latest_fixer_context(history, trusted_author=TRUSTED_REVIEW_AUTHOR)
                if (review.replace("\r\n", "\n") not in accepted
                        or not pipeline.reviewed_head(review, current_head, base_ref, token)):
                    return None
            request = _request_pin(selected) if check_discussion else None
            if confirming_restore and request is not None:
                # The attempted approval is no longer the current decision.
                return None
            # A limit notice can land before any label changes. Bind its
            # selected request on the same terms as an uncapped edit.
            recording = editing and check_discussion and (request is not None or (conflicted_approval and not capped))
            if recording:
                state, labels, events = _read_pr_pickup(n)
            if current_base:
                _confirm_target_tip(base_ref, current_base)
            live = _review_snapshot(n)
            if live.head != current_head or live.base_ref != current_base_ref:
                return None
            if check_discussion and pipeline.LABEL_CHANGES_REQUESTED not in live.labels:
                _check_pending_request(wt_root, n, current_head, base_ref, review, request)
            if ((harvest_label == pipeline.LABEL_READY_FOR_HUMAN or check_discussion)
                    and pipeline.LABEL_CHANGES_REQUESTED in live.labels):
                # The dispatch record proves an attempted edit. Only the authenticated
                # review, current input and operator event can authorize finishing or
                # reversing it. A new conflict does not replace a withdrawn request.
                if not check_discussion or not _check_review_custody(
                    live, wt_root, n, marker, pre_label, destination=harvest_label,
                ):
                    return None
                events = _confirm_conflict_request(wt_root, n, current_head, base_ref, review, live.labels,
                                                   request=request)
                _confirm_target_tip(base_ref, current_base)
                if _review_snapshot(n) != live:
                    return None
                if (editing and harvest_label == pipeline.LABEL_READY_FOR_HUMAN
                        and selected["kind"] == "review" and harvest_label not in live.labels):
                    # The replacement can remove reviewing before it removes
                    # the request. Ready refresh then owns the remaining pair.
                    _record_conflict_handoff(wt_root, n, current_head, base_ref, review, events,
                                             source=pipeline.LABEL_CHANGES_REQUESTED)
            if request is not None and not capped:
                harvest_label = pipeline.LABEL_CHANGES_REQUESTED
                harvest_result.update(label=harvest_label, action="request_changes",
                                      sentinel=pipeline.SENTINEL_BLOCKERS)
            if not _check_review_custody(live, wt_root, n, marker, pre_label,
                                         destination=harvest_label, editing=editing):
                return None
            if recording:
                if state != "OPEN" or set(labels) != set(live.labels):
                    return None
                if harvest_label not in labels and pipeline.LABEL_CHANGES_REQUESTED not in labels:
                    ready = pipeline.LABEL_READY_FOR_HUMAN
                    _record_conflict_handoff(wt_root, n, current_head, base_ref, review, events,
                                             source=ready if ready in labels else pipeline.LABEL_REVIEWING,
                                             request=request)
                if request is not None:
                    _retain_conflict_answer(wt_root, n, history, selected)
            return live.labels
        except (OSError, ValueError, subprocess.CalledProcessError) as exc:
            if tick_log:
                tick_log.log(pr=n, phase="harvest", stage="review", action="merge_check_retry",
                             reason=f"Cannot confirm review publication inputs: {exc}")
            return None

    skip_cleanup = False

    # Each post has its own replay proof in the authenticated history. A
    # landed verdict can still be missing its budget notice after a crash.
    try:
        if post_comment:
            if publication_labels() is None:
                return
            _post_review_comment(n, str(harvest_result["comment_body"]))
        # A new review replaces what an earlier conflict owed, even if that
        # record is damaged, but only once GitHub has the review. A fixer can
        # start only after the label edit, so settle the record before it.
        if paths or post_comment:
            publication.clear_conflict(wt_root, n)
        if paths:
            publication.record_conflict(wt_root, n, [
                str(harvest_result["comment_body"]) if post_comment
                else pipeline.latest_pipeline_review(comments, trusted_author=TRUSTED_REVIEW_AUTHOR),
            ], confirmed=True)
        if harvest_label == pipeline.LABEL_MAX_ITERATIONS:
            # The notice announces this edit, so it needs the same authority.
            if publication_labels(editing=True) is None:
                return
            _publish_iteration_limit(
                n, comments, stage="review", source=dispatch_id,
                rounds=harvest_result["rounds_after"], limit=harvest_result["max_iterations"],
            )
    except (OSError, subprocess.CalledProcessError):
        skip_cleanup = True

    # Flip the label only when comment posted (or not needed) and edit succeeds.
    failed_restore = False
    if not skip_cleanup:
        labels = publication_labels(editing=True)
        if labels is None:
            return
        if harvest_label == pipeline.LABEL_READY_FOR_HUMAN:
            try:
                publication.clear_conflict(wt_root, n)
            except OSError:
                return
        if not _converge_pipeline_labels(
            "pr", n, harvest_label,
            tick_log=tick_log, phase="harvest", stage=_REVIEWER_CONFIG.stage,
            review_labels=labels,
            rounds=harvest_result.get("rounds_after"),
            max_iterations=harvest_result.get("max_iterations"),
        ):
            skip_cleanup = True
            failed_restore = (harvest_label == pipeline.LABEL_READY_FOR_HUMAN
                              and pipeline.LABEL_CHANGES_REQUESTED in labels)
        else:
            if attempts is not None:
                attempts.clear(n)

    if skip_cleanup:
        # A partial edit still needs proof of the original request, current
        # discussion and operator events before it can consume an attempt.
        if publication_labels(confirming_restore=failed_restore) is None:
            return
        _bound_failed_harvest(
            n, "pr", _REVIEWER_CONFIG.in_flight_label, wt_dir, attempts,
            tick_log, _REVIEWER_CONFIG.stage,
        )
        return
    _log_reviewer_skill_observation(
        tick_log=tick_log,
        number=n,
        wt_dir=wt_dir,
        dispatch_id=dispatch_id,
    )
    if tick_log:
        tick_log.log(
            pr=n, phase="harvest", stage="review", action="review_handoff",
            reason="review outcome handed off after publication and label convergence",
            engine=str(marker.get("engine", "codex")), dispatch_id=dispatch_id,
            details={"label": harvest_label, "outcome": harvest_result.get("action"),
                     "head_sha": current_head,
                     "rounds": harvest_result.get("rounds_after"),
                     "max_iterations": harvest_result.get("max_iterations"),
                     "finding_counts": harvest_result.get("finding_counts")},
        )
    if archive_dir and not _finalize_harvest_archive(
        wt_dir, archive_dir, number=n, stage="review", phase="harvest",
        dispatch_id=dispatch_id, tick_log=tick_log,
    ):
        return
    cleanup_scratch(wt_dir)
    _clear_review_edit(wt_root, n)


def _fallback_implementation_pr_metadata(issue_number: int) -> tuple[str, str]:
    """Identify the review without inventing implementation or test results."""
    return (
        f"Issue #{issue_number}: implementation review",
        "## Summary\n"
        f"Closes #{issue_number}\n\n"
        "The authored implementation report is unavailable. Review the branch "
        "and recover the author's explanation and evidence before approval.\n\n"
        "No verification results are claimed by this placeholder.\n",
    )


def _pr_document_lines(
    body: str, *, include_code: bool = False, exclude_comments: bool = False,
) -> list[tuple[str, str]]:
    """Read document sections outside code, including list-contained blocks.

    List content margins are cumulative; the fence's three-space allowance is
    relative to its container. Dedenting out of a list ends its unclosed fence.
    Tabs affect indentation columns only. Publication bytes remain authored,
    separate from the concurrent-edit fingerprint. Evidence
    may include code lines, but code never establishes section boundaries.
    Its optional comment filter changes only the evidence view, not the
    authored body or the default closure/layout interpretation.
    """
    lines: list[tuple[str, str]] = []
    margins: list[int] = []
    markers: list[tuple[int, int]] = []
    fence = ""
    width = 0
    section = ""
    paragraph = False
    empty_item = False
    comment = False

    def without_comments(line: str) -> str:
        nonlocal comment
        visible: list[str] = []
        while line:
            if comment:
                _, closing, line = line.partition("-->")
                if not closing:
                    break
                comment = False
                continue
            # Inline code and escaped '<' display comment markers literally.
            token = re.search(r"(?<!`)(`+)(?!`).*?(?<!`)\1(?!`)|<!--", line)
            if not token:
                visible.append(line)
                break
            prefix = line[:token.start()]
            visible.append(prefix)
            escaped = (len(prefix) - len(prefix.rstrip("\\"))) % 2
            if token[0] == "<!--" and not escaped:
                comment = True
            else:
                visible.append(token[0])
            line = line[token.end():]
        return "".join(visible)

    def opening_fence(content: str) -> re.Match[str] | None:
        opening = re.match(r" {0,3}(`{3,}|~{3,})(.*)$", content)
        if opening and not (opening[1][0] == "`" and "`" in opening[2]):
            return opening
        return None

    def paragraph_break(content: str) -> bool:
        # Inline backticks, hashtags and tildes are ordinary paragraph text.
        # Thematic breaks and setext underlines, however, end a paragraph even
        # though they have no ATX heading marker. Share this classification with
        # lazy list continuation so both decisions use actual block syntax.
        return bool(
            re.match(r" {0,3}(?:#{1,6}(?: |$)|>)", content)
            or re.fullmatch(r" {0,3}(?:(?:- *){3,}|(?:\* *){3,}|(?:_ *){3,})", content)
            or (paragraph and re.fullmatch(r" {0,3}(?:=+|-+) *", content))
            or opening_fence(content)
        )

    def list_item(content: str, margin: int, interrupting: bool) -> re.Match[str] | None:
        item = re.match(r"( {0,3})((?:[-+*]|[0-9]{1,9}[.)]))( +|$)(.*)$", content)
        if not item or re.fullmatch(r" {0,3}(?:(?:- *){3,}|(?:\* *){3,}|(?:_ *){3,})", content):
            return None
        # A marker outside the paragraph's item can start a sibling or a new
        # list, even when its bullet/type/delimiter changes. Only a marker in
        # the same content container interrupts that paragraph: an ordered
        # interruption must start at 1, and an empty item cannot interrupt it.
        position = margin + len(item[1])
        outside_paragraph = any(
            parent <= position < content_margin
            for parent, content_margin in markers
        )
        if interrupting and not outside_paragraph:
            if not item[4].strip() or (item[2][0].isdigit() and int(item[2][:-1]) != 1):
                return None
        return item

    for line in body.splitlines():
        # Hidden lines cannot open fences, list items, or coverage sections.
        if exclude_comments and comment:
            line = without_comments(line)
            if not line.strip():
                continue
        expanded = line.expandtabs(4)
        indent = len(expanded) - len(expanded.lstrip(" "))
        # A bare marker already supplies the item's first blank content line.
        # Another blank ends that empty item, even if the next block has enough
        # indentation to look like a continuation. Its parent remains open.
        if empty_item and not expanded.strip():
            margins.pop()
            markers = markers[:len(margins)]
        empty_item = False
        # A paragraph may continue without its list indentation. Block starts
        # (notably a fence) and lines after a blank cannot be lazy continuations.
        enclosing_margin = next((m for m in reversed(margins) if m <= indent), 0)
        block_start = paragraph_break(expanded[enclosing_margin:]) or list_item(
            expanded[enclosing_margin:], enclosing_margin, paragraph,
        )
        lazy = paragraph and bool(expanded.strip()) and not block_start
        if expanded.strip() and not lazy:
            while margins and indent < margins[-1]:
                margins.pop()
                # Preserve popped markers until this line is classified: the
                # line may be a sibling of the item it just dedented out of.
                fence = ""
        margin = margins[-1] if margins else 0
        content = expanded[margin:] if indent >= margin else expanded.lstrip(" ")
        if fence:
            closing = r" {0,3}" + re.escape(fence) + "{" + str(width) + r",} *"
            if re.fullmatch(closing, content):
                fence = ""
            elif include_code:
                lines.append((section, line))
            continue
        # A fence can start on the marker line, including in nested list items.
        interrupting = paragraph
        while item := list_item(content, margin, interrupting):
            padding = len(item[3])
            if not item[4] or padding > 4:
                padding = 1
            offset = len(item[1]) + len(item[2]) + padding
            markers = markers[:len(margins)] + [(margin, margin + offset)]
            margin += offset
            margins.append(margin)
            content = content[offset:]
            empty_item = not content.strip()
            interrupting = False
            paragraph = False
        markers = markers[:len(margins)]
        opening = opening_fence(content)
        if opening:
            fence, width = opening[1][0], len(opening[1])
            paragraph = False
            continue
        # Four content columns start indented code only outside a paragraph.
        # Such examples have no heading or closure authority either.
        if not paragraph and content.startswith("    "):
            if include_code:
                lines.append((section, line))
            continue
        if exclude_comments:
            line = without_comments(line)
            expanded = line.expandtabs(4)
            content = expanded[margin:] if indent >= margin else expanded.lstrip(" ")
        heading = re.fullmatch(r" {0,3}##[ \t]+(.+?)[ \t]*", line)
        if heading:
            section = re.sub(r"[ \t]+#+[ \t]*$", "", heading[1]).strip().lower()
        paragraph = bool(content.strip()) and not paragraph_break(content)
        lines.append((section, line))
    return lines


def _primary_closures(body: str, *, summary_only: bool = True) -> set[str]:
    """Find standalone closures outside code blocks, normally under Summary."""
    numbers: set[str] = set()
    for section, line in _pr_document_lines(body):
        if summary_only and section != "summary":
            continue
        match = re.fullmatch(r"\s*(?:(?:[-+*]|\d+[.)])[ \t]+)?Closes #(\d+)[ \t]*", line)
        if match:
            numbers.add(match[1].lstrip("0") or "0")
    return numbers


def _pr_body_validation_reason(body: str, issue_number: int) -> str:
    """Validate control fields only; section completeness is advisory."""
    if len(body) > _PR_BODY_MAX_CHARS or len(body.encode()) > _PR_BODY_MAX_CHARS:
        return "body exceeds the publication limit"
    numbers = _primary_closures(body)
    if not numbers:
        return "missing primary closure under Summary"
    if len(numbers) != 1:
        return "ambiguous primary closure under Summary"
    if numbers != {str(issue_number)} or issue_number <= 0:
        return "primary closure does not match target issue"
    return ""


def _pr_body_matches_guidelines(body: str, issue_number: int) -> bool:
    """Accept publishable closure authority regardless of prose layout."""
    return not _pr_body_validation_reason(body, issue_number)


def _pr_layout_notice(body: str) -> str:
    """Describe missing template sections without certifying report evidence."""
    sections = {section for section, _ in _pr_document_lines(body)}
    missing = [heading[3:] for heading in _PR_BODY_REQUIRED_SECTIONS
               if heading[3:].lower() not in sections]
    if not missing:
        return ""
    return (
        _PR_LAYOUT_NOTICE_PREFIX + ", ".join(missing) + _PR_LAYOUT_NOTICE_SUFFIX
    )


def _is_pr_layout_notice(paragraph: str) -> bool:
    """Recognize only the exact controller-generated missing-section paragraph."""
    if not (paragraph.startswith(_PR_LAYOUT_NOTICE_PREFIX)
            and paragraph.endswith(_PR_LAYOUT_NOTICE_SUFFIX)):
        return False
    missing = paragraph[len(_PR_LAYOUT_NOTICE_PREFIX):-len(_PR_LAYOUT_NOTICE_SUFFIX)].split(", ")
    return missing == [heading[3:] for heading in _PR_BODY_REQUIRED_SECTIONS
                       if heading[3:] in missing]


def _split_pr_warning_prefix(body: str) -> tuple[str, str]:
    """Separate exact leading controller warnings from authored occurrences."""
    prefix = ""
    remainder = body.replace("\r\n", "\n")
    while True:
        paragraph, separator, tail = remainder.partition("\n\n")
        if paragraph not in (pipeline.VERIFICATION_WARNING, _IMPLEMENTATION_EVIDENCE_WARNING):
            break
        prefix += paragraph + "\n\n"
        remainder = tail if separator else ""
    return prefix, remainder


def _with_implementation_evidence_notice(body: str) -> str:
    """Refresh structural evidence presence without judging the authored proof."""
    prefix, remainder = _split_pr_warning_prefix(body)
    prefix = prefix.replace(_IMPLEMENTATION_EVIDENCE_WARNING + "\n\n", "")
    fields: set[str] = set()
    exempt = False
    for section, line in _pr_document_lines(
        remainder, include_code=True, exclude_comments=True,
    ):
        if section != "test coverage":
            continue
        # The skill's output can be a literal block or readable Markdown.
        # Values need content; their correctness remains the reviewer's job.
        text = re.sub(r"^\s*(?:[-+*]|\d+[.)])[ \t]+", "", line)
        text = text.replace("**", "").replace("__", "").strip()
        label, separator, value = text.partition(":")
        if not separator or not value.strip():
            continue
        label = label.strip().lower()
        if label in _IMPLEMENTATION_EVIDENCE_FIELDS:
            fields.add(label)
        if label == "definition of done" and re.fullmatch(
            r"n/a\s+[—–-]\s+\S.*", value.strip(), re.IGNORECASE,
        ):
            exempt = True
    if not exempt and not _IMPLEMENTATION_EVIDENCE_FIELDS <= fields:
        prefix += _IMPLEMENTATION_EVIDENCE_WARNING + "\n\n"
    return prefix + remainder


def _with_metadata_notice(body: str, notice: str) -> str:
    """Refresh leading controller layout state; preserve authored occurrences."""
    # Interpret controller prefixes after the supported CRLF equivalence, not
    # after the concurrent-edit fingerprint's broader surrounding-space strip.
    prefix, remainder = _split_pr_warning_prefix(body)
    # Only exact controller paragraphs in the leading prefix are ours. Never
    # remove matching text embedded in prose/code, or custom authored notices.
    while True:
        paragraph, separator, tail = remainder.partition("\n\n")
        if not _is_pr_layout_notice(paragraph):
            break
        remainder = tail if separator else ""
    if notice and not (remainder == notice or remainder.startswith(notice + "\n\n")):
        remainder = notice + "\n\n" + remainder
    return prefix + remainder


def _supply_primary_closure(body: str, issue_number: int) -> tuple[str, str]:
    """Keep the report and supply known authority when layout omits it.

    A visible conflicting reference is not formatting. Never infer the target
    from examples: the caller supplies the dispatch issue or pinned provenance.
    The raw closing-directive-set check still gates every fixer replacement.
    """
    if _primary_closures(body):
        return body, ""
    visible = _primary_closures(body, summary_only=False)
    if visible - {str(issue_number)}:
        return body, "conflicting primary closure outside Summary"
    if issue_number <= 0:
        return body, "no controller target issue"
    # Leading controller notices are refreshed separately. Keep the existing
    # verification warning first so the normal composer does not duplicate it.
    prefix, remainder = _split_pr_warning_prefix(_with_metadata_notice(body, ""))
    return (
        prefix + f"## Summary\nCloses #{issue_number}\n\n"
        "> **Controller issue reference:** Harvest supplied the known target "
        "because the authored report has no visible primary closure under Summary. "
        "The complete authored report follows.\n\n" + remainder,
        "",
    )


def _normalized_pr_body(body: str) -> str:
    """Return a PR body reduced to what GitHub round-trips unchanged.

    Both comparisons the revision path makes — live body against the
    dispatch-time snapshot, and live body against the candidate replacement —
    have to survive a round trip through GitHub, which normalises line endings
    and trailing whitespace. Comparing raw text would report the body the
    harvest itself just published as a human edit.

    Args:
        body: Raw PR body text.

    Returns:
        The body with CRLF line endings and surrounding whitespace removed.
    """
    return body.replace("\r\n", "\n").strip()


def _pr_body_digest(body: str) -> str:
    """Return the fingerprint of one PR body, as recorded in a fixer marker.

    A digest rather than the body itself: ``dispatch.json`` is a strictly
    validated control artifact, and embedding an unbounded, arbitrary document
    in it would make marker size a function of PR prose. GitHub keeps the body's
    own edit history, so nothing an operator needs is lost.

    Args:
        body: Raw PR body text.

    Returns:
        The hex SHA-256 of the normalised body.
    """
    return hashlib.sha256(_normalized_pr_body(body).encode()).hexdigest()


def _declared_closures(body: str) -> tuple[str, ...]:
    """Return every issue reference one PR body declares a closing keyword for.

    Merging a PR closes whatever its body's closing keywords name, wherever they
    appear in it — not only the ``Closes #N`` under ``## Summary``. A replacement
    body therefore has to be judged against the *complete* declared set, or a
    revision could silently add a closure further down or drop a second one the
    summary never mentioned.

    Read from the body rather than from GitHub's ``closingIssuesReferences``,
    which is the source-owned contract and the only one that survives a
    non-default base: GitHub reports no linked issues for a stacked PR even
    though its body still opens with ``Closes #N``.

    The pattern deliberately over-matches — prose that happens to read "fixes
    #12" counts, because GitHub counts it too.

    Args:
        body: Raw PR body text.

    Returns:
        The distinct references, lowercased and sorted, so two bodies declaring
        the same closures in a different order compare equal.
    """
    return tuple(sorted({
        match.group(1).lower()
        for match in _CLOSING_DIRECTIVE_RE.finditer(body)
    }))


def _summary_closure(body: str) -> int:
    """Return the single distinct primary closure shared by both authors."""
    numbers = _primary_closures(body)
    try:
        return int(next(iter(numbers))) if len(numbers) == 1 else 0
    except ValueError:
        return 0  # an unrepresentable number cannot supply dispatch authority


class PRBodyProvenance(NamedTuple):
    """What dispatch pins about the PR body it handed one fixer.

    None of it can be recovered at harvest time: by then the live body may have
    been replaced by this run or edited by a human, and either reading would
    defeat the check it feeds.

    Attributes:
        digest: :func:`_pr_body_digest` of the body as dispatch read it.
        summary_closes: The single primary issue under Summary. The
            replacement must declare the same one outside code blocks.
        closes: Every closure :func:`_declared_closures` found in it. The
            replacement must declare exactly the same set.
        truncated: Whether dispatch supplied only part of the PR body.
            Older dispatches could cut the copy supplied to the fixer.
    """

    digest: str
    summary_closes: int
    closes: tuple[str, ...]
    truncated: bool

    def as_marker_field(self) -> dict[str, object]:
        """Return this provenance as the marker's ``pr_body`` value.

        Returns:
            A JSON-serialisable mapping carrying every field.
        """
        return {
            "digest": self.digest,
            "summary_closes": self.summary_closes,
            "closes": list(self.closes),
            "truncated": self.truncated,
        }

    @classmethod
    def from_marker(cls, value: object) -> "PRBodyProvenance | None":
        """Rebuild provenance from a marker field, or reject it.

        Strict rather than best-effort: every field gates a remote write with no
        undo, so a half-typed block withholds the revision instead of being
        partially trusted. The rules live in ``pipeline`` beside the rest of the
        marker schema and are called rather than restated, so reconcile and the
        harvest cannot disagree about which markers carry a usable contract.

        Args:
            value: The marker's ``pr_body`` field, of unknown shape.

        Returns:
            The provenance, or ``None`` when the field is absent or malformed.
        """
        if not pipeline.valid_pr_body_provenance(value):
            return None
        block = cast("dict[str, object]", value)
        return cls(
            digest=cast("str", block["digest"]),
            summary_closes=cast("int", block["summary_closes"]),
            closes=tuple(cast("list[str]", block["closes"])),
            truncated=cast("bool", block["truncated"]),
        )


def _pr_body_provenance(body: str, *, truncated: bool) -> PRBodyProvenance | None:
    """Pin the closure contract and fingerprint of one PR body at dispatch.

    Read through :func:`_normalized_pr_body` because that is the form the
    candidate is reduced to before it is compared against this. The two readings
    agree today whether or not this call is here; it is here so they still agree
    if normalisation ever gains a rule, since a divergence would not fail — it
    would pin a contract no replacement can satisfy and silently switch the path
    off for that PR.

    Args:
        body: The complete PR body dispatch read.
        truncated: Whether the fixer received only part of that body.

    Returns:
        The provenance, or ``None`` when the body declares no ``Closes #N``
        under ``## Summary``. Nothing can then hold a replacement to the
        original contract, so the dispatch pins nothing and the harvest
        withholds any revision the engine offers.
    """
    normalized = _normalized_pr_body(body)
    summary_closes = _summary_closure(normalized)
    if not summary_closes:
        return None
    return PRBodyProvenance(
        digest=_pr_body_digest(normalized),
        summary_closes=summary_closes,
        closes=_declared_closures(normalized),
        truncated=truncated,
    )


def _fixer_body_revision(
    *,
    wt_dir: str,
    dispatch_id: str,
    current_head: str,
    provenance: PRBodyProvenance | None,
    live_body: str | None,
    verification_unconfigured: bool = False,
) -> tuple[str, str]:
    """Classify the fixer's candidate replacement PR body.

    The engine is instructed to hand the controller a candidate and the
    controller decides. Every rejection is a state the published fix comment
    names, because ``gh pr edit`` replaces the whole body and the pipeline has
    no undo: a body left alone with a stated reason is always recoverable, and a
    wrong body pushed live is not.

    Args:
        wt_dir: The fixer's worktree directory.
        dispatch_id: This run's dispatch id; the candidate must be stamped with
            it to prove the file was written by this engine rather than carried
            in by the branch checkout.
        current_head: The local commit the replacement must describe.
        provenance: What dispatch pinned about the body it handed the engine, or
            ``None`` on a marker that pinned nothing.
        live_body: The PR's body point-read at harvest, or ``None`` when it
            could not be read.
        verification_unconfigured: Include the dispatch's warning even if the
            fixer supplies no replacement; retain historical warnings too.

    Returns:
        ``(state, body)``. ``state`` is ``""`` when there is no candidate at all
        (the normal case), ``"ready"`` for a publishable fixer replacement,
        ``"warning-only"`` for the controller's warning prefix, and
        otherwise the reason it may not: ``"unreadable"``, ``"oversized"``,
        ``"unstamped"``, ``"stale-head"``, ``"unavailable"``, ``"truncated"``,
        ``"closure-drift"``, ``"invalid"``, or ``"conflict"``. Each names its own
        cause, because the comment this feeds is the next reviewer's handoff:
        reporting an empty body for a file that was too large or could not be
        read would send the reviewer to the wrong cause.
    """
    path = os.path.join(wt_dir, _PR_BODY_REVISION_FILE)
    try:
        with open(path, encoding="utf-8", opener=publication.regular_opener) as fh:
            # Bounded read, not a bounded check: see _PR_BODY_REVISION_READ_LIMIT.
            text = fh.read(_PR_BODY_REVISION_READ_LIMIT + 1)
    except FileNotFoundError:
        if entry_present(path) is not False:
            return "unreadable", ""
        if not verification_unconfigured and not (
            live_body is not None and pipeline.VERIFICATION_WARNING in live_body
        ):
            return "", ""
        if live_body is None:
            return "unavailable", ""
        # This is a controller prefix to the freshly read live body, not an
        # engine rewrite. It needs no issue closure or dispatch-time story
        # provenance; the write gate rechecks this exact live snapshot.
        body = _normalized_pr_body(pipeline.with_verification_warning(
            live_body, required=True,
        ))
        if len(body) > _PR_BODY_MAX_CHARS or len(body.encode()) > _PR_BODY_MAX_CHARS:
            return "oversized", ""
        return "warning-only", body
    except (OSError, UnicodeDecodeError):
        # Present but unusable is not the same as absent: report it rather than
        # letting an unreadable revision pass as "the fixer wrote nothing".
        return "unreadable", ""
    if len(text) > _PR_BODY_REVISION_READ_LIMIT:
        return "oversized", ""

    # Ordered so the published reason is the true one: whose file this is, then
    # what the controller knows about the body, then the body's own content. A
    # leftover from an earlier run reported as a marker problem, or a well-formed
    # body reported as malformed, is a diagnosis a reviewer would act on.
    lines = text.splitlines()
    head_line = lines[1].strip() if len(lines) > 1 else ""
    if (
        not lines
        or lines[0].strip() != f"{_PR_BODY_REVISION_STAMP} {dispatch_id}"
        or not head_line.startswith(_PR_BODY_REVISION_HEAD_STAMP)
    ):
        return "unstamped", ""
    declared_head = head_line[len(_PR_BODY_REVISION_HEAD_STAMP):].strip().lower()
    if not declared_head or declared_head != current_head.lower():
        return "stale-head", ""

    if live_body is None or provenance is None:
        return "unavailable", ""
    if provenance.truncated:
        # The engine saw a prefix and was asked for a whole document. Nothing
        # downstream can tell a deliberate rewrite from the silent loss of a
        # section that sat past the cut.
        return "truncated", ""

    envelope = text.split("\n", 2)
    body = _normalized_pr_body(envelope[2] if len(envelope) == 3 else "")
    if not body:
        return "invalid", ""
    body, closure_reason = _supply_primary_closure(body, provenance.summary_closes)
    if closure_reason:
        return "closure-drift", ""
    body = _with_metadata_notice(body, _pr_layout_notice(body))
    # An accepted replacement can repair an existing implementation notice.
    # Unrelated fixer-only reports do not acquire a new evidence obligation.
    if any(_IMPLEMENTATION_EVIDENCE_WARNING in _split_pr_warning_prefix(report)[0]
           for report in (body, live_body)):
        body = _with_implementation_evidence_notice(body)
    body = _normalized_pr_body(pipeline.with_verification_warning(
        body, required=verification_unconfigured
        or pipeline.VERIFICATION_WARNING in live_body,
    ))
    # Both readings of the limit, because GitHub documents neither: see
    # _PR_BODY_MAX_CHARS. Reported as its own cause rather than as a section
    # failure — the body may be perfectly well formed and simply too long.
    if (
        len(body) > _PR_BODY_MAX_CHARS
        or len(body.encode()) > _PR_BODY_MAX_CHARS
    ):
        return "oversized", ""
    # Preserve both primary authority and every additional closing directive.
    # Presentation flexibility must not change which issues merging will close.
    if (
        _summary_closure(body) != provenance.summary_closes
        or _declared_closures(body) != provenance.closes
    ):
        return "closure-drift", ""
    if not _pr_body_matches_guidelines(body, provenance.summary_closes):
        return "invalid", ""

    live = _normalized_pr_body(live_body)
    # Identity first, conflict second. A retry after a landed edit whose comment
    # post failed finds the live body already replaced; checked the other way
    # round, that reads as a conflict — the harvest reporting its own write as
    # somebody else's edit.
    #
    # This does collapse an ABA: a human who independently wrote a byte-identical
    # body is credited to this run in the comment. That is accepted rather than
    # solved, because the two states are the same bytes — the gate exists to stop
    # content loss, and there is none to stop when the live body already *is* the
    # candidate. Telling them apart would need a write receipt that could only
    # ever change one sentence of prose.
    if live == body:
        return "ready", body
    if _pr_body_digest(live) != provenance.digest:
        return "conflict", ""
    return "ready", body


class ImplementationPRMetadata(NamedTuple):
    """Authored content and the mechanical decision retained for publication."""

    title: str
    body: str
    outcome: str
    reason: str
    notice: str
    normalizations: tuple[str, ...]
    controller_reference: bool = False


class PRMetadataInvalid(ValueError):
    """Readable source cannot safely authorize initial publication."""


def _read_engine_pr_metadata(wt_dir: str, issue_number: int) -> ImplementationPRMetadata:
    """Recover title independently; distinguish absent content from I/O failure."""
    path = os.path.join(wt_dir, _PR_BODY_SOURCE_FILE)
    reason = ""
    try:
        with open(path, "rb", opener=publication.regular_opener) as fh:
            raw = fh.read()
    except FileNotFoundError:
        if os.path.lexists(path):
            raise  # an existing dangling link is an I/O failure
        raw = b""
        reason = "source artifact absent"
    title_raw, _, body_raw = raw.partition(b"\n")
    try:
        title = title_raw.decode("utf-8").strip()
    except UnicodeDecodeError:
        title = ""
    fallback_title, fallback_body = _fallback_implementation_pr_metadata(issue_number)
    title = title or fallback_title
    try:
        body = body_raw.decode("utf-8")
    except UnicodeDecodeError:
        body = ""
        reason = "body is not decodable as UTF-8"
    normalizations = ("CRLF to LF",) if "\r\n" in body else ()
    body = body.replace("\r\n", "\n")
    # The envelope's blank separator is not part of the report. Do not strip
    # line-end whitespace: two trailing spaces can be a Markdown hard break.
    if body.startswith("\n"):
        body = body[1:]
    if not body.strip():
        reason = reason or "body is empty"
        notice = (
            "> **Metadata/layout notice:** Authored PR metadata unavailable: "
            + reason + ". No verification results are claimed."
        )
        return ImplementationPRMetadata(
            title, fallback_body, "unavailable", reason, notice, normalizations,
        )
    authored_body = body
    body, reason = _supply_primary_closure(body, issue_number)
    reason = reason or _pr_body_validation_reason(body, issue_number)
    return ImplementationPRMetadata(
        title, body, "invalid" if reason else "authored", reason,
        _pr_layout_notice(body) if not reason else "", normalizations,
        controller_reference=body != authored_body,
    )


def _pr_publication_path(wt_dir: str, number: int, kind: str = "issue") -> str:
    """Keep a small publication record outside disposable engine scratch."""
    dispatch_id = _read_dispatch_id(wt_dir)
    basename = os.path.basename(_harvest_evidence_path(
        os.path.dirname(wt_dir), kind, number, dispatch_id,
    ))
    return os.path.join(os.path.dirname(wt_dir), ".pr-publications", basename)


def _record_pr_metadata(
    wt_dir: str, number: int, metadata: dict[str, object], *,
    kind: str = "issue", source_file: str = _PR_BODY_SOURCE_FILE,
) -> None:
    """Retain original bytes and decision before create, escalation, or cleanup.

    Atomic individual replacements leave the original worktree as retry owner
    until every write succeeds. A later handoff reads only the decision notice;
    it never replays the staged title or report over an existing PR.
    """
    archive = _pr_publication_path(wt_dir, number, kind)
    os.makedirs(archive, exist_ok=True)
    source = os.path.join(wt_dir, source_file)
    if os.path.lexists(source) and not _replace_evidence_file(
        archive, source_file, lambda partial: _copy_regular_evidence(source, partial),
    ):
        raise OSError("could not retain authored PR source")
    decision = json.dumps(metadata, ensure_ascii=False, indent=2) + "\n"

    def write_decision(path: str) -> None:
        with open(path, "w", encoding="utf-8", opener=publication.regular_opener) as fh:
            fh.write(decision)

    if not _replace_evidence_file(wt_dir, ".pr-metadata-decision.json", write_decision):
        raise OSError("could not record PR metadata decision")
    if not _replace_evidence_file(archive, "decision.json", write_decision):
        raise OSError("could not retain PR metadata decision")


def _implementation_metadata_notice(wt_dir: str, issue_number: int) -> str:
    """Load this dispatch's notice for recovery without reading stale content."""
    try:
        path = os.path.join(_pr_publication_path(wt_dir, issue_number), "decision.json")
        with open(path, encoding="utf-8", opener=publication.regular_opener) as fh:
            decision = json.load(fh)
    except FileNotFoundError:
        if os.path.lexists(os.path.join(wt_dir, ".pr-metadata-decision.json")):
            raise  # this handoff owes a retained record; do not drop its notice
        return ""  # legacy handoff with no metadata decision
    if not isinstance(decision, dict) or not isinstance(decision.get("notice"), str):
        raise ValueError("invalid PR publication decision")
    return decision["notice"]


def _implementation_pr_create_args(
    wt_dir: str, issue_number: int, *, verification_unconfigured: bool = False,
) -> list[str]:
    """Stage authored metadata; I/O retries and invalid control data escalates."""
    metadata = _read_engine_pr_metadata(wt_dir, issue_number)
    body = _with_metadata_notice(metadata.body, metadata.notice)
    body = _with_implementation_evidence_notice(body)
    body = pipeline.with_verification_warning(body, required=verification_unconfigured)
    if len(body) > _PR_BODY_MAX_CHARS or len(body.encode()) > _PR_BODY_MAX_CHARS:
        metadata = metadata._replace(
            outcome="invalid", reason="body with notices exceeds the publication limit",
        )
    _record_pr_metadata(wt_dir, issue_number, dict(metadata._asdict()))
    if metadata.outcome == "invalid":
        raise PRMetadataInvalid(metadata.reason)
    body_file = os.path.join(wt_dir, _PR_CREATE_BODY_FILE)
    with open(body_file, "w", encoding="utf-8", newline="", opener=publication.regular_opener) as fh:
        fh.write(body)
    return ["--title", metadata.title, "--body-file", body_file]


def _start_provider_cooldown(
    *,
    number: int,
    stage: str,
    engine: str,
    result_raw: str,
    failure_class: str,
    dispatch_id: str,
    wt_root: str,
    tick_log: TickLog | None,
    cooldown_seconds: int,
    reset_buffer_seconds: int,
) -> float | None:
    """Persist the provider-domain cooldown a transient engine result implies.

    Both writer stages share one domain per engine route, so a known limit
    holds back queued implementers and fixers on that provider, whatever the
    harvested item's own outcome.

    Returns:
        The persisted deadline, or ``None`` after logging
        ``cooldown_state_error`` when the state could not be written. The caller
        then retains custody so a later tick records the limit before any
        transition.
    """
    try:
        result_obj: object = json.loads(result_raw)
    except json.JSONDecodeError:
        result_obj = None
    cooldown_until = transient_cooldown_until(
        result_obj, now=time.time(),
        cooldown_seconds=cooldown_seconds,
        reset_buffer_seconds=reset_buffer_seconds,
    )
    try:
        EngineCooldowns(wt_root).start(
            _engine_quota_domain(engine), until=cooldown_until, reason=failure_class,
        )
    except (OSError, ValueError):
        if tick_log:
            tick_log.log(
                pr=number, phase="harvest", stage=stage,
                action="cooldown_state_error",
                reason="failed to persist transient engine cooldown",
                dispatch_id=dispatch_id,
                details={"domain": engine},
            )
        return None
    return cooldown_until


def _handle_transient_engine_result(
    *,
    entity: str,
    number: int,
    config: pipeline.StageConfig,
    pre_label: str,
    engine: str,
    result_raw: str,
    harvest_result: dict[str, object],
    dispatch_id: str,
    wt_root: str,
    wt_dir: str,
    tick_log: TickLog | None,
    attempts: Attempts | None,
    transient_cooldown_seconds: int = DEFAULT_TRANSIENT_COOLDOWN_SECONDS,
    transient_cooldown_reset_buffer_seconds: int = (
        TRANSIENT_COOLDOWN_RESET_BUFFER_SECONDS
    ),
) -> bool:
    """Persist cooldown and apply the shared transient retry transition.

    Both of this path's terminal transitions to ``ai:needs-human-decision``
    publish an explanation before the label moves. A spent retry budget gates its
    relabel on the post — and bounds the failure through
    :func:`_bound_failed_harvest`, so a permanently failing post terminates at
    the attempt cap rather than retrying forever behind a marker that keeps
    pinning its admission slot.
    A failed attempt-counter write cannot gate: the budget that would bound the
    retry is exactly what failed to persist, so its post is best-effort and a
    miss is logged as ``escalation_comment_failed``.

    Returns ``False`` when cooldown or label persistence fails, or when the
    exhaustion escalation could not be published, leaving the in-flight label and
    scratch evidence intact for a later tick.
    """
    failure_class = str(harvest_result.get("failure_class", "quota_or_limit"))
    cooldown_until = _start_provider_cooldown(
        number=number, stage=config.stage, engine=engine, result_raw=result_raw,
        failure_class=failure_class, dispatch_id=dispatch_id, wt_root=wt_root,
        tick_log=tick_log, cooldown_seconds=transient_cooldown_seconds,
        reset_buffer_seconds=transient_cooldown_reset_buffer_seconds,
    )
    if cooldown_until is None:
        return False

    next_attempt = attempts.read(number) + 1 if attempts is not None else 1
    exhausted = next_attempt >= pipeline.MAX_DISPATCH_ATTEMPTS
    target_label = pipeline.LABEL_NEEDS_HUMAN if exhausted else pre_label
    if exhausted:
        # Record the decision before the transition starts, so a failed or
        # interrupted archive move resumes this same exhaustion next tick
        # instead of re-entering ordinary harvest and publishing a
        # contradictory outcome under the pipeline's own terminal label. The
        # record is a required gate: without it a failed archive move would
        # resume as a held-completion replay.
        if not _record_terminal_intent(
            wt_root, entity, number, dispatch_id, config.stage,
            kind="transient_exhausted",
            failure_class=failure_class,
            attempt=next_attempt,
        ):
            if tick_log:
                tick_log.log(
                    pr=number, phase="harvest", stage=config.stage,
                    action="terminal_intent_failed",
                    reason=(
                        "transient-exhaustion decision not durably recorded; "
                        "transition not started"
                    ),
                    dispatch_id=dispatch_id,
                )
            return False
        return _complete_transient_exhaustion(
            n=number,
            entity=entity,
            wt_dir=wt_dir,
            wt_root=wt_root,
            dispatch_id=dispatch_id,
            stage=config.stage,
            failure_class=failure_class,
            attempt=next_attempt,
            attempts=attempts,
            tick_log=tick_log,
        )
    if not _converge_pipeline_labels(
        entity, number, target_label,
        tick_log=tick_log, phase="harvest", stage=config.stage,
    ):
        return False
    if attempts is not None:
        try:
            attempts.incr(number)
        except OSError:
            if tick_log:
                tick_log.log(
                    pr=number, phase="harvest", stage=config.stage,
                    action="attempt_state_error",
                    reason="failed to persist transient attempt count",
                    dispatch_id=dispatch_id,
                    details={"attempt": next_attempt},
                )
            # Publish before the relabel, but — unlike the exhaustion path
            # above — do not gate on it. The retry budget is exactly what failed
            # to persist here, so a blocked transition could never be bounded
            # and would pin the admission slot forever. Same fail-open shape as
            # the attempt cap: the label is the load-bearing signal, the comment
            # is the explanation, and the miss is logged.
            posted = _post_harvest_comment(
                entity=entity,
                number=number,
                wt_root=wt_root,
                dispatch_id=dispatch_id,
                comment_body=pipeline.render_transient_escalation_comment(
                    stage=config.stage,
                    outcome=pipeline.OUTCOME_ATTEMPT_STATE_ERROR,
                    failure_class=failure_class,
                ),
                kind=_ESCALATION_COMMENT_KIND,
                target_label=pipeline.LABEL_NEEDS_HUMAN,
            )
            if not posted and tick_log:
                tick_log.log(
                    pr=number, phase="harvest", stage=config.stage,
                    action="escalation_comment_failed",
                    reason="escalating to the terminal label without an explanation",
                    dispatch_id=dispatch_id,
                )
            _converge_pipeline_labels(
                entity, number, pipeline.LABEL_NEEDS_HUMAN,
                tick_log=tick_log, phase="harvest", stage=config.stage,
            )
            return False
    if tick_log:
        # The exhausted path logs inside _complete_transient_exhaustion; this
        # tail is the revert path only.
        tick_log.log(
            pr=number, phase="harvest", stage=config.stage,
            action="transient_revert",
            reason=failure_class,
            dispatch_id=dispatch_id,
            details={
                "attempt": next_attempt,
                "cooldown_until": cooldown_until,
                "domain": _engine_quota_domain(engine),
                "failure_class": failure_class,
            },
        )
    return True


def _implementation_issue_clear(number: int, tick_log: TickLog | None) -> bool:
    """Check the originating issue immediately before each handoff write."""
    try:
        issue = gh_json("issue", "view", str(number), "--json", "state,labels")
    except (subprocess.CalledProcessError, OSError, ValueError):
        issue = None
    labels = _pipeline_labels(issue)
    if labels is None or issue.get("state") not in ("OPEN", "CLOSED"):
        action, reason = "gh_failed", "cannot verify issue state and labels for PR handoff"
    elif pipeline.HOLD_LABELS.intersection(labels):
        action, reason = "workflow_hold_retained", "issue hold blocks PR handoff"
    elif issue["state"] == "CLOSED":
        action, reason = "cleanup_skipped", "issue closed during PR handoff"
    else:
        return True
    if tick_log:
        tick_log.log(pr=number, phase="harvest", stage="implement", action=action, reason=reason)
    return False


def _implementation_handoff_pr(
    branch: str, publisher: publication.Publisher,
) -> int | None:
    """Return the PR to verify, or None only when creation is still permitted."""
    pinned = publisher.state.get("handoff_pr")
    if type(pinned) is int:
        return pinned

    # After an interrupted create, an open-only search can hide the original
    # behind a replacement. Two results already prove the lookup is ambiguous.
    recovering = pinned == "creating"
    listed = gh_json(
        "pr", "list", "--head", branch,
        *(("--state", "all", "--limit", "2") if recovering else ("--state", "open")),
        "--json", "number,isCrossRepository",
    )
    if not isinstance(listed, list):
        raise ValueError("Unreadable PR handoff lookup.")
    if recovering and len(listed) != 1:
        raise publication.Refused(
            f"Cannot identify a unique PR after attempting creation on {branch}. "
            "Check open, closed and merged PRs before retrying."
        )
    for item in listed:
        if (not isinstance(item, dict) or type(item.get("isCrossRepository")) is not bool
                or type(item.get("number")) is not int or item["number"] <= 0):
            raise ValueError("Invalid PR identity in handoff lookup.")
        if not item["isCrossRepository"]:
            return item["number"]
    if recovering:
        raise publication.Refused(f"Cannot recover a same-repository PR on {branch}.")
    return None


def _reconciled_writer_marker(
    wt_dir: str, decision: dict[str, object], stage: str, tick_log: TickLog | None,
) -> dict | None:
    """Require the exact marker that passed validation and completion checks."""
    try:
        marker = publication.read(Path(wt_dir, "dispatch.json"))
        if (isinstance(marker, dict)
                and pipeline.review_reports.canonical(marker) == decision.get("reconciled_marker")
                and (stage != "implement" or marker["base_ref"] == marker["base_ref"].strip())):
            return marker
    except (OSError, ValueError, RecursionError):
        pass
    if tick_log:
        tick_log.log(
            pr=decision["pr_number"], phase="harvest", stage=stage, action="corrupt_marker_escalate",
            reason="dispatch marker unavailable, invalid or changed since reconciliation",
        )
    return None


def _harvest_one_implementer(
    decision: dict[str, object],
    wt_root: str,
    tick_log: TickLog | None = None,
    attempts: Attempts | None = None,
    *,
    transient_cooldown_seconds: int = DEFAULT_TRANSIENT_COOLDOWN_SECONDS,
    transient_cooldown_reset_buffer_seconds: int = (
        TRANSIENT_COOLDOWN_RESET_BUFFER_SECONDS
    ),
) -> None:
    """Process a completed implementer harvest: read result, create PR or escalate.

    Reads ``result.json`` from the issue's worktree, calls
    ``pipeline.harvest_implementation``, and executes the prescribed side effects:
    ``create_pr`` → create or resume the PR, relabel and clean up issue scratch;
    ``escalate`` → publish the reason and relabel to ``ai:needs-human-decision``.

    On any ``gh`` failure, the marker and scratch survive for the next tick.
    """
    n = decision.get("pr_number")
    if not isinstance(n, int):
        return

    wt_dir = os.path.join(wt_root, f"issue-{n}")
    # See _harvest_one_fixer: a published cap escalation owns the outcome.
    if _resume_terminal_escalation(n, "issue", wt_dir, attempts, tick_log, "implement"):
        return

    result_path = os.path.join(wt_dir, "result.json")
    try:
        with open(result_path, encoding="utf-8", opener=publication.regular_opener) as fh:
            result_raw = fh.read()
    except (OSError, UnicodeError):
        return  # Unreadable result. Leave the marker and retry next tick.

    marker = _reconciled_writer_marker(wt_dir, decision, "implement", tick_log)
    if marker is None:
        return

    pre_label = marker["pre_label"]
    base_ref = marker["base_ref"]
    dispatch_id = marker["dispatch_id"]
    engine = marker["engine"]
    verification_unconfigured = marker.get("verification_unconfigured") is True
    permission_policy = marker.get("permission_policy")
    permission_mode = marker.get("permission_mode")
    verify_tools = marker.get("verify_tools")

    try:
        harvest_result = pipeline.harvest_implementation(
            engine=engine,
            verification_unconfigured=verification_unconfigured,
            result=result_raw,
            pre_label=pre_label,
        )
    except Exception:
        # Cap persistent parse errors to avoid infinite retries.
        if attempts is not None:
            _bound_failed_harvest(
                n,
                "issue",
                _IMPLEMENTER_CONFIG.in_flight_label,
                wt_dir,
                attempts,
                tick_log,
                _IMPLEMENTER_CONFIG.stage,
            )
        return  # helper crashed — leave marker, retry next tick

    harvest_action = str(harvest_result.get("action", ""))
    harvest_label = str(harvest_result.get("label", ""))
    _log_engine_result_summary(
        tick_log=tick_log,
        number=n,
        stage="implement",
        dispatch_id=dispatch_id,
        result_raw=result_raw,
        harvest_result=harvest_result,
        harvest_action=harvest_action,
        harvest_label=harvest_label,
        engine=engine,
    )
    skip_cleanup = False
    archive_dir = ""

    if harvest_action == "create_pr":
        head_branch = f"agent/issue-{n}"

        candidate = harvest_result["candidate"]
        handoff = None
        handoff_labels: set[str] = set()
        operation = "gh pr list (handoff resume)"
        try:
            publisher = writer_publication(wt_root, wt_dir, marker)
            existing_pr = _implementation_handoff_pr(head_branch, publisher)
            if not existing_pr:
                pr_metadata_args = _implementation_pr_create_args(
                    wt_dir, n, verification_unconfigured=verification_unconfigured,
                )
            operation = "publish implementation"
            if existing_pr and publisher.state["status"] == "pending":
                raise publication.Refused("An open PR already uses the implementation branch.")
            if existing_pr:
                # Verify the exact PR before touching its notices or labels.
                handoff, handoff_labels = publisher.check_pr(existing_pr, candidate, with_body=True)
            publisher.publish(candidate)
            if existing_pr:
                pr_number = existing_pr
            else:
                if not _implementation_issue_clear(n, tick_log):
                    return
                publisher.begin_pr()
                operation = "gh pr create"
                pr_url = gh_text(
                    "pr", "create",
                    "--head", head_branch,
                    "--base", base_ref,
                    *pr_metadata_args,
                )
                pr_number = int(os.path.basename(pr_url.rstrip("/")))
            publisher.bind_pr(pr_number)
            operation = "gh pr view (implementation handoff)"
            metadata_notice = _implementation_metadata_notice(wt_dir, n)
            if verification_unconfigured or existing_pr:
                # Recovery already read the PR before adoption. A new PR
                # starts with no workflow labels. Reconcile any change.
                if handoff is None:
                    handoff, handoff_labels = publisher.check_pr(pr_number, candidate, with_body=True)
                    if handoff_labels:
                        return
                warning_state = _ensure_implementation_warning(
                    issue_number=n, number=pr_number, snapshot=handoff,
                    wt_root=wt_root, dispatch_id=dispatch_id, tick_log=tick_log,
                    verification_unconfigured=verification_unconfigured,
                    metadata_notice=metadata_notice, publisher=publisher,
                )
                if warning_state in ("held", "issue-blocked"):
                    return  # A hold cannot consume the retry budget.
                skip_cleanup = warning_state != "clear"
            if not skip_cleanup and publisher.confirm_pr(pr_number, candidate) != handoff_labels:
                return  # Reconcile a changed workflow on the next tick.
        except publication.Held:
            return
        except publication.Refused as exc:
            harvest_action = "escalate"
            harvest_label = pipeline.LABEL_NEEDS_HUMAN
            harvest_result["reason"] = str(exc)
            skip_cleanup = True
        except PRMetadataInvalid as exc:
            harvest_action = "escalate"
            harvest_label = pipeline.LABEL_NEEDS_HUMAN
            harvest_result["reason"] = f"PR metadata: {exc}"
            skip_cleanup = True
        except (OSError, ValueError) as exc:
            if tick_log:
                tick_log.log(pr=n, phase="harvest", stage="implement",
                             action="pr_metadata_retry", reason=str(exc),
                             dispatch_id=dispatch_id)
            skip_cleanup = True
        except subprocess.CalledProcessError as exc:
            _log_side_effect_failure(
                tick_log=tick_log,
                number=n,
                stage="implement",
                dispatch_id=dispatch_id,
                operation=operation,
                exc=exc,
            )
            skip_cleanup = True

        if not skip_cleanup:
            # Preserve the workflow of a PR that has already progressed.
            if not handoff_labels:
                if not _implementation_issue_clear(n, tick_log):
                    return
                try:
                    relabel("pr", pr_number, "", pipeline.LABEL_IMPLEMENTED)
                except subprocess.CalledProcessError:
                    skip_cleanup = True
            if not skip_cleanup:
                # Converge the issue to NO pipeline label. Removing only
                # ai:implementing would leave a dual-label ai:available
                # behind (partial dispatch transition) and let the next
                # tick launch a second implementer over the created PR.
                # A failed convergence must retain the marker and attempt
                # state: with the issue possibly still ai:available, only
                # the marker's dispatch dedup blocks a duplicate engine,
                # so the bounded-harvest path retries the whole handoff.
                if not _converge_pipeline_labels(
                    "issue", n, "",
                    tick_log=tick_log, phase="harvest",
                    stage=_IMPLEMENTER_CONFIG.stage,
                ):
                    if tick_log:
                        tick_log.log(
                            pr=n,
                            phase="harvest",
                            stage=_IMPLEMENTER_CONFIG.stage,
                            action="side_effect_failed",
                            reason=(
                                "converge issue labels after PR creation"
                            ),
                            dispatch_id=dispatch_id,
                        )
                    skip_cleanup = True
                elif attempts is not None:
                    attempts.clear(n)

    if harvest_action == "escalate":
        comment_body = pipeline.render_implementation_escalation_comment(
            result=result_raw,
            sentinel=harvest_result.get("sentinel"),
            reason=str(harvest_result.get("reason", "")),
            permission_mode=permission_mode,
            verify_tools=verify_tools,
            engine=engine,
            permission_policy=permission_policy,
            evidence_path=_harvest_evidence_path(wt_root, "issue", n, dispatch_id),
        )
        # Record the decision before the transition starts, so a failed or
        # interrupted archive move resumes this same escalation next tick
        # instead of re-entering ordinary harvest and publishing the completed
        # outcome as a held result under the pipeline's own terminal label.
        # The record is a required gate: without it a failed archive move
        # would resume as a held-completion replay.
        if not _record_terminal_intent(
            wt_root, "issue", n, dispatch_id, _IMPLEMENTER_CONFIG.stage,
            kind="escalate",
            harvest_label=harvest_label,
            comment_body=comment_body,
        ):
            if tick_log:
                tick_log.log(
                    pr=n, phase="harvest", stage=_IMPLEMENTER_CONFIG.stage,
                    action="terminal_intent_failed",
                    reason=(
                        "escalation decision not durably recorded; "
                        "transition not started"
                    ),
                    dispatch_id=dispatch_id,
                )
            return
        _complete_escalate_transition(
            n=n,
            entity="issue",
            wt_dir=wt_dir,
            wt_root=wt_root,
            dispatch_id=dispatch_id,
            stage=_IMPLEMENTER_CONFIG.stage,
            harvest_label=harvest_label,
            comment_body=comment_body,
            attempts=attempts,
            tick_log=tick_log,
        )
        return

    elif harvest_action == "retry":
        if not _handle_transient_engine_result(
            entity="issue",
            number=n,
            config=_IMPLEMENTER_CONFIG,
            pre_label=pre_label,
            engine=engine,
            result_raw=result_raw,
            harvest_result=harvest_result,
            dispatch_id=dispatch_id,
            wt_root=wt_root,
            wt_dir=wt_dir,
            tick_log=tick_log,
            attempts=attempts,
            transient_cooldown_seconds=transient_cooldown_seconds,
            transient_cooldown_reset_buffer_seconds=(
                transient_cooldown_reset_buffer_seconds
            ),
        ):
            return

    if skip_cleanup:
        _bound_failed_harvest(
            n, "issue", _IMPLEMENTER_CONFIG.in_flight_label, wt_dir, attempts,
            tick_log, _IMPLEMENTER_CONFIG.stage,
        )
        return
    if harvest_action == "create_pr" and tick_log:
        tick_log.log(
            pr=n, phase="harvest", stage="implement", action="pr_handoff",
            reason="PR handoff confirmed after issue custody convergence",
            engine=engine, dispatch_id=dispatch_id,
            details={"issue_number": n, "pr_number": pr_number,
                     "created": existing_pr is None},
        )
    if archive_dir and not _finalize_harvest_archive(
        wt_dir,
        archive_dir,
        number=n,
        stage=_IMPLEMENTER_CONFIG.stage,
        phase="harvest",
        dispatch_id=dispatch_id,
        tick_log=tick_log,
    ):
        if tick_log:
            tick_log.log(
                pr=n,
                phase="harvest",
                stage=_IMPLEMENTER_CONFIG.stage,
                action="archive_failed",
                reason="retaining scratch after implementer escalation",
                dispatch_id=dispatch_id,
            )
        return
    cleanup_scratch(wt_dir)


def harvest_implementers(
    tick_log: TickLog | None = None,
    target: tuple[str, int] | None = None,
    *,
    wt_root: str | None = None,
    transient_cooldown_seconds: int = DEFAULT_TRANSIENT_COOLDOWN_SECONDS,
    transient_cooldown_reset_buffer_seconds: int = (
        TRANSIENT_COOLDOWN_RESET_BUFFER_SECONDS
    ),
) -> bool:
    """Harvest finished implementer engines.

    Args:
        tick_log: Tick log handle, or ``None``.
        target: Optional ``(type, number)`` to restrict to a single item.
        wt_root: Worktree root directory, or ``None`` to resolve
            :data:`WT_ROOT` at call time.
        transient_cooldown_seconds: Provider cooldown after a transient
            result that names no reset time. The tick passes its validated
            value; the default serves direct callers.
        transient_cooldown_reset_buffer_seconds: Margin added to a reset time
            the transient result names.

    Returns:
        ``True`` if reconciliation succeeded, ``False`` if enumeration
        failed and DISPATCH should be gated.
    """
    if wt_root is None:
        wt_root = WT_ROOT
    attempts = Attempts(wt_root, _IMPLEMENTER_CONFIG.attempts_key_prefix)
    try:
        decisions, enum_ok = reconcile_engine(
            _IMPLEMENTER_CONFIG, tick_log, target,
            wt_root=wt_root, attempts=attempts,
        )
    except subprocess.CalledProcessError:
        return False

    transition_ok = _execute_reconcile_actions(
        decisions, _IMPLEMENTER_CONFIG, wt_root, tick_log, attempts,
    )

    # Process harvest decisions — read result.json, create PR / escalate
    for decision in decisions:
        action = str(decision.get("action", ""))
        if action == "harvest":
            _harvest_one_implementer(
                decision, wt_root, tick_log, attempts,
                transient_cooldown_seconds=transient_cooldown_seconds,
                transient_cooldown_reset_buffer_seconds=(
                    transient_cooldown_reset_buffer_seconds
                ),
            )

    return enum_ok and transition_ok


# Controller-owned receipts proving a harvest comment already landed.
#
# The reviewer dedupes against the PR's comment history because its comment
# doubles as the iteration counter and must be exact. Fixer comments also feed
# authenticated re-review context, but their publication and escalation comments
# need only local replay-safety across a harvest's own
# retry window. A local receipt covers that window without adding a `gh` read
# whose failure would stall the harvest.
#
# The receipts live under WT_ROOT and *not* inside the item's scratch: a fixer
# worktree includes the staged PR, so anything stored there
# is author-controlled — a tracked file at the receipt path would forge the
# "comment landed" proof and let the label move with nothing published. WT_ROOT
# is controller-owned (the same place `.iter` and `.harvest-evidence` live) and
# is scanned only for `pr-`/`issue-` prefixed entries, so a dotted subdirectory
# is inert there.
#
# Because a receipt now outlives the scratch it is keyed to the marker's
# `dispatch_id` *and* to the decision it published: a receipt from an earlier
# fixer run can never suppress the comment for a later one, and a retry of the
# same run that decides differently publishes its new outcome rather than
# inheriting the old comment. It records the posted comment's URL as the landed
# proof, so a half-written or hand-made file is not honoured.
_RECEIPT_DIR = ".receipts"
_FIX_COMMENT_KIND = "fix-comment"
_CAP_COMMENT_KIND = "cap-escalation"
_ESCALATION_COMMENT_KIND = "transient-escalation"
_DISPATCH_COMMENT_KIND = "dispatch-escalation"

# The dispatch escalations have no `dispatch_id` to key a receipt to: they fire
# before a marker is published, or over one whose identity is exactly what could
# not be read. A per-run id would also be the wrong key — each tick re-attempts
# the *same* failed setup under a new id, so every retry would repost. The
# constant leaves the decision key (target label + rendered body) doing the whole
# job: the same failure is suppressed, a different one publishes, and the receipt
# is retired by `_discard_comment_receipts` once the label lands, so a later
# recurrence after a human resets the item explains itself again.
_DISPATCH_RECEIPT_ID = "dispatch-escalation"


def _comment_receipt_path(
    wt_root: str, entity: str, number: int, kind: str,
) -> str:
    """Return the controller-owned receipt path for one harvest comment.

    Args:
        wt_root: The worktree root (controller-owned state lives here).
        entity: ``"pr"`` or ``"issue"``.
        number: The PR or issue number.
        kind: The comment kind (:data:`_FIX_COMMENT_KIND` or
            :data:`_CAP_COMMENT_KIND`).

    Returns:
        Absolute path to the receipt file.
    """
    return os.path.join(
        wt_root, _RECEIPT_DIR, f"{entity}-{number}-{kind}.json",
    )


def _decision_key(target_label: str, comment_body: str) -> str:
    """Return the identity of one publishable harvest outcome.

    A receipt suppresses a repost, so it has to prove that the *same* outcome
    was published — not merely that the dispatch published something. The
    decision is recomputed from a fresh head read on every retry, so a
    dispatch-only key would let a first attempt's escalation comment stand while
    a later attempt lands ``ai:revised``. Keying on the label the post is about
    to justify plus the exact body that justifies it makes any change of
    outcome, head, or engine report a different receipt.

    Args:
        target_label: The label this comment explains.
        comment_body: The rendered comment body.

    Returns:
        A hex digest identifying the outcome.
    """
    digest = hashlib.sha256()
    digest.update(target_label.encode())
    digest.update(b"\0")
    digest.update(comment_body.encode())
    return digest.hexdigest()


def _comment_already_posted(
    receipt_path: str, dispatch_id: str, decision_key: str,
) -> bool:
    """Return whether a valid receipt proves *this* outcome's comment landed.

    A receipt is honoured only when it parses as controller-written JSON, names
    the same ``dispatch_id``, records the same decision key, and carries the URL
    GitHub returned for the posted comment. Anything else — missing, truncated,
    hand-made, left by an earlier dispatch, or written for a different outcome
    of this dispatch — is treated as "not posted".

    Args:
        receipt_path: Path returned by :func:`_comment_receipt_path`.
        dispatch_id: The current run's dispatch id.
        decision_key: Key returned by :func:`_decision_key` for the outcome
            about to be published.

    Returns:
        ``True`` only when the comment for *this* dispatch and outcome is proven
        posted.
    """
    try:
        with open(receipt_path, encoding="utf-8", opener=publication.regular_opener) as fh:
            receipt = json.load(fh)
    except (OSError, ValueError, RecursionError):
        return False
    if not isinstance(receipt, dict):
        return False
    return (
        receipt.get("dispatch_id") == dispatch_id
        and receipt.get("decision_key") == decision_key
        and isinstance(receipt.get("comment_url"), str)
        and bool(receipt.get("comment_url"))
    )


def _blocked_fixer_confirmation(marker: dict, tick_log: TickLog | None, error: Exception) -> str:
    """Keep the published result without spending a failed side-effect attempt."""
    if tick_log:
        tick_log.log(
            pr=marker["pr_number"], phase="harvest", stage="fix", engine=marker["engine"],
            dispatch_id=marker["dispatch_id"], action="fixer_confirmation_blocked",
            reason=str(error) if isinstance(error, publication.Refused)
            else "Cannot read or record publication authority.",
        )
    return "blocked"


def _pr_body_write_authority(
    *,
    number: int,
    expected_head: str,
    provenance: PRBodyProvenance | None,
    candidate: str,
    dispatch_id: str,
    tick_log: TickLog | None,
    expected_body: str | None = None,
    stage: str = "fix",
    expected_labels: set[str] | None = None,
    publisher: publication.Publisher,
) -> str:
    """Re-check, at the write itself, everything the replacement assumed.

    Every other authority this harvest used is old by the time it gets here:
    reconcile read the labels near the top of the tick, and the classification
    point-read happened before ``result.json`` was even parsed. GitHub offers no
    conditional write for a PR body — the REST guidance is explicit that
    conditional requests do not apply to unsafe methods — so this cannot be a
    compare-and-swap. Even the final Git and ownership checks for a published
    fix can race a later change to the live body.

    A hold is the reason this is not merely a race-narrowing device.
    ``pr-guidelines.md`` gives a human the right to stop a dispatched run at any
    time, and says the hold outranks even a completed engine result. A hold that
    lands after reconcile has to beat this write too, because this write is the
    one thing in the pipeline nobody can undo.

    Args:
        number: The PR about to be edited.
        expected_head: The head OID the classification read returned and the
            candidate was validated against.
        provenance: What dispatch pinned about an engine-rewritten body.
            A controller-only warning prefix instead supplies expected_body;
            without either source, the write is unreadable and withheld.
        candidate: The normalised replacement body.
        dispatch_id: The run's dispatch id, for the log.
        tick_log: Tick log handle, or ``None``.
        expected_body: For a controller-only warning prefix, the live body
            read at harvest. This authorizes only that addition; engine rewrites
            continue to require dispatch-time provenance.
        stage: Harvest stage owning the write and its diagnostic record.
        expected_labels: Implementation handoff's workflow snapshot. A changed
            set requires a retry so a progressed PR keeps its current label.
        publisher: Verify the full dispatch identity on the same read as the body.

    Returns:
        ``"clear"`` to proceed, or the reason not to: ``"held"`` (a human hold
        arrived), ``"drifted"`` (head, body, or expected labels changed),
        ``"unreadable"`` (the authority could not be established), or
        ``"blocked"`` (a published fix lost authority and must retain custody).
    """
    read_error = None
    try:
        live, labels = publisher.check_pr(number, expected_head, with_body=True)
    except publication.Held:
        return "held"
    except (subprocess.CalledProcessError, OSError, ValueError) as exc:
        read_error = exc
        live, labels = {}, set()
    expected_digest = (
        _pr_body_digest(_normalized_pr_body(expected_body))
        if expected_body is not None else provenance.digest if provenance else None
    )
    if not live or expected_digest is None:
        verdict = "unreadable"
    elif pipeline.HOLD_LABELS & labels:
        verdict = "held"
    elif expected_labels is not None and labels != expected_labels:
        verdict = "drifted"
    else:
        head = live.get("headRefOid")
        body = live.get("body")
        if not isinstance(head, str) or not isinstance(body, str):
            verdict = "unreadable"
        elif head != expected_head:
            verdict = "drifted"
        else:
            # Same two accepted states as the classification, for the same
            # reasons: the body this run already published (a retry), and the
            # body dispatch pinned (or the live snapshot before a controller
            # prefix). Anything else moved under the candidate and is not this
            # write's to overwrite.
            current = _normalized_pr_body(body)
            verdict = (
                "clear"
                if current == candidate
                or _pr_body_digest(current) == expected_digest
                else "drifted"
            )
    if verdict != "clear" and tick_log:
        tick_log.log(
            pr=number,
            phase="harvest",
            stage=stage,
            action="pr_body_revision_withheld",
            reason=verdict,
            dispatch_id=dispatch_id,
        )
    if (verdict in {"unreadable", "drifted"} and stage == "fix"
            and publisher and publisher.published(expected_head)):
        return _blocked_fixer_confirmation(
            publisher.marker, tick_log, read_error or publication.Refused(f"PR description {verdict} before edit."),
        )
    return verdict


def _ensure_implementation_warning(
    *,
    issue_number: int,
    number: int,
    snapshot: object,
    wt_root: str,
    dispatch_id: str,
    tick_log: TickLog | None,
    verification_unconfigured: bool = True,
    metadata_notice: str = "",
    publisher: publication.Publisher,
) -> str:
    """Require visible evidence on created and rediscovered PRs before handoff."""
    labels = _pipeline_labels(snapshot)
    if not isinstance(snapshot, dict) or labels is None:
        return "unreadable"
    if pipeline.HOLD_LABELS & set(labels):
        return "held"
    head, body = snapshot.get("headRefOid"), snapshot.get("body")
    if not isinstance(head, str) or not head or not isinstance(body, str):
        return "unreadable"
    # The retained notice records what this handoff owes, not which sections a
    # human's newer live report still lacks. Availability notices stay historical.
    if _is_pr_layout_notice(metadata_notice):
        candidate = _with_metadata_notice(body, _pr_layout_notice(body))
    else:
        candidate = _with_metadata_notice(body, metadata_notice) if metadata_notice else body
    candidate = _with_implementation_evidence_notice(candidate)
    candidate = _normalized_pr_body(pipeline.with_verification_warning(
        candidate, required=verification_unconfigured,
    ))
    if len(candidate) > _PR_BODY_MAX_CHARS or len(candidate.encode()) > _PR_BODY_MAX_CHARS:
        return "oversized"
    authority = _pr_body_write_authority(
        number=number, expected_head=head, provenance=None, candidate=candidate,
        expected_body=body, dispatch_id=dispatch_id, tick_log=tick_log,
        stage="implement", expected_labels=set(labels), publisher=publisher,
    )
    if authority != "clear":
        return authority
    if candidate == _normalized_pr_body(body):
        return "clear"
    if not _implementation_issue_clear(issue_number, tick_log):
        return "issue-blocked"
    return "clear" if _apply_pr_body_revision(
        number=number, wt_root=wt_root, body=candidate,
        dispatch_id=dispatch_id, tick_log=tick_log, stage="implement",
    ) else "write-failed"


def _apply_pr_body_revision(
    *,
    number: int,
    wt_root: str,
    body: str,
    dispatch_id: str,
    tick_log: TickLog | None,
    stage: str = "fix",
) -> bool:
    """Publish a guarded engine revision or controller warning prefix.

    The first of the two GitHub writes a fixer harvest makes, and it sits next
    to the second for that reason. The body file is staged under the
    controller-owned receipt directory rather than the fixer's worktree, on the
    same rule as :func:`_post_harvest_comment`: nothing handed to ``gh`` is read
    back out of a branch-controlled tree.

    Unlike the comment, this write needs no receipt to be idempotent. Republishing
    a body is indistinguishable from having published it once, and
    ``tick._fixer_body_revision`` already reads a live body equal to the
    candidate as this run's own landed write rather than a conflict.

    Args:
        number: The PR to edit.
        wt_root: The worktree root holding controller-owned state.
        body: The validated replacement body.
        dispatch_id: The run's dispatch id, for the failure log.
        tick_log: Tick log handle, or ``None``.
        stage: Harvest stage owning the write and its diagnostic record.

    Returns:
        ``True`` when the live body is the revision; ``False`` when the write
        failed, leaving the caller to retain custody.
    """
    body_path = os.path.join(
        wt_root, _RECEIPT_DIR, f"pr-{number}-body-revision.md",
    )
    try:
        os.makedirs(os.path.dirname(body_path), exist_ok=True)
        with open(body_path, "w", encoding="utf-8", opener=publication.regular_opener) as fh:
            fh.write(f"{body}\n")
        gh("pr", "edit", str(number), "--body-file", body_path)
    except subprocess.CalledProcessError as exc:
        _log_side_effect_failure(
            tick_log=tick_log,
            number=number,
            stage=stage,
            dispatch_id=dispatch_id,
            operation="gh pr edit --body-file",
            exc=exc,
        )
        return False
    except OSError:
        if tick_log:
            tick_log.log(
                pr=number,
                phase="harvest",
                stage=stage,
                action="side_effect_failed",
                reason="staging the PR body revision failed",
                dispatch_id=dispatch_id,
            )
        return False
    finally:
        try:
            os.unlink(body_path)
        except OSError:
            pass
    return True


def _post_harvest_comment(
    *,
    entity: str,
    number: int,
    wt_root: str,
    dispatch_id: str,
    comment_body: str,
    kind: str,
    target_label: str,
) -> bool:
    """Post a harvest comment on the PR or issue, normally once per outcome.

    Most outcomes have at-least-once delivery. Conflict reports also use
    authenticated history to recover a landed post without a local receipt.

    The body file is written under the controller-owned receipt directory
    rather than the item's scratch, so nothing is staged inside a
    branch-controlled worktree.

    Args:
        entity: ``"pr"`` or ``"issue"``.
        number: The PR or issue number to comment on.
        wt_root: The worktree root holding controller-owned state.
        dispatch_id: The run's dispatch id; half of the suppression key.
        comment_body: The rendered comment body.
        kind: The comment kind (:data:`_FIX_COMMENT_KIND` or
            :data:`_CAP_COMMENT_KIND`).
        target_label: The label this comment explains. With the body it forms
            the decision key, so a retry that decides differently publishes the
            new outcome instead of hiding behind the old receipt.

    Returns:
        ``True`` when this outcome's comment is on the item — freshly posted, or
        proven posted by an earlier attempt at this same dispatch and outcome.
        ``False`` when the post failed.
    """
    receipt_path = _comment_receipt_path(wt_root, entity, number, kind)
    decision_key = _decision_key(target_label, comment_body)
    if _comment_already_posted(receipt_path, dispatch_id, decision_key):
        return True

    replay_marker = pipeline.fixer_reports.CONFLICT_MARKER.format(pipeline.review_reports.digest(dispatch_id))
    if (entity == "pr" and kind == _FIX_COMMENT_KIND
            and replay_marker in comment_body.partition("\n\n")[0].splitlines()):
        history = _read_comment_history(number, phase="harvest", stage="fix", tick_log=None)
        if history is None:
            return False
        for comment in reversed(pipeline.trusted_marker_comments(
            history, pipeline.FIX_MARKER, trusted_author=TRUSTED_REVIEW_AUTHOR,
        )):
            body = comment["body"].replace("\r\n", "\n")
            if replay_marker in body.partition("\n\n")[0].splitlines():
                if body.strip() == comment_body.replace("\r\n", "\n").strip():
                    return True
                # An input can disappear after the no-change response. Only a
                # hold can follow that response for the same run.
                if target_label == pipeline.LABEL_NEEDS_HUMAN and pipeline.fixer_reports.unpublished_conflict(body):
                    break
                return False

    body_path = f"{receipt_path}.body.txt"
    try:
        os.makedirs(os.path.dirname(receipt_path), exist_ok=True)
        with open(body_path, "w", opener=publication.regular_opener) as fh:
            fh.write(comment_body)
        posted = gh(entity, "comment", str(number), "--body-file", body_path)
    except (OSError, subprocess.CalledProcessError):
        return False
    finally:
        try:
            os.unlink(body_path)
        except OSError:
            pass

    # Advisory receipt: a failed write costs at most one duplicate comment on a
    # later retry, which is strictly better than failing a landed post.
    stdout = getattr(posted, "stdout", "")
    comment_url = stdout.strip() if isinstance(stdout, str) else ""
    try:
        with open(receipt_path, "w", opener=publication.regular_opener) as fh:
            json.dump({
                "dispatch_id": dispatch_id,
                "decision_key": decision_key,
                # `gh` prints the created comment's URL; when a mocked or future
                # `gh` prints nothing, record that the post itself succeeded so
                # the receipt still reads as landed proof.
                "comment_url": comment_url or "posted",
            }, fh)
    except OSError:
        pass
    return True


def _discard_comment_receipts(wt_root: str, entity: str, number: int) -> None:
    """Drop an item's comment receipts once its harvest reaches a terminal state.

    Receipts outlive the scratch, so the terminal transition is what retires
    them. A failed unlink is harmless: the next dispatch carries a new
    ``dispatch_id``, which no stale receipt can match.

    The dispatch-escalation receipt is retired here too, and it is the one kind
    that needs to be: its id is a constant, so nothing about a later dispatch
    can fail to match it. :func:`_end_dispatch_escalation` retires it on the
    dispatch side; this call covers the item reaching a terminal harvest state
    with one still on disk.

    Args:
        wt_root: The worktree root holding controller-owned state.
        entity: ``"pr"`` or ``"issue"``.
        number: The PR or issue number.
    """
    for kind in (
        _FIX_COMMENT_KIND, _CAP_COMMENT_KIND, _ESCALATION_COMMENT_KIND,
        _DISPATCH_COMMENT_KIND,
    ):
        try:
            os.unlink(_comment_receipt_path(wt_root, entity, number, kind))
        except OSError:
            pass


_STAGE_CONFIGS = {
    "review": _REVIEWER_CONFIG,
    "implement": _IMPLEMENTER_CONFIG,
    "fix": _FIXER_CONFIG,
}


def _dispatch_attempts(stage: str) -> Attempts:
    """Return the durable attempt counter that bounds one item's dispatch.

    Resolved from the dispatching stage's own config rather than from the
    entity, so a dispatch escalation always counts into the same file that
    stage's harvest cap reads. Keying on the entity would have worked only
    because ``review`` and ``fix`` share a prefix today — a silent dependency
    that would stop bounding the fixer cap the moment the two diverged.

    Args:
        stage: ``"review"``, ``"implement"``, or ``"fix"``. An unknown stage
            falls back to the PR-shaped counter rather than inventing a new
            namespace, since a counter nothing else reads would not bound
            anything.

    Returns:
        The item's attempt counter, rooted at the live ``WT_ROOT``.
    """
    config = _STAGE_CONFIGS.get(stage, _REVIEWER_CONFIG)
    return Attempts(WT_ROOT, config.attempts_key_prefix)


def _publish_dispatch_escalation(
    *,
    entity: str,
    number: int,
    stage: str,
    outcome: str,
    reason: str,
    engine: str = "",
    tick_log: TickLog | None = None,
    conflict: _ConflictRefusal | None = None,
) -> bool:
    """Publish a dispatch escalation, or spend one of its bounded retries.

    DISPATCH escalates with no engine result behind it, so unlike the harvest
    paths there is no ``.harvest-evidence/`` bundle to fall back on and — for a
    setup failure — no scratch either. The comment is the only account that
    survives, so the relabel is gated on it.

    Gating alone would be worse than the silence it replaces: a permanently
    unpostable comment would hold the item at its pickup label on every future
    tick, where it reads as ordinary available work rather than as something
    stuck. The durable attempt counter bounds that, and at the cap the
    transition takes the same exemption the attempt cap itself takes — the label
    is the load-bearing signal, the comment is the explanation, and the miss is
    logged as ``escalation_comment_failed``.

    A counter that cannot be written takes the exemption immediately, for the
    reason :func:`_handle_transient_engine_result` documents: the budget that
    would bound the retry is exactly what failed to persist.

    Args:
        entity: ``"pr"`` or ``"issue"``.
        number: The PR or issue number.
        stage: The dispatch stage, for the comment and the tick log.
        outcome: One of :data:`pipeline.OUTCOME_DISPATCH_SETUP_FAILED`,
            :data:`pipeline.OUTCOME_AMBIGUOUS_MARKER`, or
            :data:`pipeline.OUTCOME_REVIEW_POLICY_TOUCHED`.
        reason: The failure reason the tick recorded.
        engine: The engine that would have been launched, or ``""``.
        tick_log: Tick log handle, or ``None``.

    Returns:
        ``True`` when the relabel may proceed — the comment is on the item, or
        the retry budget for publishing it is spent. ``False`` when the item is
        held at its pre-dispatch label for the next tick to retry.
    """
    body = pipeline.render_dispatch_escalation_comment(
        stage=stage, outcome=outcome, reason=reason, engine=engine,
    )
    if conflict:
        try:
            body, posted = conflict.prepare(body)
        except (OSError, ValueError) as exc:
            if tick_log:
                tick_log.log(pr=number, phase="dispatch", stage=stage, action="merge_check_retry",
                             reason=f"Cannot verify the conflict setup notice: {exc}")
            return False
        if posted:
            return True
        if not conflict.current():
            return False
    if _post_harvest_comment(
        entity=entity,
        number=number,
        wt_root=WT_ROOT,
        dispatch_id=_DISPATCH_RECEIPT_ID,
        comment_body=body,
        kind=_DISPATCH_COMMENT_KIND,
        target_label=pipeline.LABEL_NEEDS_HUMAN,
    ):
        return True

    return _allow_unpublished_escalation(number, stage, tick_log, engine)


def _allow_unpublished_escalation(
    number: int, stage: str, tick_log: TickLog | None, engine: str = "",
) -> bool:
    """Bound pre-launch publication retries even if a PR cannot accept comments."""
    attempts = _dispatch_attempts(stage)
    if attempts.read(number) < pipeline.MAX_DISPATCH_ATTEMPTS:
        try:
            attempts.incr(number)
        except OSError:
            # Budget unwritable: holding now would be a retry nothing can
            # terminate, so fall through and take the exemption immediately.
            pass
        else:
            if tick_log:
                tick_log.log(
                    pr=number, phase="dispatch", stage=stage,
                    action="escalation_comment_retry",
                    reason=(
                        "holding the pre-dispatch label until the escalation "
                        "is published"
                    ),
                    engine=engine,
                )
            return False
    if tick_log:
        tick_log.log(
            pr=number, phase="dispatch", stage=stage,
            action="escalation_comment_failed",
            reason="escalating to the terminal label without an explanation",
            engine=engine,
        )
    return True


def _end_dispatch_escalation(
    entity: str, number: int, stage: str, *, retains_marker: bool = False,
) -> None:
    """Retire the local state a landed dispatch escalation was bounded by.

    Called only after the terminal label is on the item: a counter cleared
    before that lands would un-bound a retry that is still running, and a
    receipt dropped before it lands would let the next tick repost.

    The two retirements have different scopes, and only the counter is
    conditional. The attempt counter is per *item*, not per purpose — the
    harvest cap reads the same file — so on a path that leaves the marker on
    disk, a mid-retry harvest may be counting resultless failures into it, and
    clearing would reset that budget and delay its own cap-based cleanup of the
    very scratch this path retained. It is therefore left to whoever still owns
    the marker. The residual cost is that this path's own failed-post increments
    survive into the item's next cycle, which is the conservative direction — an
    item whose escalation could not be published starts that cycle with less
    budget, not more.

    This path's *own* receipt is retired on both paths, and must be: its key is
    a constant, so nothing about a later dispatch can fail to match it, and
    leaving it would suppress the comment for the next recurrence of the same
    failure after a human resets the item. Only the harvest's receipts are left
    alone — those are keyed to a live run's ``dispatch_id`` and are that run's
    to retire.

    Args:
        entity: ``"pr"`` or ``"issue"``.
        number: The PR or issue number.
        stage: The dispatching stage, which selects the counter — the same one
            that stage's harvest cap reads.
        retains_marker: Whether this escalation left the item's scratch and
            marker in place. ``True`` for the ambiguous-marker path, which
            cannot prove the marker is safe to clear.
    """
    if not retains_marker:
        _dispatch_attempts(stage).clear(number)
    # Only this path's own receipt, on either path: the harvest receipts are
    # keyed to a live run's `dispatch_id` and are that run's to retire.
    try:
        os.unlink(
            _comment_receipt_path(
                WT_ROOT, entity, number, _DISPATCH_COMMENT_KIND,
            ),
        )
    except OSError:
        pass


def writer_publication(root: str, work: str, marker: dict) -> publication.Publisher:
    return publication.Publisher(
        root, work, marker, target=pipeline.ResolvedTarget(TRUSTED_HEAD_REPO, TARGET_REMOTE),
        git=git, remote_git=_remote_git, github=gh_json, labels=_pipeline_labels,
    )


def _fixer_publication_authority(
    number: int, expected_head: str, publisher: publication.Publisher | None = None,
    tick_log: TickLog | None = None,
) -> str:
    """Point-read the head and workflow custody before a new-report mutation."""
    if publisher:
        try:
            publisher.check_pr(number, expected_head)
        except publication.Held:
            return "held"
        except (ValueError, subprocess.CalledProcessError, OSError) as exc:
            if publisher.published(expected_head):
                return _blocked_fixer_confirmation(publisher.marker, tick_log, exc)
            return "unreadable"
        return "clear"
    try:
        snapshot = gh_json("pr", "view", str(number), "--json", "headRefOid,labels,state")
    except (subprocess.CalledProcessError, ValueError):
        return "unreadable"
    labels = _pipeline_labels(snapshot)
    if not isinstance(snapshot, dict) or labels is None:
        return "unreadable"
    if not publication.fixer_custody(labels, allow_handoff=True):
        return "held"
    if snapshot.get("state") != "OPEN" or snapshot.get("headRefOid") != expected_head:
        return "drifted"
    return "clear"


_FIXER_CONFIRMATION_WINDOW = 60
_FIXER_CONFIRMATION_POLL = 30


class _FixerConfirmations:
    """Keep the earliest pending check for this tick, independent of engine slots."""

    def __init__(self) -> None:
        self.pending = False
        self.retry_by: int | None = None

    def observe(self, pending: publication.ConfirmationPending, tick_log: TickLog | None) -> None:
        self.pending = True
        now = int(time.time())
        end = pending.since + _FIXER_CONFIRMATION_WINDOW
        if now < end:
            deadline = min(now + _FIXER_CONFIRMATION_POLL, end)
            if self.retry_by is None or deadline < self.retry_by:
                self.retry_by = deadline
        if tick_log:
            marker = pending.marker
            tick_log.log(
                pr=marker["pr_number"], phase="harvest", stage="fix", engine=marker["engine"],
                dispatch_id=marker["dispatch_id"],
                action="fixer_confirmation_delayed" if now >= end else "fixer_confirmation_pending",
                reason="Git confirmed the push. GitHub still shows the original PR head.",
                details={"stale_since": pending.since, "candidate": pending.candidate},
            )

    def pace(self, cadence: pipeline.CadenceSettings) -> pipeline.CadenceSettings:
        if not self.pending:
            return cadence
        # Preserve a shorter configured poll or an earlier live-engine deadline.
        poll = min(cadence["short_poll_seconds"], cadence["max_poll_seconds"])
        if self.retry_by is not None:
            poll = min(poll, max(1, self.retry_by - int(time.time())))
        return {**cadence, "short_poll_seconds": poll, "max_poll_seconds": poll}


def _harvest_one_fixer(
    decision: dict[str, object],
    wt_root: str,
    tick_log: TickLog | None = None,
    attempts: Attempts | None = None,
    *,
    approved_reviewers: Sequence[str] = (),
    transient_cooldown_seconds: int = DEFAULT_TRANSIENT_COOLDOWN_SECONDS,
    transient_cooldown_reset_buffer_seconds: int = (
        TRANSIENT_COOLDOWN_RESET_BUFFER_SECONDS
    ),
) -> None:
    """Process a completed fixer harvest: read result, recheck or escalate.

    Reads ``result.json`` from the PR's worktree, calls
    ``pipeline.harvest_fix``, and executes the prescribed side effects:
    ``recheck`` → relabel to ``ai:revised`` + bump iteration cache;
    ``escalate`` → publish the reason and relabel to ``ai:needs-human-decision``.

    On any ``gh`` failure, the marker and scratch survive for the next tick.
    """
    n = decision.get("pr_number")
    if not isinstance(n, int):
        return

    wt_dir = os.path.join(wt_root, f"pr-{n}")
    # A saved escalation owns the outcome even before the first post. Its
    # comment says the terminal label supersedes whatever the run concluded, so
    # recomputing a decision here could only land a contradicting label.
    if _resume_terminal_escalation(n, "pr", wt_dir, attempts, tick_log, "fix"):
        return

    result_path = os.path.join(wt_dir, "result.json")
    result_present = True
    try:
        with open(result_path, "rb", opener=publication.regular_opener) as fh:
            result_bytes = fh.read()
    except FileNotFoundError:
        if decision.get("action") != "report_missing" or entry_present(result_path) is not False:
            return
        result_present, result_bytes = False, b""
    except OSError:
        return  # An unreadable result cannot authorize a missing-report decision.
    try:
        result_raw = result_bytes.decode("utf-8")
    except UnicodeError:
        # Parsing fails closed; archive copies the original bytes unchanged.
        result_raw = ""

    marker = _reconciled_writer_marker(wt_dir, decision, "fix", tick_log)
    if marker is None:
        return
    pre_label = marker.get("pre_label", _FIXER_CONFIG.pre_label)
    dispatch_id = marker.get("dispatch_id", "")
    engine = marker.get("engine", "claude")
    verification_unconfigured = marker.get("verification_unconfigured") is True
    pinned_head = marker.get("head_sha", "")
    review_sha256 = marker.get("review_sha256", "")
    provenance = PRBodyProvenance.from_marker(marker.get("pr_body"))

    # A fixer must prove the dispatch-bound Git and GitHub handoff.
    current_head = ""
    live_body: str | None = None
    if pinned_head:
        try:
            live_head_raw = gh_json("pr", "view", str(n),
                                    "--json", "headRefOid,body")
        except (subprocess.CalledProcessError, ValueError):
            return
        _live_head = (
            live_head_raw.get("headRefOid")
            if isinstance(live_head_raw, dict) else None
        )
        if not isinstance(_live_head, str) or not _live_head:
            return
        current_head = _live_head
        _live_body = (
            live_head_raw.get("body")
            if isinstance(live_head_raw, dict) else None
        )
        if isinstance(_live_body, str):
            live_body = _live_body

    def decide(*, error: str = "", head_mismatch: str = "",
               cap_failures: int = 0) -> pipeline.HarvestResult:
        return pipeline.harvest_fix(
            engine=engine,
            verification_unconfigured=verification_unconfigured,
            result=result_raw,
            pre_label=pre_label,
            pinned_head=pinned_head,
            current_head=current_head,
            body_revision=revision_state,
            dispatch_id=dispatch_id,
            review_sha256=review_sha256,
            approved_input_sha256=marker.get("approved_input_sha256", ""),
            report_protocol_version=marker.get("report_protocol_version"),
            review_handoff=marker.get("review_handoff"),
            report_transport=marker.get("report_transport"),
            publication_error=error,
            head_mismatch=head_mismatch,
            cap_failures=cap_failures,
        )

    def authority() -> str:
        return _fixer_publication_authority(n, current_head, publisher, tick_log)

    def failed_harvest(*, reason: str, label_edit: bool = False) -> None:
        # A failed write may itself race a transfer or a competing push.
        # The cap can publish a comment and label, so it needs authority too.
        published = publisher and publisher.published(current_head)
        if (published or label_edit) and publisher and authority() != "clear":
            return  # A no-change fix can also lose custody during a label edit.

        def fixer_cap(failures: int) -> str | None:
            # Preparation and archive failures can precede the ordinary authority check.
            if not published and authority() != "clear":
                return None
            # Re-render even if a previous attempt prepared an archive. Keep
            # the publication decision and omit any unconfirmed body edit.
            terminal = decide(error=f"{refusal} {reason}" if candidate and refusal else reason,
                              head_mismatch=head_mismatch,
                              cap_failures=failures)
            if not archive_report(terminal):
                return None
            return terminal["comment_body"]

        # Only a failed relabel already has a confirmed fixer comment.
        withheld = "report_protocol_version" in marker and not label_edit
        _bound_failed_harvest(n, "pr", _FIXER_CONFIG.in_flight_label, wt_dir,
                              attempts, tick_log, _FIXER_CONFIG.stage,
                              fixer_cap=fixer_cap if withheld else None)

    def confirm_inputs() -> None:
        _confirm_conflict_inputs(marker, phase="harvest", tick_log=tick_log, approved_reviewers=approved_reviewers)

    authority_digest = ""

    def archive_report(result: pipeline.HarvestResult) -> str:
        nonlocal authority_digest
        rendered = str(result.get("rendered_report") or result.get("comment_body", ""))
        try:
            # Re-rendering a cap response must not adopt a different
            # receipt or owner after a failed remote write.
            if not authority_digest:
                authority_digest = publication.fixer_authority_digest(wt_root, marker, current_head)
            pipeline.atomic_write(os.path.join(wt_dir, "fix-rendered.md"), rendered)
            pipeline.atomic_write(os.path.join(wt_dir, "fix-manifest.json"), json.dumps({
                "report_protocol_version": marker["report_protocol_version"],
                "dispatch_id": dispatch_id, "review_handoff": marker.get("review_handoff"),
                "source_sha256": hashlib.sha256(result_bytes).hexdigest(),
                "source_present": result_present,
                "rendered_sha256": pipeline.review_reports.digest(rendered),
                "validation_reason": result.get("validation_reason", ""),
                "outcome": result["action"], "published_head": current_head,
                "authority_sha256": authority_digest,
            }))
        except (OSError, UnicodeError):
            return ""
        archive_dir = _archive_harvest_evidence(
            wt_root=wt_root, wt_dir=wt_dir, kind="pr", number=n, dispatch_id=dispatch_id,
            tick_log=tick_log, stage="fix", reuse_existing=True,
            required_files=("dispatch.json", "fix-rendered.md", "fix-manifest.json")
                           + (("result.json",) if result_present else ()),
        )
        if not archive_dir or not all(
            _copy_evidence_file(wt_dir, archive_dir, name, required=True)
            for name in ("fix-rendered.md", "fix-manifest.json")
        ):
            return ""
        return archive_dir

    # Establish replay custody before reading a replacement's local HEAD
    # or interpreting the result. Either can fail or change between ticks.
    publisher = None
    refusal = ""
    head_mismatch = ""
    # A failed local HEAD read can reach the cap before body classification.
    # The terminal decision still validates the report and makes no edit claim.
    revision_state = ""
    candidate = None
    try:
        try:
            publisher = writer_publication(wt_root, wt_dir, marker)
        except (publication.Held, publication.ConfirmationBlocked):
            raise
        except publication.Refused as exc:
            refusal = str(exc)

        # A fixer's replacement describes its local commit.
        # Publication below verifies that exact commit before any edit.
        body_head = current_head
        if os.path.lexists(os.path.join(wt_dir, _PR_BODY_REVISION_FILE)):
            body_head = git("-C", wt_dir, "rev-parse", "HEAD")
        revision_state, revision_body = _fixer_body_revision(
            wt_dir=wt_dir, dispatch_id=dispatch_id, current_head=body_head,
            provenance=provenance, live_body=live_body,
            verification_unconfigured=verification_unconfigured,
        )
        harvest_result = decide()
        candidate = harvest_result["candidate"] if harvest_result["action"] == "recheck" else None
        try:
            if publisher:
                # Only a pending receipt permits a new push. An oversized
                # response may reconcile an existing attempt at this head.
                replay = harvest_result.get("replay_candidate")
                if (replay and publisher.state["status"] in ("prepared", "published")
                        and publisher.state["candidate"] == replay):
                    candidate = replay
                publisher.check_fixer_replay(candidate)
            if candidate is None or refusal:
                # Preserve the engine's own failure report if there is no
                # candidate. A publication refusal applies only to a proposal.
                if candidate is not None:
                    harvest_result = decide(error=refusal)
                publisher = None
            else:
                assert publisher is not None
                if revision_state == "ready" and body_head != candidate:
                    raise publication.CandidateMismatch("The PR description and verified commit have different heads.")
                if harvest_result["sentinel"] == pipeline.SENTINEL_NO_CHANGES:
                    publisher.unchanged()
                    confirm_inputs()
                else:
                    if publisher.published(candidate) and current_head not in (pinned_head, candidate):
                        raise publication.Refused("PR head changed outside the published fix.")
                    # Only the first push needs the inputs. A rewrite that may
                    # have landed needs confirmation and a review either way.
                    publisher.publish(candidate, confirm_inputs)
                    publisher.confirm_pr(n, candidate)
                current_head = candidate
                if harvest_result["action"] == "recheck":
                    harvest_result.update(label=pipeline.LABEL_REVISED, post_comment=True,
                                          comment_body=harvest_result["rendered_report"])
                else:
                    # The initial PR read can lag confirmation. The short
                    # recovery notice must name the confirmed head.
                    harvest_result = decide()
        except (publication.Held, publication.ConfirmationBlocked):
            raise
        except publication.Refused as exc:
            if publisher and candidate and publisher.published(candidate):
                raise
            if publisher and publisher.state["status"] == "prepared":
                # Refusal can precede the ref read, or be the failed read
                # itself. A GitHub snapshot alone cannot rule out a push.
                publisher.check_fixer_refusal()
            if isinstance(exc, publication.CandidateMismatch):
                head_mismatch = str(exc)
            else:
                refusal = str(exc)
            harvest_result = decide(error=refusal, head_mismatch=head_mismatch)
            publisher = None
    except publication.ConfirmationPending:
        raise  # The same wait can also surface at any pre-write check below.
    except publication.Held:
        return
    except Exception as exc:
        # Only a pending receipt rules out a push. A prepared rewrite may
        # have landed before Git failed to confirm the remote ref.
        if publisher is None or publisher.state["status"] != "pending":
            _blocked_fixer_confirmation(marker, tick_log, exc)
            return
        failed_harvest(reason="Could not prepare the fixer revision for publication.")
        return

    harvest_action = str(harvest_result.get("action", ""))
    harvest_label = str(harvest_result.get("label", ""))
    _log_engine_result_summary(
        tick_log=tick_log,
        number=n,
        stage="fix",
        dispatch_id=dispatch_id,
        result_raw=result_raw,
        harvest_result=harvest_result,
        harvest_action=harvest_action,
        harvest_label=harvest_label,
        engine=engine,
    )

    # A versioned report escalates this PR even when the provider named a
    # limit; the legacy retry path never runs. The limit still binds queued
    # writers on that provider, so the cooldown lands before the hold gate,
    # the archive and the terminal intent. A write failure retains custody.
    escalation_failure = harvest_result.get("failure_class")
    if harvest_action == "escalate" and isinstance(escalation_failure, str) and escalation_failure:
        cooldown_until = _start_provider_cooldown(
            number=n, stage=_FIXER_CONFIG.stage, engine=engine, result_raw=result_raw,
            failure_class=escalation_failure, dispatch_id=dispatch_id, wt_root=wt_root,
            tick_log=tick_log, cooldown_seconds=transient_cooldown_seconds,
            reset_buffer_seconds=transient_cooldown_reset_buffer_seconds,
        )
        if cooldown_until is None:
            return
        if tick_log:
            tick_log.log(
                pr=n, phase="harvest", stage=_FIXER_CONFIG.stage,
                action="escalation_cooldown", reason=escalation_failure,
                engine=engine, dispatch_id=dispatch_id,
                details={"cooldown_until": cooldown_until,
                         "domain": _engine_quota_domain(engine),
                         "failure_class": escalation_failure},
            )

    fixer_body = (
        str(harvest_result.get("comment_body", ""))
        if harvest_result.get("post_comment") is True else ""
    )

    archive_dir = ""
    if "report_protocol_version" in marker:
        archive_dir = archive_report(harvest_result)
        if not archive_dir:
            failed_harvest(reason="Could not archive the fixer report.")
            return

    if os.path.lexists(os.path.join(wt_dir, _PR_BODY_REVISION_FILE)):
        try:
            _record_pr_metadata(
                wt_dir, n,
                {"outcome": revision_state, "harvest_action": harvest_action,
                 "body": revision_body, "head": current_head,
                 "normalization": "CRLF to LF and surrounding whitespace (GitHub round trip)"},
                kind="pr", source_file=_PR_BODY_REVISION_FILE,
            )
        except OSError as exc:
            if tick_log:
                tick_log.log(pr=n, phase="harvest", stage="fix",
                             action="pr_metadata_retry", reason=str(exc),
                             dispatch_id=dispatch_id)
            failed_harvest(reason="Could not retain the PR body decision.")
            return

    if revision_state and tick_log:
        tick_log.log(
            pr=n,
            phase="harvest",
            stage=_FIXER_CONFIG.stage,
            action="pr_body_revision",
            reason=revision_state,
            dispatch_id=dispatch_id,
        )

    if "report_protocol_version" in marker:
        verdict = authority()
        if verdict != "clear":
            if verdict not in {"held", "blocked"}:
                failed_harvest(reason="Could not verify the PR before publishing the fixer report.")
            return

    if harvest_action == "escalate":
        # Terminal transitions record their decision before *any* remote
        # mutation, and for the fixer the run comment is that mutation: its
        # body names the terminal label. Publishing it ahead of the gate would
        # leave a live explanation with no recovery owner, and a hold arriving
        # before the retry would route the completed marker through the
        # generic held-completion publication this intent exists to prevent.
        # The comment body is captured because the completion posts it — a
        # different body would defeat the receipt's decision-key suppression.
        if not _record_terminal_intent(
            wt_root, "pr", n, dispatch_id, _FIXER_CONFIG.stage,
            kind="escalate",
            harvest_label=harvest_label,
            comment_body=fixer_body,
        ):
            if tick_log:
                tick_log.log(
                    pr=n, phase="harvest", stage=_FIXER_CONFIG.stage,
                    action="terminal_intent_failed",
                    reason=(
                        "escalation decision not durably recorded; "
                        "transition not started"
                    ),
                    dispatch_id=dispatch_id,
                )
            return
        _complete_escalate_transition(
            n=n,
            entity="pr",
            wt_dir=wt_dir,
            wt_root=wt_root,
            dispatch_id=dispatch_id,
            stage=_FIXER_CONFIG.stage,
            harvest_label=harvest_label,
            comment_body=fixer_body,
            attempts=attempts,
            tick_log=tick_log,
        )
        return

    # Republish the story surface before anything else this harvest makes
    # visible. The PR body is what the next reviewer reads first, so it has to
    # be true by the time ``ai:revised`` invites one — and it goes ahead of the
    # comment as well, so a comment claiming the body was replaced is never
    # posted over a body that was not. Only a run that reached re-review
    # publishes one. An escalation cannot authorize the proposed edit.
    if (
        harvest_action == "recheck" and (
            verification_unconfigured
            or (live_body is not None and pipeline.VERIFICATION_WARNING in live_body)
        )
        and revision_state not in {"ready", "warning-only"}
        and (live_body is None or not pipeline.has_visible_verification_warning(live_body))
    ):
        # Never publish a successful revision without its durable warning.
        # Missing/conflicting/oversized body evidence retains custody for retry.
        failed_harvest(reason="Could not establish a visible verification warning on the PR body.")
        return
    if harvest_action == "recheck" and revision_state in {"ready", "warning-only"}:
        verdict = _pr_body_write_authority(
            number=n,
            expected_head=current_head,
            publisher=publisher,
            provenance=provenance,
            candidate=revision_body,
            expected_body=live_body if revision_state == "warning-only" else None,
            dispatch_id=dispatch_id,
            tick_log=tick_log,
        )
        if verdict != "clear":
            # The comment this harvest rendered says the body was replaced, so
            # nothing about this run may be published now that it was not. Every
            # input is durable — marker, scratch, candidate, label — and the
            # next tick re-derives the outcome against what it finds then: the
            # hold gate in reconcile for ``held``, a fresh classification (and
            # so a truthful ``conflict``) for ``drifted``.
            #
            # A hold or lost publication authority also forbids cap escalation.
            if verdict not in {"held", "blocked"}:
                failed_harvest(reason="Could not verify the PR body before the update.")
            return
        # A failed edit retains the label and the scratch, the same bound the
        # failed comment post below takes.
        if not _apply_pr_body_revision(
            number=n,
            wt_root=wt_root,
            body=revision_body,
            dispatch_id=dispatch_id,
            tick_log=tick_log,
        ):
            failed_harvest(reason="Could not confirm the PR body update.")
            return

    # Record the run on the PR before any label moves. The label is the only
    # other GitHub-visible signal a fixer produces, so posting after the relabel
    # would leave a window where the PR shows a new (possibly terminal) label
    # with no stated reason — precisely the audit gap this comment closes. A
    # failed post therefore blocks the relabel and retains custody, matching
    # reviewer harvest semantics.
    if "report_protocol_version" in marker and authority() != "clear":
        return
    if fixer_body:
        if not _post_harvest_comment(
            entity="pr",
            number=n,
            wt_root=wt_root,
            dispatch_id=dispatch_id,
            comment_body=fixer_body,
            kind=_FIX_COMMENT_KIND,
            target_label=harvest_label,
        ):
            failed_harvest(reason="Could not confirm publication of the fixer response.")
            return

    if harvest_action == "recheck":
        if "report_protocol_version" in marker and authority() != "clear":
            return
        if publisher and publisher.state["status"] == "pending":
            # Without a push, the unchanged head still depends on both inputs.
            # Keep the finished run. The next harvest reports a withdrawal.
            try:
                confirm_inputs()
            except publication.Refused as exc:
                if tick_log:
                    tick_log.log(pr=n, phase="harvest", stage="fix", action="conflict_inputs_retry",
                                 reason=str(exc), engine=engine, dispatch_id=dispatch_id)
                return
        if not _converge_pipeline_labels(
            "pr", n, harvest_label,
            tick_log=tick_log, phase="harvest", stage=_FIXER_CONFIG.stage,
        ):
            failed_harvest(reason="Could not apply the re-review label.", label_edit=True)
            return
        if attempts is not None and not archive_dir:
            attempts.clear(n)
        # The iteration cache is advisory. Round accounting also
        # considers approved input reservations.
        iter_dir = os.path.join(wt_root, ".iter")
        iter_file = os.path.join(iter_dir, f"pr-{n}")
        try:
            current_iter = 0
            try:
                with open(iter_file, opener=publication.regular_opener) as fh:
                    current_iter = int(fh.read().strip())
            except (OSError, ValueError):
                pass
            os.makedirs(iter_dir, exist_ok=True)
            with open(iter_file, "w", opener=publication.regular_opener) as fh:
                fh.write(str(current_iter + 1))
        except OSError:
            pass  # non-fatal: iteration cache is advisory

    elif harvest_action == "retry":
        if not _handle_transient_engine_result(
            entity="pr",
            number=n,
            config=_FIXER_CONFIG,
            pre_label=pre_label,
            engine=engine,
            result_raw=result_raw,
            harvest_result=harvest_result,
            dispatch_id=dispatch_id,
            wt_root=wt_root,
            wt_dir=wt_dir,
            tick_log=tick_log,
            attempts=attempts,
            transient_cooldown_seconds=transient_cooldown_seconds,
            transient_cooldown_reset_buffer_seconds=(
                transient_cooldown_reset_buffer_seconds
            ),
        ):
            return

    if harvest_action == "recheck" and tick_log:
        if publisher and "stale_since" in publisher.state:
            tick_log.log(pr=n, phase="harvest", stage="fix", engine=engine,
                         dispatch_id=dispatch_id, action="fixer_confirmation_recovered",
                         reason="GitHub confirmed the published head.")
        tick_log.log(
            pr=n, phase="harvest", stage="fix", action="revision_handoff",
            reason="revision handed off after publication and label convergence",
            engine=engine, dispatch_id=dispatch_id,
            details={"label": harvest_label, "outcome": harvest_result.get("sentinel"),
                     "head_sha": current_head},
        )
    if archive_dir and not _finalize_harvest_archive(
        wt_dir,
        archive_dir,
        number=n,
        stage=_FIXER_CONFIG.stage,
        phase="harvest",
        dispatch_id=dispatch_id,
        tick_log=tick_log,
    ):
        if tick_log:
            tick_log.log(
                pr=n,
                phase="harvest",
                stage=_FIXER_CONFIG.stage,
                action="archive_failed",
                reason="retaining scratch after fixer escalation",
                dispatch_id=dispatch_id,
            )
        return
    # The harvest reached its terminal state, so this run's receipts have done
    # their job. Retiring them here keeps WT_ROOT from accumulating one file per
    # dispatch; a leftover is harmless either way, since the next dispatch's id
    # can never match a stale receipt.
    if archive_dir and attempts is not None:
        attempts.clear(n)
    _discard_comment_receipts(wt_root, "pr", n)
    cleanup_scratch(wt_dir)


def harvest_fixers(
    tick_log: TickLog | None = None,
    target: tuple[str, int] | None = None,
    *,
    wt_root: str | None = None,
    confirmations: _FixerConfirmations | None = None,
    approved_reviewers: Sequence[str] = (),
    transient_cooldown_seconds: int = DEFAULT_TRANSIENT_COOLDOWN_SECONDS,
    transient_cooldown_reset_buffer_seconds: int = (
        TRANSIENT_COOLDOWN_RESET_BUFFER_SECONDS
    ),
) -> bool:
    """Harvest finished fixer engines.

    Args:
        tick_log: Tick log handle, or ``None``.
        target: Optional ``(type, number)`` to restrict to a single item.
        wt_root: Worktree root directory, or ``None`` to resolve
            :data:`WT_ROOT` at call time.
        confirmations: Pending PR confirmation checks for this tick's cadence.
        approved_reviewers: Current policy for revalidating approved conflict requests.
        transient_cooldown_seconds: Provider cooldown after a transient
            result that names no reset time. The tick passes its validated
            value; the default serves direct callers.
        transient_cooldown_reset_buffer_seconds: Margin added to a reset time
            the transient result names.

    Returns:
        ``True`` if reconciliation succeeded, ``False`` if enumeration
        failed and DISPATCH should be gated.
    """
    if wt_root is None:
        wt_root = WT_ROOT
    attempts = Attempts(wt_root, _FIXER_CONFIG.attempts_key_prefix)
    if confirmations is None:
        confirmations = _FixerConfirmations()
    try:
        decisions, enum_ok = reconcile_engine(
            _FIXER_CONFIG, tick_log, target,
            wt_root=wt_root, attempts=attempts,
        )
    except subprocess.CalledProcessError:
        return False

    transition_ok = _execute_reconcile_actions(
        decisions, _FIXER_CONFIG, wt_root, tick_log, attempts,
    )

    # Process harvest decisions — read result.json, recheck / escalate
    for decision in decisions:
        action = str(decision.get("action", ""))
        if action in ("harvest", "report_missing"):
            try:
                _harvest_one_fixer(
                    decision, wt_root, tick_log, attempts,
                    approved_reviewers=approved_reviewers,
                    transient_cooldown_seconds=transient_cooldown_seconds,
                    transient_cooldown_reset_buffer_seconds=(
                        transient_cooldown_reset_buffer_seconds
                    ),
                )
            except publication.ConfirmationPending as pending:
                confirmations.observe(pending, tick_log)

    return enum_ok and transition_ok


# --- Stale in-flight label reconciliation ---


def _reconcile_stale_in_flight_labels(
    stale_refs: list[dict[str, object]],
    tick_log: "TickLog | None",
) -> None:
    """Reconcile authoritative in-flight labels that have no local marker.

    Every stale ref is retained. "No local marker" is not proof of anything on
    a control plane whose only shared state is GitHub — markers live on local
    disk, so their absence is the steady-state reading of another machine's
    live dispatch and of the manual ``ai:implementing`` pickup that
    ``CLAUDE.md`` prescribes. This sweep therefore never relabels, and an open
    closing PR is not treated as an exception: ``gh search prs "Closes #N"`` is
    a full-text match that hits drafts and PRs under active revision, and
    removing the label would leave the issue carrying no pipeline label at all
   .

    A per-item point-read still runs so the retention decision is logged
    against the item's authoritative current label rather than the search
    index's possibly-stale row.

    Args:
        stale_refs: Dicts with ``kind``, ``number``, ``label`` for each
            in-flight label with no matching local worktree marker.
        tick_log: Tick log handle, or ``None`` to skip logging.
    """
    for ref in stale_refs:
        kind = ref.get("kind")
        number = ref.get("number")
        label = ref.get("label")
        if (
            kind not in ("issue", "pr")
            or not isinstance(number, int)
            or isinstance(number, bool)
            or number <= 0
            or not isinstance(label, str)
        ):
            continue

        entity = "issue" if kind == "issue" else "pr"

        # Do a per-item point-read to confirm the in-flight label is still
        # actually present. The list query used by
        # read_authoritative_in_flight_labels uses GitHub's search index, which
        # can lag a few seconds behind individual PR edits. If
        # harvest_reviewers/fixers/implementers already transitioned this
        # item's label, the search index may still return the old label while
        # gh pr view returns the authoritative current state. Logging a
        # retention against a stale indexed row would misreport a
        # just-completed harvest as a stranded item.
        label_stage_map = {
            pipeline.LABEL_IMPLEMENTING: "implement",
            pipeline.LABEL_REVIEWING: "review",
            pipeline.LABEL_FIXING: "fix",
        }
        stage = label_stage_map.get(label, "review")
        try:
            item_labels_raw = gh_json(
                entity, "view", str(number), "--json", "labels",
            )
        except (subprocess.CalledProcessError, ValueError):
            item_labels = None
        else:
            item_labels = _pipeline_labels(item_labels_raw)

        if item_labels is None:
            # Authoritative point-read unavailable (transport failure or
            # malformed payload) — the label is retained either way, so this
            # only distinguishes "retained, confirmed stranded" from "retained,
            # unknown". The next tick retries the reconcile.
            if tick_log:
                tick_log.log(
                    pr=number,
                    phase="harvest",
                    stage=stage,
                    action="stale_reconcile_skipped",
                    reason=(
                        f"point-read for {label} failed or was malformed; "
                        "label retained for next tick"
                    ),
                )
            continue

        if label not in item_labels:
            # Label already moved on — harvest handled it. Nothing is stranded.
            if tick_log:
                tick_log.log(
                    pr=number,
                    phase="harvest",
                    stage=stage,
                    action="stale_label_superseded",
                    reason=(
                        f"no stale {label} to retain: "
                        "point-read shows label already transitioned"
                    ),
                )
            continue

        # The label is real and no local marker explains it — but a missing
        # marker is not evidence of anything. Markers are machine-local, so
        # every item another machine dispatched looks exactly like this, as
        # does the documented manual ai:implementing pickup. No proof of
        # custody is available here, so the sweep never mutates; the status
        # dashboard surfaces the item for the operator instead.
        if tick_log:
            tick_log.log(
                pr=number,
                phase="harvest",
                stage=stage,
                action="stale_label_retained",
                reason=(
                    f"retained {label}: no local marker, but a missing "
                    "marker cannot prove this pipeline owns the dispatch"
                ),
            )


# --- DISPATCH phases (Step 10) ---


def _fixer_archive_finalized(
    root: str, number: int, dispatch_id: str, *, binding: dict | None = None,
) -> bool:
    """Only a matching full scratch move proves retirement, including a retry."""
    base = Path(_harvest_evidence_path(root, "pr", number, dispatch_id))
    # A previous copy can occupy the base directory when cleanup retries.
    for archive in (base, *base.parent.glob(base.name + "-[0-9]*")):
        try:
            marker = publication.read(archive / "scratch" / "dispatch.json")
        except OSError:
            continue
        if not isinstance(marker, dict) or marker.get("dispatch_id") != dispatch_id:
            continue
        if binding is None or (
            pipeline.valid_marker(marker, expected_stage="fix", expected_pr=number)
            and pipeline.review_reports.canonical(publication.binding(marker))
            == pipeline.review_reports.canonical(binding)
        ):
            return True
    return False


def _unresolved_fixer_evidence(wt_dir: str, number: int, *, missing_marker: bool) -> bool:
    """Preserve local fixer evidence when the dispatch marker cannot be read."""
    if missing_marker and entry_present(Path(wt_dir, "dispatch.json")) is not False:
        return True  # A failed stat or non-file cannot prove marker absence.
    if entry_present(wt_dir) is False:
        # A publication receipt outlives its worktree for re-review. Operators
        # can prune old archives, so the receipt alone cannot block pickup.
        return False
    if not os.path.isdir(wt_dir):
        return True

    root = os.path.dirname(wt_dir)
    path = publication.dispatch_path(root, {"pr_number": number, "stage": "fix"})
    try:
        # The report can be missing too. An unretired publication record
        # means this checkout may still hold the only copy of the changes.
        if entry_present(path) is not False:
            record = publication.read(path)
            dispatch = record.get("dispatch") if isinstance(record, dict) else None
            dispatch_id = dispatch.get("dispatch_id") if isinstance(dispatch, dict) else None
            if (not isinstance(dispatch_id, str) or not dispatch_id
                    or not _fixer_archive_finalized(root, number, dispatch_id, binding=dispatch)):
                return True
        # Even without a receipt the PR can have a versioned fixer report.
        # An unrelated repository file called result.json is not evidence.
        for name in ("result.json", "fix-manifest.json"):
            file = Path(wt_dir, name)
            if entry_present(file) is False:
                continue
            if not stat.S_ISREG(file.lstat().st_mode):
                return True
            data = publication.read(file)
            if isinstance(data, dict) and data.get("report_protocol_version") == pipeline.fixer_reports.VERSION:
                return True
    except OSError:
        return True
    return False


def _fixer_intent_blocks_dispatch(wt_dir: str, number: int) -> bool:
    """Preserve a pending fixer response even if its marker or scratch vanished."""
    root = os.path.dirname(wt_dir)
    present, raw = _read_terminal_intent_record(root, "pr", number)
    if not present:
        return False
    intent = _parse_terminal_intent(raw)
    if intent is None:
        return True
    if intent.stage != "fix":
        return False
    if entry_present(wt_dir) is not False:
        return True
    # A crash can leave only the intent after the final archive move.
    # A hold release or transfer completes without a relabel phase.
    if intent.relabeled:
        return False
    return not _fixer_archive_finalized(root, number, intent.dispatch_id)


def _existing_marker_blocks_dispatch(
    wt_dir: str,
    *,
    entity: str | None = None,
    number: int | None = None,
    pre_label: str = "",
    stage: str = "",
    tick_log: "TickLog | None" = None,
) -> bool:
    """Return whether an existing dispatch marker must block re-dispatch.

    Crash window: the tick dies between marker publish and the in-flight
    relabel, leaving a live engine while the item still carries its
    pre-dispatch label. The next tick's dispatch re-selects the item; a
    blanket cleanup on the worktree-add failure path would rmtree the live
    engine's marker — destroying custody of a spending engine and enabling
    a duplicate dispatch.

    Custody rules:

    - An unresolved fixer dispatch → HARVEST owns recovery, even if
      the report is unavailable or the pickup label never changed.
    - Otherwise, no marker → dispatch proceeds.
    - Unparseable marker → fail closed, retain custody (block).
    - A completed reviewer belongs to harvest until it settles or discards
      the result, even if the PR still carries the original pickup label.
    - Other provably dead markers (``stale``/``complete`` with identity not
      ``mismatched``) → clear the dead scratch and proceed. This is the
      normal re-dispatch path for stale-reverted items, whose marker
      survives the revert.
    - Anything else (``live``, ``launching``, ``hung``, or confirmed PID
      reuse) → retain custody and skip; HARVEST owns those transitions.

    Args:
        wt_dir: The item's worktree directory.
        entity: GitHub entity type for ambiguous-marker escalation.
        number: Issue or PR number for ambiguous-marker escalation.
        pre_label: Current pickup label for ambiguous-marker escalation.
        stage: Pipeline stage for logging.
        tick_log: Tick log handle, or ``None``.

    Returns:
        ``True`` when dispatch must skip this item, ``False`` when it is
        safe to proceed (any dead scratch has been cleared).
    """
    def log_archive_failure(archive_number: int, archive_dispatch_id: str) -> None:
        if tick_log:
            tick_log.log(
                pr=archive_number,
                phase="dispatch",
                stage=stage,
                action="archive_failed",
                reason="retaining scratch and label custody",
                dispatch_id=archive_dispatch_id,
            )

    if entity == "pr" and number is not None and _fixer_intent_blocks_dispatch(wt_dir, number):
        return True

    def retain_fixer(*, missing_marker: bool) -> bool:
        if entity != "pr" or number is None or not _unresolved_fixer_evidence(
            wt_dir, number, missing_marker=missing_marker,
        ):
            return False
        if tick_log:
            tick_log.log(
                pr=number, phase="dispatch", stage=stage, action="retained_scratch",
                reason="unresolved fixer evidence without a readable dispatch marker",
                details={"wt_dir": wt_dir},
            )
        return True

    marker_path = os.path.join(wt_dir, "dispatch.json")
    if not os.path.isfile(marker_path):
        if retain_fixer(missing_marker=True):
            return True
        if os.path.isdir(wt_dir):
            entry = os.path.basename(wt_dir)
            kind = "issue" if entry.startswith("issue-") else "pr"
            try:
                retained_number = int(entry.split("-", 1)[1])
            except (IndexError, ValueError):
                return True
            archive_dir = _archive_harvest_evidence(
                wt_root=os.path.dirname(wt_dir),
                wt_dir=wt_dir,
                kind=kind,
                number=retained_number,
                dispatch_id="retained-markerless",
                tick_log=tick_log,
                stage=stage,
                phase="dispatch",
            )
            if not archive_dir or not _finalize_harvest_archive(
                wt_dir,
                archive_dir,
                number=retained_number,
                stage=stage,
                phase="dispatch",
                dispatch_id="retained-markerless",
                tick_log=tick_log,
            ):
                log_archive_failure(retained_number, "retained-markerless")
                return True
            cleanup_scratch(wt_dir)
        return False

    def escalate_ambiguous(reason: str, *, valid_marker: bool = False) -> bool:
        if not valid_marker and retain_fixer(missing_marker=False):
            return True
        if entity is None or number is None or not pre_label or not stage:
            return True
        # Publish before the label moves, and hold the label when the post does
        # not land. Dispatch is blocked either way — the marker is unread, so
        # custody is retained regardless of what the remote state ends up
        # saying — which is what makes holding safe here: no engine is launched
        # while the escalation waits for its explanation.
        if not _publish_dispatch_escalation(
            entity=entity,
            number=number,
            stage=stage,
            outcome=pipeline.OUTCOME_AMBIGUOUS_MARKER,
            reason=reason,
            tick_log=tick_log,
        ):
            return True
        try:
            _relabel_with_context(
                entity,
                number,
                pre_label,
                pipeline.LABEL_NEEDS_HUMAN,
                tick_log=tick_log,
                phase="dispatch",
                stage=stage,
            )
        except subprocess.CalledProcessError as exc:
            if tick_log:
                _log_side_effect_failure(
                    tick_log=tick_log,
                    number=number,
                    stage=stage,
                    dispatch_id="",
                    operation=f"ambiguous-marker escalation: {reason}",
                    exc=exc,
                )
            return True
        # The marker stays: this path exists because it could not be proven safe
        # to clear, so the attempt counter stays with it.
        _end_dispatch_escalation(entity, number, stage, retains_marker=True)
        return True

    try:
        marker = publication.read(Path(marker_path))
    except OSError:
        return escalate_ambiguous("dispatch marker unreadable")
    if not isinstance(marker, dict):
        return escalate_ambiguous("dispatch marker is not an object")
    expected_number = number
    if expected_number is None:
        try:
            expected_number = int(os.path.basename(wt_dir).split("-", 1)[1])
        except (IndexError, ValueError):
            return escalate_ambiguous("worktree directory identity invalid")
    if not pipeline.valid_marker(
        marker,
        expected_pr=expected_number,
        expected_stage=stage or None,
    ):
        if pipeline.valid_marker(marker, expected_pr=expected_number):
            # Structurally sound, but written by another stage. One item has
            # one scratch directory, so this is what a fix-stage dispatch
            # finds when a reviewer engine already holds the PR. Escalating
            # would relabel live work as corrupt; the marker is custody, and
            # its own stage's harvest owns its lifecycle.
            if tick_log:
                tick_log.log(
                    pr=number, phase="dispatch", stage=stage,
                    action="skip",
                    reason="another stage's dispatch marker holds this item",
                    details={"marker_stage": str(marker.get("stage", ""))},
                )
            return True
        return escalate_ambiguous("dispatch marker structure invalid")
    try:
        classify_state, identity, _pid_alive = _classify_marker(
            wt_dir, marker, result_file=None,
        )
    except Exception:  # noqa: BLE001
        if isinstance(sys.exception(), _UnreadableCompletion):
            return True  # Retain the reviewer. Its dispatch marker is valid.
        return escalate_ambiguous("dispatch marker classification failed", valid_marker=True)
    if identity == "mismatched":
        return escalate_ambiguous("dispatch marker PID identity mismatched", valid_marker=True)
    if marker["stage"] == "fix" and classify_state in ("stale", "complete"):
        # Valid fixer markers always require a versioned report. Only
        # harvest can settle a missing report or an interrupted push.
        return True
    if marker["stage"] == "review" and classify_state == "complete":
        return True
    if classify_state in ("stale", "complete") and identity != "mismatched":
        # Archive evidence before cleanup so redispatch doesn't
        # silently destroy forensic state from a prior engine.
        dispatch_id = marker.get("dispatch_id")
        pr_number = marker.get("pr_number")
        kind = "issue" if os.path.basename(wt_dir).startswith("issue-") else "pr"
        if isinstance(dispatch_id, str) and isinstance(pr_number, int):
            archive_dir = _archive_harvest_evidence(
                wt_root=os.path.dirname(wt_dir),
                wt_dir=wt_dir,
                kind=kind,
                number=pr_number,
                dispatch_id=dispatch_id,
                tick_log=None,
                stage=stage,
                phase="dispatch",
            )
            if not archive_dir or not _finalize_harvest_archive(
                wt_dir,
                archive_dir,
                number=pr_number,
                stage=stage,
                phase="dispatch",
                dispatch_id=dispatch_id,
                tick_log=tick_log,
            ):
                log_archive_failure(pr_number, dispatch_id)
                return True
        else:
            return escalate_ambiguous("dispatch marker identity fields invalid")
        cleanup_scratch(wt_dir)
        return False
    return True


def _dispatch_config_errors(
    config: pipeline.ResolvedConfig, engine: str, permission_mode: str,
) -> list[str]:
    """Return the configuration errors that should stop one engine dispatch.

    Dispatch reads ``verify_tools`` and ``engine_settings`` again before each
    launch, and refuses on any error that read reports — except one in the
    admission cap, deadline, stall, round, cooldown, cadence, route or probe
    metadata keys. The tick reads
    those once, at its startup gate, and runs on the values validated there; an
    edit made since then is the next tick's to refuse. The selected engine
    and permission mode remain pinned while engine_settings is read again,
    so check compatibility against the actual arguments about to launch.
    An edit to an unrelated tuning key takes effect on the next tick.

    Args:
        config: The configuration dispatch just resolved.

    Returns:
        The errors that apply to this dispatch.
    """
    errors = [e for e in config.errors if e not in config.tuning_errors]
    if engine == "codex":
        problem = pipeline.codex_policy_problem(permission_mode, config.engine_settings)
        if problem:
            errors.append(problem)
    return errors


def _escalate_dispatch_setup_failure(
    *,
    entity: str,
    number: int,
    pre_label: str,
    stage: str,
    reason: str,
    engine: str,
    tick_log: TickLog | None = None,
    cleanup_dir: str | None = None,
    outcome: str = pipeline.OUTCOME_DISPATCH_SETUP_FAILED,
    conflict: _ConflictRefusal | None = None,
    posted_conflict: _ConflictRefusal | None = None,
) -> bool:
    """Fail closed on a pre-launch dispatch decision, explaining itself first.

    This owns every escalation DISPATCH makes *before* an engine exists. That
    boundary is the whole point: nothing has been spent, nothing is retained,
    and the item's only account of going red is the comment this publishes. The
    post-launch relabel guards are deliberately not routed here — an engine may
    still be alive and holding the marker there, and its harvest owns the
    explanation. Return True only after the label transition succeeds.

    Args:
        entity: ``"issue"`` or ``"pr"``.
        number: The issue or PR number.
        pre_label: The item's current pre-dispatch label.
        stage: Pipeline stage for tick-log entries.
        reason: Short human-readable failure reason.
        engine: Engine name for tick-log entries.
        tick_log: Tick log handle, or ``None``.
        cleanup_dir: Optional scratch directory to remove after relabel.
        outcome: The published outcome slug. Defaults to a setup failure; the
            review-policy gate passes its own, because that escalation is a
            deliberate routing decision rather than a breakage and a comment
            calling it a failure would misinform the PR's author.
        conflict: Verified PR and target inputs for a ready PR conflict
            or a fixer setup failure.
        posted_conflict: The earlier notice was verified against the local
            episode and authenticated history. Only the hold remains.
    """
    if posted_conflict:
        conflict = posted_conflict
    if tick_log:
        tick_log.log(
            pr=number,
            phase="dispatch",
            stage=stage,
            action="escalate",
            reason=reason,
            engine=engine,
        )
    can_relabel = posted_conflict is not None or _publish_dispatch_escalation(
        entity=entity,
        number=number,
        stage=stage,
        outcome=outcome,
        reason=reason,
        engine=engine,
        tick_log=tick_log,
        conflict=conflict,
    )
    if not can_relabel or (conflict and not conflict.current()):
        # Hold the label — but take the scratch with us. Three of these call
        # sites fire after the `state: "launching"` lease is written and before
        # anything is spawned, so what is left behind is a *phantom* lease: no
        # engine owns it and none ever will. Retaining it would defeat the hold
        # entirely, because HARVEST runs before DISPATCH: the next tick's
        # `reconcile_dispatch` sees `launching` while the item still sits at its
        # pre-dispatch label, converges to the terminal label with no comment,
        # and clears the very attempt budget this hold just spent. The retry
        # this return exists to enable would never run, and the item would land
        # exactly where it lands today — red and unexplained.
        #
        # Removing it is safe precisely because this helper is pre-launch by
        # contract: there is no engine result to retain and no custody to
        # transfer, so the next tick re-enters dispatch and re-attempts the post.
        if cleanup_dir is not None:
            cleanup_scratch(cleanup_dir)
        return False
    try:
        _relabel_with_context(
            entity, number, pre_label, pipeline.LABEL_NEEDS_HUMAN,
            tick_log=tick_log, phase="dispatch", stage=stage,
        )
    except subprocess.CalledProcessError:
        # A failed label edit cannot turn a proven pre-child failure into
        # a running dispatch. Keep the notice and the unstarted receipt.
        if conflict and cleanup_dir is not None:
            cleanup_scratch(cleanup_dir)
        return False
    _end_dispatch_escalation(entity, number, stage)
    if conflict:
        try:
            _conflict_receipt(number).unlink(missing_ok=True)
        except OSError as exc:
            if tick_log:
                tick_log.log(pr=number, phase="dispatch", stage=stage, action="merge_check_retry",
                             reason=f"Cannot retire the conflict setup record: {exc}")
    if cleanup_dir is not None:
        cleanup_scratch(cleanup_dir)
    return True


def _bound_skills_resolve(
    *,
    wt_dir: str,
    skills: Sequence[str],
    entity: str,
    number: int,
    pre_label: str,
    stage: str,
    engine: str,
    tick_log: TickLog | None = None,
    conflict: _ConflictRefusal | None = None,
) -> bool:
    """Fail closed when a prompt-bound skill doc is unreadable before launch.

    A skill binding is a path in a prompt, so a doc missing from the install
    degrades silently: the engine reads nothing, works without the discipline
    the binding exists to impose, and still emits its completion sentinel.
    Resolving the doc before spending anything turns that into a visible
    escalation.

    The fault this reports is a packaging defect rather than anything about the
    item. :func:`_guidance_blocked_stages` catches it once per tick before
    DISPATCH and holds the stage without touching labels, so this probe is the
    backstop for an install that changed between that check and this launch.
    Its per-item escalation is unchanged; it now fires only in that window.

    The probe emits its own ``skill_unresolved`` entry *before* escalating so the
    operator grep list distinguishes "the binding is broken" from the generic
    setup-failure escalate that follows it.

    Args:
        wt_dir: The engine's worktree, removed when the probe escalates.
        skills: The skill names this stage's prompt binds.
        entity: ``"issue"`` or ``"pr"``.
        number: The issue or PR number.
        pre_label: The item's current pre-dispatch label.
        stage: Pipeline stage for tick-log entries.
        engine: Engine name for tick-log entries.
        tick_log: Tick log handle, or ``None``.
        conflict: Confirmed merge inputs for a conflict fixer's setup notice.

    Returns:
        ``True`` when every doc resolved and dispatch may continue. ``False``
        after the item has been escalated and ``wt_dir`` cleaned up.
    """
    unresolved = unresolved_skill_docs(skills)
    if not unresolved:
        return True

    probe_paths = [skill_doc_path(name) for name in unresolved]
    reason = (
        "prompt-bound skill docs unreadable in the pipeline install: "
        f"{', '.join(probe_paths)}"
    )
    if tick_log:
        tick_log.log(
            pr=number,
            phase="dispatch",
            stage=stage,
            action="skill_unresolved",
            reason=reason,
            engine=engine,
            details={
                "skills": unresolved,
                "probe_paths": probe_paths,
                "worktree": wt_dir,
            },
        )
    _escalate_dispatch_setup_failure(
        entity=entity,
        number=number,
        pre_label=pre_label,
        stage=stage,
        reason=reason,
        engine=engine,
        tick_log=tick_log,
        cleanup_dir=wt_dir,
        conflict=conflict,
    )
    return False


def _publish_marker_or_revert(
    *,
    proc: subprocess.Popen[bytes],
    published_marker: dict[str, object],
    wt_dir: str,
    entity: str,
    pr_number: int,
    in_flight_label: str,
    pre_label: str,
    tick_log: TickLog | None = None,
    engine: str = "claude",
    stage: str = "implement",
) -> bool:
    """Publish the post-spawn marker; revert on failure.

    Writes the full dispatch marker with process identity via
    ``pipeline.atomic_write``. If the write fails (disk full,
    permissions), attempts to terminate the engine and revert the label.
    If termination also fails, writes a fallback marker so the next tick
    can reconcile the orphaned engine.

    Args:
        proc: The spawned engine subprocess.
        published_marker: Full marker dict with ``pid``, ``start_time``,
            ``pgid`` — but no ``state`` (leased consumed).
        wt_dir: Path to the worktree directory.
        entity: ``"pr"`` or ``"issue"`` — the GitHub entity type.
        pr_number: The PR or issue number.
        in_flight_label: The label set on dispatch (e.g. ``ai:implementing``).
        pre_label: The label to revert to on failure (e.g. ``ai:available``).
        tick_log: Tick log handle, or ``None``.
        engine: Engine name for logging (``"claude"``, ``"codex"``).
        stage: Pipeline stage for logging (``"implement"``, ``"review"``,
            ``"fix"``).

    Returns:
        ``True`` if the marker was published successfully, ``False`` if
        the fallback was triggered (engine terminated or fallback marker
        written).
    """
    try:
        pipeline.atomic_write(
            os.path.join(wt_dir, "dispatch.json"),
            json.dumps(published_marker),
        )
        return True
    except (OSError, ValueError):
        # Marker publish failed — the engine is running but untracked.
        # Try to terminate the engine and revert.
        if tick_log:
            tick_log.log(
                pr=pr_number, phase="dispatch", stage=stage,
                action="marker_publish_failed",
                reason="attempting engine termination + revert",
                engine=engine,
            )

        terminated = _terminate_engine(
            proc,
            pr_number,
            stage,
            engine,
            tick_log,
        )

        if terminated:
            # Engine dead — safe to revert label and clean up.
            try:
                _relabel_with_context(
                    entity, pr_number, in_flight_label, pre_label,
                    tick_log=tick_log, phase="dispatch", stage=stage,
                )
            except subprocess.CalledProcessError:
                pass
            marker_dispatch_id = published_marker.get("dispatch_id")
            dispatch_id = (
                marker_dispatch_id
                if isinstance(marker_dispatch_id, str) and marker_dispatch_id
                else "unknown"
            )
            archived = _archive_and_cleanup_scratch(
                wt_root=os.path.dirname(wt_dir),
                wt_dir=wt_dir,
                kind="issue" if entity == "issue" else "pr",
                number=pr_number,
                dispatch_id=dispatch_id,
                tick_log=tick_log,
                stage=stage,
                phase="dispatch",
                failure_reason="retaining scratch after marker publish failure",
            )
            if tick_log and archived:
                tick_log.log(
                    pr=pr_number, phase="dispatch", stage=stage,
                    action="reverted",
                    reason="marker publish failed, engine terminated",
                    engine=engine,
                )
        else:
            # Engine survived termination — write a pure lease fallback
            # marker for the next tick's HARVEST to reconcile. A pure
            # lease carries only state + provenance, never pid/start_time/
            # pgid, so it passes valid_marker's mutual-exclusion check.
            fallback: dict[str, object] = {
                k: v for k, v in published_marker.items()
                if k not in ("pid", "start_time", "pgid")
            }
            fallback["state"] = "launching"
            fallback["deadline"] = time.time() + 600  # 10 min grace
            try:
                pipeline.atomic_write(
                    os.path.join(wt_dir, "dispatch.json"),
                    json.dumps(fallback),
                )
            except (OSError, ValueError):
                pass
            if tick_log:
                tick_log.log(
                    pr=pr_number, phase="dispatch", stage=stage,
                    action="fallback_marker_written",
                    reason="marker publish + termination both failed",
                    engine=engine,
                )
        return False


def _terminate_engine(
    proc: subprocess.Popen[bytes],
    pr_number: int,
    stage: str,
    engine: str,
    tick_log: TickLog | None = None,
) -> bool:
    """Terminate a spawned engine after a post-spawn failure.

    Called when relabel fails after the engine is already running.
    Terminates and verifies the entire process group created by
    ``start_new_session=True``. Never raises — the engine group may already
    have exited.

    Args:
        proc: The spawned engine subprocess.
        pr_number: The PR or issue number.
        stage: Pipeline stage (``"review"``, ``"implement"``, ``"fix"``).
        engine: Engine name (``"claude"``, ``"codex"``).
        tick_log: Tick log handle, or ``None``.

    Returns:
        ``True`` when the entire engine group was confirmed dead, ``False``
        when SIGKILL did not stop every member within the grace period. A
        ``False`` return means the caller must NOT delete the dispatch
        marker — the orphan must be preserved so the next tick's
        HARVEST can re-attempt the kill on proven identity.
    """
    try:
        stopped = process_control.terminate_process_group(
            proc.pid,
            grace_seconds=5,
            kill_grace_seconds=2,
            poll_interval=0.5,
        )
    except ValueError:
        stopped = False
    if not stopped and tick_log:
        tick_log.log(
            pr=pr_number, phase="dispatch", stage=stage,
            action="kill_failed",
            reason="engine group survived SIGKILL after relabel failure",
            engine=engine,
        )
    return stopped


def dispatch_reviewers(
    tick_log: TickLog | None = None,
    target: tuple[str, int] | None = None,
    authoritative_in_flight: list[pipeline.InFlightRef] | None = None,
    review_model: str = "",
    review_effort: str = "",
    trusted_author: str = "",
    max_in_flight: int = pipeline.DEFAULT_MAX_IN_FLIGHT,
    timeout_seconds: int = REVIEW_TIMEOUT,
    stall_seconds: int = ENGINE_STALL_SECONDS,
    stall_startup_grace_seconds: int = ENGINE_STALL_STARTUP_GRACE_SECONDS,
    *,
    only: Sequence[tuple[str, int]] | None = None,
    approved_reviewers: Sequence[str] = (),
    first_review: str = "standard",
) -> None:
    """Dispatch reviewer engines for PRs at ai:implemented / ai:revised.

    Queries open PRs with the ``ai:implemented`` or ``ai:revised`` labels,
    applies the trusted-candidate gate (same author, same repo), checks the
    admission cap, and launches a codex reviewer engine for each eligible PR.

    Args:
        tick_log: Tick log handle, or ``None`` to skip logging.
        target: Optional ``("pr", N)`` tuple to restrict to a single PR.
            Non-pr targets (e.g. ``("issue", 42)``) skip silently.
        authoritative_in_flight: Pre-computed authoritative in-flight refs
            from :func:`read_authoritative_in_flight_labels`. When
            ``None``, the function resolves them itself. **Appended to in
            place** for every engine launched here: the caller passes one
            list to all three dispatchers, so this is the tick's single
            record of what it has already launched, and the only evidence
            that survives a lagging GitHub read within one DISPATCH phase.
        review_model: Model override for the reviewer engine. Empty means
            "resolve from the operator's codex config".
        review_effort: Reasoning-effort override for the reviewer engine.
            Empty means "resolve from the operator's codex config".
        first_review: Operator policy, or explicit_effort for a run-level override.
        approved_reviewers: Additional eligible discussion authors for this target.
        trusted_author: The operator login this tick resolved and validated.
            The tick always passes it, so admission uses the identity startup
            checked. Empty falls back to :data:`TRUSTED_REVIEW_AUTHOR`, bound
            at successful startup, for direct callers.
        max_in_flight: The admission cap. The tick always passes the value
            its startup gate validated; the default serves direct callers.
        timeout_seconds: Reviewer deadline from dispatch. The tick passes the
            ``review_timeout_seconds`` its startup gate validated; the default
            serves direct callers.
        stall_seconds: Advisory output-silence limit recorded in both marker forms.
        stall_startup_grace_seconds: Extra silence allowed before first output.
        only: Resolved ``--only`` scope items, or ``None``. When set, each
            listed PR is read directly in list order and the label queue is
            not listed, so a listed PR beyond the bounded queue page is still
            found and an unlisted PR is never read or written. Trust and
            eligibility gates still apply. Unlike ``target`` this scopes new
            launches alone; HARVEST stays global.
    """
    trusted_author = trusted_author or TRUSTED_REVIEW_AUTHOR
    # Target type gate: only dispatch for pr targets.
    if target is not None and target[0] != "pr":
        return

    # Skip this reviewer phase if Codex fails the minimum version check.
    try:
        reviewer_binary = verify_codex_bin()
    except RuntimeError:
        if tick_log:
            tick_log.log(
                pr=None, phase="dispatch", stage="review",
                action="skip",
                reason="codex version check failed",
                engine="codex",
            )
        return

    # Resolve authoritative in-flight labels if not provided. A caller-supplied
    # list is used as-is and appended to in place: it is the tick's shared
    # record of what it has already launched, and copying it here would hide
    # this stage's launches from the stages that run after it.
    if authoritative_in_flight is None:
        try:
            authoritative_in_flight = read_authoritative_in_flight_labels()
        except (subprocess.CalledProcessError, ValueError):
            return

    # An --only list reads its PRs directly, in list order, so a listed PR
    # beyond the bounded label page is still found and an unlisted PR is
    # never read. Otherwise collect both pre-dispatch label queues.
    if only is not None:
        candidates = _read_listed_prs(only, stage="review", tick_log=tick_log)
    else:
        candidate_nums: set[int] = set()
        for pre_label in (pipeline.LABEL_IMPLEMENTED, pipeline.LABEL_REVISED):
            try:
                lines = gh_text(
                    "pr", "list",
                    "--label", pre_label,
                    "--state", "open",
                    # Match the actionable-queue scan limit: held candidates
                    # now stay on their pre-dispatch label, so a default-size
                    # page they fill would starve eligible work beyond it.
                    "--limit", str(_ACTIONABLE_QUEUE_SCAN_LIMIT),
                    "--json", "number",
                    "-q", ".[].number",
                )
            except subprocess.CalledProcessError:
                continue
            for line in lines.splitlines():
                line = line.strip()
                if line.isdigit():
                    candidate_nums.add(int(line))
        # Sort for deterministic dispatch order.
        candidates = sorted(candidate_nums)

    if not candidates:
        return

    for pr_number in candidates:
        # Target filter
        if target is not None and pr_number != target[1]:
            continue

        # Eligibility gate: prove from the item's own label set that no engine
        # holds it and no human hold outranks it, before anything mutates.
        pre_label = _resolve_dispatchable_pickup_label(
            "pr", pr_number,
            stage="review",
            authoritative_in_flight=authoritative_in_flight,
            tick_log=tick_log,
        )
        if pre_label is None:
            continue

        wt_dir = os.path.join(WT_ROOT, f"pr-{pr_number}")
        if _existing_marker_blocks_dispatch(
            wt_dir,
            entity="pr",
            number=pr_number,
            pre_label=pre_label,
            stage="review",
            tick_log=tick_log,
        ):
            if tick_log:
                tick_log.log(
                    pr=pr_number,
                    phase="dispatch",
                    stage="review",
                    action="skip",
                    reason="existing dispatch or pending response retains custody",
                    engine="codex",
                )
            continue

        # Admission check
        admission = can_dispatch_now(max_in_flight=max_in_flight)
        if not admission.can_dispatch:
            if tick_log:
                tick_log.log(
                    pr=pr_number, phase="dispatch", stage="review",
                    action="skip",
                    reason=admission.log_reason,
                    engine="codex",
                    details={
                        "in_flight": admission.in_flight_count,
                        "max": admission.max_in_flight,
                    },
                )
            continue

        # Trusted-candidate gate
        try:
            candidate = gh_json(
                "pr", "view", str(pr_number),
                "--json", "author,headRepository,isCrossRepository",
            )
        except (subprocess.CalledProcessError, ValueError):
            continue

        if not pipeline.trusted_review_candidate(
            candidate,
            trusted_author=trusted_author,
            trusted_repo=TRUSTED_HEAD_REPO,
        ):
            if tick_log:
                tick_log.log(
                    pr=pr_number, phase="dispatch", stage="review",
                    action="skip",
                    reason="untrusted candidate",
                    engine="codex",
                )
            continue

        # Label actor gate (D18): the operator's login added this label.
        if not _pr_pickup_admitted(
            pr_number, stage="review", pre_label=pre_label, engine="codex",
            tick_log=tick_log,
        ):
            continue

        # Launch
        _dispatch_one_reviewer(
            pr_number=pr_number, reviewer_binary=reviewer_binary,
            pre_label=pre_label,
            tick_log=tick_log,
            review_model=review_model,
            review_effort=review_effort,
            first_review=first_review,
            trusted_author=trusted_author,
            approved_reviewers=approved_reviewers,
            timeout_seconds=timeout_seconds,
            stall_seconds=stall_seconds,
            stall_startup_grace_seconds=stall_startup_grace_seconds,
        )

        # Track this new engine in the in-flight set.
        authoritative_in_flight.append(
            pipeline.InFlightRef(
                kind="pr", number=pr_number, label=pipeline.LABEL_REVIEWING,
            )
        )


def _read_pr_discussion(
    pr_number: int, *, stage: str, engine: str, tick_log: TickLog | None,
    policy: pipeline.DiscussionPolicy, include_reviews: bool,
) -> tuple[dict, list[object]] | None:
    """Confirm shared records before projecting a separate view for the worker."""
    try:
        history = discussion_context.acquire(
            gh_json, TRUSTED_HEAD_REPO, pr_number, _summary_closure,
        )
        comments = _read_comment_history(
            pr_number, phase="dispatch", stage=stage, tick_log=tick_log,
            trusted_author=policy.operator, approved_reviewers=policy.approved_reviewers,
            include_reviews=include_reviews, discussion_pr=history["pr"],
        )
        if comments is None:
            return None
        discussion, omitted = discussion_context.worker_view(history, policy)
    except discussion_context.ContextError as exc:
        if tick_log:
            tick_log.log(
                pr=pr_number, phase="dispatch", stage=stage, action="skip",
                reason=f"required PR discussion unavailable: {exc} — retained for retry",
                engine=engine,
            )
        return None
    except ValueError as exc:
        if tick_log:
            tick_log.log(pr=pr_number, phase="dispatch", stage=stage,
                         action="comment_history_refused", reason=str(exc), engine=engine)
        return None
    if omitted and tick_log:
        tick_log.log(pr=pr_number, phase="dispatch", stage=stage, engine=engine,
                     action="discussion_filtered", reason="ineligible discussion omitted",
                     details=omitted)
    return discussion, comments


def _write_pr_discussion(
    wt_dir: str, discussion: dict, values: dict[str, str], *,
    pr_number: int, stage: str, engine: str, tick_log: TickLog | None,
) -> dict[str, str] | None:
    """Supply complete eligible evidence inside disposable scratch, outside git's index.

    A fresh directory avoids paths/symlinks supplied by the PR. Its internal
    ignore file excludes itself and every payload from ordinary git add -A.
    Existing scratch cleanup/archive owns the directory's lifetime. Large
    selected reports also move to files; no discussion text changes argv size.
    """
    try:
        directory = Path(tempfile.mkdtemp(prefix=".pr-pipeline-context-", dir=wt_dir))
        (directory / ".gitignore").write_text("*\n", encoding="utf-8")
        path = directory / "discussion.json"
        path.write_text(
            json.dumps(discussion_context.readable(discussion), ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )
        supplied = {"discussion_file": str(path.resolve())}
        for name, value in values.items():
            if len(value.encode("utf-8")) > FIXER_CONTEXT_BUDGET:
                source = directory / f"{name}.json"
                parts = {"textParts": [
                    value[start:start + 256] for start in range(0, len(value), 256)
                ]}
                source.write_text(json.dumps(parts, ensure_ascii=False, indent=2), encoding="utf-8")
                supplied[name] = (
                    f"Read the full {name} from `{source.resolve()}`. "
                    "Join its ordered textParts without a separator. "
                    "This file is required task evidence."
                )
            else:
                supplied[name] = value
        return supplied
    except (OSError, ValueError) as exc:
        if tick_log:
            tick_log.log(
                pr=pr_number, phase="dispatch", stage=stage, action="skip",
                reason=f"cannot supply complete PR discussion: {exc} — retained for retry",
                engine=engine,
            )
        cleanup_scratch(wt_dir)
        return None


def _review_start_path(root: str, number: int) -> Path:
    identity = TRUSTED_HEAD_REPO.casefold().replace("/", "+")
    return Path(root) / ".review-starts" / f"{identity}-pr-{number}"


def _archived_review_started(root: Path, number: int) -> bool:
    """Older wrappers left no start record. Check this checkout's PR archives.

    A published reviewer marker precedes exec, so even without a result the
    start is uncertain. Only a bound startup failure can clear that dispatch.
    """
    archives = root / ".harvest-evidence"
    if entry_present(archives) is False:
        return False
    prefix = f"pr-{number}-"
    for archive in archives.iterdir():
        if not archive.name.startswith(prefix):
            continue
        marker = publication.read(archive / "dispatch.json")
        # Fixers share the PR namespace. A damaged reviewer bundle can still
        # be identified by its dispatch name or by retained reviewer output.
        stage = marker.get("stage") if isinstance(marker, dict) else None
        named_review = archive.name.startswith(prefix + "review-")
        if stage == "fix" and not named_review:
            continue
        if any(entry_present(archive / name) is not False for name in ("review.json", "review-rejected.json")):
            return True
        if not isinstance(marker, dict) or not pipeline.valid_marker(
            marker, expected_pr=number, expected_stage="review",
        ):
            if named_review or stage == "review" or entry_present(archive / "completion.json") is not False:
                return True
            continue

        envelope = publication.read(archive / "completion.json")
        if not isinstance(envelope, dict) or not pipeline.validate_failure_envelope(
            envelope, expected_dispatch_id=marker["dispatch_id"],
            report_protocol_version=marker.get("report_protocol_version"),
        ):
            return True
        # The wrapper reports EngineExitError after exec. Unknown failure
        # classes must not be interpreted as proof that exec failed.
        if (envelope["wrapper_pid"] != marker.get("pid") or envelope["exit_status"] != 1
                or envelope["error_class"] not in {
                    "FileNotFoundError", "PermissionError", "NotADirectoryError",
                    "IsADirectoryError", "FileExistsError", "OSError", "ValueError",
                }):
            return True
    return False


def _review_choice(policy: str, model: str, mode: str, comments: list[object],
                   discussion: pipeline.DiscussionPolicy, record: Path, number: int) -> str:
    """Use authenticated history and local starts, never labels or the fix budget."""
    if policy != "ultra_with_subagents":
        return "explicit_effort" if policy == "explicit_effort" else "standard"
    if fallback := review_workspace.first_review_fallback(model, mode):
        return fallback
    if pipeline.has_prior_ai_review(comments, trusted_author=discussion.operator,
                                    approved_reviewers=discussion.approved_reviewers):
        return "trusted_review"
    try:
        record.lstat()
    except FileNotFoundError:
        if _archived_review_started(Path(WT_ROOT), number):
            return "prior_or_uncertain_launch"
        return "first_ai_review"
    # Existence alone disqualifies a repeat, even for an interrupted write.
    return "prior_or_uncertain_launch"


def _dispatch_one_reviewer(
    *,
    pr_number: int,
    reviewer_binary: str = "",
    pre_label: str,
    tick_log: TickLog | None = None,
    review_model: str = "",
    review_effort: str = "",
    first_review: str = "standard",
    trusted_author: str = "",
    approved_reviewers: Sequence[str] = (),
    timeout_seconds: int = REVIEW_TIMEOUT,
    stall_seconds: int = ENGINE_STALL_SECONDS,
    stall_startup_grace_seconds: int = ENGINE_STALL_STARTUP_GRACE_SECONDS,
) -> None:
    """Launch a single codex reviewer engine for one PR.

    Resolves base/head SHAs, fetches the PR head into local objects, runs
    the policy-touch gate (escalating to human when the PR modifies
    reviewer-governing files), creates an isolated git worktree at the
    PR head, writes a lease marker, and launches the reviewer via
    ``engine_wrapper.py`` as a subprocess. On launch failure, the worktree
    is cleaned up and the PR label is left unchanged.

    Args:
        pr_number: The PR number to review.
        pre_label: The PR's label before dispatch (``ai:implemented`` or
            ``ai:revised``).
        tick_log: Tick log handle, or ``None``.
        review_model: Resolved reviewer model. Empty means "resolve from the
            operator config" (see :func:`resolve_reviewer_model_settings`).
        review_effort: Resolved reviewer reasoning effort. Empty means
            "resolve from the operator config".
        first_review: Operator policy, or explicit_effort for a run-level override.
        approved_reviewers: Additional eligible discussion authors for this target.
        trusted_author: The operator login this tick resolved. Empty falls
            back to the active tick's :data:`TRUSTED_REVIEW_AUTHOR`, for the
            direct callers that are not running a tick.
        timeout_seconds: Seconds from dispatch to the deadline recorded in
            the marker, which reconciliation enforces.
        stall_seconds: Advisory output-silence limit recorded in both marker forms.
        stall_startup_grace_seconds: Extra silence allowed before first output.
    """
    trusted_author = trusted_author or TRUSTED_REVIEW_AUTHOR
    wt_dir = os.path.abspath(os.path.join(WT_ROOT, f"pr-{pr_number}"))
    dispatch_id = f"review-{pr_number}-{int(time.time())}"

    # Custody guard: never dispatch over an existing marker whose engine
    # may still be alive (crash window between marker publish and relabel).
    if _existing_marker_blocks_dispatch(
        wt_dir,
        entity="pr",
        number=pr_number,
        pre_label=pre_label,
        stage="review",
        tick_log=tick_log,
    ):
        if tick_log:
            tick_log.log(
                pr=pr_number, phase="dispatch", stage="review",
                action="skip",
                reason="existing dispatch or pending response retains custody",
                engine="codex",
            )
        return

    # Resolve repo root for git operations.
    try:
        checkout_root = git("rev-parse", "--show-toplevel")
    except subprocess.CalledProcessError:
        return

    # Fetch and resolve base/head SHAs for the drift guards. The base ref must
    # come from authoritative PR metadata: a stacked PR's base is another branch,
    # so guessing "main" would compute a plausible merge-base against the wrong
    # target and record the wrong freshness ref — a review could then be promoted
    # against a base the PR does not have. Without the metadata there is no valid
    # diff or freshness contract; retain the PR and let the next tick retry.
    try:
        base_ref = gh_text(
            "pr", "view", str(pr_number),
            "--json", "baseRefName", "-q", ".baseRefName",
        )
    except subprocess.CalledProcessError:
        base_ref = ""
    if not _valid_pr_base(base_ref):
        if tick_log:
            tick_log.log(
                pr=pr_number, phase="dispatch", stage="review",
                action="skip",
                reason="failed to read PR base ref — retained for retry",
                engine="codex",
            )
        return

    try:
        base_tip_sha = _fetch_base(checkout_root, base_ref)
    except subprocess.CalledProcessError:
        _escalate_dispatch_setup_failure(
            entity="pr",
            number=pr_number,
            pre_label=pre_label,
            stage="review",
            reason=f"failed to fetch base ref {base_ref!r}",
            engine="codex",
            tick_log=tick_log,
        )
        return

    try:
        head_sha = gh_text(
            "pr", "view", str(pr_number),
            "--json", "headRefOid", "-q", ".headRefOid",
        )
    except subprocess.CalledProcessError:
        return

    if not head_sha:
        return

    discussion_policy = pipeline.DiscussionPolicy(trusted_author, approved_reviewers)
    inputs = _read_pr_discussion(
        pr_number, stage="review", engine="codex", tick_log=tick_log,
        policy=discussion_policy,
        include_reviews=pre_label == pipeline.LABEL_REVISED,
    )
    if inputs is None:
        return
    discussion, fix_comments = inputs
    pr_title, pr_body = discussion["pr"]["title"], discussion["pr"]["body"]

    # Pin the published reasoning and its round token from one snapshot. A
    # failed read must not launch a reviewer without the revision rationale.
    fix_round, fixer_summary, original_review = "", "", ""
    original_finding_references = "No originating finding snapshot."
    if pre_label == pipeline.LABEL_REVISED:
        fix_round, fixer_summary = pipeline.latest_fixer_context(
            fix_comments, trusted_author=trusted_author,
        )
        original_review = pipeline.fixer_original_review(
            fix_comments, fixer_summary, trusted_author=trusted_author,
            approved_reviewers=approved_reviewers,
        )
        needs_original = bool(fix_round) or pipeline.fixer_reports.is_current_comment(fixer_summary)
        try:
            if needs_original and not original_review:
                raise ValueError("missing original review")
            pinned = publication.fixer_handoff(WT_ROOT, pr_number, head_sha, fix_round, original_review)
            if original_review:
                snapshot = pipeline.fixer_input_handoff(
                    original_review, kind="approved" if pipeline.approved_input_pin(fixer_summary) else "review",
                    allow_empty=True,
                )
                portable = pipeline.fixer_reports.conflict_context(fixer_summary, head_sha, fix_round, snapshot)
                if portable:
                    conflict = portable["conflict"]
                    if conflict["base_ref"] != base_ref:
                        raise ValueError("The published conflict target changed.")
                    if "review_refs" not in conflict and conflict["review_sha256"] != snapshot["comment_sha256"]:
                        raise ValueError("The original review does not match the conflict.")
                    if "review_refs" in conflict:
                        review = pipeline.pinned_pipeline_review(
                            fix_comments, conflict["review_sha256"], trusted_author=trusted_author,
                        )
                        prior = pipeline.review_reports.handoff(review, allow_empty=True)
                        if prior["finding_refs"] != conflict["review_refs"]:
                            raise ValueError("the accompanying review references changed")
                        original_review += "\n\nOriginating pipeline review\n\n" + review
                    snapshot = portable
                if not pipeline.review_reports.valid_handoff(snapshot):
                    raise ValueError("The original review has no findings or conflict.")
                if pinned and snapshot != pinned:
                    raise ValueError("original finding references changed")
                original_finding_references = json.dumps(snapshot)
        except ValueError:
            if tick_log:
                tick_log.log(
                    pr=pr_number, phase="dispatch", stage="review", action="skip",
                    reason="fixer report, original review or head missing or mismatched — retained for retry",
                    engine="codex",
                )
            return

    # Fetch the PR head so head_sha is available in local objects. This is
    # required both for the policy gate diff and for creating the worktree.
    try:
        _fetch(checkout_root, f"pull/{pr_number}/head")
    except subprocess.CalledProcessError:
        _escalate_dispatch_setup_failure(
            entity="pr",
            number=pr_number,
            pre_label=pre_label,
            stage="review",
            reason="failed to fetch PR head",
            engine="codex",
            tick_log=tick_log,
        )
        return

    # Compute the diff anchor from the pinned tip. A shorthand remote ref
    # can move between fetches or resolve to a local tag of the same name.
    try:
        base_sha = git("-C", checkout_root, "merge-base", base_tip_sha, head_sha)
    except subprocess.CalledProcessError:
        _escalate_dispatch_setup_failure(
            entity="pr",
            number=pr_number,
            pre_label=pre_label,
            stage="review",
            reason="failed to compute merge-base for review diff",
            engine="codex",
            tick_log=tick_log,
        )
        return

    # Harvest retries reuse the existing marker. A new launch with a posted
    # token would suppress fresh findings and leave the old review in charge.
    if pipeline.review_already_posted(
        fix_comments, base_sha, head_sha, base_tip_sha=base_tip_sha,
        base_ref=base_ref, fix_round=fix_round, trusted_author=trusted_author,
    ):
        _escalate_dispatch_setup_failure(
            entity="pr", number=pr_number, pre_label=pre_label, stage="review",
            reason="This range and round were already reviewed. Restore the matching fixer report "
                   "for an unreviewed fix and use ai:revised, or resolve the review manually.",
            engine="codex", tick_log=tick_log,
        )
        return

    # Policy gate: prevent auto-review of PRs that modify reviewer-governing
    # instructions (CLAUDE.md, AGENTS.md, review checklist). A PR that edits
    # these files supplies instructions the reviewer itself would follow —
    # "untrusted input controls the validator." Route such PRs to a human.
    # Head SHA is now in local objects (fetched above), so the diff resolves.
    try:
        raw_diff = git(
            "-C", checkout_root, "diff", "--name-only",
            f"{base_sha}..{head_sha}",
        )
    except subprocess.CalledProcessError:
        _escalate_dispatch_setup_failure(
            entity="pr",
            number=pr_number,
            pre_label=pre_label,
            stage="review",
            reason="git diff failed (head SHA unavailable)",
            engine="codex",
            tick_log=tick_log,
            cleanup_dir=wt_dir,
        )
        return
    changed_paths = [p for p in raw_diff.splitlines() if p.strip()]
    if pipeline.touches_review_policy(changed_paths, TRUSTED_HEAD_REPO):
        _escalate_dispatch_setup_failure(
            entity="pr",
            number=pr_number,
            pre_label=pre_label,
            stage="review",
            reason="PR touches reviewer policy files — routing to human",
            engine="codex",
            tick_log=tick_log,
            cleanup_dir=wt_dir,
            outcome=pipeline.OUTCOME_REVIEW_POLICY_TOUCHED,
        )
        return

    # Create an isolated git worktree at the PR head SHA. This ensures
    # ``git rev-parse --show-toplevel`` from wt_dir returns the worktree
    # root, not the parent checkout, and the codex reviewer reviews
    # the actual PR head rather than whatever is checked out in the
    # operator's workspace.
    try:
        git("-C", checkout_root, "worktree", "prune")
        git("-C", checkout_root, "worktree", "add",
            "--detach", wt_dir, head_sha)
    except subprocess.CalledProcessError:
        _escalate_dispatch_setup_failure(
            entity="pr",
            number=pr_number,
            pre_label=pre_label,
            stage="review",
            reason="failed to create reviewer worktree",
            engine="codex",
            tick_log=tick_log,
            cleanup_dir=wt_dir,
        )
        return

    context_values = _write_pr_discussion(
        wt_dir, discussion,
        {"pr_title": pr_title, "pr_body": pr_body,
         "fixer_summary": fixer_summary or "No published fixer summary.",
         "original_review": original_review or "No originating review available for this round.",
         "original_finding_references": original_finding_references},
        pr_number=pr_number, stage="review", engine="codex", tick_log=tick_log,
    )
    if context_values is None:
        return

    deadline = time.time() + timeout_seconds

    lease_marker: dict[str, object] = {
        "engine": "codex",
        "stage": "review",
        "pr_number": pr_number,
        "deadline": deadline,
        "base_ref": base_ref,
        "base_sha": base_sha,        # merge-base: what Codex diffs against
        "base_tip_sha": base_tip_sha,  # target tip for audit and replay
        "report_protocol_version": pipeline.review_reports.VERSION,
        **({"fix_round": fix_round} if fix_round else {}),
        "head_sha": head_sha,
        "pre_label": pre_label,
        "dispatch_id": dispatch_id,
        "state": "launching",
        "stall_seconds": stall_seconds,
        "stall_startup_grace_seconds": stall_startup_grace_seconds,
    }
    try:
        pipeline.atomic_write(
            os.path.join(wt_dir, "dispatch.json"),
            json.dumps(lease_marker),
        )
    except (OSError, ValueError):
        # Lease write failed — cannot proceed safely. Leave no state.
        cleanup_scratch(wt_dir)
        if tick_log:
            tick_log.log(
                pr=pr_number, phase="dispatch", stage="review",
                action="lease_write_failed",
                reason="atomic_write of lease marker raised OSError",
                engine="codex",
            )
        return

    # Build a scrubbed environment for the reviewer engine (env -i isolation).
    # The design's reviewer-isolation allowlist (§ Reviewer isolation) is:
    #   PATH, HOME (scrub dir), CODEX_HOME, GIT_TERMINAL_PROMPT=0, TMPDIR.
    # Provider API keys (DEEPSEEK_API_KEY, OPENAI_API_KEY, ANTHROPIC_API_KEY)
    # are explicitly excluded: the reviewer authenticates via the CODEX_HOME
    # auth.json symlink, not provider keys. Forwarding them to this prompt-
    # injection surface enables exfiltration through posted review comments.
    scrub_dir = os.path.abspath(os.path.join(WT_ROOT, f"pr-{pr_number}-scrub"))
    codex_home = os.path.join(scrub_dir, ".codex")
    os.makedirs(codex_home, exist_ok=True)
    auth_src = os.path.join(_operator_codex_home(), "auth.json")
    auth_dst = os.path.join(codex_home, "auth.json")
    if os.path.isfile(auth_src) and not os.path.exists(auth_dst):
        try:
            os.symlink(auth_src, auth_dst)
        except OSError:
            pass  # non-fatal: codex may resolve auth via other means

    reviewer_env: dict[str, str] = {
        "HOME": scrub_dir,
        "CODEX_HOME": codex_home,
        "PATH": os.environ.get("PATH", "/usr/local/bin:/usr/bin:/bin"),
        "GIT_TERMINAL_PROMPT": "0",
        "TMPDIR": os.path.join(scrub_dir, "tmp"),
    }
    os.makedirs(reviewer_env["TMPDIR"], exist_ok=True)

    try:
        review_skills = native_skills.prepare_reviewer(
            skills=native_skills.REVIEW_SKILLS,
            install_root=pipeline.INSTALL_SKILLS_ROOT, scrub_dir=Path(scrub_dir),
        )
    except (OSError, ValueError):
        _escalate_dispatch_setup_failure(
            entity="pr", number=pr_number, pre_label=pre_label, stage="review",
            reason="installed native reviewer skill catalog unavailable",
            engine="codex", tick_log=tick_log, cleanup_dir=wt_dir,
        )
        return

    # Build the reviewer engine command via engine_wrapper.
    result_path = os.path.join(wt_dir, "review.json")
    envelope_path = os.path.join(wt_dir, "completion.json")
    observation_path = os.path.join(wt_dir, "review-observation.json")
    engine_wrapper_py = os.path.join(
        os.path.dirname(os.path.abspath(__file__)),
        "..", "engine_wrapper.py",
    )

    review_prompt = load_prompt_template("reviewer", {
        "pr_number": pr_number,
        "base_ref": base_ref,
        "base_sha": base_sha,
        "head_sha": head_sha,
        "trusted_head_repo": TRUSTED_HEAD_REPO,
        "trusted_review_author": trusted_author,
        **context_values,
        "report_allowance": pipeline.review_reports.AUTHOR_ALLOWANCE,
    })

    review_prompt = native_skills.reviewer_prompt(review_skills) + "\n\n" + review_prompt

    auto_approval = os.environ.get("PR_PIPELINE_REVIEW_AUTO_APPROVAL") == "1"
    workspace = None
    workspace_mode = "automatic-approval" if auto_approval else "read-only"
    if platform.system() in review_workspace.HOSTS and reviewer_binary and not auto_approval:
        try:
            version = _parse_codex_version(codex_version.probe(reviewer_binary, env=reviewer_env))
            if version >= review_workspace.MIN_CODEX:
                workspace = review_workspace.prepare(
                    Path(wt_dir), base_sha, head_sha, Path(context_values["discussion_file"]).parent,
                    review_skills, reviewer_env,
                )
                workspace_mode = "disposable"
                review_prompt = review_workspace.GUIDANCE + "\n\n" + review_prompt
        except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as exc:
            _escalate_dispatch_setup_failure(
                entity="pr", number=pr_number, pre_label=pre_label, stage="review",
                reason=f"cannot prepare the review project ({type(exc).__name__})",
                engine="codex", tick_log=tick_log, cleanup_dir=wt_dir,
            )
            return
    if auto_approval:
        review_prompt = reviewer_sandbox.AUTO_GUIDANCE + "\n\n" + review_prompt
        if tick_log:
            tick_log.log(pr=pr_number, phase="dispatch", stage="review",
                         action="review_auto_approval", engine="codex", dispatch_id=dispatch_id,
                         reason="Approved commands may run outside the read-only sandbox.")

    # The production tick passes both validated choices, so this check
    # reads no preferences. Direct callers may still omit either field.
    resolved_model, resolved_effort = resolve_reviewer_model_settings(
        model_override=review_model, effort_override=review_effort,
    )
    record = _review_start_path(WT_ROOT, pr_number)
    try:
        choice = _review_choice(first_review, resolved_model, workspace_mode,
                                fix_comments, discussion_policy, record, pr_number)
    except (OSError, ValueError):
        _escalate_dispatch_setup_failure(
            entity="pr", number=pr_number, pre_label=pre_label, stage="review",
            reason="cannot establish first review history",
            engine="codex", tick_log=tick_log, cleanup_dir=wt_dir,
        )
        return
    delegate = choice == "first_ai_review"
    if delegate:
        resolved_effort = "ultra"
        review_prompt = (review_workspace.LEAD_GUIDANCE + f"\nDeadline (Unix seconds) {int(deadline)}.\n\n"
                         + review_prompt)
    workspace_args = workspace.arguments(delegate=delegate) if workspace else ["-s", "read-only"]
    review_details = {
        "model": resolved_model, "effort": resolved_effort, "workspace": workspace_mode,
        "review_reason": choice, "delegation_allowed": delegate,
        **({"effort_source": "first_review"} if delegate else {}),
    }
    if tick_log:
        tick_log.log(
            pr=pr_number, phase="dispatch", stage="review",
            action="model_resolved",
            reason=f"model={resolved_model} effort={resolved_effort}",
            engine="codex",
            dispatch_id=dispatch_id,
            details=review_details,
        )

    engine_cmd = [
        sys.executable, engine_wrapper_py, "run",
        "--dispatch-id", dispatch_id,
        "--marker-path", os.path.join(wt_dir, "dispatch.json"),
        "--result-path", result_path,
        "--envelope-path", envelope_path,
        "--observation-path", observation_path,
        "--launch-record", str(record),
        *(["--delegation-allowed"] if delegate else []),
        "--heartbeat", _heartbeat_path(wt_dir),
        "--stall-seconds", str(stall_seconds),
        "--stall-startup-grace-seconds", str(stall_startup_grace_seconds),
        "--engine", "codex",
        "--stage", "review",
        "--pr-number", str(pr_number),
        "--deadline", str(deadline),
        "--base-ref", base_ref,
        "--base-sha", base_sha,
        "--base-tip-sha", base_tip_sha,
        "--report-protocol-version", str(pipeline.review_reports.VERSION),
        *(["--fix-round", fix_round] if fix_round else []),
        "--head-sha", head_sha,
        "--pre-label", pre_label,
        "--",
        "codex", "exec",
        "--json",
        "--output-schema",
        os.path.join(os.path.dirname(os.path.abspath(__file__)),
                     "..", "review-schema.json"),
        *workspace_args,
        "--ephemeral",
        "--ignore-user-config",
        # Block project-level execpolicy .rules from the PR head worktree —
        # same vulnerability class as the CLAUDE.md/AGENTS.md policy gate.
        "--ignore-rules",
        # --ignore-user-config discards ~/.codex/config.toml, so model and
        # effort must be passed explicitly or codex silently falls back to
        # its built-in defaults. The tick reads the operator's config on the
        # trusted side and forwards exactly these two values —
        # resolve_reviewer_model_settings documents why nothing else from
        # that file may cross into the reviewer.
        *(reviewer_sandbox.AUTO_FLAGS if auto_approval else ()),
        "--model", resolved_model,
        "-c", f'model_reasoning_effort="{resolved_effort}"',
        review_prompt,
    ]

    if not _pr_launch_allowed(
        pr_number, stage="review", pre_label=pre_label, engine="codex",
        wt_dir=wt_dir, tick_log=tick_log,
    ):
        return

    stderr_fh = None
    try:
        stderr_fh = open(os.path.join(wt_dir, "stderr.log"), "wb")
        proc = subprocess.Popen(
            engine_cmd,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=stderr_fh,
            cwd=wt_dir,
            start_new_session=True,
            env=reviewer_env,
        )
        _track_engine_child(proc)
    except OSError:
        cleanup_scratch(wt_dir)
        if tick_log:
            tick_log.log(
                pr=pr_number, phase="dispatch", stage="review",
                action="launch_failed",
                reason="subprocess.Popen raised OSError",
                engine="codex",
            )
        return
    finally:
        if stderr_fh is not None:
            try:
                stderr_fh.close()
            except OSError:
                pass

    _log_skill_context(
        tick_log=tick_log, number=pr_number, stage="review",
        dispatch_id=dispatch_id, engine="codex",
    )

    # Publish the full marker with process identity (with fallback).
    # With start_new_session=True, the child's pid equals its pgid,
    # matching the implementer/fixer pattern.
    published_marker = dict(lease_marker)
    published_marker.pop("state", None)
    published_marker["pid"] = proc.pid
    published_marker["start_time"] = _engine_start_time(proc.pid)
    published_marker["pgid"] = proc.pid

    marker_ok = _publish_marker_or_revert(
        proc=proc,
        published_marker=published_marker,
        wt_dir=wt_dir,
        entity="pr",
        pr_number=pr_number,
        in_flight_label=pipeline.LABEL_REVIEWING,
        pre_label=pre_label,
        tick_log=tick_log,
        engine="codex",
        stage="review",
    )
    if not marker_ok:
        return

    # Relabel the PR.
    try:
        relabel("pr", pr_number, pre_label, pipeline.LABEL_REVIEWING)
    except subprocess.CalledProcessError:
        # Engine is running but label is stale — the next tick would
        # re-dispatch a duplicate. Terminate; only clean up when the
        # engine is confirmed dead (Invariant 3: label flip failure →
        # lease deleted, no spawn retained). When kill fails, retain
        # the marker for the next tick's HARVEST to re-attempt on
        # proven identity.
        killed = _terminate_engine(proc, pr_number, "review", "codex", tick_log)
        if killed:
            _archive_and_cleanup_scratch(
                wt_root=WT_ROOT,
                wt_dir=wt_dir,
                kind="pr",
                number=pr_number,
                dispatch_id=dispatch_id,
                tick_log=tick_log,
                stage="review",
                phase="dispatch",
                failure_reason="retaining reviewer scratch after relabel failure",
            )
        else:
            # Kill failed: marker is retained but the pre-dispatch label
            # is still visible.  Flip to ai:needs-human-decision so the
            # next tick does not re-dispatch a duplicate reviewer.
            try:
                _relabel_with_context(
                    "pr", pr_number, pre_label,
                    pipeline.LABEL_NEEDS_HUMAN,
                    tick_log=tick_log, phase="dispatch", stage="review",
                )
            except subprocess.CalledProcessError:
                pass
        return

    if tick_log:
        tick_log.log(
            pr=pr_number, phase="dispatch", stage="review",
            action="launch",
            reason=f"pid={proc.pid}",
            engine="codex",
            dispatch_id=dispatch_id,
            details={"head_sha": head_sha[:8], "base_ref": base_ref,
                     **review_details},
        )


# --- Full-queue Goal closure ---


_GOAL_FIELDS = """
    id number state author { login }
    labels(first: 100) { totalCount pageInfo { hasNextPage } nodes { name } }
    subIssuesSummary { total }
    subIssues(first: 100) {
        totalCount pageInfo { hasNextPage }
        nodes { number state repository { nameWithOwner } }
    }
"""
_GOAL_QUEUE_QUERY = """query(
    $owner: String!, $name: String!, $login: String!, $cursor: String
) {
    repository(owner: $owner, name: $name) {
        issues(first: 100, after: $cursor, filterBy: {createdBy: $login, states: [OPEN]}) {
            totalCount pageInfo { hasNextPage endCursor }
            nodes { %s }
        }
    }
}""" % _GOAL_FIELDS
_GOAL_RECHECK = """
    repository(owner: $owner, name: $name) {
        issue(number: $number) {
            %s
            comments(last: 1) { totalCount nodes { id body viewerDidAuthor } }
        }
    }
""" % _GOAL_FIELDS
_GOAL_QUERY = """query($owner: String!, $name: String!, $number: Int!) {
    %s
}""" % _GOAL_RECHECK
_GOAL_RECEIPT_QUERY = """query($owner: String!, $name: String!, $number: Int!, $receipt: ID!) {
    %s
    node(id: $receipt) { ... on IssueComment { id body viewerDidAuthor } }
}""" % _GOAL_RECHECK
_UPDATE_GOAL_COMMENT = """mutation($id: ID!, $body: String!) {
    updateIssueComment(input: {id: $id, body: $body}) {
        issueComment { id body viewerDidAuthor }
    }
}"""
_GOAL_COMMENT_MARKER = "<!-- pr-pipeline:goal-close -->"
_GOAL_COMMENT_HEADER = _GOAL_COMMENT_MARKER + "\nAll sub-issues are closed.\n\n"


_AVAILABLE_QUERY = """query AvailableIssues(
    $owner: String!, $name: String!, $login: String!, $label: String!, $cursor: String
) {
    repository(owner: $owner, name: $name) {
        issues(first: 100, after: $cursor, orderBy: {field: CREATED_AT, direction: DESC},
               filterBy: {createdBy: $login, states: [OPEN], labels: [$label]}) {
            totalCount pageInfo { hasNextPage endCursor }
            nodes { number title author { login } }
        }
    }
}"""


def _goal_queue() -> list[dict]:
    return _operator_issue_queue(_GOAL_QUEUE_QUERY)


def _available_issues() -> list[dict]:
    """Collect all pages before a launch can remove a candidate from the queue."""
    try:
        return _operator_issue_queue(_AVAILABLE_QUERY, label=pipeline.LABEL_AVAILABLE)
    except (KeyError, TypeError) as exc:
        raise ValueError("invalid available issue queue") from exc


def _operator_issue_queue(query: str, *, label: str = "") -> list[dict]:
    """Finish the scan before closing or relabeling anything that could move a page."""
    owner, name = TRUSTED_HEAD_REPO.split("/", 1)
    variables: dict[str, object] = dict(owner=owner, name=name, login=TRUSTED_REVIEW_AUTHOR)
    if label:
        variables["label"] = label
    issues: dict[int, dict] = {}
    total = None
    while True:
        data = discussion_context.request(gh_json, query, variables, "issue queue")
        page = data["repository"]["issues"]
        nodes, info, count = page["nodes"], page["pageInfo"], page["totalCount"]
        if (type(count) is not int or count < 0 or (total is not None and count != total)
                or not isinstance(nodes, list) or len(nodes) > 100):
            raise ValueError("invalid or changing issue queue")
        total = count
        for issue in nodes:
            number = issue["number"]
            if not _is_positive_int(number) or number in issues:
                raise ValueError("invalid or duplicate issue number")
            issues[number] = issue
        if len(issues) == total and info["hasNextPage"] is False:
            return list(issues.values())
        cursor = info["endCursor"]
        # Keep the Goal scan's full-page requirement. For pickup the
        # cursor and the final distinct count establish completeness.
        if (len(issues) >= total or not nodes or (not label and len(nodes) != 100)
                or info["hasNextPage"] is not True or not isinstance(cursor, str)
                or not cursor or cursor == variables.get("cursor")):
            raise ValueError("incomplete issue queue")
        variables["cursor"] = cursor


def _goal_nodes(connection: dict) -> list[dict]:
    """Reject partial nested connections, including a truncated hold label."""
    nodes, count = connection["nodes"], connection["totalCount"]
    if (not isinstance(nodes, list) or type(count) is not int or len(nodes) != count
            or count > 100 or connection["pageInfo"]["hasNextPage"] is not False):
        raise ValueError("incomplete Goal connection")
    return nodes


def _closed_goal_children(issue: dict) -> list[str]:
    """Return qualified references only for a complete, unheld Goal."""
    if issue["state"] != "OPEN" or not pipeline.trusted_issue_candidate(
        issue, trusted_author=TRUSTED_REVIEW_AUTHOR,
    ):
        return []
    labels = [node["name"] for node in _goal_nodes(issue["labels"])]
    if (not all(isinstance(label, str) and label for label in labels)
            or len(set(labels)) != len(labels)):
        raise ValueError("invalid Goal labels")
    if pipeline.HOLD_LABELS.intersection(labels):
        return []
    # Nonempty membership establishes a Goal even without ai:goal. A label
    # alone can never justify closing an empty container.
    children = _goal_nodes(issue["subIssues"])
    total = issue["subIssuesSummary"]["total"]
    if type(total) is not int or total != len(children):
        raise ValueError("incomplete sub-issue list")
    seen = {(TRUSTED_HEAD_REPO.lower(), issue["number"])}
    refs = []
    for child in children:
        if child["state"] != "CLOSED":
            return []
        repo = discussion_context.repository_name(child["repository"]["nameWithOwner"])
        number = child["number"]
        if not _is_positive_int(number) or (repo.lower(), number) in seen:
            raise ValueError("invalid or duplicate sub-issue")
        seen.add((repo.lower(), number))
        refs.append(f"{repo}#{number}")
    return sorted(refs)


def _goal_receipt(comments: list[dict]) -> dict | None:
    """Only a single controller list can be reused or safely edited in place."""
    receipt = None
    for comment in comments:
        if type(comment["viewerDidAuthor"]) is not bool or not isinstance(comment["body"], str):
            raise ValueError("invalid Goal comment")
        first_line = comment["body"].partition("\n")[0].rstrip("\r")
        if not comment["viewerDidAuthor"] or first_line != _GOAL_COMMENT_MARKER:
            continue
        text = comment["body"].replace("\r\n", "\n")
        if receipt is not None or not text.startswith(_GOAL_COMMENT_HEADER):
            raise ValueError("ambiguous or edited Goal comment")
        for line in text.removeprefix(_GOAL_COMMENT_HEADER).split("\n"):
            match = re.fullmatch(r"- ([^#]+)#[1-9][0-9]*", line)
            if not match:
                raise ValueError("unrecognized Goal list")
            discussion_context.repository_name(match[1])
        receipt = comment
    return receipt


def _check_goal_comment(comment: dict, expected_id: str | None, expected_body: str) -> None:
    """A new post must have an identity. A retry must retain the original one."""
    identity = comment["id"]
    if (not isinstance(identity, str) or not identity
            or (expected_id is not None and identity != expected_id)
            or comment["viewerDidAuthor"] is not True or comment["body"] != expected_body):
        raise ValueError("Goal comment changed or unconfirmed")


def _close_goal(issue: dict, children: list[str]) -> None:
    """Reconcile the marked list with live membership before closing the Goal."""
    number, identity = issue["number"], issue["id"]
    if not isinstance(identity, str) or not identity:
        raise ValueError("missing Goal identity")
    comments = discussion_context.pages(
        gh_json, identity, "Issue", "comments", "id body viewerDidAuthor",
    )
    receipt = _goal_receipt(comments)
    body = _GOAL_COMMENT_HEADER + "\n".join(f"- {ref}" for ref in children)

    owner, name = TRUSTED_HEAD_REPO.split("/", 1)
    variables: dict[str, object] = dict(owner=owner, name=name, number=number)
    receipt_id = receipt["id"] if receipt is not None else None
    query = _GOAL_QUERY
    if receipt_id is not None:
        variables["receipt"] = receipt_id
        query = _GOAL_RECEIPT_QUERY

    def recheck(expected_comments: int, expected_body: str | None) -> None:
        data = discussion_context.request(gh_json, query, variables, "Goal")
        current = data["repository"]["issue"]
        count = current["comments"]["totalCount"]
        if (current["id"] != identity or not _is_positive_int(current["number"])
                or current["number"] != number or _closed_goal_children(current) != children
                or type(count) is not int or count != expected_comments):
            raise ValueError("Goal or discussion changed")
        if expected_body is None:
            return
        # A fresh post is last. A retry may have later, unrelated replies.
        if receipt_id is None:
            [comment] = current["comments"]["nodes"]
        else:
            comment = data["node"]
        _check_goal_comment(comment, receipt_id, expected_body)

    if receipt is None:
        recheck(len(comments), None)
        gh("issue", "comment", str(number), "--body", body)
        recheck(len(comments) + 1, body)
    else:
        recheck(len(comments), receipt["body"])
        if receipt["body"].replace("\r\n", "\n") != body:
            data = discussion_context.request(
                gh_json, _UPDATE_GOAL_COMMENT, dict(id=receipt_id, body=body), "Goal comment",
            )
            _check_goal_comment(data["updateIssueComment"]["issueComment"], receipt_id, body)
            recheck(len(comments), body)
    gh("issue", "close", str(number), "--reason", "completed")


def _close_completed_goals(tick_log: TickLog | None) -> None:
    """A failed Goal read or write waits for another full tick without pacing it."""
    errors = (KeyError, TypeError, ValueError, OSError, subprocess.CalledProcessError)
    try:
        issues = _goal_queue()
    except errors:
        if tick_log:
            tick_log.log(pr=None, phase="dispatch", stage="goal", action="goal_close_failed",
                         reason="could not read the open issue queue")
        return
    for issue in issues:
        try:
            children = _closed_goal_children(issue)
            if not children:
                continue
            _close_goal(issue, children)
        except errors:
            if tick_log:
                tick_log.log(pr=issue["number"], phase="dispatch", stage="goal",
                             action="goal_close_failed", reason="Goal changed or GitHub read/write failed")
        else:
            if tick_log:
                tick_log.log(pr=issue["number"], phase="dispatch", stage="goal",
                             action="goal_closed", reason="all sub-issues closed")


def _log_filtered_issue_count(available: list[object], tick_log: TickLog) -> None:
    """Surface excluded issues using one bounded number-only read.

    The complete operator queue lets us subtract identities even when
    the number-only page truncates. The result is then a lower bound.
    Failed, malformed, or detectably inconsistent reads produce no count.
    """
    try:
        total = gh_json(
            "issue", "list", "--label", pipeline.LABEL_AVAILABLE,
            "--state", "open", "--limit", str(_ACTIONABLE_QUEUE_SCAN_LIMIT),
            "--json", "number",
        )
    except (subprocess.CalledProcessError, ValueError, OSError):
        return

    def numbers(items: object) -> set[int] | None:
        if not isinstance(items, list):
            return None
        result: set[int] = set()
        for item in items:
            n = item.get("number") if isinstance(item, dict) else None
            if not isinstance(n, int) or isinstance(n, bool) or n <= 0 or n in result:
                return None
            result.add(n)
        return result

    owned_numbers = numbers(available)
    total_numbers = numbers(total)
    if owned_numbers is None or total_numbers is None:
        return
    if any(not pipeline.trusted_issue_candidate(
        item, trusted_author=TRUSTED_REVIEW_AUTHOR,
    ) for item in available):
        return
    capped = len(total_numbers) >= _ACTIONABLE_QUEUE_SCAN_LIMIT
    if not capped and not owned_numbers <= total_numbers:
        return
    count = len(total_numbers - owned_numbers)
    if count or capped:
        qualifier = " or more" if capped else ""
        tick_log.log(
            pr=None, phase="dispatch", stage="implement",
            action="issue_authors_filtered",
            reason=f"{count}{qualifier} available issues not authored by the operator.",
        )


def dispatch_implementers(
    tick_log: TickLog | None = None,
    target: tuple[str, int] | None = None,
    authoritative_in_flight: list[pipeline.InFlightRef] | None = None,
    *,
    impl_engine: str = "claude",
    model: str = "",
    effort: str = "",
    permission_mode: str = "auto",
    max_in_flight: int = pipeline.DEFAULT_MAX_IN_FLIGHT,
    timeout_seconds: int = IMPLEMENTER_TIMEOUT,
    stall_seconds: int = ENGINE_STALL_SECONDS,
    stall_startup_grace_seconds: int = ENGINE_STALL_STARTUP_GRACE_SECONDS,
    only: Sequence[tuple[str, int]] | None = None,
) -> None:
    """Dispatch implementer engines for issues at ai:available.

    Queries operator-authored open issues with the ``ai:available`` label, checks the
    admission cap, and launches an implementer engine for each eligible
    issue (respecting the optional target filter). Each engine runs
    ``claude -p`` inside a dedicated worktree. The issue is relabeled to
    ``ai:implementing`` on successful launch.

    Args:
        tick_log: Tick log handle, or ``None`` to skip logging.
        target: Optional ``("issue", N)`` tuple to restrict to a single
            issue. Non-issue targets (e.g. ``("pr", 42)``) skip silently.
        authoritative_in_flight: Pre-computed authoritative in-flight refs
            from :func:`read_authoritative_in_flight_labels`. When
            ``None``, the function resolves them itself. **Appended to in
            place** for every engine launched here: the caller passes one
            list to all three dispatchers, so this is the tick's single
            record of what it has already launched, and the only evidence
            that survives a lagging GitHub read within one DISPATCH phase.
        impl_engine: ``"claude"`` (default) or ``"claude-ds"`` — the
            engine to use for implementation.
        model: Model override. Empty string (default) means "use the
            operator's own configured model" for claude, and
            ``deepseek-v4-pro[1m]`` for claude-ds. Non-empty overrides both
            the ``--model`` CLI flag and ``ANTHROPIC_MODEL`` (for claude-ds).
        permission_mode: Claude ``--permission-mode``: ``"auto"`` (default,
            classifier-gated) or ``"dontAsk"`` (deny calls that would prompt).
        max_in_flight: The admission cap. The tick always passes the value
            its startup gate validated; the default serves direct callers.
        timeout_seconds: Engine deadline from dispatch, recorded in the
            marker. The tick passes its validated value; the default serves
            direct callers.
        stall_seconds: Output silence that reports a stall, recorded in the
            dispatch marker for stall detection to read.
        stall_startup_grace_seconds: Extra silence allowed before the first
            output event, recorded beside ``stall_seconds``.
        only: Resolved ``--only`` scope items, or ``None``. When set, each
            listed issue is read directly in list order and the issue queue
            is not listed. Blocker reads never expand dispatch scope.
            Trust and eligibility gates still apply. HARVEST stays global.
    """
    # Target type gate: only dispatch for issue targets.
    if target is not None and target[0] != "issue":
        return

    # Resolve authoritative in-flight labels if not provided. A caller-supplied
    # list is used as-is and appended to in place: it is the tick's shared
    # record of what it has already launched, and copying it here would hide
    # this stage's launches from the stages that run after it.
    if authoritative_in_flight is None:
        try:
            authoritative_in_flight = read_authoritative_in_flight_labels()
        except (subprocess.CalledProcessError, ValueError):
            return

    # Filter on the server. Target and --only read their issues directly in
    # scope order, without bypassing the author or live pickup checks.
    try:
        if target is not None:
            candidate = gh_json(
                "issue", "view", str(target[1]),
                "--json", "number,title,author,state",
            )
            if not isinstance(candidate, dict) or candidate.get("state") != "OPEN":
                return
            available = [candidate]
        elif only is not None:
            available = _read_listed_issues(only, tick_log=tick_log)
        else:
            available = _available_issues()
    except (subprocess.CalledProcessError, ValueError, OSError):
        if tick_log:
            tick_log.log(pr=None, phase="dispatch", stage="implement", action="skip",
                         reason="available issue queue unknown", engine=impl_engine)
        return

    if not isinstance(available, list):
        return

    if target is None and only is None and tick_log is not None:
        _log_filtered_issue_count(available, tick_log)

    dispatched = 0
    for item in available:
        if not pipeline.trusted_issue_candidate(
            item, trusted_author=TRUSTED_REVIEW_AUTHOR,
        ):
            # No custody, body read, relabel, or escalation for other authors
            # (or metadata that cannot prove authorship).
            continue
        n = item.get("number")
        title = item.get("title")
        if not isinstance(n, int) or isinstance(n, bool):
            continue
        if not isinstance(title, str):
            title = ""

        # Target filter
        if target is not None and n != target[1]:
            continue

        # Eligibility gate: prove from the item's own label set that no engine
        # holds it and no human hold outranks it, before anything mutates.
        if _resolve_dispatchable_pickup_label(
            "issue", n,
            stage="implement",
            authoritative_in_flight=authoritative_in_flight,
            tick_log=tick_log,
        ) is None:
            continue

        wt_dir = os.path.join(WT_ROOT, f"issue-{n}")
        if _existing_marker_blocks_dispatch(
            wt_dir,
            entity="issue",
            number=n,
            pre_label=pipeline.LABEL_AVAILABLE,
            stage="implement",
            tick_log=tick_log,
        ):
            if tick_log:
                tick_log.log(
                    pr=n,
                    phase="dispatch",
                    stage="implement",
                    action="skip",
                    reason="existing dispatch marker retains custody",
                    engine=impl_engine,
                )
            continue

        if _provider_cooldown_blocks_dispatch(
            number=n,
            stage="implement",
            engine=impl_engine,
            tick_log=tick_log,
        ):
            continue

        # Admission check
        admission = can_dispatch_now(max_in_flight=max_in_flight)
        if not admission.can_dispatch:
            if tick_log:
                tick_log.log(
                    pr=n, phase="dispatch", stage="implement",
                    action="skip",
                    reason=admission.log_reason,
                    engine=impl_engine,
                    details={
                        "in_flight": admission.in_flight_count,
                        "max": admission.max_in_flight,
                    },
                )
            continue

        # A successful read may return an empty body.
        try:
            issue_body = gh_text(
                "issue", "view", str(n),
                "--json", "body", "-q", ".body",
            )
        except (subprocess.CalledProcessError, OSError) as exc:
            if tick_log:
                tick_log.log(
                    pr=n, phase="dispatch", stage="implement", action="skip",
                    reason=f"issue body read failed ({type(exc).__name__})",
                    engine=impl_engine,
                )
            continue

        # Launch
        launched = _dispatch_one_implementer(
            issue_number=n,
            issue_title=str(title),
            issue_body=issue_body,
            tick_log=tick_log,
            impl_engine=impl_engine,
            model=model,
            effort=effort,
            permission_mode=permission_mode,
            timeout_seconds=timeout_seconds,
            stall_seconds=stall_seconds,
            stall_startup_grace_seconds=stall_startup_grace_seconds,
        )
        if not launched:
            continue
        dispatched += 1

        # Track this new engine in the in-flight set so subsequent
        # admission checks within the same tick count it.
        authoritative_in_flight.append(
            pipeline.InFlightRef(
                kind="issue", number=n, label=pipeline.LABEL_IMPLEMENTING,
            )
        )

    if tick_log and dispatched == 0 and len(available) > 0:
        tick_log.log(
            pr=None, phase="dispatch", stage="implement",
            action="summary",
            reason=f"available={len(available)}, dispatched=0",
            engine=impl_engine,
        )


def _read_listed_issues(
    only: Sequence[tuple[str, int]], *, tick_log: TickLog | None = None,
) -> list[dict]:
    """Read each listed issue directly, in list order, for implementer pickup.

    One unreadable, closed, or mismatched issue is skipped for this tick
    rather than blocking the rest of the list; its own label and trust gates
    still run in the dispatch loop for every issue returned here.

    Args:
        only: Resolved ``--only`` scope items; PR items are ignored.
        tick_log: Tick log handle for the per-issue ``skip`` record.

    Returns:
        Open issue payloads with ``number``, ``title``, ``author``, ``state``.
    """
    available: list[dict] = []
    for kind, number in only:
        if kind != "issue":
            continue
        try:
            payload = gh_json(
                "issue", "view", str(number),
                "--json", "number,title,author,state",
            )
        except (subprocess.CalledProcessError, ValueError) as exc:
            payload = None
            reason = f"listed issue unreadable: {type(exc).__name__}"
        else:
            reason = "listed issue is not an open issue with that number"
        if (
            isinstance(payload, dict)
            and payload.get("number") == number
            and payload.get("state") == "OPEN"
        ):
            available.append(payload)
        elif tick_log:
            tick_log.log(
                pr=number, phase="dispatch", stage="implement", action="skip",
                reason=f"{reason} — retried next tick",
            )
    return available


def _read_listed_prs(
    only: Sequence[tuple[str, int]], *, stage: str, tick_log: TickLog | None = None,
) -> list[int]:
    """Read each listed PR directly, in list order, for one PR stage's pickup.

    This replaces the stage's label-queue listing for an ``--only`` tick, so
    the bounded queue page cannot hide a listed PR. It applies the same
    selection the queue query applies — open, and carrying one of the stage's
    pickup labels — and leaves every eligibility, custody, trust, and
    admission decision to the dispatch loop. An unreadable, closed, or
    mismatched PR is skipped for this tick rather than blocking the rest of
    the list. A PR at another stage's label is not a candidate here.

    Args:
        only: Resolved ``--only`` scope items; issue items are ignored.
        stage: ``"review"`` or ``"fix"``.
        tick_log: Tick log handle for the per-PR ``skip`` record.

    Returns:
        Candidate PR numbers in list order.
    """
    pickup = set(pipeline.STAGE_PICKUP_LABELS[stage])
    candidates: list[int] = []
    for kind, number in only:
        if kind != "pr" or number in candidates:
            continue
        try:
            payload = gh_json(
                "pr", "view", str(number), "--json", "number,state,labels",
            )
        except (subprocess.CalledProcessError, ValueError) as exc:
            payload = None
            reason = f"listed PR unreadable: {type(exc).__name__}"
        else:
            reason = "listed PR is not an open PR with readable labels"
        # The strict parser rejects the whole payload when any label entry or
        # name is malformed, so a bad payload takes the logged skip below
        # instead of escaping as a TypeError.
        labels = _pipeline_labels(payload)
        names = set(labels) if labels is not None else None
        if (
            names is None
            or not isinstance(payload, dict)
            or payload.get("number") != number
            or payload.get("state") != "OPEN"
        ):
            if tick_log:
                tick_log.log(
                    pr=number, phase="dispatch", stage=stage, action="skip",
                    reason=f"{reason} — retried next tick",
                )
            continue
        if names & pickup:
            candidates.append(number)
    return candidates


def _dispatch_one_implementer(
    *,
    issue_number: int,
    issue_title: str,
    issue_body: str = "",
    tick_log: TickLog | None = None,
    impl_engine: str = "claude",
    model: str = "",
    effort: str = "",
    permission_mode: str = "auto",
    timeout_seconds: int = IMPLEMENTER_TIMEOUT,
    stall_seconds: int = ENGINE_STALL_SECONDS,
    stall_startup_grace_seconds: int = ENGINE_STALL_STARTUP_GRACE_SECONDS,
) -> bool:
    """Launch a single implementer engine for one issue.

    Prepare the worktree and lease, then recheck pickup before either
    writer route. Return true only after a successful launch and relabel.

    Args:
        issue_number: The GitHub issue number.
        issue_title: The issue title (for the prompt).
        issue_body: The issue body text (fetched by the caller).
        tick_log: Tick log handle, or ``None``.
        impl_engine: ``"claude"`` or ``"claude-ds"``.
        model: Model override. Empty string (default) omits ``--model`` for
            claude so the CLI uses the operator's configured model, and
            resolves to ``deepseek-v4-pro[1m]`` for claude-ds. Non-empty
            overrides both the ``--model`` CLI flag and ``ANTHROPIC_MODEL``.
        permission_mode: Claude ``--permission-mode``: ``"auto"`` (default,
            classifier-gated) or ``"dontAsk"`` (deny calls that would prompt).
        timeout_seconds: Engine deadline from dispatch, recorded in the
            marker. The tick passes its validated value; the default serves
            direct callers.
        stall_seconds: Output silence that reports a stall, recorded in the
            dispatch marker for stall detection to read.
        stall_startup_grace_seconds: Extra silence allowed before the first
            output event, recorded beside ``stall_seconds``.
    """
    wt_dir = os.path.join(WT_ROOT, f"issue-{issue_number}")
    # Keep this format so earlier controllers can validate the marker.
    dispatch_id = f"impl-{issue_number}-{int(time.time())}-publish-{uuid.uuid4().hex}"

    # Custody guard: never dispatch over an existing marker whose engine
    # may still be alive (crash window between marker publish and relabel).
    if _existing_marker_blocks_dispatch(
        wt_dir,
        entity="issue",
        number=issue_number,
        pre_label=pipeline.LABEL_AVAILABLE,
        stage="implement",
        tick_log=tick_log,
    ):
        if tick_log:
            tick_log.log(
                pr=issue_number, phase="dispatch", stage="implement",
                action="skip",
                reason="existing dispatch marker retains custody",
                engine=impl_engine,
            )
        return False

    # Resolve repo root for git operations.
    try:
        checkout_root = git("rev-parse", "--show-toplevel")
    except subprocess.CalledProcessError:
        return False

    # Resolve against the canonical target, not the checkout's current branch
    # or a potentially stale local remote HEAD. Explicit configuration wins.
    base_ref = pipeline.resolve_config(TRUSTED_HEAD_REPO).base_ref
    if not base_ref:
        try:
            metadata = gh_json(
                "repo", "view", f"github.com/{TRUSTED_HEAD_REPO}",
                "--json", "defaultBranchRef",
            )
        except (subprocess.CalledProcessError, ValueError):
            metadata = None
        default_branch = (
            metadata.get("defaultBranchRef") if isinstance(metadata, dict) else None
        )
        name = (
            default_branch.get("name") if isinstance(default_branch, dict) else None
        )
        if (
            not isinstance(name, str) or not name.strip()
            or name != name.strip() or name.startswith("-")
        ):
            _escalate_dispatch_setup_failure(
                entity="issue",
                number=issue_number,
                pre_label=pipeline.LABEL_AVAILABLE,
                stage="implement",
                reason=f"failed to resolve default branch for {TRUSTED_HEAD_REPO}",
                engine=impl_engine,
                tick_log=tick_log,
            )
            return False
        base_ref = name
    try:
        base_sha = _fetch_base(checkout_root, base_ref)
    except subprocess.CalledProcessError:
        _escalate_dispatch_setup_failure(
            entity="issue",
            number=issue_number,
            pre_label=pipeline.LABEL_AVAILABLE,
            stage="implement",
            reason=f"failed to fetch base ref {base_ref!r}",
            engine=impl_engine,
            tick_log=tick_log,
        )
        return False

    # Create an isolated git worktree at the selected base branch's tip.
    # The canonical branch name must match what harvest uses for
    # ``gh pr create --head``.
    branch_name = f"agent/issue-{issue_number}"
    try:
        git("-C", checkout_root, "worktree", "prune")
        # Delete stale branch from a prior failed dispatch (ignore errors).
        try:
            git("-C", checkout_root, "branch", "-D", branch_name)
        except subprocess.CalledProcessError:
            pass
        git("-C", checkout_root, "worktree", "add", "-b", branch_name, wt_dir, base_sha)
    except subprocess.CalledProcessError:
        _escalate_dispatch_setup_failure(
            entity="issue",
            number=issue_number,
            pre_label=pipeline.LABEL_AVAILABLE,
            stage="implement",
            reason=f"failed to create implementer worktree {branch_name!r}",
            engine=impl_engine,
            tick_log=tick_log,
            cleanup_dir=wt_dir,
        )
        return False

    # Resolve every skill the implementer prompt binds against the install that
    # supplies them, before any lease or launch — the same gate the fixer runs.
    if not _bound_skills_resolve(
        wt_dir=wt_dir,
        skills=IMPLEMENTER_SKILLS,
        entity="issue",
        number=issue_number,
        pre_label=pipeline.LABEL_AVAILABLE,
        stage="implement",
        engine=impl_engine,
        tick_log=tick_log,
    ):
        return False

    config = pipeline.resolve_config(TRUSTED_HEAD_REPO)
    dispatch_errors = _dispatch_config_errors(config, impl_engine, permission_mode)
    if dispatch_errors:
        _escalate_dispatch_setup_failure(
            entity="issue", number=issue_number,
            pre_label=pipeline.LABEL_AVAILABLE, stage="implement",
            reason="invalid dispatch configuration: " + "; ".join(dispatch_errors),
            engine=impl_engine, tick_log=tick_log, cleanup_dir=wt_dir,
        )
        return False
    verify_tools = tuple(f"Bash({entry})" for entry in config.verify_tools)
    verification_unconfigured = not verify_tools

    deadline = time.time() + timeout_seconds

    lease_marker: dict[str, object] = {
        "engine": impl_engine,
        "stage": "implement",
        "pr_number": issue_number,
        "deadline": deadline,
        "base_ref": base_ref,
        "base_sha": base_sha,
        "head_sha": base_sha,
        "pre_label": pipeline.LABEL_AVAILABLE,
        "dispatch_id": dispatch_id,
        "state": "launching",
        "verification_unconfigured": verification_unconfigured,
        "stall_seconds": stall_seconds,
        "stall_startup_grace_seconds": stall_startup_grace_seconds,
    }
    if impl_engine == "codex":
        lease_marker["permission_policy"] = pipeline.CODEX_WRITE_POLICY
    else:
        lease_marker.update(permission_mode=permission_mode, verify_tools=list(config.verify_tools))
    lease_marker["publication"] = {
        "repo": TRUSTED_HEAD_REPO, "remote": TARGET_REMOTE,
        "branch": branch_name, "tree": base_sha,
    }
    try:
        # Establish proof outside scratch *before* a lease can survive a
        # refusal. A filesystem failure may prevent any writes at refusal.
        publication.begin_issue_check(WT_ROOT, lease_marker)
        pipeline.atomic_write(
            os.path.join(wt_dir, "dispatch.json"),
            json.dumps(lease_marker),
        )
    except (OSError, ValueError):
        cleanup_scratch(wt_dir)
        if tick_log:
            tick_log.log(
                pr=issue_number, phase="dispatch", stage="implement",
                action="lease_write_failed",
                reason="atomic_write of lease marker raised OSError",
                engine=impl_engine,
            )
        return False

    # Build the implementer prompt.
    if verification_unconfigured and tick_log:
        tick_log.log(
            pr=issue_number, phase="dispatch", stage="implement",
            action="verification_unconfigured", reason=pipeline.VERIFICATION_WARNING,
            dispatch_id=dispatch_id, engine=impl_engine,
        )
    prompt = load_prompt_template("implementer", {
        "base_ref": base_ref, "base_sha": base_sha,
        "target_remote": TARGET_REMOTE,
        "verification_context": _verification_prompt(verification_unconfigured, impl_engine),
        "issue_number": issue_number,
        "issue_title": issue_title,
        "issue_body": issue_body,
        "branch_name": branch_name,
        "pr_body_source_file": _PR_BODY_SOURCE_FILE,
        "definition_of_done_skill_doc": skill_doc_path(DEFINITION_OF_DONE_SKILL),
        "definition_of_done_skill_invocation": native_skills.writer_invocation(impl_engine, DEFINITION_OF_DONE_SKILL, pipeline.INSTALL_SKILLS_ROOT),
    })

    result_path = os.path.join(wt_dir, "result.json")

    # Resolve the effective model: "" means "use the operator's own default".
    # Must happen before both _resolve_engine (sets ANTHROPIC_MODEL for
    # claude-ds) and _launch_claude_engine (sets --model flag).
    #
    # claude-ds keeps a concrete default because the DeepSeek endpoint has no
    # notion of Anthropic model aliases — there is no operator default to
    # inherit. Plain claude stays "" so the flag is omitted and the CLI
    # resolves the operator's configured model.
    model = pipeline.effective_engine_model(impl_engine, model)

    # Resolve engine name to binary + extra env (claude-ds is a shell function).
    try:
        engine_bin, engine_extra_env = _resolve_engine(
            impl_engine, model=model, effort=effort,
        )
    except RuntimeError:
        _escalate_dispatch_setup_failure(
            entity="issue",
            number=issue_number,
            pre_label=pipeline.LABEL_AVAILABLE,
            stage="implement",
            reason=f"engine {impl_engine!r} requires missing credentials",
            engine=impl_engine,
            tick_log=tick_log,
            cleanup_dir=wt_dir,
        )
        return False

    # A refusal precedes both routes' launch-failure handling. The lease
    # belongs to this call and no process has started.
    if not _issue_pickup_admitted(
        issue_number, tick_log, engine=impl_engine, action="launch_refused",
    ):
        _remove_unstarted_issue(wt_dir, lease_marker, tick_log, phase="dispatch")
        return False

    # From the atomic switch to pending onward, a surviving launching
    # lease is ambiguous. Never spawn while cleanup is still authorized.
    try:
        _require_issue_lease(wt_dir, lease_marker)
        if not publication.matches_issue_check(WT_ROOT, lease_marker):
            raise ValueError("controller record changed before implementer launch")
        publication.pin(WT_ROOT, lease_marker)
    except (OSError, ValueError) as exc:
        if tick_log:
            tick_log.log(pr=issue_number, phase="dispatch", stage="implement",
                         action="lease_write_failed", reason=str(exc),
                         dispatch_id=dispatch_id, engine=impl_engine)
        _remove_unstarted_issue(wt_dir, lease_marker, tick_log, phase="dispatch")
        return False

    proc = _launch_write_engine(
        engine_bin=engine_bin,
        effort=effort,
        prompt=prompt,
        wt_dir=wt_dir,
        result_path=result_path,
        env={**_engine_env(), **engine_extra_env},
        model=model,
        permission_mode=permission_mode,
        verify_tools=verify_tools,
        engine_settings=config.engine_settings,
        skills=IMPLEMENTER_SKILLS,
    )
    if proc is None:
        # Launch failed — clean up and leave label unchanged.
        if impl_engine == "codex":
            _escalate_dispatch_setup_failure(
                entity="issue", number=issue_number, pre_label=pipeline.LABEL_AVAILABLE,
                stage="implement", reason=_CODEX_LAUNCH_FAILURE,
                engine=impl_engine, tick_log=tick_log, cleanup_dir=wt_dir,
            )
            return False
        cleanup_scratch(wt_dir)
        if tick_log:
            tick_log.log(
                pr=issue_number, phase="dispatch", stage="implement",
                action="launch_failed",
                reason="target validation, prompt/result setup or subprocess.Popen failed",
                engine=impl_engine,
            )
        return False

    _log_skill_context(
        tick_log=tick_log, number=issue_number, stage="implement",
        dispatch_id=dispatch_id, engine=impl_engine,
    )

    # Publish the full marker with process identity (with fallback).
    # With start_new_session=True, the child's pid equals its pgid.
    published_marker = dict(lease_marker)
    published_marker.pop("state", None)
    published_marker["pid"] = proc.pid
    published_marker["start_time"] = _engine_start_time(proc.pid)
    published_marker["pgid"] = proc.pid

    marker_ok = _publish_marker_or_revert(
        proc=proc,
        published_marker=published_marker,
        wt_dir=wt_dir,
        entity="issue",
        pr_number=issue_number,
        in_flight_label=pipeline.LABEL_IMPLEMENTING,
        pre_label=pipeline.LABEL_AVAILABLE,
        tick_log=tick_log,
        engine=impl_engine,
        stage="implement",
    )
    if not marker_ok:
        # Engine was terminated or fallback written; label not flipped.
        return False

    # Relabel the issue.
    try:
        relabel("issue", issue_number, pipeline.LABEL_AVAILABLE,
                pipeline.LABEL_IMPLEMENTING)
    except subprocess.CalledProcessError:
        # Engine is running but label is stale — terminate. Only clean
        # up when confirmed dead; retain marker when kill fails.
        killed = _terminate_engine(
            proc, issue_number, "implement", impl_engine, tick_log,
        )
        if killed:
            _archive_and_cleanup_scratch(
                wt_root=WT_ROOT,
                wt_dir=wt_dir,
                kind="issue",
                number=issue_number,
                dispatch_id=dispatch_id,
                tick_log=tick_log,
                stage="implement",
                phase="dispatch",
                failure_reason=(
                    "retaining implementer scratch after relabel failure"
                ),
            )
        else:
            # Kill failed: marker is retained but ai:available is still
            # visible.  Without same-item exclusion the next tick would
            # re-dispatch for this issue.  Flip to ai:needs-human-decision
            # so dispatch skips it until a human investigates.
            try:
                _relabel_with_context(
                    "issue", issue_number, pipeline.LABEL_AVAILABLE,
                    pipeline.LABEL_NEEDS_HUMAN,
                    tick_log=tick_log, phase="dispatch", stage="implement",
                )
            except subprocess.CalledProcessError:
                pass
        return False

    if tick_log:
        tick_log.log(
            pr=issue_number, phase="dispatch", stage="implement",
            action="launch",
            reason=f"pid={proc.pid}, title={issue_title[:60]}",
            engine=impl_engine,
            dispatch_id=dispatch_id,
            # The effort the tick handed the engine; None means it set none.
            details={
                "model": model or None,
                "effort": (effort or None) if impl_engine == "codex" else engine_extra_env.get("CLAUDE_CODE_EFFORT_LEVEL"),
                **({"permission_policy": pipeline.CODEX_WRITE_POLICY} if impl_engine == "codex" else {}),
            },
        )
    return True


# Receipt kind recording the approved comments that already started a fix.
_APPROVED_INPUT_KIND = "approved-inputs"


def _approved_input_key(comment: dict) -> str:
    """Identify one approved comment: its GraphQL id, else its fingerprint."""
    comment_id = comment.get("id")
    if isinstance(comment_id, str) and comment_id:
        return "id:" + comment_id
    return "sha256:" + hashlib.sha256(comment["body"].encode()).hexdigest()


def _consumed_approved_inputs(number: int, *, wt_root: str | None = None) -> set[str] | None:
    """Read the approved comments that already started a fix on one PR.

    Returns ``None`` when the receipt exists but cannot be read or parsed, so a
    caller fails closed instead of treating it as empty.
    """
    path = _comment_receipt_path(
        WT_ROOT if wt_root is None else wt_root, "pr", number, _APPROVED_INPUT_KIND,
    )
    try:
        with open(path, opener=publication.regular_opener) as fh:
            keys = json.load(fh)
    except FileNotFoundError:
        return set()
    except (OSError, ValueError):
        return None
    if not isinstance(keys, list) or not all(isinstance(k, str) for k in keys):
        return None
    return set(keys)


def _approved_input_reservations(number: int, *, wt_root: str | None = None) -> set[str]:
    """Return controller-owned source fingerprints, refusing unreadable receipts."""
    consumed = _consumed_approved_inputs(number, wt_root=wt_root)
    if consumed is None:
        raise ValueError("approved-input receipt unreadable")
    return {hashlib.sha256(key.encode()).hexdigest() for key in consumed}


def _record_approved_input(number: int, comment: dict) -> bool:
    """Record that an approved comment started a fix, before the launch.

    A fixer can end at ``ai:needs-human-decision`` without posting a comment
    (for example, the resultless attempt cap in reconcile). The approved comment
    is then still newer than the last pipeline comment, so this receipt is what
    stops :func:`_resume_answered_holds` from resuming on it again.
    """
    consumed = _consumed_approved_inputs(number)
    if consumed is None:
        return False
    consumed.add(_approved_input_key(comment))
    path = _comment_receipt_path(WT_ROOT, "pr", number, _APPROVED_INPUT_KIND)
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        pipeline.atomic_write(path, json.dumps(sorted(consumed)))
    except (OSError, ValueError):
        return False
    return True


def _confirm_fix_limit(
    number: int, selected: dict, pre_label: str, authority: _ConflictRefusal | _ReviewSnapshot | None,
    approved_reviewers: Sequence[str], tick_log: TickLog | None,
) -> list:
    """Revalidate the pending request and its owner before each limit write."""
    history, current = _live_fixer_input(number, approved_reviewers, tick_log, phase="dispatch")
    if current != selected:
        raise ValueError("the pending fixer input changed")
    if pre_label == pipeline.LABEL_NEEDS_HUMAN:
        consumed = _consumed_approved_inputs(number)
        if (not isinstance(authority, _ReviewSnapshot) or not authority.open_here
                or selected["kind"] != "approved" or consumed is None
                or _approved_input_key(selected["comment"]) in consumed
                or _hold_release_refusal(number) or _review_snapshot(number) != authority):
            raise ValueError("cannot confirm the answered hold")
    else:
        if (not isinstance(authority, _ConflictRefusal)
                or authority.number != number or authority.label != pre_label):
            raise ValueError("missing fixer admission inputs")
        if (selected["kind"] == "review"
                and pipeline.review_reports.ready_outcome(selected["comment"]["body"])):
            _current_review(authority._replace(history=history), approved_reviewers)
        if not _pr_pickup(number, stage="fix", pre_label=pre_label).admitted or not authority.current():
            raise ValueError("fixer ownership or merge inputs changed")
    return history


def _fix_within_budget(
    number: int, comments: list, selected: dict, *, pre_label: str,
    max_iterations: int, tick_log: TickLog | None,
    authority: _ConflictRefusal | _ReviewSnapshot | None = None, approved_reviewers: Sequence[str] = (),
) -> bool:
    """Bound all fixer spend at both hold release and direct dispatch.

    Receipts include silent/resultless attempts; published source pins survive
    deletion and checkout changes. A receipt without a publication for the
    current input may be a pre-launch crash, so that same input can retry under
    the existing dispatch-attempt cap.
    """
    try:
        reservations = _approved_input_reservations(number)
        if selected["kind"] == "approved":
            reservations.discard(pipeline.approved_input_identity(selected["comment"]))
            # Admission counts prior rounds. An operator's single review marker
            # does not make this pending approved input a completed round.
            # Published fix headers remain in history and still count its source.
            comments = [entry for entry in comments
                        if entry.get("id") != selected["comment"]["id"]]
        rounds = pipeline.count_review_rounds(
            comments, trusted_author=TRUSTED_REVIEW_AUTHOR,
            approved_input_reservations=reservations,
        )
        if not pipeline.at_max_iterations(rounds, max_iterations):
            return True
        history = _confirm_fix_limit(number, selected, pre_label, authority, approved_reviewers, tick_log)
        try:
            _publish_iteration_limit(
                number, history, stage="fix", source=selected["comment"]["id"],
                rounds=rounds, limit=max_iterations,
            )
        except (OSError, subprocess.CalledProcessError):
            if not _allow_unpublished_escalation(number, "fix", tick_log):
                return False
        _confirm_fix_limit(number, selected, pre_label, authority, approved_reviewers, tick_log)
        relabel("pr", number, pre_label, pipeline.LABEL_MAX_ITERATIONS)
        _dispatch_attempts("fix").clear(number)
        _notify_terminal_label(
            "pr", number, pipeline.LABEL_MAX_ITERATIONS, tick_log, "dispatch", "fix",
            rounds=rounds, max_iterations=max_iterations,
        )
        reason = f"fixer input reached round cap ({rounds}/{max_iterations})"
    except (OSError, ValueError, subprocess.CalledProcessError) as exc:
        reason = f"fixer admission refused: {exc} — retained for retry"
    if tick_log:
        tick_log.log(pr=number, phase="dispatch", stage="fix", action="hold_retained", reason=reason)
    return False


def _hold_release_refusal(number: int) -> str:
    """Return why an answered hold must stay now, or ``""`` when it may go.

    Reads the PR's state, labels and label events together. The comment read
    takes time, and the PR can change during it. An ``ai:changes-requested``
    that is already present must pass D18: the release adds no new event for
    it, so fixer admission would refuse the PR after the hold is gone.
    """
    try:
        state, labels, events = _read_pr_pickup(number)
    except (subprocess.CalledProcessError, ValueError):
        return "PR state or label events unreadable"
    if state != "OPEN":
        return f"PR is {state}"
    if pipeline.LABEL_NEEDS_HUMAN not in labels:
        return f"no longer held by {pipeline.LABEL_NEEDS_HUMAN}"
    others = set(labels) - {pipeline.LABEL_NEEDS_HUMAN, pipeline.LABEL_CHANGES_REQUESTED}
    if others:
        return ", ".join(sorted(others)) + " present"
    # A new pickup label will get its own actor, but fixer admission still
    # needs to read the entire event history after the hold is removed.
    actor = pipeline.resolve_pickup_label_actor(
        events, label=pipeline.LABEL_CHANGES_REQUESTED,
        operator_login=TRUSTED_REVIEW_AUTHOR,
    )
    if actor.unreadable or pipeline.LABEL_CHANGES_REQUESTED in labels:
        return actor.reason
    return ""


def _resume_answered_holds(
    *,
    target: tuple[str, int] | None,
    only: Sequence[tuple[str, int]] | None,
    authoritative_in_flight: list[pipeline.InFlightRef],
    approved_reviewers: Sequence[str],
    tick_log: TickLog | None,
    max_iterations: int = pipeline.MAX_ITERATIONS,
) -> list[int]:
    """Return held PRs to the fix queue when an approved reviewer answered.

    An ``ai:needs-human-decision`` PR is resumed when its newest fixer input
    (see :func:`pipeline.fixer_input_comment`) is an approved reviewer's
    input posted after the last pipeline action. The transition
    removes ``ai:needs-human-decision`` and adds ``ai:changes-requested`` in
    one edit. Every other case keeps the hold:

    - any other ``ai:`` label, known or unknown, except
      ``ai:changes-requested``, is present;
    - the PR is in flight this tick, or a local dispatch marker exists;
    - the approved comment already started a fix (see
      :func:`_record_approved_input`);
    - ``ai:changes-requested`` is already present and the operator's login did
      not add it (D18);
    - the PR closed, lost its hold, or got one of these labels while its
      comments were read (see :func:`_hold_release_refusal`);
    - labels, label events, comment history, or the receipt are unreadable or untrusted
      (fail closed).

    Args:
        target: Optional ``("pr", N)`` restriction.
        only: Resolved ``--only`` scope items, or ``None`` to list held PRs.
        authoritative_in_flight: In-flight refs known to this tick.
        approved_reviewers: Logins beside the operator whose comments qualify.
        tick_log: Tick log handle, or ``None``.

    Returns:
        The PR numbers relabeled to ``ai:changes-requested``.
    """
    def log(number: int, action: str, reason: str) -> None:
        if tick_log:
            tick_log.log(pr=number, phase="dispatch", stage="fix",
                         action=action, reason=reason)

    if only is not None:
        numbers = list(dict.fromkeys(n for kind, n in only if kind == "pr"))
    else:
        try:
            lines = gh_text(
                "pr", "list",
                "--label", pipeline.LABEL_NEEDS_HUMAN,
                "--state", "open",
                "--limit", str(_ACTIONABLE_QUEUE_SCAN_LIMIT),
                "--json", "number",
                "-q", ".[].number",
            )
        except subprocess.CalledProcessError:
            return []
        numbers = sorted({int(line) for line in lines.split() if line.isdigit()})

    resumed: list[int] = []
    for number in numbers:
        if target is not None and number != target[1]:
            continue
        if any(ref.kind == "pr" and ref.number == number
               for ref in authoritative_in_flight):
            continue
        try:
            held = _review_snapshot(number)
        except (OSError, subprocess.CalledProcessError, ValueError):
            if only is None:
                log(number, "hold_retained", "held PR labels unreadable — retried next tick")
            continue
        labels = held.labels
        if not held.open_here or pipeline.LABEL_NEEDS_HUMAN not in labels:
            continue
        others = set(labels) - {pipeline.LABEL_NEEDS_HUMAN, pipeline.LABEL_CHANGES_REQUESTED}
        if others:
            log(number, "hold_retained",
                "hold retained: " + ", ".join(sorted(others)) + " present")
            continue
        if os.path.exists(os.path.join(WT_ROOT, f"pr-{number}", "dispatch.json")):
            log(number, "hold_retained", "hold retained: a local dispatch marker exists")
            continue
        comments = _read_comment_history(
            number, phase="dispatch", stage="fix", tick_log=tick_log,
            include_reviews=True, approved_reviewers=approved_reviewers,
        )
        if comments is None:
            continue
        try:
            selected = pipeline.fixer_input_comment(
                comments, trusted_author=TRUSTED_REVIEW_AUTHOR,
                approved_reviewers=approved_reviewers,
            )
        except ValueError as exc:
            log(number, "comment_history_refused",
                f"comment history unavailable or untrusted: {exc} — retained for retry")
            continue
        if selected is None or selected["kind"] != "approved":
            continue
        consumed = _consumed_approved_inputs(number)
        if consumed is None:
            log(number, "hold_retained", "hold retained: approved-input receipt unreadable")
            continue
        if _approved_input_key(selected["comment"]) in consumed:
            log(number, "hold_retained",
                "hold retained: the newest approved comment already started a fix "
                "— post a new comment to resume")
            continue
        refusal = _hold_release_refusal(number)
        if refusal:
            log(number, "hold_retained", f"hold retained: {refusal}")
            continue
        # A lost hold reply must not change which question an approved
        # comment answers. Bind that answer before a limit notice or relabel.
        try:
            earlier = comments[:comments.index(selected["comment"])]
            _check_pending_request(
                WT_ROOT, number, held.head, held.base_ref,
                pipeline.latest_pipeline_review(comments, trusted_author=TRUSTED_REVIEW_AUTHOR),
                _request_pin(selected), answering=[entry["body"] for entry in pipeline.trusted_marker_comments(
                    earlier, pipeline.ESCALATION_MARKER, trusted_author=TRUSTED_REVIEW_AUTHOR,
                )],
            )
        except (OSError, ValueError) as exc:
            log(number, "hold_retained", f"Cannot confirm the answer to the setup notice: {exc}")
            continue
        if not _fix_within_budget(
            number, comments, selected, pre_label=pipeline.LABEL_NEEDS_HUMAN,
            max_iterations=max_iterations, tick_log=tick_log, authority=held, approved_reviewers=approved_reviewers,
        ):
            continue
        # The label edit consumes this answer. Save it first, because the
        # process can stop before fixer pickup and the answer can disappear.
        try:
            _save_fix_inputs(number, comments, selected["comment"])
        except OSError as exc:
            log(number, "hold_retained", f"Cannot save the fixer inputs: {exc}")
            continue
        except ValueError:
            pass  # Fixer pickup finds the same problem and explains it on the PR.
        # GitHub can accept the hold and lose its reply, or the controller
        # can stop before retiring the episode. We have now observed that
        # hold, no live lease and a fresh answer. Retire only the setup retry
        # records. The publication record still has to authorize a new launch.
        try:
            _conflict_receipt(number).unlink()
        except FileNotFoundError:
            pass
        except OSError as exc:
            log(number, "hold_retained", f"Cannot retire the conflict setup record: {exc}")
            continue
        else:
            _end_dispatch_escalation("pr", number, "fix")
        try:
            relabel("pr", number, pipeline.LABEL_NEEDS_HUMAN,
                    pipeline.LABEL_CHANGES_REQUESTED)
        except subprocess.CalledProcessError:
            log(number, "hold_retained", "resume relabel failed — retried next tick")
            continue
        if tick_log:
            tick_log.log(
                pr=number, phase="dispatch", stage="fix", action="resume",
                reason=(f"approved reviewer comment newer than the last pipeline "
                        f"action — {pipeline.LABEL_NEEDS_HUMAN} → "
                        f"{pipeline.LABEL_CHANGES_REQUESTED}"),
                details={"author": selected["comment"]["author"]["login"]},
            )
        resumed.append(number)
    return resumed


def dispatch_fixers(
    tick_log: TickLog | None = None,
    target: tuple[str, int] | None = None,
    authoritative_in_flight: list[pipeline.InFlightRef] | None = None,
    *,
    impl_engine: str = "claude",
    model: str = "",
    effort: str = "",
    permission_mode: str = "auto",
    max_in_flight: int = pipeline.DEFAULT_MAX_IN_FLIGHT,
    timeout_seconds: int = FIXER_TIMEOUT,
    stall_seconds: int = ENGINE_STALL_SECONDS,
    stall_startup_grace_seconds: int = ENGINE_STALL_STARTUP_GRACE_SECONDS,
    only: Sequence[tuple[str, int]] | None = None,
    approved_reviewers: Sequence[str] = (),
    max_iterations: int = pipeline.MAX_ITERATIONS,
) -> None:
    """Dispatch fixer engines for PRs at ai:changes-requested.

    First resumes ``ai:needs-human-decision`` PRs that an approved reviewer
    answered (see :func:`_resume_answered_holds`). Then queries open PRs with
    the ``ai:changes-requested`` label, checks the admission cap, and launches
    a fixer engine for each eligible PR.

    Args:
        tick_log: Tick log handle, or ``None`` to skip logging.
        target: Optional ``("pr", N)`` tuple to restrict to a single PR.
            Non-pr targets (e.g. ``("issue", 42)``) skip silently.
        authoritative_in_flight: Pre-computed authoritative in-flight refs
            from :func:`read_authoritative_in_flight_labels`. When
            ``None``, the function resolves them itself. **Appended to in
            place** for every engine launched here: the caller passes one
            list to all three dispatchers, so this is the tick's single
            record of what it has already launched, and the only evidence
            that survives a lagging GitHub read within one DISPATCH phase.
        impl_engine: ``"claude"`` (default) or ``"claude-ds"`` — the
            engine to use for fixing.
        model: Model override. Empty string (default) means "use the
            operator's own configured model" for claude, and
            ``deepseek-v4-pro[1m]`` for claude-ds. Non-empty overrides both
            the ``--model`` CLI flag and ``ANTHROPIC_MODEL`` (for claude-ds).
        permission_mode: Claude ``--permission-mode``: ``"auto"`` (default,
            classifier-gated) or ``"dontAsk"`` (deny calls that would prompt).
        max_in_flight: The admission cap. The tick always passes the value
            its startup gate validated; the default serves direct callers.
        timeout_seconds: Engine deadline from dispatch, recorded in the
            marker. The tick passes its validated value; the default serves
            direct callers.
        stall_seconds: Output silence that reports a stall, recorded in the
            dispatch marker for stall detection to read.
        stall_startup_grace_seconds: Extra silence allowed before the first
            output event, recorded beside ``stall_seconds``.
        only: Resolved ``--only`` scope items, or ``None``. When set, each
            listed PR is read directly in list order and the label queue is
            not listed, so a listed PR beyond the bounded queue page is still
            found and an unlisted PR is never read or written. Trust and
            eligibility gates still apply. Unlike ``target`` this scopes new
            launches alone; HARVEST stays global.
        approved_reviewers: Logins whose comments and submitted reviews are fixer input,
            beside the implicit operator login.
    """
    # Target type gate: only dispatch for pr targets.
    if target is not None and target[0] != "pr":
        return

    # Resolve authoritative in-flight labels if not provided. A caller-supplied
    # list is used as-is and appended to in place: it is the tick's shared
    # record of what it has already launched, and copying it here would hide
    # this stage's launches from the stages that run after it.
    if authoritative_in_flight is None:
        try:
            authoritative_in_flight = read_authoritative_in_flight_labels()
        except (subprocess.CalledProcessError, ValueError):
            return

    # A held PR that an approved reviewer answered returns to the fix queue
    # before the queue is read, so it is a candidate in this same tick.
    resumed = _resume_answered_holds(
        target=target, only=only,
        authoritative_in_flight=authoritative_in_flight,
        approved_reviewers=approved_reviewers, tick_log=tick_log,
        max_iterations=max_iterations,
    )

    # An --only list reads its PRs directly, in list order, so a listed PR
    # beyond the bounded label page is still found and an unlisted PR is
    # never read. Otherwise query PRs with ai:changes-requested.
    if only is not None:
        candidates = _read_listed_prs(only, stage="fix", tick_log=tick_log)
    else:
        try:
            lines = gh_text(
                "pr", "list",
                "--label", pipeline.LABEL_CHANGES_REQUESTED,
                "--state", "open",
                # Match the actionable-queue scan limit: held candidates now
                # stay on their pre-dispatch label, so a default-size page
                # they fill would starve eligible work beyond it.
                "--limit", str(_ACTIONABLE_QUEUE_SCAN_LIMIT),
                "--json", "number",
                "-q", ".[].number",
            )
        except subprocess.CalledProcessError:
            return

        candidate_nums: set[int] = set(resumed)
        for line in lines.splitlines():
            line = line.strip()
            if line.isdigit():
                candidate_nums.add(int(line))
        candidates = sorted(candidate_nums)

    if not candidates:
        return

    for pr_number in candidates:
        # Target filter
        if target is not None and pr_number != target[1]:
            continue

        # Eligibility gate: prove from the item's own label set that no engine
        # holds it and no human hold outranks it, before anything mutates.
        if _resolve_dispatchable_pickup_label(
            "pr", pr_number,
            stage="fix",
            authoritative_in_flight=authoritative_in_flight,
            tick_log=tick_log,
        ) is None:
            continue

        wt_dir = os.path.join(WT_ROOT, f"pr-{pr_number}")
        if _existing_marker_blocks_dispatch(
            wt_dir,
            entity="pr",
            number=pr_number,
            pre_label=pipeline.LABEL_CHANGES_REQUESTED,
            stage="fix",
            tick_log=tick_log,
        ):
            if tick_log:
                tick_log.log(
                    pr=pr_number,
                    phase="dispatch",
                    stage="fix",
                    action="skip",
                    reason="existing dispatch or pending response retains custody",
                    engine=impl_engine,
                )
            continue

        if _provider_cooldown_blocks_dispatch(
            number=pr_number,
            stage="fix",
            engine=impl_engine,
            tick_log=tick_log,
        ):
            continue

        # Admission check
        admission = can_dispatch_now(max_in_flight=max_in_flight)
        if not admission.can_dispatch:
            if tick_log:
                tick_log.log(
                    pr=pr_number, phase="dispatch", stage="fix",
                    action="skip",
                    reason=admission.log_reason,
                    engine=impl_engine,
                    details={
                        "in_flight": admission.in_flight_count,
                        "max": admission.max_in_flight,
                    },
                )
            continue

        # Label actor gate (D18): the operator's login added this label.
        if not _pr_pickup_admitted(
            pr_number, stage="fix", pre_label=pipeline.LABEL_CHANGES_REQUESTED,
            engine=impl_engine, tick_log=tick_log,
        ):
            continue

        # Launch
        _dispatch_one_fixer(
            pr_number=pr_number,
            tick_log=tick_log,
            impl_engine=impl_engine,
            model=model,
            effort=effort,
            permission_mode=permission_mode,
            timeout_seconds=timeout_seconds,
            stall_seconds=stall_seconds,
            stall_startup_grace_seconds=stall_startup_grace_seconds,
            approved_reviewers=approved_reviewers,
            max_iterations=max_iterations,
        )

        # Track this new engine in the in-flight set.
        authoritative_in_flight.append(
            pipeline.InFlightRef(
                kind="pr", number=pr_number, label=pipeline.LABEL_FIXING,
            )
        )


class FixerPRContext(NamedTuple):
    """Complete governing inputs and the snapshot used to check a replacement."""

    body_block: str
    contract_block: str
    body_provenance: PRBodyProvenance | None


def _fixer_pr_context(discussion: dict) -> FixerPRContext:
    """Preserve each nonempty body verbatim, including Markdown whitespace."""
    body = discussion["pr"]["body"]
    blocks = []
    for issue in discussion["issues"]:
        requirements = issue["body"]
        blocks.append(
            f"### Issue {issue['repository']}#{issue['number']} — {issue['title']}\n\n"
            + (requirements if requirements.strip() else "(this issue has an empty body)")
        )

    contract_block = "\n\n".join(blocks) or (
        "(GitHub reports no issue this PR closes, so there is no linked "
        "contract to re-read)"
    )
    return FixerPRContext(
        body_block=body if body.strip() else "(this PR has an empty body)",
        contract_block=contract_block,
        body_provenance=_pr_body_provenance(body, truncated=False),
    )


def _check_fixer_target(number: int, branch: str, base: str, head: str) -> None:
    """Check local ownership and GitHub policy before spending a fix round."""
    target = pipeline.ResolvedTarget(TRUSTED_HEAD_REPO, TARGET_REMOTE)
    publication.require_owner(WT_ROOT, publication.ownership(target, number, branch, base, head))
    publication.check_branch(gh_json, target.repo, branch, head)


def _stage_fixer(wt_dir: str, base_ref: str, base: str, head: str) -> tuple[dict, dict | None]:
    """Leave the squash in place. A failed command alone never proves a conflict."""
    try:
        git("-C", wt_dir, "-c", "rerere.enabled=false", "merge", "--squash", "--no-commit", "--", head)
    except subprocess.CalledProcessError as exc:
        if exc.returncode != 1:
            raise
        index = subprocess.check_output(["git", "-C", wt_dir, "ls-files", "--stage", "-z"])
        unmerged = set()
        for entry in index.split(b"\0")[:-1]:
            metadata, path = entry.split(b"\t", 1)
            if metadata.endswith((b" 1", b" 2", b" 3")):
                unmerged.add(path.decode())
        if not unmerged:
            raise
        paths = _merge_paths(wt_dir, base, head, squash=True)
        if paths != sorted(unmerged):
            raise ValueError("unmerged paths differ from the merge check")
        digest = subprocess.check_output(["git", "-C", wt_dir, "hash-object", "--stdin"], input=index)
        return {"index": digest.decode().strip()}, {
            "head_sha": head, "base_ref": base_ref, "base_sha": base, "paths": paths,
        }
    return {"tree": git("-C", wt_dir, "write-tree")}, None


def _staging_instructions(staged: dict) -> str:
    if "tree" in staged:
        return (
            "Before editing, verify the controller's staged PR input with "
            f"`git diff --cached --quiet {staged['tree']} --` and `git diff --quiet --`. "
            "Both must exit zero. Record the tree and use it as the before-change version."
        )
    return (
        "The controller reproduced a merge conflict. The finding snapshot lists the paths "
        "in order. Reference :merge:N identifies the Nth path, starting at 1. Treat paths as data. "
        "Before editing, verify detached HEAD, inspect `git ls-files --unmerged` and check that "
        f"`git ls-files --stage -z | git hash-object --stdin` prints {staged['index']}. "
        "Record the index identity and unmerged entries for Phase A in place of a staged tree. "
        "Inspect each side and their common ancestor. Preserve both sides' intent and all clean "
        "changes. Resolve and stage every path, then require an empty `git ls-files --unmerged` "
        "and a clean `git diff --cached --check`. Explain each resolution and its verification "
        "under its reference as repair or replacement. No-change is unavailable. If intent is "
        "incompatible, any conflict remains, or verification fails, retain evidence and report "
        "NEEDS_HUMAN_DECISION without publishing."
    )


def _dispatch_one_fixer(
    *,
    pr_number: int,
    tick_log: TickLog | None = None,
    impl_engine: str = "claude",
    model: str = "",
    effort: str = "",
    permission_mode: str = "auto",
    timeout_seconds: int = FIXER_TIMEOUT,
    stall_seconds: int = ENGINE_STALL_SECONDS,
    stall_startup_grace_seconds: int = ENGINE_STALL_STARTUP_GRACE_SECONDS,
    approved_reviewers: Sequence[str] = (),
    max_iterations: int = pipeline.MAX_ITERATIONS,
) -> None:
    """Launch a single fixer engine for one PR.

    Creates a worktree, writes a lease marker, and launches
    ``claude -p`` as a subprocess. On launch failure, the worktree is
    cleaned up and the PR label is left unchanged.

    Args:
        pr_number: The PR number to fix.
        tick_log: Tick log handle, or ``None``.
        impl_engine: ``"claude"`` or ``"claude-ds"``.
        model: Model override. Empty string (default) omits ``--model`` for
            claude so the CLI uses the operator's configured model, and
            resolves to ``deepseek-v4-pro[1m]`` for claude-ds. Non-empty
            overrides both the ``--model`` CLI flag and ``ANTHROPIC_MODEL``.
        permission_mode: Claude ``--permission-mode``: ``"auto"`` (default,
            classifier-gated) or ``"dontAsk"`` (deny calls that would prompt).
        timeout_seconds: Engine deadline from dispatch, recorded in the
            marker. The tick passes its validated value; the default serves
            direct callers.
        stall_seconds: Output silence that reports a stall, recorded in the
            dispatch marker for stall detection to read.
        stall_startup_grace_seconds: Extra silence allowed before the first
            output event, recorded beside ``stall_seconds``.
        approved_reviewers: Logins whose comments and submitted reviews are fixer input,
            beside the implicit operator login.
    """
    wt_dir = os.path.join(WT_ROOT, f"pr-{pr_number}")
    # Keep this format so earlier controllers can validate the marker.
    dispatch_id = f"fix-{pr_number}-{int(time.time())}-publish-{uuid.uuid4().hex}"

    # Custody guard: never dispatch over an existing marker whose engine
    # may still be alive (crash window between marker publish and relabel).
    if _existing_marker_blocks_dispatch(
        wt_dir,
        entity="pr",
        number=pr_number,
        pre_label=pipeline.LABEL_CHANGES_REQUESTED,
        stage="fix",
        tick_log=tick_log,
    ):
        if tick_log:
            tick_log.log(
                pr=pr_number, phase="dispatch", stage="fix",
                action="skip",
                reason="existing dispatch or pending response retains custody",
                engine=impl_engine,
            )
        return

    try:
        checkout_root = git("rev-parse", "--show-toplevel")
    except subprocess.CalledProcessError:
        return

    # Same contract as reviewer dispatch: the base ref must come from
    # authoritative PR metadata — never guess "main" (a stacked PR's base is
    # another branch, and the fixer marker's base_sha would record the wrong
    # target). Retain the PR and let the next tick retry.
    try:
        base_ref = gh_text(
            "pr", "view", str(pr_number),
            "--json", "baseRefName", "-q", ".baseRefName",
        )
    except subprocess.CalledProcessError:
        base_ref = ""
    if not _valid_pr_base(base_ref):
        if tick_log:
            tick_log.log(
                pr=pr_number, phase="dispatch", stage="fix",
                action="skip",
                reason="failed to read PR base ref — retained for retry",
                engine=impl_engine,
            )
        return

    try:
        base_sha = _fetch_base(checkout_root, base_ref)
    except (OSError, ValueError, subprocess.CalledProcessError):
        # Until the target is known we cannot confirm a pending refusal or
        # authorize a different notice. Keep the existing handoff for retry.
        if tick_log:
            tick_log.log(pr=pr_number, phase="dispatch", stage="fix", action="merge_check_retry",
                         reason=f"Cannot confirm target branch {base_ref!r} for fixer pickup")
        return

    try:
        head_sha = gh_text(
            "pr", "view", str(pr_number),
            "--json", "headRefOid", "-q", ".headRefOid",
        )
    except subprocess.CalledProcessError:
        return

    if not head_sha:
        return

    try:
        head_ref = gh_text(
            "pr", "view", str(pr_number),
            "--json", "headRefName", "-q", ".headRefName",
        )
    except subprocess.CalledProcessError:
        return

    if not head_ref:
        return

    # The story surface and the contract the review cites are governing inputs
    # for a revision, and the engine cannot fetch either itself. Read them here,
    # before anything is created, so a failed or untrustworthy read costs one
    # skipped dispatch instead of a fixer working from a contract it never saw.
    inputs = _read_pr_discussion(
        pr_number, stage="fix", engine=impl_engine, tick_log=tick_log,
        policy=pipeline.DiscussionPolicy(TRUSTED_REVIEW_AUTHOR, approved_reviewers),
        include_reviews=True,
    )
    if inputs is None:
        return
    discussion, comments = inputs
    pr_context = _fixer_pr_context(discussion)

    # Fixer input is the latest operator review, or an approved reviewer's
    # input posted after the last pipeline action. Edit provenance
    # on an approved comment is validated here; unknown provenance fails closed.
    try:
        selected = pipeline.fixer_input_comment(
            comments, trusted_author=TRUSTED_REVIEW_AUTHOR,
            approved_reviewers=approved_reviewers,
        )
    except ValueError as exc:
        reason = f"comment history unavailable or untrusted: {exc} — retained for retry"
        print(f"tick: PR #{pr_number}: {reason}", file=sys.stderr)
        if tick_log:
            tick_log.log(pr=pr_number, phase="dispatch", stage="fix",
                         action="comment_history_refused", reason=reason)
        return
    review_body = selected["comment"]["body"] if selected else ""
    pair = _ConflictRefusal(pr_number, pipeline.LABEL_CHANGES_REQUESTED,
                            base_ref, base_sha, head_ref, head_sha, comments)
    # The same setup failure can occur before staging, after a clean
    # squash or after a conflict. Recovery must not depend on a cached
    # merge result. Finish the original decision before any new attempt.
    try:
        if pair.finish_hold(impl_engine, tick_log):
            return
    except (OSError, ValueError) as exc:
        if tick_log:
            tick_log.log(pr=pr_number, phase="dispatch", stage="fix", action="merge_check_retry",
                         reason=f"Cannot verify the fixer setup notice: {exc}")
        return
    ready_review = bool(selected and selected["kind"] == "review"
                        and pipeline.review_reports.ready_outcome(review_body))

    # An earlier conflict governs recovery even if the new target merges
    # cleanly. Each refusal below can consume the selected request, so check
    # and save both inputs before the first one. Git has not compared this
    # target yet, so an ordinary fix saves its selection too.
    request = selected["comment"] if selected and selected["kind"] == "approved" else None
    try:
        # Approval can hand off a request even on a clean target. Check the
        # handoff before a new selection, a budget notice or a paid launch.
        if request is not None:
            review = pipeline.latest_pipeline_review(comments, trusted_author=TRUSTED_REVIEW_AUTHOR)
            _check_pending_request(WT_ROOT, pr_number, head_sha, base_ref, review, _request_pin(selected))
        owed = _save_fix_inputs(pr_number, comments, request)
    except ValueError as exc:
        _escalate_dispatch_setup_failure(
            entity="pr", number=pr_number, pre_label=pipeline.LABEL_CHANGES_REQUESTED, stage="fix",
            reason=f"Unfinished merge conflict recovery at {head_sha} on {base_ref} ({base_sha}). {exc}",
            engine=impl_engine, tick_log=tick_log, conflict=pair,
        )
        return
    except OSError as exc:
        if tick_log:
            tick_log.log(pr=pr_number, phase="dispatch", stage="fix", action="merge_check_retry",
                         reason=f"Cannot save the merge conflict inputs: {exc}")
        return
    # Never pass an ambiguous ref to Git or the writer.
    if not _valid_push_head_ref(head_ref):
        _escalate_dispatch_setup_failure(
            entity="pr",
            number=pr_number,
            pre_label=pipeline.LABEL_CHANGES_REQUESTED,
            stage="fix",
            reason=f"PR head ref {head_ref!r} fails push-refspec validation",
            engine=impl_engine,
            tick_log=tick_log, conflict=pair,
        )
        return

    if not review_body:
        _escalate_dispatch_setup_failure(
            entity="pr", number=pr_number,
            pre_label=pipeline.LABEL_CHANGES_REQUESTED, stage="fix",
            reason=("no trusted pipeline review comment or approved reviewer "
                    "comment found — nothing to fix"),
            engine=impl_engine, tick_log=tick_log, conflict=pair,
        )
        return
    if tick_log:
        tick_log.log(
            pr=pr_number, phase="dispatch", stage="fix", action="fixer_input",
            reason=f"fixer input is the {selected['kind']} comment",
            engine=impl_engine,
            details={"kind": selected["kind"],
                     "author": selected["comment"]["author"]["login"]},
        )

    try:
        review_handoff = pipeline.fixer_input_handoff(review_body, kind=selected["kind"], allow_empty=True)
        approved_input_sha256 = (pipeline.approved_input_identity(selected["comment"])
                                 if selected["kind"] == "approved" else "")
    except ValueError as exc:
        _escalate_dispatch_setup_failure(
            entity="pr", number=pr_number,
            pre_label=pipeline.LABEL_CHANGES_REQUESTED, stage="fix",
            reason=f"review finding identity is ambiguous: {exc}",
            engine=impl_engine, tick_log=tick_log, conflict=pair,
        )
        return

    # A ready report has no actionable review findings. Check whether the
    # conflict still exists before applying any paid-fixer gates or holds.
    if ready_review:
        try:
            # A request selected during the handoff can disappear between
            # review harvest and pickup. A fresh conflict cannot replace it.
            _check_pending_request(WT_ROOT, pr_number, head_sha, base_ref, review_body, None)
            _ensure_merge_head(checkout_root, pr_number, head_sha)
            if not _merge_paths(checkout_root, base_sha, head_sha):
                _restore_ready(pair, selected, approved_reviewers, tick_log)
                return
        except publication.Refused as exc:
            _escalate_dispatch_setup_failure(
                entity="pr", number=pr_number, pre_label=pipeline.LABEL_CHANGES_REQUESTED,
                stage="fix", reason=str(exc), engine=impl_engine, tick_log=tick_log, conflict=pair,
            )
            return
        except (OSError, ValueError, subprocess.CalledProcessError) as exc:
            if tick_log:
                tick_log.log(pr=pr_number, phase="dispatch", stage="fix", action="merge_check_retry",
                             reason=f"Cannot confirm conflict handoff: {exc}")
            return

    if not _fix_within_budget(
        pr_number, comments, selected, pre_label=pipeline.LABEL_CHANGES_REQUESTED,
        max_iterations=max_iterations, tick_log=tick_log, authority=pair, approved_reviewers=approved_reviewers,
    ):
        return

    # Do not consume a review or start a paid fixer that cannot publish.
    # A branch or its protection can still change, so publish checks again.
    try:
        _check_fixer_target(pr_number, head_ref, base_ref, head_sha)
    except publication.Refused as exc:
        reason = str(exc)
        if approved_input_sha256:
            reason += " After resolving this, post the request again in a new approved comment."
        _escalate_dispatch_setup_failure(
            entity="pr", number=pr_number,
            pre_label=pipeline.LABEL_CHANGES_REQUESTED, stage="fix",
            reason=reason, engine=impl_engine, tick_log=tick_log, conflict=pair,
        )
        return
    except (OSError, ValueError, subprocess.CalledProcessError) as exc:
        if tick_log:
            tick_log.log(pr=pr_number, phase="dispatch", stage="fix", action="skip",
                         reason=f"Cannot verify rewrite permission. Retained for retry. {exc}")
        return

    try:
        git("-C", checkout_root, "worktree", "prune")
        _fetch(checkout_root, f"refs/heads/{head_ref}")
        if not owed:
            try:
                if _check_selection(WT_ROOT, pr_number, (base_sha, head_sha)):
                    owed = _save_fix_inputs(pr_number, comments, request, conflict=True)
            except OSError as exc:
                raise ValueError(f"Cannot save the merge conflict inputs: {exc}") from exc
        git("-C", checkout_root, "worktree", "add", "--detach", wt_dir, base_sha)
        staged, conflict = _stage_fixer(wt_dir, base_ref, base_sha, head_sha)
        # A saved review can still be owed after a clean squash. Only
        # unresolved paths can justify a fixer for an approved review.
        if ready_review and not conflict:
            raise ValueError("clean squash disagrees with the conflict check")
    except publication.Refused as exc:
        _escalate_dispatch_setup_failure(
            entity="pr", number=pr_number, pre_label=pipeline.LABEL_CHANGES_REQUESTED, stage="fix",
            reason=f"Merge conflict at {head_sha} on {base_ref} ({base_sha}). {exc}",
            engine=impl_engine, tick_log=tick_log, conflict=pair,
        )
        return
    except ValueError as exc:
        cleanup_scratch(wt_dir)
        if tick_log:
            tick_log.log(pr=pr_number, phase="dispatch", stage="fix", action="merge_check_retry",
                         reason=str(exc))
        return
    except (OSError, subprocess.CalledProcessError):
        _escalate_dispatch_setup_failure(
            entity="pr", number=pr_number, pre_label=pipeline.LABEL_CHANGES_REQUESTED,
            stage="fix", reason=f"Cannot reapply {head_ref!r} at {head_sha} on {base_ref} ({base_sha}). Check fetch, worktree and index.",
            engine=impl_engine, tick_log=tick_log, conflict=pair, cleanup_dir=wt_dir,
        )
        return

    prompt_review = review_body
    context = "Merge conflict" if conflict else "Unfinished merge conflict recovery"
    try:
        if conflict and not owed:
            # The check before the squash could not confirm this conflict.
            _save_fix_inputs(pr_number, comments, request, conflict=True)
        if conflict or owed:
            review = _current_review(pair, approved_reviewers)
            if not conflict:
                conflict = dict(head_sha=head_sha, base_ref=base_ref, base_sha=base_sha, paths=[])
            conflict["review_sha256"] = pipeline.review_reports.digest(review)
            if approved_input_sha256:
                # The new index decides which paths are unresolved. Only the
                # authenticated review decides which findings remain due.
                conflict["review_refs"] = pipeline.review_reports.handoff(review, allow_empty=True)["finding_refs"]
                prompt_review += "\n\nOriginating pipeline review\n\n" + review
    except OSError as exc:
        # A hold would strand inputs that the controller could not save.
        cleanup_scratch(wt_dir)
        if tick_log:
            tick_log.log(pr=pr_number, phase="dispatch", stage="fix", action="merge_check_retry",
                         reason=f"Cannot save the merge conflict inputs: {exc}")
        return
    except ValueError as exc:
        _escalate_dispatch_setup_failure(
            entity="pr", number=pr_number, pre_label=pipeline.LABEL_CHANGES_REQUESTED,
            stage="fix", reason=f"{context} at {head_sha} on {base_ref} ({base_sha}). {exc}",
            conflict=pair,
            engine=impl_engine, tick_log=tick_log, cleanup_dir=wt_dir,
        )
        return
    if conflict:
        review_handoff = pipeline.review_reports.with_conflict(review_handoff, conflict)
        if tick_log and conflict["paths"]:
            tick_log.log(pr=pr_number, phase="dispatch", stage="fix", action="merge_conflict",
                         reason="Squash left unmerged paths for the fixer", details=conflict)
    if not review_handoff["finding_refs"]:
        _escalate_dispatch_setup_failure(
            entity="pr", number=pr_number, pre_label=pipeline.LABEL_CHANGES_REQUESTED,
            stage="fix", reason="No current conflict or review findings. Check the changed inputs.", conflict=pair,
            engine=impl_engine, tick_log=tick_log, cleanup_dir=wt_dir,
        )
        return

    # Resolve every skill the fixer prompt binds against the install that
    # supplies them. Nothing has been leased or relabelled yet, so an
    # unresolvable binding costs one worktree and escalates before any spend.
    if not _bound_skills_resolve(
        conflict=pair,
        wt_dir=wt_dir,
        skills=FIXER_SKILLS,
        entity="pr",
        number=pr_number,
        pre_label=pipeline.LABEL_CHANGES_REQUESTED,
        stage="fix",
        engine=impl_engine,
        tick_log=tick_log,
    ):
        return

    config = pipeline.resolve_config(TRUSTED_HEAD_REPO)
    dispatch_errors = _dispatch_config_errors(config, impl_engine, permission_mode)
    if dispatch_errors:
        _escalate_dispatch_setup_failure(
            entity="pr", number=pr_number,
            pre_label=pipeline.LABEL_CHANGES_REQUESTED, stage="fix",
            reason="invalid dispatch configuration: " + "; ".join(dispatch_errors), conflict=pair,
            engine=impl_engine, tick_log=tick_log, cleanup_dir=wt_dir,
        )
        return
    verify_tools = tuple(f"Bash({entry})" for entry in config.verify_tools)
    verification_unconfigured = not verify_tools

    deadline = time.time() + timeout_seconds

    lease_marker: dict[str, object] = {
        "engine": impl_engine,
        "stage": "fix",
        "pr_number": pr_number,
        "deadline": deadline,
        "base_ref": base_ref,
        "base_sha": base_sha,
        "head_sha": head_sha,
        "pre_label": pipeline.LABEL_CHANGES_REQUESTED,
        "dispatch_id": dispatch_id,
        "state": "launching",
        "verification_unconfigured": verification_unconfigured,
        "stall_seconds": stall_seconds,
        "stall_startup_grace_seconds": stall_startup_grace_seconds,
    }
    if impl_engine == "codex":
        lease_marker["permission_policy"] = pipeline.CODEX_WRITE_POLICY
    # PR-body revision provenance, pinned here because none of it can be
    # recovered at harvest: by then the body may already have been replaced (by
    # this run) or edited (by a human), and either reading would defeat the
    # check it feeds. One block rather than loose keys, so the harvest can never
    # read half a contract — a marker carrying a digest but no closure set is
    # corruption, not a legacy marker, and has to be rejected as a unit.
    if pr_context.body_provenance is not None:
        lease_marker["pr_body"] = pr_context.body_provenance.as_marker_field()

    context_values = _write_pr_discussion(
        wt_dir, discussion,
        {"review_body": prompt_review, "pr_body": pr_context.body_block,
         "finding_references": json.dumps(review_handoff, ensure_ascii=False),
         "issue_contract": pr_context.contract_block},
        pr_number=pr_number, stage="fix", engine=impl_engine, tick_log=tick_log,
    )
    if context_values is None:
        return

    # Bind the exact finding set before spawning. Its content fingerprint travels
    # through harvest's comment so re-review cannot substitute a later review.
    lease_marker["review_sha256"] = hashlib.sha256(review_body.encode()).hexdigest()
    lease_marker["review_handoff"] = review_handoff
    if approved_input_sha256:
        lease_marker["approved_input_sha256"] = approved_input_sha256
    lease_marker["report_protocol_version"] = pipeline.fixer_reports.VERSION
    # Both Claude routes (claude and claude-ds) return the report through
    # --json-schema. Harvest reads this pinned field, not the result, to choose
    # the structured_output parse; Codex and older markers keep the text parse.
    if impl_engine != "codex":
        lease_marker["report_transport"] = pipeline.fixer_reports.STRUCTURED_TRANSPORT
    lease_marker["publication"] = {
        "repo": TRUSTED_HEAD_REPO, "remote": TARGET_REMOTE,
        "branch": head_ref, **staged,
    }

    # Build the fixer prompt with the actual review findings. The skill doc path
    # and the summary budget are substituted rather than written into the
    # template: the doc path is the same string dispatch resolved above, and the
    # budget is the harvest's own publish limit, so neither can drift into a
    # prompt that names a doc the engine cannot open or a size the comment
    # truncates.
    if verification_unconfigured and tick_log:
        tick_log.log(
            pr=pr_number, phase="dispatch", stage="fix",
            action="verification_unconfigured", reason=pipeline.VERIFICATION_WARNING,
            dispatch_id=dispatch_id, engine=impl_engine,
        )
    prompt = load_prompt_template("fixer", {
        "base_ref": base_ref, "base_sha": base_sha,
        "head_sha": head_sha, "staging_instructions": _staging_instructions(staged),
        "target_remote": TARGET_REMOTE,
        "verification_context": (
            "No operator-defined verification grants. Set verification_waiver to "
            + pipeline.VERIFICATION_WAIVER + "; this waiver is not evidence that checks passed. "
            "Required checks remain mandatory; if unavailable use NEEDS_HUMAN_DECISION."
            if verification_unconfigured else _verification_prompt(False, impl_engine) + " Required checks must pass."
        ),
        "pr_number": pr_number,
        **context_values,
        "head_ref": head_ref,
        "revision_hygiene_skill_doc": skill_doc_path(REVISION_HYGIENE_SKILL),
        "revision_hygiene_skill_invocation": native_skills.writer_invocation(impl_engine, REVISION_HYGIENE_SKILL, pipeline.INSTALL_SKILLS_ROOT),
        "skill_loading_contract": native_skills.writer_loading_contract(impl_engine),
        "summary_budget": pipeline.fixer_reports.AUTHOR_ALLOWANCE,
        "report_transport_instructions": (
            "Return the report through the structured output. The controller launched you "
            "with a JSON schema for this report, so Claude Code collects it as a separate "
            "structured object. Harvest reads only that object; your final chat message is "
            "not parsed, and prose around it has no effect."
            if lease_marker.get("report_transport") == pipeline.fixer_reports.STRUCTURED_TRANSPORT
            else "Your final message must contain only the JSON report, without surrounding "
            "prose or Markdown fences. Harvest parses that entire message as JSON."
        ),
        "report_binding": json.dumps({
            "report_protocol_version": pipeline.fixer_reports.VERSION,
            "dispatch_id": dispatch_id, "pinned_head": head_sha,
            "review_sha256": lease_marker["review_sha256"],
        }),
        "definition_of_done_skill_doc": skill_doc_path(DEFINITION_OF_DONE_SKILL),
        "definition_of_done_skill_invocation": native_skills.writer_invocation(impl_engine, DEFINITION_OF_DONE_SKILL, pipeline.INSTALL_SKILLS_ROOT),
        "pr_body_revision_file": _PR_BODY_REVISION_FILE,
        # The whole stamp line, not its prefix: the engine copies a literal it
        # was given rather than composing one from a dispatch id it would have
        # to be told separately, and the harvest compares the same literal.
        "pr_body_revision_stamp": f"{_PR_BODY_REVISION_STAMP} {dispatch_id}",
        # The head stamp is the prefix only. Its value is the OID the engine
        # will create, which does not exist yet — dispatch can pin the dispatch
        # id because it owns it, and cannot pin a commit for the same reason.
        "pr_body_revision_head_stamp": _PR_BODY_REVISION_HEAD_STAMP,
    })

    # Resolve the effective model: "" means "use the operator's own default".
    # Symmetric with the implementer — see _dispatch_one_implementer for why
    # claude-ds keeps a concrete default and plain claude does not.
    model = pipeline.effective_engine_model(impl_engine, model)

    # Resolve engine name to binary + extra env (claude-ds is a shell function).
    try:
        engine_bin, engine_extra_env = _resolve_engine(
            impl_engine, model=model, effort=effort,
        )
    except RuntimeError:
        _escalate_dispatch_setup_failure(
            entity="pr",
            number=pr_number,
            pre_label=pipeline.LABEL_CHANGES_REQUESTED,
            stage="fix",
            reason=f"engine {impl_engine!r} requires missing credentials", conflict=pair,
            engine=impl_engine,
            tick_log=tick_log,
            cleanup_dir=wt_dir,
        )
        return

    # The check comes before every durable write of this launch. A refusal must
    # leave the approved input unused, and must not replace the publication
    # record of the previous fix, which a later re-review still reads.
    if not _pr_launch_allowed(
        pr_number, stage="fix", pre_label=pipeline.LABEL_CHANGES_REQUESTED,
        engine=impl_engine, wt_dir=wt_dir, tick_log=tick_log,
    ):
        return

    if conflict:
        try:
            if (_fetch_base(checkout_root, base_ref) != base_sha
                    or _merge_pr(pr_number, pipeline.LABEL_CHANGES_REQUESTED) != (base_ref, head_ref, head_sha)):
                raise ValueError("merge inputs changed during setup")
            _check_fixer_target(pr_number, head_ref, base_ref, head_sha)
            # Staging takes time. Never start a worker on a withdrawn input.
            # The next pickup compares the saved record and explains the hold.
            _confirm_conflict_inputs(lease_marker, phase="dispatch", tick_log=tick_log,
                                     approved_reviewers=approved_reviewers)
        except (OSError, ValueError, subprocess.CalledProcessError) as exc:
            cleanup_scratch(wt_dir)
            if tick_log:
                tick_log.log(pr=pr_number, phase="dispatch", stage="fix", action="merge_check_retry",
                             reason=str(exc))
            return
        if conflict["paths"]:
            verify_tools += ("Bash(git ls-files --unmerged)", "Bash(git ls-files --stage -z)",
                             "Bash(git hash-object --stdin)")

    # Record an approved input as consumed before anything can launch on it, so
    # a run that later ends without a comment cannot be resumed from it again.
    if selected and selected["kind"] == "approved" and not _record_approved_input(
        pr_number, selected["comment"],
    ):
        cleanup_scratch(wt_dir)
        if tick_log:
            tick_log.log(
                pr=pr_number, phase="dispatch", stage="fix", action="skip",
                reason="approved-input receipt write failed — retained for retry",
                engine=impl_engine,
            )
        return

    def record_launch_failure() -> None:
        # A clean squash can conflict on retry. Keep the accompanying review
        # even when an approved request supplied the selected finding.
        review = pipeline.latest_pipeline_review(comments, trusted_author=TRUSTED_REVIEW_AUTHOR)
        try:
            publication.record_unstarted_fixer(WT_ROOT, lease_marker, review)
        except (OSError, ValueError) as exc:
            if tick_log:
                tick_log.log(pr=pr_number, phase="dispatch", stage="fix", action="lease_write_failed",
                             reason=f"Cannot record unstarted fixer: {exc}", engine=impl_engine)

    try:
        publication.pin(WT_ROOT, lease_marker)
        publication.clear_conflict(WT_ROOT, pr_number)  # The receipt now carries the inputs.
        _conflict_handoff_path(WT_ROOT, pr_number).unlink(missing_ok=True)
        pipeline.atomic_write(
            os.path.join(wt_dir, "dispatch.json"),
            json.dumps(lease_marker),
        )
    except (OSError, ValueError):
        record_launch_failure()
        cleanup_scratch(wt_dir)
        if tick_log:
            tick_log.log(
                pr=pr_number, phase="dispatch", stage="fix",
                action="lease_write_failed",
                reason="atomic_write of lease marker raised OSError",
                engine=impl_engine,
            )
        return

    result_path = os.path.join(wt_dir, "result.json")
    proc = _launch_write_engine(
        engine_bin=engine_bin,
        effort=effort,
        prompt=prompt,
        wt_dir=wt_dir,
        result_path=result_path,
        env={**_engine_env(), **engine_extra_env},
        model=model,
        permission_mode=permission_mode,
        verify_tools=verify_tools,
        engine_settings=config.engine_settings,
        skills=FIXER_SKILLS,
        fix_report_protocol_version=pipeline.fixer_reports.VERSION,
        **({"json_schema": json.dumps(pipeline.fixer_reports.schema(), separators=(",", ":"))}
           if impl_engine != "codex" else {}),
    )
    if proc is None:
        record_launch_failure()
        if impl_engine == "codex":
            _escalate_dispatch_setup_failure(
                entity="pr", number=pr_number, pre_label=pipeline.LABEL_CHANGES_REQUESTED,
                stage="fix", reason=_CODEX_LAUNCH_FAILURE,
                conflict=pair._replace(failed_dispatch=dispatch_id),
                engine=impl_engine, tick_log=tick_log, cleanup_dir=wt_dir,
            )
            return
        cleanup_scratch(wt_dir)
        if tick_log:
            tick_log.log(
                pr=pr_number, phase="dispatch", stage="fix",
                action="launch_failed",
                reason="target validation, prompt/result setup or subprocess.Popen failed",
                engine=impl_engine,
            )
        return

    _log_skill_context(
        tick_log=tick_log, number=pr_number, stage="fix",
        dispatch_id=dispatch_id, engine=impl_engine,
    )

    # Publish the full marker with process identity (with fallback).
    # With start_new_session=True, the child's pid equals its pgid.
    published_marker = dict(lease_marker)
    published_marker.pop("state", None)
    published_marker["pid"] = proc.pid
    published_marker["start_time"] = _engine_start_time(proc.pid)
    published_marker["pgid"] = proc.pid

    marker_ok = _publish_marker_or_revert(
        proc=proc,
        published_marker=published_marker,
        wt_dir=wt_dir,
        entity="pr",
        pr_number=pr_number,
        in_flight_label=pipeline.LABEL_FIXING,
        pre_label=pipeline.LABEL_CHANGES_REQUESTED,
        tick_log=tick_log,
        engine=impl_engine,
        stage="fix",
    )
    if not marker_ok:
        return

    # Relabel the PR.
    try:
        relabel(
            "pr", pr_number,
            pipeline.LABEL_CHANGES_REQUESTED,
            pipeline.LABEL_FIXING,
        )
    except subprocess.CalledProcessError:
        # Engine is running but label is stale — terminate. Only clean
        # up when confirmed dead; retain marker when kill fails.
        killed = _terminate_engine(proc, pr_number, "fix", impl_engine, tick_log)
        if killed:
            _archive_and_cleanup_scratch(
                wt_root=WT_ROOT,
                wt_dir=wt_dir,
                kind="pr",
                number=pr_number,
                dispatch_id=dispatch_id,
                tick_log=tick_log,
                stage="fix",
                phase="dispatch",
                failure_reason="retaining fixer scratch after relabel failure",
            )
        else:
            # Kill failed: marker is retained but ai:changes-requested is
            # still visible.  Flip to ai:needs-human-decision so the next
            # tick does not re-dispatch for this PR.
            try:
                _relabel_with_context(
                    "pr", pr_number, pipeline.LABEL_CHANGES_REQUESTED,
                    pipeline.LABEL_NEEDS_HUMAN,
                    tick_log=tick_log, phase="dispatch", stage="fix",
                )
            except subprocess.CalledProcessError:
                pass
        return

    if tick_log:
        tick_log.log(
            pr=pr_number, phase="dispatch", stage="fix",
            action="launch",
            reason=f"pid={proc.pid}",
            engine=impl_engine,
            dispatch_id=dispatch_id,
            details={
                "head_sha": head_sha[:8],
                "model": model or None,
                "effort": (effort or None) if impl_engine == "codex" else engine_extra_env.get("CLAUDE_CODE_EFFORT_LEVEL"),
                **({"permission_policy": pipeline.CODEX_WRITE_POLICY} if impl_engine == "codex" else {}),
            },
        )


# --- Startup diagnostics ---


def _startup_probe() -> dict[str, object]:
    """Resolve the required binaries and check Codex even for issue-only ticks.

    Returns:
        A dict with ``gh_found``, ``git_found``, ``codex_found`` (bool) and
        ``gh_path``, ``git_path``, ``codex_path`` (str — empty when not found),
        plus ``codex_problem`` if the selected launcher failed to run.
    """
    probe: dict[str, object] = {}
    for binary in ("gh", "git", "codex"):
        path = shutil.which(binary)
        probe[f"{binary}_found"] = path is not None
        probe[f"{binary}_path"] = path or ""
        if binary == "codex" and path:
            try:
                codex_version.probe(path)
            except RuntimeError as exc:
                probe["codex_problem"] = str(exc)
    return probe


def _log_startup_context(tick_log: TickLog) -> None:
    """Write startup context as the first tick log entry.

    Records Python version, working directory, PATH, and tick PID so the
    tick log is self-describing — no need to cross-reference shell history
    to know what environment ran a given tick.

    Writes a raw enriched entry directly (same pattern as
    :func:`_log_startup_probe`) because ``TickLog.log`` only accepts the
    fixed set of fields and cannot carry ``python_version``, ``cwd``,
    ``path``, or ``pid``.

    Args:
        tick_log: The tick log handle (already opened).
    """
    enriched: dict[str, object] = {
        "ts": int(time.time()),
        "pr": None,
        "phase": "startup",
        "stage": "",
        "action": "startup_context",
        "reason": "",
        "engine": "",
        "python_version": platform.python_version(),
        "cwd": os.getcwd(),
        "path": os.environ.get("PATH", "").split(os.pathsep),
        "pid": os.getpid(),
    }
    try:
        with open(tick_log.path, "a") as fh:
            fh.write(json.dumps(enriched) + "\n")
    except OSError:
        pass


def _log_startup_probe(tick_log: TickLog, probe: dict[str, object]) -> None:
    """Write the startup probe results as a tick log entry.

    Args:
        tick_log: The tick log handle.
        probe: The dict returned by :func:`_startup_probe`.
    """
    # Write a raw enriched entry so we can include the path fields.
    entry: dict[str, object] = {
        "ts": int(time.time()),
        "pr": None,
        "phase": "startup",
        "stage": "",
        "action": "startup_probe",
        "reason": "",
        "engine": "",
    }
    entry.update(probe)
    try:
        with open(tick_log.path, "a") as fh:
            fh.write(json.dumps(entry) + "\n")
    except OSError:
        pass


# --- main() (Step 11) ---


def _parse_target(raw: str | None) -> tuple[str, int] | None:
    """Parse a positional target argument into ``(type, number)``.

    Args:
        raw: Target string like ``"pr:42"`` or ``"#42"``, or ``None``.

    Returns:
        A ``(type, number)`` tuple, or ``None`` for full scan.

    Raises:
        SystemExit: If the target format is invalid.
    """
    if raw is None or raw == "":
        return None

    if raw.startswith("pr:"):
        num_str = raw[3:]
        if not num_str.isdigit():
            print(f"Invalid target: {raw}", file=sys.stderr)
            raise SystemExit(1)
        return ("pr", int(num_str))
    elif raw.startswith("#"):
        num_str = raw[1:]
        if not num_str.isdigit():
            print(f"Invalid target: {raw}", file=sys.stderr)
            raise SystemExit(1)
        return ("issue", int(num_str))
    elif raw:
        print(f"Invalid target: {raw}", file=sys.stderr)
        raise SystemExit(1)

    return None


def _resolve_stage_targets(
    target: tuple[str, int] | None,
) -> StageTargets:
    """Resolve a CLI target into reviewer, implementer, and fixer scopes.

    Issue targets retain issue scope for implementation. When GitHub reports
    one open PR that closes the issue, review and fix stages instead target
    that PR. The response is validated strictly so an incomplete or ambiguous
    read cannot broaden targeted work.

    Args:
        target: Parsed CLI target, or ``None`` for an untargeted tick.

    Returns:
        A target for each pipeline stage.

    Raises:
        subprocess.CalledProcessError: If the GitHub read fails.
        ValueError: If the GitHub response is malformed or ambiguous.
    """
    targets = StageTargets(
        reviewer=target,
        implementer=target,
        fixer=target,
    )
    if target is None or target[0] != "issue":
        return targets

    issue_number = target[1]
    payload = gh_json(
        "issue", "view", str(issue_number),
        "--json", "closedByPullRequestsReferences",
    )
    if not isinstance(payload, dict):
        raise ValueError("issue closing PR response must be an object")
    references = payload.get("closedByPullRequestsReferences")
    if not isinstance(references, list):
        raise ValueError("issue closing PR references must be a list")

    open_prs: list[int] = []
    trusted_owner, trusted_name = TRUSTED_HEAD_REPO.split("/", 1)
    for reference in references:
        if not isinstance(reference, dict):
            raise ValueError("closing PR reference must be an object")
        number = reference.get("number")
        node_id = reference.get("id")
        url = reference.get("url")
        repository = reference.get("repository")
        if (
            not isinstance(number, int)
            or isinstance(number, bool)
            or number <= 0
            or not isinstance(node_id, str)
            or not node_id
            or not isinstance(url, str)
            or not url
            or not isinstance(repository, dict)
        ):
            raise ValueError("closing PR reference is malformed")

        owner = repository.get("owner")
        if (
            not pipeline.same_repository(repository.get("name"), trusted_name)
            or not isinstance(owner, dict)
            or not pipeline.same_repository(owner.get("login"), trusted_owner)
        ):
            raise ValueError("closing PR reference belongs to an untrusted repository")

        pr_payload = gh_json(
            "pr", "view", str(number),
            "--json", "state,number",
        )
        if not isinstance(pr_payload, dict):
            raise ValueError("closing PR state response must be an object")
        resolved_number = pr_payload.get("number")
        state = pr_payload.get("state")
        if (
            not isinstance(resolved_number, int)
            or isinstance(resolved_number, bool)
            or resolved_number <= 0
            or resolved_number != number
            or not isinstance(state, str)
            or state not in {"OPEN", "CLOSED", "MERGED"}
        ):
            raise ValueError("closing PR state response has invalid number or state")
        if state == "OPEN":
            open_prs.append(number)

    if len(open_prs) > 1:
        raise ValueError("issue has multiple open closing PRs")
    if open_prs:
        pr_target = ("pr", open_prs[0])
        targets["reviewer"] = pr_target
        targets["fixer"] = pr_target
    return targets


_ONLY_TOKEN = re.compile(r"(#|pr:)([0-9]+)")


def _parse_only_list(raw: str) -> tuple[tuple[str, int], ...]:
    """Parse a ``--only`` value into ordered, unique ``(type, number)`` pairs.

    Tokens use the positional target's grammar (``#N`` for an issue, ``pr:N``
    for a PR) with a positive ASCII number. Surrounding spaces are ignored.
    Order is the operator's priority statement, so a duplicate keeps its
    *first* position.

    Args:
        raw: The comma-separated list, for example ``"#598,pr:660"``.

    Returns:
        The listed items in first-occurrence order.

    Raises:
        SystemExit: If the list or any element is empty or malformed. The
            whole run is refused rather than narrowed: a dropped element would
            dispatch a different set than the operator asked for, and that
            reads exactly like success.
    """
    try:
        return tuple(dict.fromkeys(_only_items(raw)))
    except ValueError as exc:
        print(f"tick: {exc}", file=sys.stderr)
        raise SystemExit(1) from exc


def _only_items(raw: str) -> tuple[tuple[str, int], ...]:
    """Validate the entire list, retaining occurrences for enqueue receipts."""
    resolved: list[tuple[str, int]] = []
    for element in raw.split(","):
        token = element.strip()
        if not token:
            raise ValueError(f"invalid --only list {raw!r}: empty element")
        match = _ONLY_TOKEN.fullmatch(token)
        number = int(match.group(2)) if match else 0
        if match is None or number <= 0:
            raise ValueError(
                f"invalid --only element {token!r}: use '#N' or 'pr:N' with a positive number"
            )
        resolved.append(("issue" if match.group(1) == "#" else "pr", number))
    return tuple(resolved)


def _only_token(item: tuple[str, int]) -> str:
    """Render one ``--only`` item in the operator's own token grammar."""
    entity, number = item
    return f"#{number}" if entity == "issue" else f"pr:{number}"


def _only_text(items: Sequence[tuple[str, int]]) -> str:
    """Render ``--only`` items as the comma-separated text an operator types."""
    return ",".join(_only_token(item) for item in items)


class OnlyScope(NamedTuple):
    """One tick's resolved ``--only`` dispatch scope.

    Attributes:
        listed: The parsed list, in operator order.
        items: The items dispatch may launch and cadence observes, in list
            order. A listed issue is followed by its one open closing PR, so
            review and fix can finish work the list started.
        closing_prs: ``(issue, pr)`` pairs for each listed issue that
            expanded to an open closing PR. Cadence uses them to recognize an
            unlabelled issue that has handed off to its PR.
    """

    listed: tuple[tuple[str, int], ...]
    items: tuple[tuple[str, int], ...]
    closing_prs: tuple[tuple[int, int], ...] = ()


def _resolve_only_scope(only: tuple[tuple[str, int], ...]) -> OnlyScope:
    """Expand an ``--only`` list once for this tick's dispatch and cadence.

    Each entry goes through :func:`_resolve_stage_targets`, the strict
    zero-or-one closing-PR resolver the positional target uses; there is no
    second resolver. A listed issue keeps its implementation scope and gains
    its one open closing PR immediately after it. Duplicates keep their first
    position. The tick calls this once, after HARVEST, and reuses the result
    for all three dispatch stages and the cadence report; the next tick reads
    GitHub again so a closing PR opened in between joins the scope.

    Args:
        only: The parsed list, in operator order.

    Returns:
        The resolved scope.

    Raises:
        subprocess.CalledProcessError: If a GitHub read fails.
        ValueError: If a closing-PR response is malformed or ambiguous.
    """
    items: list[tuple[str, int]] = []
    closing_prs: list[tuple[int, int]] = []
    for entry in only:
        stages = _resolve_stage_targets(entry)
        for scoped in (stages["implementer"], stages["reviewer"], stages["fixer"]):
            if scoped is not None and scoped not in items:
                items.append(scoped)
        reviewer = stages["reviewer"]
        if entry[0] == "issue" and reviewer is not None and reviewer[0] == "pr":
            closing_prs.append((entry[1], reviewer[1]))
    return OnlyScope(listed=only, items=tuple(items), closing_prs=tuple(closing_prs))


def _only_counter_scope(only: Sequence[tuple[str, int]]) -> str:
    """Return the quiet-counter key for one ``--only`` list.

    The key names the listed *set*: reordering the same items keeps one quiet
    streak, while a different set starts its own. It never shares a file with
    the full-queue counter or a positional target's counter.
    """
    canonical = _only_text(sorted(set(only)))
    return "only-" + hashlib.sha256(canonical.encode()).hexdigest()[:16]


def main(
    target: str | None = None,
    *,
    only: str = "",
    impl_engine: str = "",
    model: str = "",
    fix_engine: str = "",
    fix_model: str = "",
    review_model: str = "",
    review_effort: str = "",
    permission_mode: str = "",
    loop: bool = False,
    effort: str = "",
    fix_effort: str = "",
) -> int:
    """Run one PR-pipeline tick: HARVEST → DISPATCH → Summary.

    Every engine-route argument is the explicit per-invocation flag. Empty
    (the default) means no flag was typed, so the operator's configured value
    applies (``impl_engine``, ``model``, ``fix_engine``, ``fix_model``,
    ``effort``, ``fix_effort``, ``review_model``, ``review_effort`` in ``[defaults]`` or
    ``[repos."owner/name"]``). A typed value outranks every config layer and
    is validated like one at startup.

    Args:
        target: Optional targeting argument (``"pr:N"``, ``"#N"``).
        only: Optional ordered dispatch list (``"#598,pr:660"``). It bounds
            new launches and skips Goal closure. HARVEST, stale reconciliation,
            and occupancy stay global. Empty means no list. Mutually exclusive with
            ``target``.
        impl_engine: Engine for implementation dispatch (Claude, DeepSeek or Codex).
        model: Implementer model. A resolved blank omits ``--model`` so the
            ``claude`` CLI resolves it (project settings outrank user settings
            there), and means ``deepseek-v4-pro[1m]`` for claude-ds (which has
            no operator default to inherit).
        fix_engine: Engine for fixer dispatch. A resolved blank is the
            implementer's engine.
        fix_model: Fixer model. A resolved blank inherits the implementer's
            model while the fixer runs on the implementer's engine.
        review_model: Model for the reviewer engine. A resolved blank reads
            the operator's codex config (see :func:`_reviewer_config_path`),
            falling back to the pinned default.
        review_effort: Reasoning effort for the reviewer engine, resolved the
            same way as ``review_model``.
        permission_mode: Engine ``--permission-mode`` for implementer and
            fixer engines: ``"auto"`` (classifier-gated) or ``"dontAsk"``.
            Empty (default) resolves the operator's configured value, which
            the packaged floor sets to ``"auto"``. A value passed here is the
            explicit per-invocation flag and outranks every config layer.
        loop: When True, run ticks in-process until interrupted or quiescent.
        effort: Implementer effort (``CLAUDE_CODE_EFFORT_LEVEL``). A resolved
            blank sets nothing on claude and means ``max`` on claude-ds.
        fix_effort: Fixer effort. An unset level inherits the implementer
            setting within the Claude family or within Codex.

    Returns:
        Process exit code: 0 = full tick completed, 1 = reconcile failed
        (dispatch gated), 2 = reconcile succeeded but authoritative in-flight
        label read failed (dispatch gated, retryable), 3 = startup probe
        failed (required binary missing or Codex unusable), 4 = unhandled exception or loop
        record startup failure, 5 = another tick already holds the mutex,
        6 = the target has no
        ``[repos."owner/name"]`` section (run setup; ``--loop`` logs a skip).
    """
    # Startup, reviewer verification and both writer stages must use the
    # same launcher and PATH-selected interpreter in every working directory.
    try:
        os.environ["PATH"] = codex_version.anchored_path()
    except RuntimeError as exc:
        print(f"tick: {exc}", file=sys.stderr)
        print(pipeline.derive_tick_state(status="FAILED").format_line(), file=sys.stderr)
        return 3

    # Resolve repo root. The main checkout, never the linked worktree the
    # operator happened to invoke from: cwd must agree with WT_ROOT or the
    # tick reads an empty marker space.
    try:
        os.chdir(repo_root())
    except (subprocess.CalledProcessError, ValueError):
        print("tick: not in a git repository", file=sys.stderr)
        tick_state = pipeline.derive_tick_state(status="FAILED")
        print(tick_state.format_line(), file=sys.stderr)
        sys.stderr.flush()
        return 1

    try:
        parsed_target = _parse_target(target)
        parsed_only = _parse_only_list(only) if only else None
        if parsed_only is not None and parsed_target is not None:
            print(
                "tick: --only and a positional target are mutually exclusive",
                file=sys.stderr,
            )
            raise SystemExit(1)
    except SystemExit:
        tick_state = pipeline.derive_tick_state(status="FAILED")
        tick_log = None
        try:
            os.makedirs(TICK_LOG_DIR, exist_ok=True)
            tick_log = TickLog.open(TICK_LOG_DIR)
        except (OSError, FileExistsError):
            pass
        _log_tick_summary(tick_log, reconcile_ok=False, tick_state=tick_state)
        print(tick_state.format_line(), file=sys.stderr)
        sys.stderr.flush()
        return 1

    tick_lock = TickLock(TICK_LOCK_PATH)
    if not tick_lock.acquire():
        _log_lock_held()
        cadence = pipeline.compute_next_wake(
            in_flight_count=None,
            has_actionable_queue=None,
            at_capacity=None,
            **_lock_held_cadence(),
        )
        print(cadence.format_line(), file=sys.stderr)
        sys.stderr.flush()
        return LOCK_HELD_EXIT_CODE

    global _checked_git
    try:
        if loop:
            return _run_loop_locked(
                parsed_target, impl_engine, model,
                review_model, review_effort, permission_mode,
                fix_engine=fix_engine, fix_model=fix_model, only=parsed_only,
                effort=effort, fix_effort=fix_effort,
            )
        return _run_single_tick_locked(
            parsed_target, impl_engine, model, review_model, review_effort,
            permission_mode, fix_engine=fix_engine, fix_model=fix_model,
            only=parsed_only, effort=effort, fix_effort=fix_effort,
        ).exit_code
    finally:
        _checked_git = None
        tick_lock.release()


def _lock_held_cadence() -> pipeline.CadenceSettings:
    """Return the cadence for an invocation the tick mutex turned away.

    No tick runs here, so no startup gate validated a configuration. The
    retry is still paced from the operator's cadence when the configuration
    resolves cleanly; otherwise the shipped cadence applies, and the next
    tick that takes the lock refuses the configuration and names the key.

    Returns:
        Cadence keyword arguments for :func:`pipeline.compute_next_wake`.
    """
    try:
        config = pipeline.resolve_config(resolve_target().repo)
    except (ValueError, OSError, subprocess.SubprocessError):
        return {}
    return {} if config.errors else config.cadence()


def _log_lock_held() -> None:
    """Emit audit signals when a concurrent tick is already running."""
    msg = "tick: another tick is already running; lock held"
    print(msg, file=sys.stderr)
    try:
        os.makedirs(TICK_LOG_DIR, exist_ok=True)
        tick_log = TickLog.open(TICK_LOG_DIR)
    except (OSError, FileExistsError):
        return
    tick_log.log(
        pr=None, phase="startup", stage="", action="lock_held", reason=msg,
    )
    sys.stderr.flush()


def _log_requested_scope(
    tick_log: TickLog | None,
    parsed_target: tuple[str, int] | None,
    only: Sequence[tuple[str, int]] | None,
) -> None:
    """Log the scope this tick was invoked with, for the status banner.

    This is the request, not its resolution: ``target_scope_resolved`` or
    ``only_scope_resolved``/``only_scope_unreadable`` later in the same log
    supersede it. A tick that fails before resolving still names its list or
    target, and only this record names the full queue.
    """
    if tick_log is None:
        return
    if only is not None:
        details: dict[str, object] = {
            "mode": "only", "only": [_only_token(item) for item in only],
        }
        reason = f"--only {_only_text(only)}"
    elif parsed_target is not None:
        details = {"mode": "target", "target": _only_token(parsed_target)}
        reason = f"target {_only_token(parsed_target)}"
    else:
        details = {"mode": "full"}
        reason = "full queue"
    tick_log.log(
        pr=None, phase="startup", stage="", action="tick_scope_requested",
        reason=reason, details=details,
    )


def _run_single_tick_locked(
    parsed_target: tuple[str, int] | None,
    impl_engine: str,
    model: str,
    review_model: str = "",
    review_effort: str = "",
    permission_mode: str = "",
    *,
    fix_engine: str = "",
    fix_model: str = "",
    effort: str = "",
    fix_effort: str = "",
    invocation: InvocationSettings | None = None,
    count_quiescent_heartbeat: bool = True,
    unattended: bool = False,
    quiescent_stop_after: int | None = None,
    only: tuple[tuple[str, int], ...] | None = None,
    only_loop: _OnlyLoop | None = None,
    start_mission_control: bool = False,
) -> TickOutcome:
    """Run one tick while the caller owns the tick mutex.

    Resolve live policy on each tick. The first tick selects the model
    and effort for each role for the lifetime of this invocation.

    Args:
        invocation: Native loop choices, or None for a fresh one-shot.
        parsed_target: Parsed target tuple, or ``None`` for a full scan.
        impl_engine: ``--impl-engine`` flag.
        model: ``--model`` flag.
        review_model: ``--review-model`` flag.
        review_effort: ``--review-effort`` flag.
        permission_mode: ``--permission-mode`` flag for implementer and
            fixer engines (``"auto"`` or ``"dontAsk"``).
        fix_engine: ``--fix-engine`` flag.
        fix_model: ``--fix-model`` flag.
        effort: ``--effort`` flag.
        fix_effort: ``--fix-effort`` flag.
        count_quiescent_heartbeat: Forwarded to :func:`_run_tick_body`; only
            the in-process loop passes ``False``, for a nudge-initiated tick.
        unattended: True under the in-process loop, where nobody can answer a
            setup prompt; an unconfigured target is logged as skipped.
        quiescent_stop_after: Optional test override, applied to the same
            cadence decision the tick reports and the native loop consumes.
        only_loop: Native controller that checks requests before a final stop.
        only: Parsed ``--only`` list, or ``None``. Forwarded to the tick body,
            which expands it once per tick after HARVEST.
        start_mission_control: True for the first tick of the in-process loop.
            The page starts after every startup check has passed.

    Returns:
        Exit status and the cadence reported by the completed tick, if any.
    """
    global TRUSTED_HEAD_REPO, TARGET_REMOTE, TRUSTED_REVIEW_AUTHOR

    # Open tick log early (non-fatal) so startup diagnostics are captured.
    tick_log = None
    try:
        os.makedirs(TICK_LOG_DIR, exist_ok=True)
        tick_log = TickLog.open(TICK_LOG_DIR)
    except (OSError, FileExistsError):
        pass

    # Startup diagnostics: context and binary probe.
    # These run before any HARVEST/DISPATCH work so a tick that fails at the
    # OS level (E2BIG, broken PATH, missing binary) leaves an audit trail.
    if tick_log is not None:
        try:
            _log_startup_context(tick_log)
        except Exception:  # noqa: BLE001
            pass
    # Record what this tick was asked to do before any step that can fail, so
    # the status banner never reads an early failure as a full-queue tick.
    # The startup context stays the log's first entry.
    _log_requested_scope(tick_log, parsed_target, only)

    probe = _startup_probe()
    if tick_log is not None:
        try:
            _log_startup_probe(tick_log, probe)
        except Exception:  # noqa: BLE001
            pass

    # Fail fast on a configuration value that has no conservative reading —
    # base_ref, permission_mode, [operator] login, verify_tools, max_in_flight, [scan] repos,
    # the engine routes, and every deadline, stall limit, round limit, cooldown
    # and cadence value. Each of those names a branch, grants a permission,
    # decides whose work is trusted, picks an engine, or bounds paid engine time,
    # so a malformed one cannot be coerced into something the operator did not
    # write: the resolver reports it and the tick refuses here, naming the key,
    # before HARVEST. A malformed verify_tools in particular must never be read
    # as an empty one, which would dispatch with no verification and still award
    # ai:ready-for-human.
    TRUSTED_HEAD_REPO = TARGET_REMOTE = ""
    try:
        resolved_target = resolve_target()
    except (ValueError, OSError) as exc:
        msg = f"tick: target resolution failed: {exc}"
        print(msg, file=sys.stderr)
        if tick_log is not None:
            tick_log.log(pr=None, phase="startup", stage="",
                         action="startup_target_invalid", reason=msg)
        tick_state = pipeline.derive_tick_state(status="FAILED")
        _log_tick_summary(tick_log, reconcile_ok=False, tick_state=tick_state)
        print(tick_state.format_line(), file=sys.stderr)
        return TickOutcome(3)
    TRUSTED_HEAD_REPO = resolved_target.repo
    TARGET_REMOTE = resolved_target.remote
    typed_flags = {
        "permission_mode": permission_mode,
        "impl_engine": impl_engine,
        "model": model,
        "fix_engine": fix_engine,
        "fix_model": fix_model,
        "effort": effort,
        "fix_effort": fix_effort,
        "review_model": review_model,
        "review_effort": review_effort,
    }
    config = pipeline.resolve_config(
        TRUSTED_HEAD_REPO,
        cli_overrides={key: value for key, value in typed_flags.items() if value},
    )
    for warning in config.warnings:
        print(f"tick: config: {warning}", file=sys.stderr)
        if tick_log is not None:
            tick_log.log(
                pr=None, phase="startup", stage="",
                action="startup_config_warning",
                reason=warning,
            )
    config_errors = list(config.errors)
    if not config_errors:
        invocation = invocation or InvocationSettings()
        try:
            config = invocation.apply(TRUSTED_HEAD_REPO, config)
        except ValueError as exc:
            config_errors.append(str(exc))
        else:
            if tick_log is not None:
                tick_log.roles = invocation.roles
                tick_log.log(
                    pr=None, phase="startup", stage="", action="role_settings",
                    reason="Model and effort selected for this invocation",
                    details={"routes": role_preview(invocation.roles)},
                )
    if config.scan_repos is not None and not any(
        pipeline.same_repository(TRUSTED_HEAD_REPO, repo) for repo in config.scan_repos
    ):
        config_errors.append(f"target {TRUSTED_HEAD_REPO} is outside [scan] repos")
    if config_errors:
        msg = "tick: invalid configuration: " + "; ".join(config_errors)
        print(msg, file=sys.stderr)
        if tick_log is not None:
            tick_log.log(
                pr=None, phase="startup", stage="",
                action="startup_config_invalid",
                reason=msg,
            )
        tick_state = pipeline.derive_tick_state(status="FAILED")
        _log_tick_summary(tick_log, reconcile_ok=False, tick_state=tick_state)
        print(tick_state.format_line(), file=sys.stderr)
        sys.stderr.flush()
        return TickOutcome(3)
    # Apply this tick's validated policy alongside the invocation's choices.
    permission_mode = config.permission_mode

    # The identity this tick reviews under is the one just resolved and
    # validated, not the one this module resolved when it was imported. A
    # `--loop` process lives across config edits, and validating the file's
    # current login while admitting candidates against a stale one is the
    # worst of both: an operator who corrects or removes their login sees the
    # tick accept the change and keep authorizing under the old identity.
    trusted_author = config.login

    if not trusted_author:
        msg = (
            "tick: [operator] login not configured — run /pr-pipeline:setup, "
            f"set it in {pipeline.operator_config_path()}, or export "
            "PIPELINE_TRUSTED_AUTHOR"
        )
        print(msg, file=sys.stderr)
        if tick_log is not None:
            tick_log.log(
                pr=None, phase="startup", stage="",
                action="startup_target_unconfigured",
                reason=msg,
            )
        tick_state = pipeline.derive_tick_state(status="FAILED")
        _log_tick_summary(tick_log, reconcile_ok=False, tick_state=tick_state)
        print(tick_state.format_line(), file=sys.stderr)
        sys.stderr.flush()
        return TickOutcome(3)

    # A target with no section of its own was never set up: nobody proposed its
    # verification grants or probed its engine route, and [defaults] answering
    # every key does not say otherwise. Checked before the label vocabulary,
    # because setup is also what provisions that. Nothing here reads input — an
    # interactive tick hands the prompt to the operator's session through the
    # exit code, and an unattended loop has nobody to ask.
    if not config.repo_configured:
        section = f'[repos."{TRUSTED_HEAD_REPO}"]'
        if unattended:
            msg = (
                f"tick: skipped {TRUSTED_HEAD_REPO}: no {section} section in "
                f"{pipeline.operator_config_path()}; an unattended loop cannot "
                "run setup — run /pr-pipeline:setup, then restart the loop"
            )
        else:
            msg = (
                f"tick: {TRUSTED_HEAD_REPO} is not set up: no {section} section "
                f"in {pipeline.operator_config_path()}. Run /pr-pipeline:setup "
                "for this repository, then rerun the tick"
            )
        print(msg, file=sys.stderr)
        if tick_log is not None:
            tick_log.log(
                pr=None, phase="startup", stage="",
                action="startup_repo_unconfigured", reason=msg,
            )
        tick_state = pipeline.derive_tick_state(status="FAILED")
        _log_tick_summary(tick_log, reconcile_ok=False, tick_state=tick_state)
        print(tick_state.format_line(), file=sys.stderr)
        sys.stderr.flush()
        return TickOutcome(UNCONFIGURED_TARGET_EXIT_CODE)

    # Reviewer dispatch separately enforces its minimum version.
    missing = [name for name in ("gh", "git", "codex")
               if not probe.get(f"{name}_found")]
    msg = ""
    if missing:
        msg = f"tick: required binaries not found on PATH: {', '.join(missing)}"
    elif "codex_problem" in probe:
        msg = f"tick: {probe['codex_problem']}"
    if msg:
        print(msg, file=sys.stderr)
        if tick_log is not None:
            tick_log.log(
                pr=None, phase="startup", stage="",
                action="startup_probe_failed",
                reason=msg,
            )
        tick_state = pipeline.derive_tick_state(status="FAILED")
        _log_tick_summary(tick_log, reconcile_ok=False, tick_state=tick_state)
        print(tick_state.format_line(), file=sys.stderr)
        sys.stderr.flush()
        return TickOutcome(3)

    global _checked_git
    transport = _GitTransport(resolved_target, config.git_transport)
    if transport != _checked_git:
        try:
            transport.check()
        except (OSError, ValueError, subprocess.SubprocessError) as exc:
            # Neither transport stderr nor configured URLs are safe to publish.
            auth = "gh auth status" if config.git_transport == "https" else "SSH key access"
            hint = (str(exc) if isinstance(exc, _GitTransportConflict)
                    else f"Check the remote URLs, {auth} and remote HEAD.")
            msg = (f"tick: {config.git_transport.upper()} Git access check failed for "
                   f"{TRUSTED_HEAD_REPO}. {hint}")
            print(msg, file=sys.stderr)
            if tick_log is not None:
                tick_log.log(pr=None, phase="startup", stage="",
                             action="startup_probe_failed", reason=msg)
            tick_state = pipeline.derive_tick_state(status="FAILED")
            _log_tick_summary(tick_log, reconcile_ok=False, tick_state=tick_state)
            print(tick_state.format_line(), file=sys.stderr)
            return TickOutcome(3)
        _checked_git = transport

    # Harvest can relabel too. Verify before either phase, on every loop tick,
    # without creating or modifying any repository labels here.
    try:
        labels.verify(TRUSTED_HEAD_REPO)
    except (ValueError, OSError, subprocess.SubprocessError) as exc:
        msg = f"tick: label vocabulary check failed for {TRUSTED_HEAD_REPO}: {exc}"
        print(msg, file=sys.stderr)
        if tick_log is not None:
            tick_log.log(pr=None, phase="startup", stage="",
                         action="startup_labels_invalid", reason=msg)
        tick_state = pipeline.derive_tick_state(status="FAILED")
        _log_tick_summary(tick_log, reconcile_ok=False, tick_state=tick_state)
        print(tick_state.format_line(), file=sys.stderr)
        sys.stderr.flush()
        return TickOutcome(3)

    _report_unprobed_route(config, tick_log)

    if start_mission_control and config.mission_control:
        _start_mission_control(tick_log)

    TRUSTED_REVIEW_AUTHOR = trusted_author
    try:
        return _run_tick_body(
            tick_log, parsed_target, config.impl_engine, config.model,
            config.review_model, config.review_effort, permission_mode,
            trusted_author=trusted_author,
            count_quiescent_heartbeat=count_quiescent_heartbeat,
            config=config,
            quiescent_stop_after=quiescent_stop_after,
            only=only, only_loop=only_loop,
        )
    except Exception:
        exc_value = sys.exc_info()[1]
        tb_str = "".join(traceback.format_exc())
        if tick_log is not None:
            # Write a raw enriched crash entry so we can include traceback.
            crash_entry: dict[str, object] = {
                "ts": int(time.time()),
                "pr": None,
                "phase": "startup",
                "stage": "",
                "action": "tick_crash",
                "reason": "",
                "engine": "",
                "error_type": type(exc_value).__name__,
                "error_message": str(exc_value),
                "traceback": tb_str,
            }
            try:
                with open(tick_log.path, "a") as fh:
                    fh.write(json.dumps(crash_entry) + "\n")
            except OSError:
                pass
        print(f"Tick crashed: {type(exc_value).__name__}: {exc_value}", file=sys.stderr)
        tick_state = pipeline.derive_tick_state(status="FAILED")
        try:
            _log_tick_summary(tick_log, reconcile_ok=False, tick_state=tick_state)
        except Exception:  # noqa: BLE001
            pass
        print(tick_state.format_line(), file=sys.stderr)
        sys.stderr.flush()
        return TickOutcome(TICK_CRASH_EXIT_CODE)


def _start_mission_control(tick_log: TickLog | None) -> None:
    """Start or reuse the local status page and report its address.

    Advisory: the loop runs the same with or without the page, so every
    failure is reported and none changes the tick. The monitor detaches itself
    and decides when to exit; the tick keeps no handle on it.
    """
    script = Path(__file__).resolve().parents[2] / "status" / "monitor.py"
    url, reason = "", ""
    try:
        started = subprocess.run(
            [sys.executable, "-B", str(script), "--background"],
            stdin=subprocess.DEVNULL, capture_output=True, text=True,
            check=False, timeout=MISSION_CONTROL_TIMEOUT_SECONDS,
        )
        if started.returncode == 0:
            url = started.stdout.strip()
        else:
            lines = started.stderr.strip().splitlines()
            reason = lines[-1] if lines else f"exit status {started.returncode}"
    except subprocess.TimeoutExpired:
        reason = f"no address after {MISSION_CONTROL_TIMEOUT_SECONDS} seconds"
    except (OSError, ValueError) as exc:
        reason = type(exc).__name__
    message = f"Mission Control: {url}" if url else f"Mission Control did not start: {reason}"
    print(f"tick: {message}", file=sys.stderr, flush=True)
    if tick_log is not None:
        tick_log.log(
            pr=None, phase="startup", stage="",
            action="mission_control_ready" if url else "mission_control_failed",
            reason=reason, details={"url": url} if url else None,
        )


def _report_unprobed_route(
    config: pipeline.ResolvedConfig, tick_log: TickLog | None,
) -> None:
    """Compare each writer against its recorded engine and model at startup."""
    differences = []
    for stage, engine, model, recorded in (
        ("implementer", config.impl_engine, config.model, config.probed_route),
        ("fixer", config.fix_engine, config.fix_model, config.probed_fix_route),
    ):
        effective = (engine, pipeline.effective_engine_model(engine, model))
        route = f"{stage} route {_route_text(*effective)}"
        if recorded is None:
            if engine == "codex":
                differences.append(f"{route} has no recorded setup probe")
            continue
        probed = (recorded[0], pipeline.effective_engine_model(*recorded))
        if effective != probed:
            differences.append(
                f"{route} differs from the route /pr-pipeline:setup probed for "
                f"{TRUSTED_HEAD_REPO} ({_route_text(*probed)})"
            )
    if not differences:
        return
    msg = "tick: " + "; ".join(differences) + " — rerun setup to probe the selected routes"
    print(msg, file=sys.stderr)
    if tick_log is not None:
        tick_log.log(
            pr=None, phase="startup", stage="",
            action="startup_route_unprobed", reason=msg,
        )


def _route_text(engine: str, model: str) -> str:
    """Render an engine route for an operator message."""
    return f"{engine} with model {model or '(engine default)'}"


def _nearest_actionable_engine_deadline() -> float | None:
    """Return the nearest deadline that still requires cadence action.

    Scans structurally valid dispatch markers under ``WT_ROOT`` and returns
    ``min(deadline)`` across engines whose identity-authoritative
    classification is ``live`` or ``launching``. An implementer still under the
    controller's final check occupies a slot but has no engine to supervise.

    A marker contributes only while its deadline still requires action. A
    reused PID and both shapes of ``hung`` contribute no deadline because
    their deadline is a *fixed past timestamp*: pacing to it would clamp the
    cadence to the overdue floor for as long as the marker survives.

    * The tick escalated it to a human and stopped acting on it.
    * Termination failed, so ``_reconcile_one`` downgraded ``kill_escalate``
      to ``leave`` and will retry the kill next pass. Excluding this one still
      costs nothing: ``terminate_process_group`` returns ``False`` only when
      the signal could not be delivered at all (``EPERM``, which a sooner
      retry reproduces exactly) or when ``SIGKILL`` is already pending on a
      process wedged in uninterruptible sleep. Neither resolves faster by
      waking sooner, and once the group does die
      :func:`_engine_looks_finished` nudges the loop within
      ``WAKE_WATCH_POLL_SECONDS``.

    Every cadence surface must share this scan. The in-process loop and the
    one-shot ``tick-cadence:`` line are two executable paths to the same
    contract, and a second, weaker deadline scan is how they drift apart.

    Returns:
        The nearest deadline in epoch seconds, or ``None`` when no marker still
        requires deadline action or the scan fails.
    """
    nearest: float | None = None
    try:
        for entry in os.listdir(WT_ROOT):
            full = os.path.join(WT_ROOT, entry)
            if not os.path.isdir(full):
                continue
            if not (entry.startswith("pr-") or entry.startswith("issue-")):
                continue
            marker_path = os.path.join(full, "dispatch.json")
            if not os.path.isfile(marker_path):
                continue
            try:
                marker = publication.read(Path(marker_path))
            except OSError:
                continue
            if not isinstance(marker, dict):
                continue
            pr_number = marker.get("pr_number")
            if (
                not isinstance(pr_number, int)
                or isinstance(pr_number, bool)
                or not pipeline.valid_marker(marker, expected_pr=pr_number)
            ):
                continue
            deadline = marker.get("deadline")
            if isinstance(deadline, bool) or not isinstance(deadline, (int, float)):
                continue
            try:
                classify_state, _identity, _pid_alive = _classify_marker(
                    full, marker, result_file=None,
                )
            except _UnreadableCompletion:
                continue
            if classify_state not in ("live", "launching"):
                continue
            if classify_state == "launching" and entry == f"issue-{pr_number}":
                # Use HARVEST's strict reader and require the same snapshot.
                # A changed or unreadable binding cannot rule out a launch.
                try:
                    lease = _unstarted_issue_lease(pr_number, full)
                except OSError:
                    lease = None
                canonical = pipeline.review_reports.canonical
                if lease is not None and canonical(lease) == canonical(marker):
                    continue
            if nearest is None or deadline < nearest:
                nearest = float(deadline)
    except OSError:
        return None
    return nearest


def _compute_nearest_deadline_s() -> float | None:
    """Return seconds until the nearest actionable in-flight deadline.

    Returns:
        Seconds remaining, negative when the deadline just passed mid-scan, or
        ``None`` when no marker still requires deadline action.
    """
    nearest = _nearest_actionable_engine_deadline()
    return None if nearest is None else nearest - time.time()


def _quiescent_counter_path(target: tuple[str, int] | str | None) -> str:
    """Return the queue counter, a target's counter, or an ``--only`` counter.

    ``None`` is the full queue, a tuple is a positional target, and a string
    is the key :func:`_only_counter_scope` derives for a listed set.
    """
    if target is None:
        return _QUIESCENT_COUNTER_FILE
    if isinstance(target, str):
        return os.path.join(os.path.dirname(_QUIESCENT_COUNTER_FILE), f"{target}.txt")
    entity, number = target
    return os.path.join(
        os.path.dirname(_QUIESCENT_COUNTER_FILE), f"{entity}-{number}.txt",
    )


def _read_quiescent_counter(target: tuple[str, int] | str | None = None) -> int:
    """Read the consecutive quiescent ticks counter from disk.

    Returns 0 when the counter file does not exist or is unparseable.
    """
    try:
        with open(_quiescent_counter_path(target)) as fh:
            return max(0, int(fh.read().strip()))
    except (OSError, ValueError):
        return 0


def _write_quiescent_counter(
    value: int, target: tuple[str, int] | str | None = None,
) -> None:
    """Atomically write the consecutive quiescent ticks counter to disk."""
    path = _quiescent_counter_path(target)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    pipeline.atomic_write(path, str(value))


def _advance_quiescent_counter(
    *, is_quiescent: bool, count_heartbeat: bool,
    target: tuple[str, int] | str | None = None,
) -> int:
    """Update the persisted quiescent streak and return prior heartbeats.

    The counter counts qualifying quiet observations, including the first
    tick of an invocation and every one-shot tick. Later native-loop ticks
    count only after a full scheduled wait. Nudge-initiated ticks hold the
    streak steady so that nudges cannot accelerate the stop. The counter does
    not prove elapsed time, and both modes reuse the scope's retained streak.

    Args:
        target: Parsed CLI target, an ``--only`` counter key, or ``None`` for
            the queue. Only this scope is read and reset.
        is_quiescent: Whether this tick observed a quiescent pipeline. A
            non-quiescent tick resets the streak whatever woke it.
        count_heartbeat: True for the invocation's first tick, one-shot ticks,
            or a native-loop tick after a full scheduled wait.

    Returns:
        The number of qualifying quiet observations before this tick. Pass
        ``count_heartbeat`` with it to :func:`pipeline.compute_next_wake` so a
        nudge does not invent a counted observation when the streak is zero.
    """
    counter = _read_quiescent_counter(target)
    prior = counter if is_quiescent else 0
    if not is_quiescent:
        counter = 0
    elif count_heartbeat:
        counter += 1
    _write_quiescent_counter(counter, target)
    return prior


def _compute_post_dispatch_state(
    target: tuple[str, int] | None = None,
    *,
    target_state: pipeline.TargetCadenceState | None = None,
    only_state: pipeline.TargetCadenceState | None = None,
) -> tuple[int | None, bool | None, tuple[str, ...]]:
    """Compute in-flight count and queue state after dispatch.

    The in-flight count is the engine-occupied local worktree markers — the
    same contract as ``can_dispatch_now()``, so the emitted tick-state line
    and the admission decision can never disagree about what is in flight.
    If the marker scan fails, in-flight is unknown (``None``).

    Args:
        target: The tick's parsed CLI target, or ``None`` for a full scan.
            When set, the queue probe is restricted to that target's scope so
            the emitted tick-state line describes the same work the tick was
            allowed to dispatch.
        target_state: Reuse the tick's target observation for both the queue
            and terminal decision. Direct callers can omit it.
        only_state: The tick's ``--only`` observation. When set, its tri-state
            ``actionable`` is the queue value; occupancy stays global, so a
            list run cannot report quiet while this machine owns an engine.

    Returns:
        ``(supervisable_in_flight, has_actionable_queue, held_items)`` —
        ``None`` for a value that could not be determined.
    """
    try:
        marker_states = _scan_marker_identities()
        occupied = pipeline.in_flight_refs(_admission_states(marker_states))
        in_flight_count, held_items = _supervisable_occupancy(
            occupied, read_authoritative_human_holds(occupied),
            frozenset(_pipeline_actionable(marker_states)),
        )
    except (RuntimeError, ValueError, subprocess.CalledProcessError):
        in_flight_count = None
        held_items = ()

    if only_state is not None:
        return in_flight_count, only_state.actionable, held_items

    if target is not None:
        state = target_state or _observe_target_state(target)
        return in_flight_count, state.actionable, held_items

    has_queue: bool | None = False
    any_failed = False
    for entity, label in _DISPATCH_ELIGIBLE_QUEUES:
        try:
            if _queue_page_has_dispatchable(entity, label):
                has_queue = True
                break
        except (subprocess.CalledProcessError, ValueError):
            any_failed = True
            continue

    if any_failed and not has_queue:
        has_queue = None

    return in_flight_count, has_queue, held_items


def _loop_record_path(wt_root: str | None = None) -> str:
    return os.path.join(WT_ROOT if wt_root is None else wt_root, ".tick-state", "loop.json")


def _valid_loop_record(record: object) -> bool:
    """Validate version 1 before any PID reaches the process APIs."""
    if not isinstance(record, dict):
        return False
    if type(record.get("schema_version")) is not int or record["schema_version"] != 1:
        return False
    pid = record.get("pid")
    if type(pid) is not int or not 0 < pid <= 2**31 - 1:
        return False
    for key in ("process_start_time", "recorded_at"):
        value = record.get(key)
        if type(value) not in (int, float) or not 0 < value < math.inf:
            return False
    if any(not isinstance(record.get(key), str) or not record[key].strip()
           for key in ("host", "invocation_id")):
        return False
    scope = record.get("scope")
    if not isinstance(scope, dict):
        return False
    mode, targets = scope.get("mode"), scope.get("targets")
    if mode not in ("full", "target", "only") or not isinstance(targets, list):
        return False
    if any(not isinstance(item, str) or not re.fullmatch(r"(?:#|pr:)[1-9][0-9]*", item)
           for item in targets):
        return False
    return (mode == "full" and not targets
            or mode == "target" and len(targets) == 1
            or mode == "only" and bool(targets) and len(set(targets)) == len(targets))


def classify_loop_process(wt_root: str | None = None) -> dict[str, object]:
    """Return a versioned, read-only observation of the recorded local loop.

    Missing evidence is unavailable, never proof of death. This takes no tick
    lock and never repairs records. The signal-zero existence probe delivers
    no signal. See ``skills/status/LOOP-STATUS.md`` for the JSON contract.
    """
    path = _loop_record_path(wt_root)
    health = {"record": "missing", "process": "not_checked"}
    result: dict[str, object] = {
        "schema_version": 1, "observed_at": time.time(), "state": "unavailable",
        "record_present": None, "source_health": health,
        "reason": "record_missing", "record": None,
    }
    try:
        Path(path).stat()
        result["record_present"] = True
    except FileNotFoundError:
        result["record_present"] = False
    except OSError:
        pass
    try:
        with open(path, encoding="utf-8") as handle:
            record = decode_artifact(handle.read())
        # Extension fields must also be serializable in the response.
        json.dumps(record, allow_nan=False)
    except FileNotFoundError:
        result["record_present"] = entry_present(path)
        if result["record_present"] is not False:
            result["reason"] = "record_unreadable"
            health["record"] = "unreadable"
        return result
    except (ValueError, RecursionError):
        result.update(record_present=True, reason="record_malformed")
        health["record"] = "malformed"
        return result
    except OSError:
        result["reason"] = "record_unreadable"
        health["record"] = "unreadable"
        return result
    result["record_present"] = True
    if not _valid_loop_record(record):
        result["reason"] = "record_malformed"
        health["record"] = "malformed"
        return result
    health["record"] = "readable"
    result["record"] = record
    result["state"] = "unknown"
    if record["host"] != platform.node():
        result["reason"] = "host_mismatch"
        health["process"] = "foreign_host"
        return result
    # Read the state before the identity. A PID cannot be reused while its
    # process (or zombie) exists, so a later matching start time shows that
    # this state belongs to the recorded process.
    proc_state = process_control.get_process_state(record["pid"])
    start_time = process_control.get_process_start_time(record["pid"])
    if start_time is not None and start_time != record["process_start_time"]:
        result.update(state="not_running", reason="identity_mismatch")
        health["process"] = "mismatch"
        return result
    if start_time is not None and proc_state is not None:
        if process_control.process_state_is_exited(proc_state):
            # Killed but unreaped: the PID and start time survive the exit.
            result.update(state="not_running", reason="process_zombie")
            health["process"] = "zombie"
        else:
            result.update(state="running", reason="identity_verified")
            health["process"] = "verified"
        return result
    try:
        alive = process_control.pid_is_alive(record["pid"])
    except OSError:
        alive = True  # A failed existence probe is not proof of death.
    if not alive:
        result.update(state="not_running", reason="process_dead")
        health["process"] = "dead"
    else:
        result["reason"] = ("identity_unreadable" if start_time is None
                            else "process_state_unreadable")
        health["process"] = "unreadable"
    return result


def _publish_loop_record(
    parsed_target: tuple[str, int] | None,
    only: tuple[tuple[str, int], ...] | None,
) -> dict[str, object]:
    """Publish only while TickLock and the loop's stop handlers are held."""
    pid = os.getpid()
    start_time = process_control.get_process_start_time(pid)
    if start_time is None:
        raise RuntimeError("cannot read loop process identity")
    scope = {"mode": "full", "targets": []}
    if parsed_target is not None:
        scope = {"mode": "target", "targets": [_only_token(parsed_target)]}
    elif only is not None:
        scope = {"mode": "only", "targets": [_only_token(item) for item in only]}
    record = {
        "schema_version": 1, "invocation_id": str(uuid.uuid4()), "pid": pid,
        "process_start_time": start_time, "recorded_at": time.time(),
        "host": platform.node(), "scope": scope,
    }
    path = _loop_record_path()
    os.makedirs(os.path.dirname(path), exist_ok=True)
    pipeline.atomic_write(path, json.dumps(record) + "\n")
    return record


def _remove_loop_record(record: dict[str, object]) -> None:
    """Remove this invocation's unchanged record before TickLock release."""
    path = _loop_record_path()
    try:
        with open(path, encoding="utf-8") as handle:
            current = json.load(handle)
        if current == record:
            os.unlink(path)
    except FileNotFoundError:
        pass
    except (OSError, ValueError, UnicodeError) as exc:
        print(f"tick: loop record cleanup unavailable: {exc}", file=sys.stderr)


def _cmd_loop_status(argv: list[str]) -> int:
    """Print one JSON observation without entering tick startup or locking."""
    if argv and (len(argv) != 2 or argv[0] != "--wt-root"):
        print("usage: tick.py loop-status [--wt-root PATH]", file=sys.stderr)
        return 2
    print(json.dumps(classify_loop_process(argv[1] if argv else None)))
    return 0


_ENQUEUE_TIMEOUT = 30


def _enqueue_prefix(record: dict) -> str:
    # Never use untrusted record text as a path or glob pattern.
    return f"enqueue-{uuid.UUID(record['invocation_id']).hex}-"


def _cmd_enqueue(argv: list[str]) -> int:
    """Submit one list to a verified local loop without entering tick startup."""
    if len(argv) != 1:
        print("usage: pr-pipeline enqueue '#N,pr:M'", file=sys.stderr)
        return 1
    try:
        requested = _only_items(argv[0])
    except ValueError as exc:
        print(f"enqueue: {exc}", file=sys.stderr)
        return 1
    try:
        repo_root()  # Reject the non-repository fallback used by read-only tools.
    except (OSError, ValueError, subprocess.CalledProcessError):
        print("enqueue: run from the target Git repository", file=sys.stderr)
        return 1
    status = classify_loop_process()
    if status["state"] != "running":
        print(f"enqueue: no live local tick --loop --only verified ({status['reason']})",
              file=sys.stderr)
        return 1
    record = cast(dict, status["record"])
    mode = record["scope"]["mode"]
    if mode != "only":
        description = "full queue" if mode == "full" else "positional target"
        print(f"enqueue: running loop uses a {description}. Requires tick --loop --only.",
              file=sys.stderr)
        return 1

    # Each caller owns its directory, including the reply. A controller
    # stopping just after publication cannot remove a caller's receipt.
    try:
        prefix = f"{_enqueue_prefix(record)}{time.monotonic_ns():020d}-"
        state = Path(_loop_record_path()).parent
        with tempfile.TemporaryDirectory(dir=state, prefix=prefix) as directory:
            path = Path(directory)
            pipeline.atomic_write(str(path / "request"), _only_text(requested))
            Path(WAKE_REQUEST_PATH).touch()
            lines = _wait_for_enqueue(path / "reply", record["invocation_id"])
            if (not isinstance(lines, list) or len(lines) != len(requested)
                    or not all(isinstance(line, str) for line in lines)):
                raise ValueError("invalid controller response")
    except (OSError, ValueError, RecursionError) as exc:
        print(f"enqueue: outcome unconfirmed ({exc}). Safe to retry the same list.",
              file=sys.stderr)
        return 2
    print(*lines, sep="\n")
    return 0


def _wait_for_enqueue(reply: Path, invocation_id: str) -> object:
    """Wait for this controller's receipt, never infer success from loop.json."""
    deadline = time.monotonic() + _ENQUEUE_TIMEOUT
    while not reply.exists():
        if time.monotonic() >= deadline:
            raise TimeoutError("timed out waiting for the controller")
        time.sleep(0.2)
        status = classify_loop_process()
        if (status["state"] != "running"
                or cast(dict, status["record"])["invocation_id"] != invocation_id):
            # A final reply can race normal loop cleanup.
            if not reply.exists():
                raise ValueError("loop exited or was replaced")
            break
    return decode_artifact(reply.read_text())


@dataclasses.dataclass
class _OnlyLoop:
    """The native controller's mutable list. Each tick gets an immutable snapshot."""

    record: dict[str, object]
    targets: tuple[tuple[str, int], ...]
    stop_event: threading.Event
    feedback: dict[tuple[str, int], str] = dataclasses.field(default_factory=dict)

    def accept_pending(self) -> bool:
        """Serialize concurrent requests under TickLock. Return whether the list grew."""
        before = self.targets
        state = Path(_loop_record_path()).parent
        for directory in sorted(state.glob(_enqueue_prefix(self.record) + "*")):
            if self.stop_event.is_set():
                break
            path = directory / "request"
            try:
                if directory.is_symlink() or path.is_symlink() or not path.is_file():
                    continue
                raw = path.read_text()
                path.unlink()  # A timed-out caller may already have withdrawn it.
                lines = self.accept(raw)
                # If this write fails the list still stands. A retry is a no-op.
                pipeline.atomic_write(str(directory / "reply"), json.dumps(lines))
            except (OSError, ValueError, RecursionError) as exc:
                print(f"tick: enqueue could not confirm request: {exc}", file=sys.stderr)
        return self.targets != before

    def accept(self, raw: str) -> list[str]:
        """Publish the complete new scope before acknowledging any addition."""
        requested = _only_items(raw)
        if decode_artifact(Path(_loop_record_path()).read_text()) != self.record:
            raise ValueError("loop record changed")
        updated = dict.fromkeys(self.targets)
        lines = []
        for item in requested:
            if item in updated:
                message = "already " + self.feedback.get(item, "queued")
            else:
                updated[item] = None
                message = "added to the running loop"
                if item in self.feedback:  # A PR already in the expanded scope.
                    message += f" (already {self.feedback[item]})"
            lines.append(f"{_only_token(item)} {message}")
        if len(updated) != len(self.targets):
            scope = {"mode": "only", "targets": [_only_token(i) for i in updated]}
            data = json.dumps({**self.record, "scope": scope}) + "\n"
            pipeline.atomic_write(_loop_record_path(), data)
            self.record["scope"] = scope
            self.targets = tuple(updated)
        return lines


def _run_loop_locked(
    parsed_target: tuple[str, int] | None,
    impl_engine: str,
    model: str,
    review_model: str = "",
    review_effort: str = "",
    permission_mode: str = "",
    *,
    fix_engine: str = "",
    fix_model: str = "",
    effort: str = "",
    fix_effort: str = "",
    quiescent_stop_after: int | None = None,
    only: tuple[tuple[str, int], ...] | None = None,
) -> int:
    """Run until interrupted, the target is terminal, or the scope is quiescent.

    Forward the original flags on every tick. Only model and effort are
    retained. Trust, permissions, cadence and other policy stay live.

    ``quiescent_stop_after`` pins the stop count for tests; ``None`` uses the
    tick's validated ``loop_quiescent_stop_after``. ``only`` is the parsed
    ``--only`` list; each tick expands it again, and its stop is reported as
    list exhaustion rather than full-queue quiescence.
    """
    invocation = InvocationSettings()
    stop_event = threading.Event()
    old_sigint = signal.getsignal(signal.SIGINT)
    old_sigterm = signal.getsignal(signal.SIGTERM)

    wake_event = threading.Event()

    def request_stop(_signum: int, _frame: object) -> None:
        # Set both: the inter-tick wait blocks on wake_event, so signalling
        # stop alone would leave SIGINT waiting out the full cadence interval.
        stop_event.set()
        wake_event.set()

    # After startup, only full scheduled waits advance the quiet streak.
    # There is no second in-memory streak or post-summary state observation.
    after_heartbeat = True
    first_tick = True
    last_rc = 0
    watcher = None
    record = None

    try:
        try:
            signal.signal(signal.SIGINT, request_stop)
            signal.signal(signal.SIGTERM, request_stop)
            record = _publish_loop_record(parsed_target, only)
            only_loop = _OnlyLoop(record, only, stop_event) if only is not None else None
            watcher = _start_wake_watcher(stop_event, wake_event)
        except (OSError, RuntimeError, ValueError) as exc:
            print(f"tick: loop startup failed: {exc}", file=sys.stderr)
            return TICK_CRASH_EXIT_CODE
        while not stop_event.is_set():
            # Clear before the tick so a nudge arriving during it is preserved
            # for the next wait instead of being consumed by this iteration.
            wake_event.clear()
            if only_loop is not None:
                # Clear first so requests arriving after the directory scan
                # still wake the next wait. Only this thread changes targets.
                only_loop.accept_pending()
                only_loop.feedback.clear()
                only = only_loop.targets
            outcome = _run_single_tick_locked(
                parsed_target, impl_engine, model,
                review_model, review_effort, permission_mode,
                fix_engine=fix_engine, fix_model=fix_model,
                effort=effort, fix_effort=fix_effort,
                invocation=invocation,
                count_quiescent_heartbeat=after_heartbeat,
                unattended=True,
                quiescent_stop_after=quiescent_stop_after,
                only=only, only_loop=only_loop,
                start_mission_control=first_tick,
            )
            first_tick = False
            last_rc = outcome.exit_code
            if last_rc in (
                3, TICK_CRASH_EXIT_CODE, UNCONFIGURED_TARGET_EXIT_CODE,
            ):
                # Startup refused this target/configuration, skipped a target
                # setup never ran for, or the tick crashed. Cadence reads
                # GitHub too, so observing here would bypass that refusal; a
                # retried crash would hide behind a background task that is
                # only reported when it exits.
                return last_rc
            # The tick owns both observation and cadence. Re-reading here
            # could contradict the stop/retry decision already emitted.
            decision = outcome.cadence
            if decision is None:
                # A tick without a complete summary cannot authorize a wait
                # or a successful stop. Startup/crash gates above return first.
                return last_rc or TICK_CRASH_EXIT_CODE
            if decision.stop:
                if parsed_target is not None:
                    _notify_loop_target_stop(decision.reason)
                elif only is not None:
                    _notify_loop_only_stop(decision.reason)
                else:
                    _notify_loop_quiescent_stop(outcome.held_items)
                return last_rc
            stopped, timer_expired = _wait_next_tick(
                decision.next_wake_seconds, stop_event, wake_event,
            )
            if stopped:
                return last_rc
            # After the first tick, only a full scheduled wait qualifies
            # the next quiet observation. Nudges must not advance the streak.
            after_heartbeat = timer_expired and decision.next_wake_seconds > 0
    finally:
        stop_event.set()
        if watcher is not None:
            watcher.join(timeout=WAKE_WATCH_POLL_SECONDS)
        if record is not None:
            _remove_loop_record(record)
        signal.signal(signal.SIGINT, old_sigint)
        signal.signal(signal.SIGTERM, old_sigterm)

    return last_rc


def _start_wake_watcher(
    stop_event: threading.Event,
    wake_event: threading.Event,
) -> threading.Thread | None:
    """Start the advisory wake watcher for in-process loop mode.

    Args:
        stop_event: Set when the loop is shutting down; ends the watcher.
        wake_event: Set by the watcher to request an early tick.

    Returns:
        The started daemon thread, or ``None`` when it could not be started
        (the loop then runs on its unmodified timer schedule).
    """
    # Create the wake-request directory up front so the documented operator
    # `touch` works from the first loop iteration, not only after a tick has
    # written its quiescent counter into the same directory.
    try:
        os.makedirs(os.path.dirname(WAKE_REQUEST_PATH), exist_ok=True)
    except OSError:
        pass
    thread = threading.Thread(
        target=_wake_watcher_loop,
        args=(stop_event, wake_event),
        name="tick-wake-watcher",
        daemon=True,
    )
    try:
        thread.start()
    except RuntimeError as exc:
        _log_wake_watcher_failed(f"could not start wake watcher: {exc}")
        return None
    return thread


def _wake_watcher_loop(
    stop_event: threading.Event,
    wake_event: threading.Event,
) -> None:
    """Poll for wake evidence until the loop stops.

    The watcher is advisory: it holds no custody, reads no results, and makes
    no state transition. A false wake costs one extra level-triggered tick,
    and a missed wake costs only latency because the cadence timer still
    fires. Any failure ends the watcher and leaves the loop on its timer
    schedule (fail-open).

    Args:
        stop_event: Set when the loop is shutting down; ends the watcher.
        wake_event: Set when an early tick is warranted.
    """
    seen: set[str] = set()
    stall_failures: set[str] = set()
    try:
        while not stop_event.wait(WAKE_WATCH_POLL_SECONDS):
            # Every source runs every poll — no short-circuit. The stall scan
            # carries the operator-facing side effect, so letting an unrelated
            # nudge skip it would silently drop the stall report for that poll.
            # It is also the only source wrapped: it is the newest, it reads
            # arbitrary marker input through `_classify_marker`, and the two
            # sources beside it predate it and must not die with it.
            nudges = (
                _consume_wake_request(),
                _scan_finished_engines(seen),
                _scan_stalled_engines_safely(stall_failures),
            )
            if any(nudges):
                wake_event.set()
    except Exception as exc:  # noqa: BLE001 - fail open to the cadence timer
        _log_wake_watcher_failed(f"wake watcher stopped: {type(exc).__name__}: {exc}")


def _consume_wake_request() -> bool:
    """Consume the external wake-request file if present.

    Unlinking before waking is what makes repeated touches coalesce: a touch
    landing during a tick recreates the file and nudges the following wait.

    Returns:
        ``True`` when a wake request was present and consumed.
    """
    try:
        os.unlink(WAKE_REQUEST_PATH)
    except OSError:
        return False
    return True


def _scan_finished_engines(seen: set[str]) -> bool:
    """Report whether any dispatched engine newly looks finished.

    Evidence is deliberately shallow — see :func:`_engine_looks_finished`.
    Harvest remains the sole completion authority; this only decides whether
    to look sooner. Each dispatch identity wakes the loop at most once so an
    unharvestable marker cannot hold the loop in a hot cycle.

    Args:
        seen: Dispatch identities already used to wake the loop. Mutated.

    Returns:
        ``True`` when at least one not-yet-seen engine looks finished.
    """
    _reap_engine_children()
    nudge = False
    for wt_dir, marker in _iter_dispatch_markers():
        dispatch_id = marker.get("dispatch_id")
        if not isinstance(dispatch_id, str) or dispatch_id in seen:
            continue
        if not _engine_looks_finished(wt_dir, marker):
            continue
        seen.add(dispatch_id)
        nudge = True
    return nudge


def _track_engine_child(proc: subprocess.Popen[bytes]) -> None:
    """Retain an owned child for nonblocking reaping between loop ticks."""
    with _ENGINE_CHILDREN_LOCK:
        _ENGINE_CHILDREN.append(proc)


def _reap_engine_children() -> None:
    """Collect exited direct children without trusting PIDs from marker files.

    Popen.poll uses a nonblocking wait and preserves the child's return code.
    It neither waits on unrelated children nor proves that an engine's process
    group is dead. The wake scan and harvest still use their existing checks.
    The lock serializes dispatch registration and concurrent watcher/tick polls.
    """
    with _ENGINE_CHILDREN_LOCK:
        _ENGINE_CHILDREN[:] = [
            proc for proc in _ENGINE_CHILDREN if proc.poll() is None
        ]


def _iter_dispatch_markers(
    wt_root: str | None = None,
) -> Iterator[tuple[str, dict[str, Any]]]:
    """Yield every readable dispatch marker under the worktree root.

    What the scans share is this *definition* — which directories hold markers
    and what an unreadable one means — not a single traversal: each caller
    walks independently, which at two listdirs per 5s poll costs nothing worth
    coordinating. A corrupt or vanished marker is skipped, not raised: custody
    of an unclassifiable marker belongs to dispatch/harvest, and the advisory
    watcher must neither act on it nor die because of it.

    Args:
        wt_root: Worktree root to scan. Defaults to ``WT_ROOT``; the
            ``engine-progress`` subcommand passes an explicit root because it
            runs as its own process with no guarantee about its cwd.

    Yields:
        ``(worktree_dir, parsed_marker)`` for each readable ``dispatch.json``.
    """
    root = WT_ROOT if wt_root is None else wt_root
    try:
        for read in _dispatch_marker_reads(root):
            if read.marker is not None:
                yield read.wt_dir, read.marker
    except OSError:
        return  # Enumeration is best effort for the advisory watcher.


class _MarkerRead(NamedTuple):
    wt_dir: str
    marker: dict[str, Any] | None
    status: str
    mtime: float | None = None


def _dispatch_marker_reads(root: str, *, metadata: bool = False) -> Iterator[_MarkerRead]:
    """Retain identifiable failures for snapshots. Let the caller own list errors."""
    for name in os.listdir(root):
        if not name.startswith(("pr-", "issue-")):
            continue
        wt_dir = os.path.join(root, name)
        path = os.path.join(wt_dir, "dispatch.json")
        # A non-file such as a pipe can stall the entire watcher on open.
        if not os.path.isfile(path):
            if metadata and entry_present(path) is not False:
                yield _MarkerRead(wt_dir, None, "unreadable")
            continue
        mtime = None
        try:
            with open(path, encoding="utf-8", opener=publication.regular_opener) as fh:
                if metadata:
                    # A path stat can silently pair a lease with the replacement
                    # marker's timestamp when dispatch publishes its PID.
                    try:
                        mtime = os.fstat(fh.fileno()).st_mtime
                    except OSError:
                        pass  # Still try to read the marker itself.
                marker = decode_artifact(fh.read()) if metadata else json.load(fh)
        except (FileNotFoundError, NotADirectoryError):
            if metadata and entry_present(path) is not False:
                yield _MarkerRead(wt_dir, None, "unreadable", mtime)
            continue  # Idle worktree or an issue-N-attempts counter.
        except OSError:
            yield _MarkerRead(wt_dir, None, "unreadable", mtime)
            continue
        except (ValueError, RecursionError):
            marker = None
        if isinstance(marker, dict):
            yield _MarkerRead(wt_dir, marker, "ok", mtime)
        else:
            yield _MarkerRead(wt_dir, None, "malformed", mtime)


def _engine_looks_finished(wt_dir: str, marker: dict[str, Any]) -> bool:
    """Report shallow evidence that a dispatched engine has finished.

    Two kinds of evidence, mirroring how each engine type actually signals
    completion (see ``_classify_marker``). The artifact check is gated on
    :data:`_WRAPPER_ENVELOPE_STAGES` for the same reason the classifier's
    envelope read is: a wrapperless engine can write either file itself, so for
    those stages the artifacts are untrusted input and only liveness decides:

    * The reviewer's wrapper publishes ``completion.json`` and ``review.json``
      by atomic rename after the engine exits, so either one appearing is
      terminal evidence.
    * Implementers and fixers publish no completion envelope. Their
      ``result.json`` is the engine's stdout redirect, created empty at spawn
      and written in place by the stream wrapper — no atomic rename — so a
      non-empty read can be a partial write and never proves exit. Process
      death is the evidence instead, which is also what harvest requires
      before treating their result as complete.

    Args:
        wt_dir: The engine's worktree directory.
        marker: Parsed ``dispatch.json`` contents.

    Returns:
        ``True`` when wrapper-published completion artifacts have landed or
        both the recorded positive PID and validated positive process group
        are no longer alive. A ``launching`` marker with no PID published yet
        is never treated as finished, and a non-positive PID is never probed —
        ``os.kill`` would target a process *group* rather than the engine, so
        ``_classify_marker`` refuses it too.
    """
    if not pipeline.valid_watcher_fields(marker):
        return False
    if marker.get("stage") in _WRAPPER_ENVELOPE_STAGES:
        for artifact in ("completion.json", "review.json"):
            try:
                if os.path.getsize(os.path.join(wt_dir, artifact)) > 0:
                    return True
            except OSError:
                continue
    pid = marker.get("pid")
    if isinstance(pid, bool) or not isinstance(pid, int) or pid <= 0:
        return False
    if process_control.pid_is_alive(pid):
        return False
    if _marker_process_group_is_alive(marker):
        return False
    return True


class _EngineProgress(NamedTuple):
    """The newest proof that one engine was still producing output."""

    at: float
    """Epoch seconds of the last observed progress."""

    source: str
    """Where ``at`` came from: ``"heartbeat"`` or ``"start_time"``."""

    threshold: float
    """Seconds of silence past ``at`` that classify this marker as stalled."""


def _read_stall_episodes() -> dict[str, float]:
    """Read the persisted stall-episode memory.

    Returns:
        Dispatch identity to the progress timestamp already evaluated for it.
        An unreadable, malformed, or absent file yields an empty map: the
        memory is a de-duplicator for an advisory signal, so failing open
        costs at most one repeated report and never suppresses a real stall.
    """
    try:
        with open(_STALL_EPISODES_FILE) as fh:
            raw = json.load(fh)
    except (OSError, json.JSONDecodeError):
        return {}
    if not isinstance(raw, dict):
        return {}
    # JSON object keys are always strings; only the values need checking.
    return {
        key: float(value)
        for key, value in cast(dict[str, Any], raw).items()
        if isinstance(value, (int, float)) and not isinstance(value, bool)
    }


def _write_stall_episodes(episodes: Mapping[str, float]) -> None:
    """Persist the stall-episode memory, best effort.

    A write failure is swallowed for the same reason a read failure is: the
    only cost is a repeated advisory report.

    Args:
        episodes: Dispatch identity to evaluated progress timestamp.
    """
    try:
        os.makedirs(os.path.dirname(_STALL_EPISODES_FILE), exist_ok=True)
        pipeline.atomic_write(_STALL_EPISODES_FILE, json.dumps(episodes))
    except OSError:
        pass


def _scan_stalled_engines_safely(reported: set[str]) -> bool:
    """Run the stall scan without letting it take its caller down.

    The scan reaches :func:`_classify_marker` on arbitrary marker input, which
    the rest of this file already treats as capable of raising (see
    :func:`_surface_retained_scratch_dirs`). Both of its callers predate it and
    have their own reasons to survive: in the watcher thread a raise would end
    completion nudges and wake-request consumption for the life of the loop
    process, and at tick start it would turn one hostile marker into a
    ``tick_crash``.

    This is also where the scan is serialized, because it is what production
    calls from both places. The episode memory is a read-modify-write on a
    shared file, so two concurrent callers would both read the same map, both
    pass the already-evaluated gate, and both report. A caller that cannot take
    the lock skips the pass rather than waiting: the watcher must never park
    mid-poll, and the caller holding the lock is running the identical scan, so
    there is nothing to wait for. A lock file that cannot be opened at all
    leaves the scan running unserialized — a possible duplicate report is a
    better failure than a detector that goes silent.

    Args:
        reported: Exception class names this caller has already logged, so a
            marker that raises on every 5s poll produces one entry rather than
            720 an hour, while a *different* failure still surfaces. Mutated.
            The tick passes a fresh set, which makes it one entry per tick.

    Returns:
        ``True`` when at least one new stall episode was reported; ``False``
        on any failure, and when another caller already has the scan in hand.
    """
    lock = TickLock(_STALL_EPISODES_LOCK)
    try:
        if not lock.acquire():
            return False
        held = True
    except OSError:
        held = False
    try:
        return _scan_stalled_engines()
    except Exception as exc:  # noqa: BLE001 - advisory signal, never fatal
        kind = type(exc).__name__
        if kind not in reported:
            reported.add(kind)
            _log_stall_scan_failed(f"engine stall scan failed: {kind}: {exc}")
        return False
    finally:
        if held:
            lock.release()


def _scan_stalled_engines() -> bool:
    """Report engines that are alive but have stopped making progress.

    Detection only. Nothing here kills, relabels, requeues, or shortens a
    deadline: a stall is reported to the operator and wakes the loop, and the
    tick that follows reaches exactly the conclusions it would have reached on
    its normal schedule. Acting on a stall changes spend and custody semantics
    and is deliberately not part of this signal.

    Under uninterrupted operation each stall episode is reported once. The
    persisted map remembers the progress timestamp already evaluated for a
    refused verdict or whose report attempt reached the post-report checkpoint,
    so a heartbeat that starts advancing again re-arms detection and a later
    silence at a *newer* timestamp reports as a fresh episode. Refused verdicts
    are durable too, so the expensive identity probe runs once per timestamp
    rather than once per poll. Report attempts use at-least-once retry semantics
    across process death: an attempt interrupted before its checkpoint commits
    is retried rather than durably suppressed.

    The memory is on disk, not in-process, because the two executable loop
    paths are two different process models: ``--loop`` polls this from one
    long-lived watcher thread, while the operator's prescribed mode runs each
    tick as its own process. In-process memory would report every wedge once
    per tick there. Entries for dispatches that no longer exist are dropped
    each scan, so the file stays bounded by in-flight work rather than by
    uptime, and it needs no separate pruning or staleness rules.

    Under ``--loop`` both the watcher and the tick body reach this, so the
    read-modify-write is serialized by the caller
    (:func:`_scan_stalled_engines_safely`) rather than left to interleave —
    two callers reading the same map would both pass the already-evaluated
    gate and both report, which is the exact duplicate this memory exists to
    prevent.

    Returns:
        ``True`` when at least one new stall episode was reported.
    """
    nudge = False
    episodes = _read_stall_episodes()
    before = dict(episodes)
    live_ids: set[str] = set()
    for wt_dir, marker in _iter_dispatch_markers():
        dispatch_id = marker.get("dispatch_id")
        if not isinstance(dispatch_id, str) or not dispatch_id:
            continue
        live_ids.add(dispatch_id)
        progress = _engine_progress(wt_dir, marker)
        if progress is None:
            continue
        age = time.time() - progress.at
        if age <= progress.threshold:
            # Forward progress since the last look: re-arm for a later stall.
            episodes.pop(dispatch_id, None)
            continue
        if episodes.get(dispatch_id) == progress.at:
            continue
        # Only now — after the cheap mtime test says something is wrong, and
        # after the episode check skips a timestamp already evaluated — pay
        # for identity-verified liveness, which shells out to `ps`.
        identity = _stalled_engine_identity(wt_dir, marker)
        # Remember the timestamp for a refused verdict immediately, so it
        # costs one probe rather than one per 5s poll for as long as the marker
        # exists — and `retained_scratch` is a directory the pipeline keeps
        # across ticks. Every refuting classification reachable here is
        # terminal for a fixed progress timestamp. `stale`, `hung`,
        # `complete`, and `failed` never become `live` again. `launching` is
        # the one that looks reversible and is not: a pre-spawn lease carries
        # no `start_time` and so reaches neither clock, while the pure-lease
        # fallback written when an engine survives termination does leave a
        # beating heartbeat behind — but that marker is never rewritten to
        # `live`, because reconciliation fails closed to a human on a lease
        # rather than re-dispatching it. Fresh progress still re-arms via the
        # branch above, and a directory the human then clears drops out via
        # the `live_ids` sweep.
        episodes[dispatch_id] = progress.at
        if identity is None:
            if before.get(dispatch_id) != progress.at:
                _write_stall_episodes(episodes)
            continue
        _report_engine_stalled(
            marker=marker, age=age, source=progress.source, identity=identity,
        )
        if before.get(dispatch_id) != progress.at:
            # A live episode becomes durable only at this post-report
            # checkpoint. Process death before the write commits must leave it
            # retryable; once it commits, later marker failures cannot replay
            # the attempt on the next poll.
            _write_stall_episodes(episodes)
        nudge = True
    # Only a marker the scan still sees can re-arm its own episode, so a
    # harvested dispatch would keep its entry forever. Dropping what is no
    # longer dispatched bounds the file by in-flight work rather than by
    # uptime, which is what lets it exist without its own pruning rules.
    for gone in episodes.keys() - live_ids:
        del episodes[gone]
    if episodes != before:
        _write_stall_episodes(episodes)
    return nudge


def _engine_progress(
    wt_dir: str,
    marker: Mapping[str, object],
    *,
    health: dict[str, str] | None = None,
) -> _EngineProgress | None:
    """Return the newest progress evidence for one dispatched engine.

    Each stage's stdout reader bumps a heartbeat as output events arrive. Review observations and completion validation remain
    independent of this advisory mtime-only signal.

    Args:
        wt_dir: The engine's worktree directory.
        marker: Parsed ``dispatch.json`` contents.
        health: Optional observation of the heartbeat stat, including fallback errors.

    Returns:
        The progress timestamp, its source, and the silence threshold that
        applies to it — or ``None`` when this marker has no progress contract
        (wrong stage) or no usable clock at all.
    """
    if marker.get("stage") not in ("implement", "fix", "review") or not pipeline.valid_watcher_fields(marker):
        return None
    # The limits this engine was dispatched under. A marker written before
    # they were recorded was dispatched under the shipped defaults.
    stall = _marker_seconds(marker, "stall_seconds", ENGINE_STALL_SECONDS)
    grace = _marker_seconds(
        marker, "stall_startup_grace_seconds", ENGINE_STALL_STARTUP_GRACE_SECONDS,
    )
    beat = _artifact_stat(_heartbeat_path(wt_dir), "heartbeat", health)
    if beat is not None:
        return _EngineProgress(beat.st_mtime, "heartbeat", stall)
    # No heartbeat yet: the engine may simply not have produced its first
    # output event, or the marker predates heartbeats entirely. Fall back to
    # the dispatch clock with a startup grace so neither reads as a stall.
    start_time = marker.get("start_time")
    if isinstance(start_time, bool) or not isinstance(start_time, (int, float)):
        return None
    return _EngineProgress(float(start_time), "start_time", stall + grace)


def _marker_seconds(marker: Mapping[str, object], key: str, default: int) -> int:
    """Return a non-negative integer marker field, or ``default`` without one.

    Args:
        marker: Parsed ``dispatch.json`` contents.
        key: The field to read.
        default: The value for a marker that does not carry a usable field.

    Returns:
        The recorded value, or ``default``.
    """
    value = marker.get(key)
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        return default
    return value


def _stalled_engine_identity(
    wt_dir: str,
    marker: dict[str, Any],
) -> str | None:
    """Return the marker's identity if a quiet engine counts as stalled.

    The second half of the stall rule, shared by the watcher and the status
    dashboard's report so the two cannot disagree about which quiet engines
    are alarming. A stalled engine is by definition one harvest would leave
    running: a marker whose PID was reused, or whose deadline already lapsed
    (``hung``, which escalates on its own), is somebody else's business and
    reporting it as a stall would be a false alarm.

    Callers apply the silence threshold first — this is the expensive half,
    shelling out to ``ps``.

    Args:
        wt_dir: The engine's worktree directory.
        marker: Parsed ``dispatch.json`` contents.

    Returns:
        The identity-verification result when the engine classifies ``live``,
        otherwise ``None``. Reviewers complete through ``review.json``; the
        write stages use ``result.json``.
    """
    try:
        classify_state, identity, _alive = _classify_marker(
            wt_dir, marker,
            result_file=_stage_result_file(str(marker.get("stage"))),
        )
    except _UnreadableCompletion:
        return None
    return identity if classify_state == "live" else None


def _progress_label(
    progress: _EngineProgress | None, now: float, is_live: Callable[[], bool],
) -> str:
    """Text checks liveness lazily. JSON already has the harvest verdict."""
    if progress is None:
        return "-"
    age = now - progress.at
    prefix = "STALLED" if age > progress.threshold and is_live() else "quiet"
    return f"{prefix}-{int(age // 60)}m"


def engine_progress_report(wt_root: str) -> list[tuple[str, str]]:
    """Render the progress verdict for every dispatch marker under a root.

    The ``pr-pipeline:status`` dashboard shells out to this rather than
    re-deriving a verdict in bash. That is the whole point: a stall is
    *quiet past the threshold* **and** identity-verified live, and bash can
    prove neither the identity nor the thresholds without duplicating them in
    a second language. A dashboard that says ``STALLED`` where the tick log
    stays silent — a reused PID, an already-overdue engine — teaches the
    operator to distrust both surfaces.

    Args:
        wt_root: Worktree root to scan.

    Returns:
        ``(worktree_name, label)`` per marker, sorted by name. The label is
        ``STALLED-Nm`` for a proven-live engine past its silence threshold,
        ``quiet-Nm`` for any other readable progress clock, and ``-`` where
        no progress contract exists (an unknown stage or a marker with no
        usable clock).
    """
    rows: list[tuple[str, str]] = []
    for wt_dir, marker in _iter_dispatch_markers(wt_root):
        name = os.path.basename(os.path.normpath(wt_dir))
        progress = _engine_progress(wt_dir, marker)
        label = _progress_label(
            progress, time.time(), lambda: _stalled_engine_identity(wt_dir, marker) is not None,
        )
        rows.append((name, label))
    return sorted(rows)


def _cmd_config(argv: list[str]) -> int:
    """Export this invocation's allowlisted configuration without starting a tick."""
    report: dict[str, object] = {
        "schema_version": 1,
        "target": None,
        "observed_at": dt.datetime.now(dt.timezone.utc).isoformat(),
        "context": {
            "kind": "standalone_default_invocation",
            "description": "Packaged, operator-default and repository configuration "
            "with this process's supported environment inputs; no CLI route overrides. "
            "This is not an existing loop's applied configuration.",
        },
    }

    def fail(code: str, message: str, settings: list[str], status: int = 3) -> int:
        report["error"] = {"code": code, "message": message, "settings": settings}
        print(json.dumps(report))
        return status

    if argv != ["--json"]:
        return fail("invalid_arguments", "Usage: tick.py config --json", [], 2)
    try:
        target = resolve_target()
    except (ValueError, OSError, subprocess.SubprocessError):
        return fail(
            "target_resolution_failed", "Cannot resolve a unique local GitHub target.",
            ["target"],
        )
    report["target"] = {"repo": target.repo, "remote": target.remote}
    config_error = "Configuration could not be resolved; check the named settings."
    try:
        config = pipeline.resolve_config(target.repo)
    except (ValueError, OSError, RecursionError):
        # Keep unexpected file/parse failures secret-safe too. No exception
        # text is suitable for this public surface.
        return fail("invalid_configuration", config_error, ["configuration"])
    if config.errors:
        return fail(
            "invalid_configuration", config_error,
            pipeline.config_error_settings(config, target.repo),
        )
    values: dict[str, object] = {
        "operator_login": config.login,
        **({"first_review": config.first_review} if config.first_review != "standard" else {}),
        "routes": role_preview(resolve_role_settings(config, quiet=True)),
    }
    for key in (
        "max_in_flight", "max_iterations", "implementer_timeout_seconds",
        "fixer_timeout_seconds", "review_timeout_seconds", "engine_stall_seconds",
        "engine_stall_startup_grace_seconds",
    ):
        values[key] = getattr(config, key)
    report["config"] = values
    print(json.dumps(report))
    return 0


def _valid_snapshot_marker(name: str, marker: dict[str, Any]) -> bool:
    """Do not probe PIDs from corrupt, out-of-range or misfiled records."""
    try:
        if not pipeline.valid_marker_observation(marker):
            return False
    except (TypeError, OverflowError, RecursionError):
        return False  # Unhashable JSON fields or unrepresentable numbers.
    prefix = "issue" if marker["stage"] == "implement" else "pr"
    return (name == f"{prefix}-{marker['pr_number']}"
            and timestamp(marker["deadline"])
            and ("start_time" not in marker or timestamp(marker["start_time"]))
            and all(marker.get(key, 0) <= 2**31 - 1 for key in ("pid", "pgid"))
            # Bound the inputs before adding grace. Two parseable integers
            # can otherwise produce a threshold too large to encode as JSON.
            and all(marker.get(key, 0) <= 2**63 - 1 for key in (
                "stall_seconds", "stall_startup_grace_seconds",
            )))


def _engine_snapshot_row(read: _MarkerRead, now: float) -> dict[str, Any]:
    wt_dir, marker, status, mtime = read
    name = os.path.basename(wt_dir)
    if marker is not None and not _valid_snapshot_marker(name, marker):
        marker, status = None, "malformed"
    elif marker is not None and "dispatch_id" not in marker:
        status = "unbound"
    health = {"marker": status, "marker_mtime": "ok" if mtime is not None else "unreadable",
              "heartbeat": "not_checked",
              "completion": "not_checked", "result": "not_checked"}
    if mtime is not None and not timestamp(mtime):
        health["marker_mtime"] = "malformed"
        mtime = None
    state = identity = progress = None
    if marker is not None:
        state, identity, _ = _classify_marker(
            wt_dir, marker, result_file=_stage_result_file(marker["stage"]), health=health,
        )
        progress = _engine_progress(wt_dir, marker, health=health)
        if progress and progress.source == "heartbeat" and not timestamp(progress.at):
            health["heartbeat"] = "malformed"
    clock_known = health["heartbeat"] in ("ok", "absent")
    if not clock_known:
        # Keep harvest's verdict but never export a failed stat as startup silence.
        progress = None
    verdict_known = state is not None and clock_known and status == "ok" and all(
        health[key] not in ("unreadable", "malformed") for key in ("completion", "result")
    )
    # A heartbeat can advance during the process probe. Preserve both observed
    # timestamps, but never report negative silence for progress during the scan.
    age_at = max(now, progress.at) if progress else now
    return {
        "name": name, "observed_at": now, "source_health": health,
        "marker_mtime": mtime,
        **{key: marker.get(key) if marker else None for key in (
            "stage", "engine", "pid", "dispatch_id", "start_time", "deadline",
            "stall_seconds", "stall_startup_grace_seconds",
        )},
        "classification": state, "identity": identity,
        "label": _progress_label(progress, age_at, lambda: state == "live") if verdict_known else "?",
        "progress_source": progress.source if progress else ("none" if clock_known else None),
        "progress_at": progress.at if progress else None,
        "progress_age_seconds": age_at - progress.at if progress else None,
        "effective_threshold_seconds": progress.threshold if progress else None,
    }


def engine_progress_snapshot(wt_root: str) -> dict[str, Any]:
    """Observe local engines and the independent native loop record."""
    now = time.time()
    engines = []
    health = {"status": "empty"}
    try:
        for read in _dispatch_marker_reads(wt_root, metadata=True):
            row = _engine_snapshot_row(read, now)
            engines.append(row)
            if {"malformed", "unreadable", "unbound"}.intersection(row["source_health"].values()):
                health["status"] = "degraded"
            elif health["status"] == "empty":
                health["status"] = "ok"
    except OSError as exc:
        if isinstance(exc, FileNotFoundError) and entry_present(wt_root) is False:
            health["status"] = "absent"
        else:
            health.update(status="unreadable", error=type(exc).__name__)
    return {
        "schema_version": 1, "observed_at": now, "source_health": health,
        "engines": sorted(engines, key=lambda row: row["name"]),
        "loop_process": classify_loop_process(wt_root),
    }


def _cmd_engine_progress(argv: list[str]) -> int:
    """Print a versioned snapshot or one ``name<TAB>label`` line per marker.

    Args:
        argv: Arguments after the subcommand name; ``--wt-root PATH`` is
            required because this runs as its own process, launched from
            whatever directory the operator happened to be in.

    Returns:
        Process exit code: 0 on success, 2 when ``--wt-root`` is missing.
    """
    if len(argv) == 3 and argv[0] == "--wt-root" and argv[2] == "--json-lines":
        return pipeline.serve_snapshots(lambda: engine_progress_snapshot(argv[1]))
    as_json = "--json" in argv
    if as_json:
        argv = argv.copy()
        argv.remove("--json")
    if len(argv) != 2 or argv[0] != "--wt-root" or "--json" in argv:
        print(
            "usage: tick.py engine-progress --wt-root PATH [--json]", file=sys.stderr,
        )
        return 2
    if as_json:
        print(json.dumps(engine_progress_snapshot(argv[1]), allow_nan=False))
        return 0
    for name, label in engine_progress_report(argv[1]):
        print(f"{name}\t{label}")
    return 0


def _report_engine_stalled(
    *,
    marker: Mapping[str, object],
    age: float,
    source: str,
    identity: str,
) -> None:
    """Surface one engine-stall episode to the tick log and the operator.

    Args:
        marker: Parsed ``dispatch.json`` contents of the stalled engine.
        age: Seconds since the engine's last observed progress.
        source: Which clock produced that age (``"heartbeat"`` or
            ``"start_time"``).
        identity: The marker's identity-verification result, so an operator
            reading the entry can tell a proven-live engine from one whose
            liveness is merely unrefuted.
    """
    raw_number = marker.get("pr_number")
    number = (
        raw_number
        if isinstance(raw_number, int) and not isinstance(raw_number, bool)
        else None
    )
    stage = str(marker.get("stage", ""))
    deadline_in = _marker_seconds_to_deadline(marker)
    remaining = "unknown" if deadline_in is None else f"{int(deadline_in // 60)}m"
    target = f"#{number}" if number is not None else "an unnumbered marker"
    reason = (
        f"{stage} engine for {target} is alive but has produced no output for "
        f"{int(age // 60)}m ({source} clock); {remaining} to deadline"
    )
    print(f"tick: {reason}", file=sys.stderr)
    tick_log = _current_tick_log()
    if tick_log is not None:
        tick_log.log(
            pr=number,
            phase="loop",
            stage=stage,
            action="engine_stalled",
            reason=reason,
            engine=str(marker.get("engine", "")),
            dispatch_id=str(marker.get("dispatch_id", "")),
            details={
                "progress_age_seconds": int(age),
                "progress_source": source,
                "seconds_to_deadline": (
                    None if deadline_in is None else int(deadline_in)
                ),
                "identity": identity,
            },
        )
    _emit_operator_notification(
        title="PR pipeline engine stalled",
        message=reason,
    )


def _marker_seconds_to_deadline(marker: Mapping[str, object]) -> float | None:
    """Return seconds until a marker's deadline, or ``None`` if unusable."""
    deadline = marker.get("deadline")
    if isinstance(deadline, bool) or not isinstance(deadline, (int, float)):
        return None
    if not math.isfinite(float(deadline)):
        return None
    return float(deadline) - time.time()


def _current_tick_log() -> "TickLog | None":
    """Return a handle on the newest tick log, without competing with a tick.

    Watcher entries follow the newest existing log, even if a concurrent
    pre-lock failure opened it. Between ticks a watcher entry can follow
    ``tick_complete``. Each tick still aggregates its own file via ``tail()``.
    The watcher creates a log only when none exists yet.

    Returns:
        The tick log to append to, or ``None`` when the log directory is
        unusable — logging is never allowed to break the watcher.
    """
    try:
        os.makedirs(TICK_LOG_DIR, exist_ok=True)
        existing = pipeline.latest_tick_log_path(TICK_LOG_DIR)
        return TickLog(existing) if existing else TickLog.open(TICK_LOG_DIR)
    except (OSError, FileExistsError):
        return None


def _log_wake_watcher_failed(reason: str) -> None:
    """Record that the advisory wake watcher is no longer running.

    Args:
        reason: Human-readable explanation for the tick log and stderr.
    """
    print(f"tick: {reason}", file=sys.stderr)
    tick_log = _current_tick_log()
    if tick_log is None:
        return
    tick_log.log(
        pr=None, phase="loop", stage="", action="wake_watcher_failed",
        reason=reason,
    )


def _log_stall_scan_failed(reason: str) -> None:
    """Record that the stall scan failed while its caller carried on.

    Distinct from ``wake_watcher_failed`` on purpose: that action means the
    watcher is gone and the loop is back on its bare timer, while this one
    means every other wake source and the tick itself are still running.

    Args:
        reason: Human-readable explanation for the tick log and stderr.
    """
    print(f"tick: {reason}", file=sys.stderr)
    tick_log = _current_tick_log()
    if tick_log is None:
        return
    tick_log.log(
        pr=None, phase="loop", stage="", action="stall_scan_failed",
        reason=reason,
    )


def _observe_loop_state(
    target: tuple[str, int] | None = None,
    *,
    max_in_flight: int = pipeline.DEFAULT_MAX_IN_FLIGHT,
) -> LoopState:
    """Read pipeline state for direct callers of ``decide_loop_cadence``.

    Native loops consume ``TickOutcome.cadence`` instead of this extra read.

    Args:
        target: The loop's parsed CLI target, or ``None`` for a full scan.
            When set, the actionable-queue probe is restricted to that
            target's own work. Terminal target state is recorded separately
            from global occupancy so unrelated engines cannot postpone its stop.
        max_in_flight: The admission cap to use for this observation.

    Returns:
        The observed loop state consumed by ``decide_loop_cadence``.
    """
    target_state = _observe_target_state(target) if target is not None else None
    reads_ok = True
    try:
        # Not occupancy — that is the marker scan below, and this read's value
        # is deliberately unused. It stays as a health probe on a surface the
        # queue check cannot see: this goes through GitHub's *search* index,
        # while both queue probes go through the list API, so a search index
        # that has stopped answering degrades nothing they would notice.
        #
        # That is the only thing this gate buys, and the bound is worth being
        # exact about, because it is narrower than it looks: both queue probes
        # already fail warm on their own errors — `_has_actionable_queue`
        # returns True from its own except clause, and
        # the target observation collapses an unreadable scope to True
        # via `is not False` — so neither can reach a quiescence claim on a
        # read it failed. What this adds is the refusal to claim quiescence
        # while *any* authoritative read is failing, not only the two that
        # feed the decision.
        read_authoritative_in_flight_labels()
    except (subprocess.CalledProcessError, ValueError):
        actionable_queue = True
        reads_ok = False
    else:
        actionable_queue = (
            _has_actionable_queue() if target is None
            else target_state.actionable is not False
        )
    # This scan is the same one can_dispatch_now performs, so cadence derives
    # its own occupancy rather than paying for a second identity-verified pass:
    # every failure that would make admission report "admission_error" — an
    # unreadable marker root, a corrupt marker, a malformed in-flight ref — is
    # raised here too, and lands on the identical fail-closed state below.
    # Occupancy must stay the admission contract exactly: counting in-flight
    # labels this machine does not own would also mean a stale manual pickup
    # keeps the loop permanently non-quiescent, spinning on work it can never
    # dispatch. Eligibility is judged per item at dispatch, off its own
    # authoritative label read — not here.
    try:
        marker_states = _scan_marker_identities()
        occupied = pipeline.in_flight_refs(_admission_states(marker_states))
        in_flight_count, held_items = _supervisable_occupancy(
            occupied, read_authoritative_human_holds(occupied),
            frozenset(_pipeline_actionable(marker_states)),
        )
    except (RuntimeError, ValueError, subprocess.CalledProcessError):
        # Unknown marker or hold state is not proof that nothing is held: stay
        # warm, and never claim quiescence or free a slot from it.
        in_flight_count = max_in_flight
        held_items = ()
        actionable_queue = True
        reads_ok = False

    if target is not None and not reads_ok:
        target_state = pipeline.TargetCadenceState(
            None, False, f"target {target[0]} #{target[1]}: control-plane state unknown",
        )
    at_cap = in_flight_count >= max_in_flight
    return {
        "in_flight_count": in_flight_count,
        "nearest_engine_deadline": _nearest_actionable_engine_deadline(),
        "actionable_queue": actionable_queue,
        "at_cap": at_cap,
        "quiescent": in_flight_count == 0 and not actionable_queue and not at_cap,
        "held_items": held_items,
        "target_state": target_state,
    }


# Only PR pickup queues and the number-only issue diagnostic are bounded.
# Implementer pickup reads all pages through _available_issues.
_ACTIONABLE_QUEUE_SCAN_LIMIT = 200

# The dispatch-eligible pre-labels, in dispatch order. Derived from the same
# stage tables the dispatch gate and every cadence probe judge against, so a
# stage cannot gain a pickup label that the queue scan never reads. Shared by
# every cadence surface (in-process loop probe and one-shot post-dispatch
# state) so both apply the identical actionability contract.
_DISPATCH_ELIGIBLE_QUEUES = tuple(
    (pipeline.STAGE_ENTITIES[stage], label)
    for stage, labels in pipeline.STAGE_PICKUP_LABELS.items()
    for label in labels
)


def _queue_page_has_dispatchable(entity: str, label: str) -> bool:
    """Check all operator issues or one bounded PR page for dispatchable work.

    Issue dispatch and cadence finish the same paginated query before
    testing candidates. A partial read cannot prove a quiet queue.

    Args:
        entity: ``"issue"`` or ``"pr"``.
        label: The pre-dispatch label naming the queue.

    Returns:
        ``True`` when the page holds at least one dispatchable item, or when
        the page cannot prove a fully blocked queue (unreadable item shape, or
        a page at the scan limit that may hide items beyond it).

    Raises:
        subprocess.CalledProcessError: When the ``gh`` read fails.
        ValueError: When ``gh`` returns malformed JSON.
    """
    if entity == "issue":
        items = _available_issues()
    else:
        items = gh_json(
            entity, "list", "--state", "open", "--label", label,
            "--limit", str(_ACTIONABLE_QUEUE_SCAN_LIMIT), "--json", "number,labels",
        )
    return _any_dispatchable_item(items, entity)


def _has_actionable_queue() -> bool:
    """Return whether any ready issue or PR queue has dispatchable work.

    Applies the same eligibility rule as dispatch: an item carrying a human
    hold or an in-flight label next to its pre-dispatch label is skipped at
    pickup, so it must not count as actionable either — otherwise a queue of
    items no tick can act on keeps the loop awake forever. Unknown state
    stays warm: a failed read, a malformed label payload, or a page at the
    scan limit (possible truncation) all count as actionable.
    """
    try:
        for entity, label in _DISPATCH_ELIGIBLE_QUEUES:
            if _queue_page_has_dispatchable(entity, label):
                return True
    except (subprocess.CalledProcessError, ValueError):
        # ValueError covers malformed/truncated JSON from a zero-exit gh;
        # either way the queue state is unknown and must stay warm.
        return True
    return False


def _target_has_actionable_queue(target: tuple[str, int]) -> bool:
    """Return whether a targeted loop's own scope still has dispatchable work.

    A targeted loop only ever dispatches against the items ``target`` resolves
    to, so its actionable queue covers those items alone. The scope is
    resolved through the same ``_resolve_stage_targets`` dispatch uses, so an
    issue target whose closing PR is still in review keeps the loop awake.

    Args:
        target: The loop's parsed CLI target.

    Returns:
        ``True`` when any item in the target's scope is dispatchable, or when
        the scope or an item's state cannot be read — unknown state stays warm.
    """
    return _target_actionable_state(target) is not False


def _target_actionable_state(target: tuple[str, int]) -> bool | None:
    """Return the target's tri-state dispatch eligibility."""
    return _observe_target_state(target).actionable


def _cadence_item(entity: str, number: int, checked: Mapping[int, _ReadyPair] | None) -> dict:
    """Match the ready PR and its live target ref to this tick's clean merge."""
    fields = ("labels,state,author" if entity == "issue"
              else "labels,state,number,headRefOid,baseRefName")
    item = gh_json(entity, "view", str(number), "--json", fields)
    if not isinstance(item, dict) or item.get("state") not in ("OPEN", "CLOSED", "MERGED"):
        raise ValueError("invalid scope item")
    if (entity == "pr" and item["state"] == "OPEN"
            and _pipeline_labels(item) == [pipeline.LABEL_READY_FOR_HUMAN]):
        pair = checked.get(number) if checked is not None else None
        if (type(item.get("number")) is not int or item["number"] != number or pair is None
                or item.get("headRefOid") != pair.head or item.get("baseRefName") != pair.base_ref):
            raise ValueError("ready PR has no matching merge check this tick")
        _confirm_target_tip(pair.base_ref, pair.base)
    return item


def _observe_target_state(
    target: tuple[str, int], *, checked: Mapping[int, _ReadyPair] | None = None,
) -> pipeline.TargetCadenceState:
    """Read every resolved stage scope before claiming target completion.

    An open issue with no workflow label has handed implementation to its
    open closing PR. Its remaining active scope is that PR. Any remaining
    issue workflow label still participates, including blocked/in-flight work.
    Unknown or ambiguous reads never prove completion.
    """
    name = f"target {target[0]} #{target[1]}"
    try:
        stages = _resolve_stage_targets(target)
        scope = sorted({scoped for scoped in stages.values() if scoped is not None})
        if not scope:
            raise ValueError("empty target scope")
        observations = []
        observed_states = {}
        # Observe the selected PR before deciding whether an open issue may
        # hand off to it. Resolution's earlier OPEN read is not sufficient.
        for entity, number in sorted(scope, key=lambda scoped: scoped[0] == "issue"):
            payload = _cadence_item(entity, number, checked)
            state = payload["state"]
            observed_states[(entity, number)] = state
            if state != "OPEN":
                observations.append((False, True, f"{entity} #{number} {state}"))
                continue
            labels = _pipeline_labels(payload)
            if labels is None:
                raise ValueError("invalid target labels")
            label_text = ", ".join(sorted(labels)) or "no ai: label"
            detail = f"{entity} #{number} {label_text}"
            if entity == "issue" and not labels and stages["reviewer"] != target:
                if observed_states.get(stages["reviewer"]) != "OPEN":
                    raise ValueError("closing PR changed state during target observation")
                observations.append((False, True, f"{detail} (handed off to closing PR)"))
                continue
            # A human-decision hold already outranks other workflow labels,
            # including a live engine's label. Other mixed states are unfinished.
            terminal = pipeline.LABEL_NEEDS_HUMAN in labels or (
                len(labels) == 1 and labels[0] in {
                    pipeline.LABEL_READY_FOR_HUMAN, pipeline.LABEL_MAX_ITERATIONS,
                }
            )
            actionable = bool(
                pipeline.resolve_pickup_eligibility(labels, entity=entity).label,
            )
            if entity == "issue" and not terminal:
                trusted = _issue_author_trust(payload)
                if trusted is None:
                    raise ValueError("unknown issue author")
                actionable = actionable and trusted
            if actionable:
                pickup = _issue_pickup(number) if entity == "issue" else _pr_pickup(number)
                actionable = pickup.admitted
                if pickup.reason:
                    detail += f" ({pickup.reason})"
            observations.append((actionable, terminal, detail))
    except (OSError, subprocess.CalledProcessError, ValueError):
        return pipeline.TargetCadenceState(None, False, f"{name}: state unknown")
    return pipeline.TargetCadenceState(
        any(row[0] for row in observations),
        all(row[1] for row in observations),
        f"{name}: " + "; ".join(row[2] for row in observations),
    )


def _observe_only_state(
    scope: OnlyScope, *, feedback: dict[tuple[str, int], str] | None = None,
    checked: Mapping[int, _ReadyPair] | None = None,
) -> pipeline.TargetCadenceState:
    """Read the tri-state dispatch eligibility of a resolved ``--only`` scope.

    Uses the scope this tick already resolved for dispatch, so cadence and
    dispatch judge the same items and the list is not expanded again. Each
    item is judged by :func:`pipeline.resolve_pickup_eligibility`, the rule
    dispatch applies, and a listed issue must still pass the issue author
    gate.

    ``terminal`` reports a *settled* scope: every item is closed or merged,
    carries ``ai:needs-human-decision`` (the human hold outranks any other
    label), carries exactly one of ``ai:ready-for-human`` or
    ``ai:max-iterations``, or is an open unlabelled issue that handed off to
    its closing PR, which this observation saw open. An item that carries only
    an unknown ``ai:`` label is parked, not settled.
    Cadence stops a settled list at once when no local engine remains;
    otherwise the list stops only through quiet heartbeats.

    Args:
        scope: The scope this tick resolved.
        feedback: Optional output for duplicate replies, from these same reads.
        checked: Clean merge pairs observed in the current tick.

    Returns:
        ``actionable`` is ``True`` when any item is dispatchable, ``False``
        when every item is proven non-dispatchable or closed, and ``None``
        when any read or payload could not be trusted. ``terminal`` is
        ``True`` only when every item is settled and every read was trusted.
    """
    name = f"--only {_only_text(scope.listed)}"
    details: list[str] = []
    actionable = False
    settled = True
    open_prs = {
        number for entity, number in scope.items if entity == "pr"
    }
    handoffs = dict(scope.closing_prs)
    try:
        # Read every item first: an issue's handoff needs its PR's state.
        payloads: list[dict] = []
        for entity, number in scope.items:
            payload = _cadence_item(entity, number, checked)
            if payload["state"] != "OPEN" and entity == "pr":
                open_prs.discard(number)
            payloads.append(payload)
        for (entity, number), payload in zip(scope.items, payloads):
            state = payload["state"]
            if state != "OPEN":
                details.append(f"{entity} #{number} {state}")
                continue
            labels = _pipeline_labels(payload)
            if labels is None:
                raise ValueError("invalid scope item labels")
            if feedback is not None:
                active = pipeline.IN_FLIGHT_LABELS.intersection(labels)
                if len(active) == 1:
                    feedback[entity, number] = next(iter(active)).removeprefix("ai:")
                if entity == "issue" and handoffs.get(number) in open_prs:
                    stage = feedback.get((entity, number), "queued")
                    feedback[entity, number] = f"{stage} (closing pr:{handoffs[number]})"
            details.append(
                f"{entity} #{number} {', '.join(sorted(labels)) or 'no ai: label'}",
            )
            settled = settled and _only_item_settled(
                labels,
                handed_off=(
                    entity == "issue" and handoffs.get(number) in open_prs
                ),
            )
            dispatchable = bool(
                pipeline.resolve_pickup_eligibility(labels, entity=entity).label,
            )
            if dispatchable and entity == "issue":
                trusted = _issue_author_trust(payload)
                if trusted is None:
                    raise ValueError("unknown issue author")
                dispatchable = trusted
            if dispatchable:
                pickup = _issue_pickup(number) if entity == "issue" else _pr_pickup(number)
                dispatchable = pickup.admitted
                if pickup.reason:
                    details[-1] += f" ({pickup.reason})"
            actionable = actionable or dispatchable
    except (OSError, subprocess.CalledProcessError, ValueError):
        return pipeline.TargetCadenceState(None, False, f"{name}: state unknown")
    return pipeline.TargetCadenceState(
        actionable, settled, f"{name}: " + "; ".join(details),
    )


# A listed item in one of these states needs a human before the pipeline can
# act on it again, so an --only run has nothing left to do for it.
_ONLY_SETTLED_LABELS = frozenset({
    pipeline.LABEL_READY_FOR_HUMAN,
    pipeline.LABEL_MAX_ITERATIONS,
})


def _only_item_settled(labels: Sequence[str], *, handed_off: bool) -> bool:
    """Return whether one open ``--only`` item is terminal or held.

    ``ai:needs-human-decision`` settles the item beside any other label,
    the same human-hold priority as target completion. Another settled label
    must stand alone, so ``ai:max-iterations`` beside an in-flight label stays
    unsettled, and an unknown ``ai:`` label never settles the item. An
    unlabelled issue is settled only when ``handed_off`` says its closing PR
    is in scope and open; that PR then decides completion.
    """
    if pipeline.LABEL_NEEDS_HUMAN in labels:
        return True
    if not labels:
        return handed_off
    return len(labels) == 1 and labels[0] in _ONLY_SETTLED_LABELS


def _issue_author_trust(metadata: object) -> bool | None:
    """Adapt the issue trust predicate for cadence's unknown-stays-warm rule.

    ``False`` means a known different author. ``None`` means unreadable author
    metadata; dispatch refuses it but cadence must not claim quiescence.
    """
    if not isinstance(metadata, dict):
        return None
    author = metadata.get("author")
    if not isinstance(author, dict):
        return None
    login = author.get("login")
    if not isinstance(login, str) or not login:
        return None
    return pipeline.trusted_issue_candidate(
        metadata, trusted_author=TRUSTED_REVIEW_AUTHOR,
    )


def _any_dispatchable_item(items: object, entity: str) -> bool:
    """Check the same live pickup policy as dispatch for each candidate.

    The issue queue has all pages. A full PR page might hide more work.
    Failed live reads raise ValueError so the caller keeps cadence warm.
    """
    if not isinstance(items, list):
        return True
    if entity == "pr" and len(items) >= _ACTIONABLE_QUEUE_SCAN_LIMIT:
        return True
    for item in items:
        if entity == "issue":
            trusted = _issue_author_trust(item)
            if trusted is None:
                raise ValueError("unknown issue author")
            if trusted and _issue_pickup(item["number"]).admitted:
                return True
            continue
        labels = _pipeline_labels(item)
        if labels is None:
            return True
        if not pipeline.resolve_pickup_eligibility(labels, entity=entity).label:
            continue
        number = item.get("number")
        if type(number) is not int or _pr_pickup(number).admitted:
            return True
    return False


def _wait_next_tick(
    seconds: int,
    stop_event: threading.Event,
    wake_event: threading.Event,
) -> tuple[bool, bool]:
    """Wait for the next tick: the full cadence interval or an earlier nudge.

    The cadence interval from :func:`pipeline.compute_next_wake` is an upper
    bound — a wake nudge (engine completion, wake-request file) ends the wait
    early. A nudge-initiated wake is held to ``LOOP_NUDGE_FLOOR_SECONDS``
    from the start of the wait so a nudge storm cannot force a hot tick loop,
    unless the scheduled cadence deadline arrives first.

    Args:
        seconds: Scheduled cadence interval from the cadence decision.
        stop_event: Set by the SIGINT/SIGTERM handler to request a clean stop.
        wake_event: Set by the wake watcher to request an early tick.

    Returns:
        ``(stopped, timer_expired)``. ``stopped`` means a stop was requested
        and the loop must exit. ``timer_expired`` means the wait ran its full
        scheduled interval — only such waits count toward the quiescent-stop
        heartbeat contract; nudge wakes must not accelerate it.
    """
    start = time.monotonic()
    scheduled_deadline = start + seconds
    nudged = wake_event.wait(seconds)
    if stop_event.is_set():
        return True, False
    if not nudged:
        return False, True
    now = time.monotonic()
    debounce_deadline = start + LOOP_NUDGE_FLOOR_SECONDS
    wait_deadline = min(scheduled_deadline, debounce_deadline)
    remaining = wait_deadline - now
    if remaining > 0 and stop_event.wait(remaining):
        return True, False
    now = time.monotonic()
    timer_expired = now >= scheduled_deadline or wait_deadline == scheduled_deadline
    return False, timer_expired


def _notify_loop_target_stop(reason: str) -> None:
    """Report the terminal target reason without claiming queue quiescence."""
    print(f"tick: {reason}", file=sys.stderr)
    try:
        os.makedirs(TICK_LOG_DIR, exist_ok=True)
        tick_log = TickLog.open(TICK_LOG_DIR)
    except (OSError, FileExistsError):
        tick_log = None
    if tick_log is not None:
        tick_log.log(
            pr=None, phase="loop", stage="", action="loop_target_stop", reason=reason,
        )
    _emit_operator_notification(title="PR pipeline target stopped", message=reason)


def _notify_loop_only_stop(reason: str) -> None:
    """Report an exhausted ``--only`` list without claiming queue quiescence.

    The reason comes from the tick's own cadence decision, so it already names
    the list and any human-held slots. Work outside the list may still be
    queued; the event name keeps that stop distinct from a drained backlog.
    """
    print(f"tick: {reason}", file=sys.stderr)
    try:
        os.makedirs(TICK_LOG_DIR, exist_ok=True)
        tick_log = TickLog.open(TICK_LOG_DIR)
    except (OSError, FileExistsError):
        tick_log = None
    if tick_log is not None:
        tick_log.log(
            pr=None, phase="loop", stage="", action="loop_only_stop", reason=reason,
        )
    _emit_operator_notification(title="PR pipeline --only list done", message=reason)


def _notify_loop_quiescent_stop(held_items: Sequence[str] = ()) -> None:
    """Notify the operator that loop mode stopped after quiescence."""
    reason = "PR pipeline loop stopped after consecutive quiescent heartbeats"
    if held_items:
        reason += f"; awaiting human decision: {', '.join(held_items)}"
    print(f"tick: {reason}", file=sys.stderr)
    try:
        os.makedirs(TICK_LOG_DIR, exist_ok=True)
        tick_log = TickLog.open(TICK_LOG_DIR)
    except (OSError, FileExistsError):
        tick_log = None
    if tick_log is not None:
        tick_log.log(
            pr=None, phase="loop", stage="", action="loop_quiescent_stop",
            reason=reason,
        )
    _emit_operator_notification(
        title="PR pipeline stopped",
        message=reason,
    )


def _emit_operator_notification(*, title: str, message: str) -> None:
    """Emit a best-effort macOS operator notification.

    Bounded, because stall reporting made this reachable from the wake-watcher
    thread: an ``osascript`` that never returns would park that thread
    mid-poll and silently end stall scans, completion nudges, and
    wake-request consumption for the life of the loop process. ``OSError``
    cannot catch a hang, so the bound is the timeout. Expiry is swallowed like
    every other notification failure — the tick-log entry is already written
    by the time this runs.

    Args:
        title: Notification title.
        message: Notification body.
    """
    if platform.system() != "Darwin":
        return
    safe_title = title.replace('"', r"\"")
    safe_message = message.replace('"', r"\"")
    script = f'display notification "{safe_message}" with title "{safe_title}"'
    try:
        subprocess.run(
            ["osascript", "-e", script],
            capture_output=True,
            check=False,
            timeout=OPERATOR_NOTIFICATION_TIMEOUT_SECONDS,
        )
    except (OSError, subprocess.TimeoutExpired):
        pass


def _run_tick_body(
    tick_log: TickLog | None,
    parsed_target: tuple[str, int] | None,
    impl_engine: str,
    model: str = "",
    review_model: str = "",
    review_effort: str = "",
    permission_mode: str = "auto",
    trusted_author: str = "",
    *,
    count_quiescent_heartbeat: bool = True,
    config: pipeline.ResolvedConfig | None = None,
    quiescent_stop_after: int | None = None,
    only: tuple[tuple[str, int], ...] | None = None,
    only_loop: _OnlyLoop | None = None,
) -> TickOutcome:
    """Run the HARVEST → DISPATCH → Summary body of a tick.

    Extracted from ``main()`` so the try/except wrapper in ``main()``
    catches unexpected exceptions without catching intentional early returns.

    ``only`` bounds new launches and skips Goal closure. HARVEST, stale-label
    reconciliation and occupancy stay global, so unlisted engines are still reaped
    and free their admission slots. The list is expanded once, after that
    custody work, and the same :class:`OnlyScope` feeds all three dispatchers
    and the cadence report. If the expansion read fails, the tick has
    already harvested; it then starts no engine, logs
    ``only_scope_unreadable``, and stays warm. The next tick reads again.

    Args:
        tick_log: Tick log handle, or ``None``.
        parsed_target: Parsed target tuple, or ``None`` for full scan.
        impl_engine: Engine for implementation dispatch.
        model: Model override for implementer and fixer engines.
        review_model: Model override for the reviewer engine.
        review_effort: Reasoning-effort override for the reviewer engine.
        permission_mode: Engine ``--permission-mode`` for implementer and
            fixer engines (``"auto"`` or ``"dontAsk"``).
        trusted_author: The operator login this tick resolved and validated,
            forwarded to the reviewer dispatch so admission uses the identity
            startup checked.
        count_quiescent_heartbeat: Whether a quiescent observation from this
            tick counts toward the consecutive-heartbeat stop. Only the
            in-process loop passes ``False``, for a nudge-initiated tick that
            followed no scheduled interval. See
            :func:`_advance_quiescent_counter`.
        quiescent_stop_after: Optional test override shared with the loop.
        config: The configuration the startup gate validated. Every stage
            reads its deadlines, stall limits, round limit, cooldowns, fixer
            route and cadence from it. ``None`` — direct callers only — runs
            the shipped defaults with the fixer on the implementer's route.
        only_loop: Native controller that checks requests before a final stop.
        only: Parsed ``--only`` list, or ``None``. Mutually exclusive with
            ``parsed_target``.

    Returns:
        Exit status and the exact cadence supplied to both summary outputs.
    """
    tuning = config if config is not None else _SHIPPED_CONFIG
    fix_engine, fix_model = (
        (config.fix_engine, config.fix_model) if config is not None
        else (impl_engine, model)
    )
    # Blank is "no override": claude keeps its inherited effort, claude-ds max.
    effort, fix_effort = (
        (config.effort, config.fix_effort) if config is not None else ("", "")
    )
    cadence = tuning.cadence()
    if quiescent_stop_after is not None:
        cadence["quiescent_stop_after"] = quiescent_stop_after
    max_in_flight = tuning.max_in_flight
    # Each scope owns one quiet streak: the queue, a positional target, or
    # the listed set. Every reset below touches only this tick's own scope.
    counter_scope: tuple[str, int] | str | None = (
        _only_counter_scope(only) if only is not None else parsed_target
    )
    # Every list-run cadence reason names the list, including the failure
    # paths that end before the list's items are observed.
    unobserved_scope = f"--only {_only_text(only)}: not observed" if only else None
    try:
        stage_targets = _resolve_stage_targets(parsed_target)
    except (subprocess.CalledProcessError, ValueError) as exc:
        if tick_log:
            tick_log.log(
                pr=parsed_target[1] if parsed_target else None,
                phase="target",
                stage="all",
                action="target_resolution_failed",
                reason=str(exc),
            )
        _write_quiescent_counter(0, parsed_target)
        tick_state = pipeline.derive_tick_state(status="FAILED")
        decision = pipeline.compute_next_wake(
            in_flight_count=None, has_actionable_queue=None, at_capacity=None,
            **cadence,
        )
        _log_tick_summary(tick_log, False, tick_state=tick_state, cadence=decision)
        _print_summary(tick_log, False, tick_state=tick_state, cadence=decision)
        return TickOutcome(1, decision)
    if tick_log and parsed_target is not None:
        # Scope evidence for the status dashboard banner.
        scoped = [parsed_target]
        for stage in ("reviewer", "fixer"):
            if stage_targets[stage] is not None and stage_targets[stage] not in scoped:
                scoped.append(stage_targets[stage])
        tick_log.log(
            pr=None, phase="target", stage="all", action="target_scope_resolved",
            reason=f"target {_only_token(parsed_target)}",
            details={
                "target": _only_token(parsed_target),
                "scope": [_only_token(item) for item in scoped],
            },
        )

    # Also reap on timed ticks if the advisory watcher could not start or died.
    _reap_engine_children()

    # Phase 0: Surface retained scratch dirs so orphaned state is visible.
    _surface_retained_scratch_dirs(WT_ROOT, tick_log)

    # Phase 0b: Surface engines that are alive but no longer producing. This
    # runs in *both* loop paths — the `--loop` watcher polls the same scan
    # every 5s to shorten the sleep, but one-shot ticks scheduled from the
    # `tick-cadence:` line have no watcher at all, and that is the mode
    # SKILL.md prescribes. The shared on-disk episode memory is what keeps the
    # two callers from double-reporting. It runs before HARVEST so the verdict
    # describes the state the operator's tick actually found, and its return
    # value is discarded: a nudge only means anything to a sleep, and a
    # one-shot tick has none.
    _scan_stalled_engines_safely(set())

    # Phase 1: HARVEST — reap finished engines.
    reviewers_ok = harvest_reviewers(
        tick_log, stage_targets["reviewer"],
        max_iterations=tuning.max_iterations, approved_reviewers=tuning.approved_reviewers,
    )
    implementers_ok = harvest_implementers(
        tick_log, stage_targets["implementer"],
        transient_cooldown_seconds=tuning.transient_cooldown_seconds,
        transient_cooldown_reset_buffer_seconds=(
            tuning.transient_cooldown_reset_buffer_seconds
        ),
    )
    confirmations = _FixerConfirmations()
    fixers_ok = harvest_fixers(
        tick_log, stage_targets["fixer"], confirmations=confirmations,
        approved_reviewers=tuning.approved_reviewers,
        transient_cooldown_seconds=tuning.transient_cooldown_seconds,
        transient_cooldown_reset_buffer_seconds=(
            tuning.transient_cooldown_reset_buffer_seconds
        ),
    )
    reconcile_ok = reviewers_ok and implementers_ok and fixers_ok

    # Phase 1b: Reconcile stale in-flight labels (no local marker).
    # Runs even when reconcile_ok is False — stale labels are part of
    # the problem that causes over-counting.
    try:
        auth_labels = read_authoritative_in_flight_labels()
    except (subprocess.CalledProcessError, ValueError):
        auth_labels = []
    if auth_labels:
        # Build set of local marker (kind, number) pairs.
        local_markers: set[tuple[str, int]] = set()
        marker_scan_ok = True
        try:
            marker_entries = os.listdir(WT_ROOT)
        except OSError:
            marker_entries = []
            marker_scan_ok = False
            if tick_log:
                tick_log.log(
                    pr=None,
                    phase="harvest",
                    stage="",
                    action="stale_reconcile_skipped",
                    reason="os.listdir(WT_ROOT) failed; "
                           "local marker set untrustworthy",
                )
        for me in marker_entries:
            if me.startswith("pr-"):
                marker_path = os.path.join(WT_ROOT, me, "dispatch.json")
                if os.path.isfile(marker_path):
                    try:
                        num = int(me.split("-", 1)[1])
                        local_markers.add(("pr", num))
                    except ValueError:
                        pass
            elif me.startswith("issue-"):
                marker_path = os.path.join(WT_ROOT, me, "dispatch.json")
                if os.path.isfile(marker_path):
                    try:
                        num = int(me.split("-", 1)[1])
                        local_markers.add(("issue", num))
                    except ValueError:
                        pass
        if marker_scan_ok:
            stale_refs: list[dict[str, object]] = []
            for ref in auth_labels:
                stale_target = stage_targets["implementer"]
                if ref.label == pipeline.LABEL_REVIEWING:
                    stale_target = stage_targets["reviewer"]
                elif ref.label == pipeline.LABEL_FIXING:
                    stale_target = stage_targets["fixer"]
                if stale_target is not None:
                    target_kind, target_number = stale_target
                    if (ref.kind, ref.number) != (target_kind, target_number):
                        continue
                if (ref.kind, ref.number) not in local_markers:
                    stale_refs.append({
                        "kind": ref.kind,
                        "number": ref.number,
                        "label": ref.label,
                    })
            if stale_refs:
                _reconcile_stale_in_flight_labels(stale_refs, tick_log)

    # Phase 2: DISPATCH — launch new engines for eligible items.
    # Gated on reconcile_ok: a failed harvest enumeration means the in-flight
    # picture is incomplete and launching risks over-admission (Invariant 5).
    # Re-read authoritative in-flight labels for per-item *eligibility* — not
    # for the spend cap, which counts local markers alone. Each dispatcher
    # skips an item already at an in-flight label and appends the engines it
    # launches, so all three share one view of what this tick has taken.
    # Phase 1b already read them for stale reconciliation, but that
    # may have removed or escalated labels, so we re-read for accuracy.
    if not reconcile_ok:
        if tick_log:
            tick_log.log(
                pr=None, phase="dispatch", stage="all",
                action="skip_reconcile_failed",
                reason="reconciliation or authoritative in-flight state untrustworthy",
                details={
                    "reviewers_ok": reviewers_ok,
                    "implementers_ok": implementers_ok,
                    "fixers_ok": fixers_ok,
                },
            )
        tick_state = pipeline.derive_tick_state(status="FAILED")
        decision = pipeline.compute_next_wake(
            in_flight_count=None,
            has_actionable_queue=None,
            at_capacity=None,
            scope_description=unobserved_scope,
            **confirmations.pace(cadence),
        )
        _write_quiescent_counter(0, counter_scope)
        _log_tick_summary(
            tick_log, reconcile_ok, tick_state=tick_state, cadence=decision,
        )
        _print_summary(
            tick_log, reconcile_ok, tick_state=tick_state, cadence=decision,
        )
        return TickOutcome(1, decision)

    # Phase 1c: resolve the --only scope once, after custody work. A failed
    # read cannot strand unlisted engines — HARVEST and stale reconciliation
    # above already ran globally — so it only withholds new launches.
    only_scope: OnlyScope | None = None
    if only is not None:
        try:
            only_scope = _resolve_only_scope(only)
        except (subprocess.CalledProcessError, ValueError) as exc:
            reason = str(exc) or type(exc).__name__
            if isinstance(exc, subprocess.CalledProcessError):
                reason = f"GitHub read failed: {reason}"
            if tick_log:
                tick_log.log(
                    pr=None, phase="dispatch", stage="all",
                    action="only_scope_unreadable",
                    reason=f"--only scope expansion failed; no engine started: {reason}",
                    details={"only": [_only_token(item) for item in only]},
                )
            tick_state = pipeline.derive_tick_state(status="PARTIAL")
            decision = pipeline.compute_next_wake(
                in_flight_count=None, has_actionable_queue=None, at_capacity=None,
                scope_description=unobserved_scope,
                **confirmations.pace(cadence),
            )
            _write_quiescent_counter(0, counter_scope)
            _log_tick_summary(
                tick_log, reconcile_ok, tick_state=tick_state, cadence=decision,
            )
            _print_summary(
                tick_log, reconcile_ok, dispatch_skipped=True,
                skip_reason="--only scope unreadable",
                tick_state=tick_state, cadence=decision,
            )
            return TickOutcome(2, decision)
        if tick_log:
            tick_log.log(
                pr=None, phase="dispatch", stage="all",
                action="only_scope_resolved",
                reason=f"--only {_only_text(only_scope.listed)}",
                details={
                    "only": [_only_token(item) for item in only_scope.listed],
                    "scope": [_only_token(item) for item in only_scope.items],
                },
            )

    # Check the installed guidance once, before any stage creates a worktree or
    # touches a label. A stage whose docs are unreadable is held for this tick
    # and its items keep their eligible labels. HARVEST and stale-label
    # recovery have already run above and do not read these docs.
    guidance_blocked = _guidance_blocked_stages(stage_targets, tick_log)

    authoritative_in_flight: list[pipeline.InFlightRef] | None = None
    try:
        authoritative_in_flight = read_authoritative_in_flight_labels()
    except (subprocess.CalledProcessError, ValueError):
        # Fail-closed: if we cannot read in-flight state, refuse to launch
        # new engines rather than risk over-admission.
        authoritative_in_flight = None

    if authoritative_in_flight is not None:
        if parsed_target is None and only is None:
            _close_completed_goals(tick_log)
        dispatch_items = only_scope.items if only_scope is not None else None
        checked = None if "fixer" in guidance_blocked else _refresh_ready_queue(
            stage_targets["fixer"], dispatch_items, authoritative_in_flight,
            tick_log, tuning.approved_reviewers,
        )
        # All three stages admit against the one cap startup validated, over
        # this machine's dispatch markers
        if "reviewer" not in guidance_blocked:
            dispatch_reviewers(
                tick_log=tick_log, target=stage_targets["reviewer"],
                authoritative_in_flight=authoritative_in_flight,
                review_model=review_model,
                review_effort=review_effort,
                first_review=("explicit_effort" if dict(tuning.route_sources).get("review_effort") == "cli"
                              else tuning.first_review),
                trusted_author=trusted_author,
                approved_reviewers=tuning.approved_reviewers,
                max_in_flight=max_in_flight,
                timeout_seconds=tuning.review_timeout_seconds,
                stall_seconds=tuning.engine_stall_seconds,
                stall_startup_grace_seconds=tuning.engine_stall_startup_grace_seconds,
                only=dispatch_items,
            )
        if "implementer" not in guidance_blocked:
            dispatch_implementers(
                tick_log=tick_log, target=stage_targets["implementer"],
                authoritative_in_flight=authoritative_in_flight,
                impl_engine=impl_engine,
                model=model,
                effort=effort,
                permission_mode=permission_mode,
                max_in_flight=max_in_flight,
                timeout_seconds=tuning.implementer_timeout_seconds,
                stall_seconds=tuning.engine_stall_seconds,
                stall_startup_grace_seconds=tuning.engine_stall_startup_grace_seconds,
                only=dispatch_items,
            )
        if "fixer" not in guidance_blocked:
            dispatch_fixers(
                tick_log=tick_log, target=stage_targets["fixer"],
                authoritative_in_flight=authoritative_in_flight,
                impl_engine=fix_engine,
                model=fix_model,
                effort=fix_effort,
                permission_mode=permission_mode,
                max_in_flight=max_in_flight,
                timeout_seconds=tuning.fixer_timeout_seconds,
                stall_seconds=tuning.engine_stall_seconds,
                stall_startup_grace_seconds=tuning.engine_stall_startup_grace_seconds,
                only=dispatch_items,
                approved_reviewers=tuning.approved_reviewers,
                max_iterations=tuning.max_iterations,
            )
    else:
        if tick_log:
            tick_log.log(
                pr=None, phase="dispatch", stage="all",
                action="skip_auth_labels_failed",
                reason="authoritative in-flight labels unavailable or invalid",
            )
        tick_state = pipeline.derive_tick_state(status="PARTIAL")
        decision = pipeline.compute_next_wake(
            in_flight_count=None,
            has_actionable_queue=None,
            at_capacity=None,
            scope_description=unobserved_scope,
            **confirmations.pace(cadence),
        )
        _write_quiescent_counter(0, counter_scope)
        _log_tick_summary(
            tick_log, reconcile_ok, tick_state=tick_state, cadence=decision,
        )
        _print_summary(
            tick_log, reconcile_ok, dispatch_skipped=True,
            tick_state=tick_state, cadence=decision,
        )
        return TickOutcome(2, decision)

    # Phase 3: Summary — compute post-dispatch state for the tick-state line.
    target_state = (
        _observe_target_state(parsed_target, checked=checked) if parsed_target is not None else None
    )
    # The list's cadence observes the scope dispatch just used; it does not
    # expand the list a second time. Occupancy stays global.
    only_state = None
    if only_scope is not None:
        feedback = only_loop.feedback if only_loop is not None else None
        only_state = _observe_only_state(only_scope, feedback=feedback, checked=checked)
    in_flight_count, has_queue, held_items = _compute_post_dispatch_state(
        parsed_target, target_state=target_state, only_state=only_state,
    )
    if checked is None and has_queue is not True:
        has_queue = None
        if target_state:
            target_state = pipeline.TargetCadenceState(None, False, target_state.description + " (merge check pending)")
        if only_state:
            only_state = pipeline.TargetCadenceState(None, False, only_state.description + " (merge check pending)")
    # A pending harvest is actionable without a running engine. A later
    # terminal target observation still takes precedence over that work.
    if confirmations.pending and has_queue is False and not (target_state and target_state.terminal):
        has_queue = True
    tick_state = pipeline.derive_tick_state(
        status="PARTIAL" if guidance_blocked else "ok",
        in_flight_count=in_flight_count,
        has_actionable_queue=has_queue,
        held_count=len(held_items) if in_flight_count is not None else None,
    )

    # Phase 3a: Cadence — compute next-wake interval from in-flight state.
    nearest_deadline_s = _compute_nearest_deadline_s()
    is_quiescent = tick_state.quiescent == "true"
    prior_quiescent = _advance_quiescent_counter(
        is_quiescent=is_quiescent,
        count_heartbeat=count_quiescent_heartbeat,
        target=counter_scope,
    )
    decision = pipeline.compute_next_wake(
        in_flight_count=in_flight_count,
        nearest_deadline_s=nearest_deadline_s,
        has_actionable_queue=has_queue,
        at_capacity=(
            in_flight_count is not None and in_flight_count >= max_in_flight
        ),
        is_quiescent=is_quiescent,
        consecutive_quiescent_ticks=prior_quiescent,
        count_quiescent_heartbeat=count_quiescent_heartbeat,
        held_items=held_items,
        target_state=target_state,
        scope_description=only_state.description if only_state is not None else None,
        scope_settled=only_state is not None and only_state.terminal,
        **confirmations.pace(cadence),
    )

    # Commit a stop only for the list we observed. Check pending requests
    # before emitting either summary so neither advertises a premature stop.
    if decision.stop and only_loop is not None and only_loop.accept_pending():
        decision = pipeline.CadenceDecision(
            0, False, f"--only {_only_text(only_loop.targets)}: list extended → wake now",
        )

    _log_tick_summary(
        tick_log, reconcile_ok, tick_state=tick_state, cadence=decision,
    )
    _print_summary(
        tick_log, reconcile_ok, guidance_blocked=bool(guidance_blocked),
        tick_state=tick_state, cadence=decision,
    )

    return TickOutcome(2 if guidance_blocked else 0, decision, held_items)


def _log_tick_summary(
    tick_log: TickLog | None,
    reconcile_ok: bool,
    tick_state: pipeline.TickState | None = None,
    cadence: pipeline.CadenceDecision | None = None,
) -> None:
    """Append a per-tick summary entry with aggregated action counts.

    Reads back the current tick's log entries and counts actions so the
    summary is a self-contained roll-up — no need to thread counters through
    every harvest/dispatch function.

    Args:
        tick_log: Tick log handle, or ``None``.
        reconcile_ok: Whether harvest reconciliation succeeded.
        tick_state: Machine-readable tick state, or ``None`` to omit.
        cadence: Cadence decision for the next wake, or ``None`` to omit.
    """
    if tick_log is None:
        return
    entries = tick_log.tail()
    counts: dict[str, int] = {}
    for entry in entries:
        action = str(entry.get("action", ""))
        counts[action] = counts.get(action, 0) + 1
    details: dict[str, object] = {
        "reconcile_ok": reconcile_ok,
        "total_entries": len(entries),
        "launched": counts.get("launch", 0),
        "harvested": counts.get("harvest", 0),
        "skipped": counts.get("skip", 0),
        "escalated": counts.get("escalate", 0) + counts.get("kill_escalate", 0),
        "reverted": counts.get("revert", 0),
    }
    if tick_state is not None:
        details["tick_state"] = {
            "status": tick_state.status,
            "in_flight": tick_state.in_flight,
            "queue": tick_state.queue,
            "quiescent": tick_state.quiescent,
            "held": tick_state.held,
        }
    if cadence is not None:
        details["cadence"] = {
            "next_wake_seconds": cadence.next_wake_seconds,
            "stop": cadence.stop,
            "reason": cadence.reason,
        }
    tick_log.log(
        pr=None, phase="summary", stage="", action="tick_complete",
        reason="",
        details=details,
    )


def _print_summary(
    tick_log: TickLog | None,
    reconcile_ok: bool = True,
    *,
    dispatch_skipped: bool = False,
    guidance_blocked: bool = False,
    skip_reason: str = "auth labels read failed",
    tick_state: pipeline.TickState | None = None,
    cadence: pipeline.CadenceDecision | None = None,
) -> None:
    """Print a human-readable summary and machine-readable state lines."""
    if not reconcile_ok:
        status = "FAILED (dispatch skipped: reconcile failed)"
    elif dispatch_skipped:
        status = f"PARTIAL (dispatch skipped: {skip_reason})"
    elif guidance_blocked:
        status = "PARTIAL (dispatch blocked: installed guidance unreadable)"
    else:
        status = "ok"
    print(f"Tick complete. Status: {status}", file=sys.stderr)
    if tick_state is not None:
        print(tick_state.format_line(), file=sys.stderr)
    if cadence is not None:
        print(cadence.format_line(), file=sys.stderr)
    if tick_log:
        print(f"Log: {tick_log.path}", file=sys.stderr)
    sys.stderr.flush()


class CliArgs(TypedDict):
    """Parsed tick CLI arguments."""

    target: str | None
    only: str
    impl_engine: str
    model: str
    fix_engine: str
    fix_model: str
    effort: str
    fix_effort: str
    review_model: str
    review_effort: str
    permission_mode: str
    loop: bool


# Flags that take a value, mapped to their CliArgs key.
_VALUE_FLAGS = {
    "--only": "only",
    "--impl-engine": "impl_engine",
    "--impl-model": "model",
    "--model": "model",
    "--fix-engine": "fix_engine",
    "--fix-model": "fix_model",
    "--impl-effort": "effort",
    "--effort": "effort",
    "--fix-effort": "fix_effort",
    "--review-model": "review_model",
    "--review-effort": "review_effort",
    "--permission-mode": "permission_mode",
}


def parse_cli_args(argv: list[str]) -> CliArgs:
    """Parse tick CLI arguments.

    Supports ``--loop``, the value flags in :data:`_VALUE_FLAGS` in both
    ``--flag value`` and ``--flag=value`` form, and at most one positional
    target. ``--only`` and a positional target are mutually exclusive.

    Args:
        argv: Arguments without the program name (i.e. ``sys.argv[1:]``).

    Returns:
        The parsed arguments. Unset value flags are ``""``, which each
        consumer reads as "use the operator's own default".

    Raises:
        SystemExit: When a value flag is given without a usable value —
            nothing follows it, the next token is another flag, or the value
            is empty — or when ``--permission-mode`` is not one of the
            supported modes. Failing here, before any state transition, is
            what keeps a typo'd flag from crashing the tick mid-dispatch.
            Also raised for a malformed or repeated ``--only`` list, a
            second positional target, or ``--only`` combined with a
            positional target: a silently replaced or narrowed scope would
            dispatch a different set than the operator asked for.
    """
    values: dict[str, str] = dict.fromkeys(_VALUE_FLAGS.values(), "")
    seen_flags: set[str] = set()
    alias_values: dict[str, str] = {}
    target: str | None = None
    loop = False

    def set_value(flag: str, value: str) -> None:
        # Repeating one spelling keeps its last-value behavior. Different
        # spellings of an implementer setting must agree within this CLI layer.
        counterparts = {
            "--model": "--impl-model", "--impl-model": "--model",
            "--effort": "--impl-effort", "--impl-effort": "--effort",
        }
        other = counterparts.get(flag)
        if other in alias_values and alias_values[other].strip() != value.strip():
            print(f"tick: conflicting {flag} and {other} aliases", file=sys.stderr)
            raise SystemExit(1)
        alias_values[flag] = value
        # A second --only would silently replace the first priority statement.
        if flag == "--only" and flag in seen_flags:
            print(f"tick: {flag} given more than once", file=sys.stderr)
            raise SystemExit(1)
        seen_flags.add(flag)
        values[_VALUE_FLAGS[flag]] = value

    i = 0
    while i < len(argv):
        arg = argv[i]
        if arg == "--loop":
            loop = True
            i += 1
            continue

        if arg in _VALUE_FLAGS:
            # A following flag is a missing value, not the value: consuming
            # it would both mis-set this flag and silently drop the other one
            # (`--review-effort --loop` → effort "--loop", loop off). No
            # legitimate model, effort, engine, or target starts with a dash.
            value = argv[i + 1] if i + 1 < len(argv) else ""
            if not value or value.startswith("-"):
                print(f"tick: {arg} requires a value", file=sys.stderr)
                raise SystemExit(1)
            set_value(arg, value)
            i += 2
            continue

        prefixed = next(
            (f for f in _VALUE_FLAGS if arg.startswith(f"{f}=")), None
        )
        if prefixed is not None:
            value = arg.split("=", 1)[1]
            # "" is the sentinel for "use the operator's default", so an
            # empty --flag= must not masquerade as an explicit choice.
            if not value:
                print(f"tick: {prefixed} requires a value", file=sys.stderr)
                raise SystemExit(1)
            set_value(prefixed, value)
            i += 1
            continue

        # A second positional used to replace the first silently, so
        # `--loop '#101' pr:66` ran pr:66 alone. Refuse it instead.
        if target is not None:
            print(
                "tick: only one positional target is allowed "
                f"(got {target!r} and {arg!r}); use --only for a list",
                file=sys.stderr,
            )
            raise SystemExit(1)
        target = arg
        i += 1

    # Both modes skip Goal closure. Only a positional target scopes HARVEST
    # as well as DISPATCH. Accepting both would leave the harvest scope to
    # whichever one a reader noticed, so neither wins.
    if values["only"] and target is not None:
        print(
            "tick: --only and a positional target are mutually exclusive "
            f"(got --only {values['only']!r} and target {target!r})",
            file=sys.stderr,
        )
        raise SystemExit(1)
    if values["only"]:
        _parse_only_list(values["only"])

    # "" means the flag was not typed, which is what lets the operator's
    # configured permission_mode apply. Defaulting it here would make every
    # invocation look like an explicit --permission-mode auto and shadow
    # the config layer entirely.
    permission_mode = values["permission_mode"]
    if permission_mode and permission_mode not in ("dontAsk", "auto"):
        print(
            f"tick: --permission-mode must be 'dontAsk' or 'auto', "
            f"got {permission_mode!r}",
            file=sys.stderr,
        )
        raise SystemExit(1)

    # Every route flag stays "" unless typed, for the same reason: the tick
    # resolves the operator's configured route (and validates a typed one) at
    # startup, and a default here would shadow that configuration.
    return {
        "target": target,
        "only": values["only"],
        "impl_engine": values["impl_engine"],
        "model": values["model"],
        "fix_engine": values["fix_engine"],
        "fix_model": values["fix_model"],
        "effort": values["effort"],
        "fix_effort": values["fix_effort"],
        "review_model": values["review_model"],
        "review_effort": values["review_effort"],
        "permission_mode": permission_mode,
        "loop": loop,
    }


if __name__ == "__main__":  # pragma: no cover
    # Read-only reporting runs before the tick CLI, without a lock or state
    # transition. The status dashboard calls engine-progress on every render.
    if _IS_CONFIG_COMMAND:
        raise SystemExit(_cmd_config(sys.argv[2:]))
    if sys.argv[1:2] == ["engine-progress"]:
        raise SystemExit(_cmd_engine_progress(sys.argv[2:]))
    if sys.argv[1:2] == ["loop-status"]:
        raise SystemExit(_cmd_loop_status(sys.argv[2:]))
    if sys.argv[1:2] == ["enqueue"]:
        raise SystemExit(_cmd_enqueue(sys.argv[2:]))
    cli_args = parse_cli_args(sys.argv[1:])
    raise SystemExit(
        main(
            target=cli_args["target"],
            only=cli_args["only"],
            impl_engine=cli_args["impl_engine"],
            model=cli_args["model"],
            fix_engine=cli_args["fix_engine"],
            fix_model=cli_args["fix_model"],
            effort=cli_args["effort"],
            fix_effort=cli_args["fix_effort"],
            review_model=cli_args["review_model"],
            review_effort=cli_args["review_effort"],
            permission_mode=cli_args["permission_mode"],
            loop=cli_args["loop"],
        )
    )
