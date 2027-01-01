"""Select, verify and activate the pr-pipeline revision that an operator runs.

One operator setting selects a channel: ``stable`` follows published releases,
``edge`` follows verified commits on the upstream main branch. Each activated
revision is a complete, separate copy of the repository, so its skills,
prompts, launcher commands and runtime always change together:

    <operator config directory>/channels/
        state.json          which revision each channel runs, and its evidence
        revisions/<sha>/    one complete tree; never edited after activation
        checked/<name>/     links to a release that cannot refuse a stale tick,
                            with checked tick and status entry points
        update.lock         serializes updates, rollbacks and selection writes

``state.json`` is replaced atomically and is the only record that activates a
revision. An update that stops earlier leaves the previous revision in effect.

``install-launcher.sh`` copies this file next to the launcher, outside every
revision, so an update or a rollback never depends on the revision it replaces.
It therefore imports the standard library only. See the operator guide,
``skills/tick/README.md`` "Release channels".
"""

from __future__ import annotations

import argparse
import contextlib
import dataclasses
import datetime as dt
import fcntl
import hashlib
import json
import os
import platform
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import time
import tomllib
from collections.abc import Callable, Iterator, Mapping, Sequence
from pathlib import Path
from typing import Any

UPSTREAM = "kwuBuild/pr-pipeline"
UPSTREAM_URL = f"https://github.com/{UPSTREAM}.git"
PLUGIN_ID = "pr-pipeline@pr-pipeline"
STABLE, EDGE = "stable", "edge"
CHANNELS = (STABLE, EDGE)
POLICY_PATH = "skills/tick/required-checks.json"

HOME_ENV = "PR_PIPELINE_HOME"
# The launcher and the loop also set HOME_ENV, to hand their selection to the
# next process. They set this one to the same value, so that it is not a pin.
SELECTED_ENV = "PR_PIPELINE_SELECTED"
CONFIG_ENV = "PR_PIPELINE_CONFIG"
CLAUDE_CONFIG_DIR_ENV = "CLAUDE_CONFIG_DIR"
CONFIG_RELATIVE = ("pr-pipeline", "config.toml")

SKILLS = ("tick", "status", "setup")
# These read or extend a running loop, so they use the revision it runs.
LOOP_HELPERS = ("enqueue", "status", "events", "monitor")
TICK_HELPERS = ("enqueue", "engine-progress", "loop-status")
CHANNEL_CODE = "skills/tick/lib/channels.py"
TICK_CODE = "skills/tick/lib/tick.py"
# Only the root that _checked_root builds has this file.
_CHECKED_CODE = "skills/tick/channel/channels.py"

_SHA = re.compile(r"[0-9a-f]{40}")
_VERSION = re.compile(r"\d+\.\d+\.\d+")
_REPO = re.compile(r"[A-Za-z0-9][A-Za-z0-9-]*/[A-Za-z0-9._-]+")
_EARLIER_LIMIT = 10
_LOCK_SECONDS = 120
_API_SECONDS = 60
_FETCH_SECONDS = 300
_HOST_SECONDS = 20
# The bootstrap cannot import a candidate to discover its dependencies.
# Include the files loaded only on first dispatch, after the startup probe.
_REQUIRED_FILES = (
    ".claude-plugin/plugin.json", "skills/definition-of-done/references/why.md",
    *(f"skills/{name}/SKILL.md" for name in (
        *SKILLS, "definition-of-done", "review-response-hygiene", "automation-control-plane-review",
        "durability-boundary-review", "loop-cadence-contract-review")),
    "skills/setup/setup.sh", "skills/setup/lib/setup_flow.py",
    *(f"skills/status/{name}" for name in (
        "status.sh", "events.sh", "events.py", "monitor.py", "monitor.html")),
    *(f"skills/tick/{name}" for name in (
        "tick.sh", "pr-pipeline.sh", "install-launcher.sh", "resolve-python.sh", "resolve-target.sh",
        "preflight.sh", "preflight-probe-schema.json", "config.toml", "engine_wrapper.py", "review-schema.json")),
    *(f"skills/tick/lib/{name}.py" for name in (
        "tick", "pipeline", "process_control", "status_evidence", "labels", "adopt", "engine_usage",
        "claude_stream_wrapper", "codex_write_wrapper", "discussion_context", "native_skills", "publication",
        "review_reports", "fixer_reports", "reviewer_observability", "reviewer_sandbox")),
    *(f"skills/tick/lib/prompts/{name}" for name in (
        "implementer.txt", "reviewer.txt", "fixer.txt", "pr-body-contract.md")),
)
_CHANNEL_FILES = ("plugin.json", CHANNEL_CODE, "skills/tick/lib/codex_version.py",
                  "skills/tick/lib/review_workspace.py", "skills/tick/lib/review_compare.py")
# Variables that would redirect Git from the staging repository to another one.
_GIT_LOCATION = (
    "GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_COMMON_DIR", "GIT_NAMESPACE",
    "GIT_OBJECT_DIRECTORY", "GIT_ALTERNATE_OBJECT_DIRECTORIES", "GIT_PREFIX",
)
# How each host gets a newer version.
HOST_REFRESH = {
    "Claude Code": "run /plugin marketplace update pr-pipeline and /plugin update pr-pipeline, "
                   "then restart Claude Code",
    "Codex": "run codex plugin marketplace upgrade pr-pipeline and codex plugin add "
             "pr-pipeline@pr-pipeline, then start a new session",
}
# How each host gets newer files under the version that it already has. Claude
# Code's own update compares only the version, so the plugin must be installed again.
HOST_INSTALL = {
    "Claude Code": ("claude plugin marketplace update pr-pipeline",
                    "claude plugin uninstall pr-pipeline@pr-pipeline",
                    "claude plugin install pr-pipeline@pr-pipeline"),
    "Codex": ("codex plugin marketplace upgrade pr-pipeline",
              "codex plugin add pr-pipeline@pr-pipeline"),
}


class ChannelError(Exception):
    """A reason, for the operator, that a channel operation did not happen."""


class _UnreadableState(ChannelError):
    """``state.json`` cannot say which revisions the operator activated."""


# --- Operator configuration ---


def config_location() -> tuple[Path, str]:
    """Return the operator config path and why an override of it is refused.

    ``$PR_PIPELINE_CONFIG`` names the file outright. Otherwise it is under the
    Claude home, ``$CLAUDE_CONFIG_DIR`` or ``~/.claude``. Both variables must be
    absolute: a relative one would name a different file per working directory,
    and an engine's working directory is a checkout of the work under review.
    On a problem the path is the default location, and the caller must not
    read it: it is not the file that was named.
    """
    default = Path.home() / ".claude" / Path(*CONFIG_RELATIVE)
    for name, what, relative in ((CONFIG_ENV, "file", ()),
                                 (CLAUDE_CONFIG_DIR_ENV, "directory", CONFIG_RELATIVE)):
        value = os.environ.get(name, "").strip()
        if value and not Path(value).is_absolute():
            return default, (
                f"${name}: {value!r} is relative — name the {what} by absolute "
                "path, or a change of working directory changes which config is read"
            )
        if value:
            return Path(value).joinpath(*relative), ""
    return default, ""


@contextlib.contextmanager
def _exclusive(path: Path, busy: str) -> Iterator[None]:
    """Let one writer in at a time. The kernel releases the lock if it dies."""
    deadline = time.monotonic() + _LOCK_SECONDS
    with path.open("a") as handle:
        while True:
            try:
                fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    raise ChannelError(busy) from None
                time.sleep(0.1)
        yield


@contextlib.contextmanager
def config_lock() -> Iterator[None]:
    """Serialize every writer of the operator config, from its read to its replacement.

    Setup and channel selection each rewrite the whole file from what they
    read. Take this lock after :meth:`Store.lock` when a command needs both.
    """
    path, problem = config_location()
    if problem:
        raise ChannelError(problem)
    path = path.resolve()  # Two names for one file must share the lock.
    path.parent.mkdir(parents=True, exist_ok=True)
    with _exclusive(path.with_name(f".{path.name}.lock"),
                    "another command is still changing the operator config"):
        yield


@dataclasses.dataclass(frozen=True)
class Selection:
    """The operator's ``[channel]`` table: a default and per-repository choices."""

    default: str = ""
    repos: Mapping[str, str] = dataclasses.field(default_factory=dict)

    def for_repo(self, repo: str) -> tuple[str, str]:
        """Return the channel and its source. A blank channel is no selection."""
        for name, channel in self.repos.items():
            if name.casefold() == repo.casefold():
                return channel, "repository"
        return self.default, "operator default" if self.default else "unset"

    def table(self) -> dict[str, object]:
        table: dict[str, object] = {"default": self.default} if self.default else {}
        if self.repos:
            table["repos"] = dict(self.repos)
        return table


def parse_selection(config: Mapping[str, object]) -> tuple[Selection, str]:
    """Read ``[channel]``. A malformed table is a problem, never a default."""
    table = config.get("channel", {})
    if not isinstance(table, dict):
        return Selection(), f"[channel]: expected a table, got {type(table).__name__}"
    unknown = sorted(set(table) - {"default", "repos"})
    if unknown:
        return Selection(), f"[channel] {unknown[0]}: unknown setting; use default or repos"
    repos = table.get("repos", {})
    if not isinstance(repos, dict):
        return Selection(), f"[channel.repos]: expected a table, got {type(repos).__name__}"
    choices = [("[channel] default", table["default"])] if "default" in table else []
    choices += [(f"[channel.repos] {name!r}", value) for name, value in repos.items()]
    for label, value in choices:
        if value not in CHANNELS:
            return Selection(), f"{label}: expected stable or edge, got {value!r}"
    for name in repos:
        if not _REPO.fullmatch(name):
            return Selection(), f"[channel.repos] {name!r}: not an \"owner/name\" repository"
    if len({name.casefold() for name in repos}) != len(repos):
        return Selection(), "[channel.repos]: duplicate repository ignoring case"
    return Selection(str(table.get("default", "")), repos), ""


def _read_config() -> tuple[Path, str, dict[str, object]]:
    path, problem = config_location()
    if problem:
        raise ChannelError(problem)
    try:
        text = path.read_text(encoding="utf-8")
        return path, text, tomllib.loads(text)
    except FileNotFoundError:
        return path, "", {}
    except (OSError, ValueError) as exc:
        raise ChannelError(f"{path}: unreadable: {exc}") from exc


def read_selection() -> Selection:
    path, _, config = _read_config()
    selection, problem = parse_selection(config)
    if problem:
        raise ChannelError(f"{path}: {problem}")
    return selection


def _replace_channel_table(text: str, table: Mapping[str, object]) -> str:
    """Rewrite only ``[channel]`` and ``[channel.repos]``; keep every other byte."""
    kept: list[str] = []
    trailing: list[str] = []
    inside = False
    for line in text.splitlines(keepends=True):
        header = re.match(r"\s*\[+\s*(\"channel\"|'channel'|[^\].\s]+)", line)
        if header:
            inside = header[1].strip("\"'") == "channel"
            if not inside:
                kept += trailing  # Comments above the next table belong to it.
            trailing = []
        if not inside:
            kept.append(line)
        elif not line.strip() or line.lstrip().startswith("#"):
            trailing.append(line)
        else:
            trailing = []
    result = "".join(kept)
    if not table:
        return result
    block = ["[channel]"]
    if "default" in table:
        block.append(f'default = "{table["default"]}"')
    repos = table.get("repos")
    if isinstance(repos, dict):
        block += ["", "[channel.repos]", *(f'"{name}" = "{value}"' for name, value in repos.items())]
    separator = "" if not result else "\n" if result.endswith("\n") else "\n\n"
    return result.rstrip("\n") + "\n" * (1 if result else 0) + separator[:1] + "\n".join(block) + "\n"


def _write_selection(selection: Selection) -> None:
    """Replace the ``[channel]`` tables. The caller holds :func:`config_lock`."""
    path, text, config = _read_config()
    table = selection.table()
    expected = {key: value for key, value in config.items() if key != "channel"}
    if table:
        expected["channel"] = table
    updated = _replace_channel_table(text, table)
    try:
        matches = tomllib.loads(updated) == expected
    except tomllib.TOMLDecodeError:
        matches = False
    if not matches:
        raise ChannelError(
            f"{path}: cannot change [channel] without touching other settings; edit it by hand")
    if updated == text:
        return
    path = path.resolve()  # Keep a config that is a link into a dotfiles checkout.
    path.parent.mkdir(parents=True, exist_ok=True)
    if text:
        shutil.copy2(path, path.with_name(path.name + ".bak"))
    _atomic_write(path, updated)


def _atomic_write(path: Path, text: str) -> None:
    handle, staged = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.")
    try:
        with os.fdopen(handle, "w", encoding="utf-8") as fh:
            fh.write(text)
            fh.flush()
            os.fsync(fh.fileno())
        with contextlib.suppress(FileNotFoundError):
            shutil.copymode(path, staged)
        os.replace(staged, path)
    except BaseException:
        with contextlib.suppress(FileNotFoundError):
            os.unlink(staged)
        raise
    _sync_directory(path.parent)


def _sync_directory(path: Path) -> None:
    fd = os.open(path, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


# --- Activated revisions ---


class Store:
    """The revisions on this machine and which one each channel runs."""

    def __init__(self) -> None:
        path, problem = config_location()
        if problem:
            raise ChannelError(problem)
        self.root = path.parent / "channels"
        self.revisions = self.root / "revisions"
        self.state_path = self.root / "state.json"

    def read(self) -> dict[str, Any]:
        try:
            state = json.loads(self.state_path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return {"schema_version": 1, "channels": {}, "revisions": {}}
        except (OSError, ValueError, RecursionError) as exc:
            raise _UnreadableState(f"{self.state_path}: unreadable: {exc}") from exc
        if not _valid_state(state):
            raise _UnreadableState(
                f"{self.state_path}: damaged, without evidence for a revision, or written by a newer "
                "version. Refresh the launcher from the newest install, or move the file aside and run "
                "pr-pipeline update stable, then pr-pipeline update edge if you use edge")
        return state

    def write(self, state: Mapping[str, object]) -> None:
        _atomic_write(self.state_path, json.dumps(state, indent=2) + "\n")

    def path(self, revision: str) -> Path:
        return self.revisions / revision

    def staged_revision(self, root: Path) -> str:
        """Return the revision whose activated copy is ``root``, else blank."""
        name = root.name
        if not _SHA.fullmatch(name) or root.resolve() != self.path(name).resolve():
            return ""
        return name

    def check_intact(self, state: Mapping[str, Any], revision: str, advice: str = "") -> None:
        path = self.path(revision)
        if not path.is_dir() or tree_digest(path) != state["revisions"][revision]["digest"]:
            advice = advice or ("When no loop or engine uses it, remove that directory and run "
                                "pr-pipeline update")
            raise ChannelError(f"the copy of {revision} changed on disk or is gone: {path}. {advice}")
        edge = state["revisions"][revision]["evidence"].get(EDGE)
        # A previous launcher may have recorded a digest for an incomplete
        # install. Recheck the same file contract before reuse or rollback.
        _tree_version(path, EDGE if edge is not None else STABLE)
        if edge is not None:
            # Compare only after the digest check, and only for the copy
            # about to run. Other copies may be missing during recovery.
            _, required = _check_policy(path, revision)
            if sorted(edge["checks"]) != sorted(required):
                raise _UnreadableState(
                    f"{self.state_path}: edge evidence for {revision} disagrees with {POLICY_PATH}. "
                    "Move the state file aside and run pr-pipeline update edge")

    @contextlib.contextmanager
    def lock(self) -> Iterator[None]:
        """Serialize writers of the revisions and ``state.json``."""
        self.revisions.mkdir(parents=True, exist_ok=True)
        with _exclusive(self.root / "update.lock", "another channel update is still running"):
            # Only a lock holder creates these, so every one left is abandoned.
            for abandoned in self.revisions.glob(".staging-*"):
                shutil.rmtree(abandoned, ignore_errors=True)
            yield


def _valid_state(state: object) -> bool:
    if not isinstance(state, dict) or state.get("schema_version") != 1:
        return False
    channels, revisions = state.get("channels"), state.get("revisions")
    if not isinstance(channels, dict) or not isinstance(revisions, dict):
        return False
    for revision, record in revisions.items():
        if (not _SHA.fullmatch(revision) or not isinstance(record, dict)
                or not all(isinstance(record.get(key), str) for key in ("version", "digest"))):
            return False
        evidence = record.get("evidence")
        if not isinstance(evidence, dict) or not evidence:
            return False
        if not all(_verified_for(record, channel) for channel in evidence):
            return False
    for name, entry in channels.items():
        if name not in CHANNELS or not isinstance(entry, dict):
            return False
        earlier = entry.get("earlier")
        if not isinstance(earlier, list) or not isinstance(entry.get("hold"), bool):
            return False
        # A digest only identifies a copy. Its evidence says which channel may run it.
        if any(not isinstance(item, str) or item not in revisions
               or not _verified_for(revisions[item], name)
               for item in (entry.get("active"), *earlier)):
            return False
        if not isinstance(entry.get("last_failure"), (dict, type(None))):
            return False
    return True


def _verified_for(record: Mapping[str, Any], channel: str) -> bool:
    """Say whether a record holds the evidence that :func:`_verify_tree` writes for a channel."""
    evidence = record["evidence"].get(channel)
    if not isinstance(evidence, dict) or not isinstance(evidence.get("verified_at"), str):
        return False
    if channel == STABLE:
        return evidence.get("release") == record["version"]
    checks = evidence.get("checks")
    return (channel == EDGE and isinstance(checks, list) and bool(checks)
            and all(isinstance(name, str) and name.strip() for name in checks))


def tree_digest(root: Path) -> str:
    """Hash names, executable bits and content; ignore interpreter caches."""
    digest = hashlib.sha256()
    for directory, names, files in os.walk(root):
        names[:] = sorted(name for name in names if name != "__pycache__")
        for name in sorted(files):
            path = Path(directory, name)
            content = os.readlink(path).encode() if path.is_symlink() else path.read_bytes()
            kind = "link" if path.is_symlink() else "exec" if os.access(path, os.X_OK) else "file"
            header = [str(path.relative_to(root)), kind, hashlib.sha256(content).hexdigest()]
            digest.update((json.dumps(header) + "\n").encode())
    return digest.hexdigest()


# --- Upstream evidence ---


def _run(argv: Sequence[str | Path], *, timeout: int, env: Mapping[str, str] | None = None) -> str:
    try:
        return _output(argv, timeout=timeout, env=env).decode()
    except UnicodeError as exc:
        raise ChannelError(f"cannot read the output of {Path(argv[0]).name}: {exc}") from exc


def _output(argv: Sequence[str | Path], *, timeout: int, env: Mapping[str, str] | None = None,
            data: bytes = b"") -> bytes:
    """Run a command with ``data`` as its input, and return its output as it is."""
    name = Path(argv[0]).name
    try:
        done = subprocess.run([str(arg) for arg in argv], capture_output=True, input=data,
                              timeout=timeout, env=env, check=False)
    except subprocess.TimeoutExpired:
        raise ChannelError(f"{name} did not answer within {timeout} seconds") from None
    except OSError as exc:
        raise ChannelError(f"cannot run {name}: {exc}") from exc
    if done.returncode:
        lines = done.stderr.decode(errors="replace").strip().splitlines() or [f"exit status {done.returncode}"]
        # The launcher scripts mark their reason. Other tools end with it.
        marked = [line.removeprefix("FAIL: ") for line in lines if line.startswith("FAIL: ")]
        raise ChannelError(marked[0] if marked else f"{name}: {lines[-1]}")
    return done.stdout


def _gh_json(path: str, *options: str) -> Any:
    raw = _run(["gh", "api", "--hostname", "github.com", *options, f"repos/{UPSTREAM}/{path}"],
               timeout=_API_SECONDS)
    try:
        return json.loads(raw)
    except (ValueError, RecursionError) as exc:
        raise ChannelError(f"gh returned malformed JSON for {path}") from exc


def _commit(ref: str) -> str:
    answer = _gh_json(f"commits/{ref}")
    revision = answer.get("sha") if isinstance(answer, dict) else None
    if not isinstance(revision, str) or not _SHA.fullmatch(revision):
        raise ChannelError(f"GitHub returned no commit for {ref}")
    return revision


def latest_release() -> str:
    """Return the published release version, without its ``v``."""
    release = _gh_json("releases/latest")
    if not isinstance(release, dict) or release.get("draft") or release.get("prerelease"):
        raise ChannelError("GitHub returned no published release")
    tag = str(release.get("tag_name"))
    if not _VERSION.fullmatch(tag.removeprefix("v")) or not tag.startswith("v"):
        raise ChannelError(f"the latest release {tag!r} is not a vX.Y.Z release")
    return tag.removeprefix("v")


def _failure(run: Mapping[str, Any]) -> str:
    """Say why a check run is not a pass, else blank.

    The status says whether the run ended and the conclusion says how, so
    neither one can stand in for the other.
    """
    if run["status"] != "completed":
        return f"{run['status']} (not completed)"
    return "" if run["conclusion"] == "success" else str(run["conclusion"] or "no conclusion")


def _check_policy(tree: Path, revision: str) -> tuple[str, list[str]]:
    """Read the same committed requirements for activation and offline use."""
    try:
        policy = json.loads((tree / POLICY_PATH).read_text(encoding="utf-8"))
        app, required = policy["app"], policy["checks"]
        if (policy["schema_version"] != 1 or not isinstance(app, str) or not app.strip()
                or not isinstance(required, list) or not required
                or not all(isinstance(name, str) and name.strip() for name in required)
                or len(set(required)) != len(required)):
            raise ValueError
    except (OSError, ValueError, KeyError, TypeError, RecursionError):
        raise ChannelError(f"commit {revision} has no usable {POLICY_PATH}") from None
    return app, required


def verify_checks(tree: Path, revision: str) -> list[str]:
    """Return the required checks after each one passed for exactly ``revision``.

    The commit declares its own list, and a test holds that list to the CI
    workflow in the same commit. A renamed job therefore cannot strand older
    installs, and a commit that declares nothing is refused.
    """
    app, required = _check_policy(tree, revision)
    pages = _gh_json(f"commits/{revision}/check-runs?per_page=100", "--paginate", "--slurp")
    try:
        runs = [run for page in pages for run in page["check_runs"]]
        total = pages[0]["total_count"]
        observed = [(run["name"], run["app"]["slug"], run["head_sha"], _failure(run)) for run in runs]
    except (KeyError, IndexError, TypeError):
        raise ChannelError(f"GitHub returned malformed check runs for {revision}") from None
    if len(runs) != total:
        raise ChannelError(f"check runs for {revision} are incomplete: read {len(runs)} of {total}")
    if any(head != revision for _, _, head, _ in observed):
        raise ChannelError(f"GitHub returned check runs for another commit than {revision}")
    problems = []
    for name in required:
        # Every run under the name must pass, so a failed rerun is not hidden.
        failures = {failure for run, slug, _, failure in observed if (run, slug) == (name, app)}
        if failures != {""}:
            problems.append(f"{name}: {', '.join(sorted(failures - {''})) or 'missing'}")
    if problems:
        raise ChannelError(f"required checks did not pass for {revision}: {'; '.join(problems)}")
    return list(required)


def _tree_version(tree: Path, channel: str) -> str:
    """Check that a tree is one complete pr-pipeline install, and name its version."""
    # The published 0.4.0 and pre-channel main installs share a version.
    # Some of the latter already have the portable manifest.
    legacy = (channel == STABLE and _manifest_version(tree) == "0.4.0"
              and not any((tree / name).exists() for name in (CHANNEL_CODE, POLICY_PATH)))
    for name in _REQUIRED_FILES + (() if legacy else _CHANNEL_FILES):
        path = tree / name
        try:
            if path.is_file() and path.read_bytes().strip():
                continue
        except OSError as exc:
            raise ChannelError(f"cannot read {name}: {exc}") from exc
        raise ChannelError(f"not a complete install: missing or empty {name}")
    try:
        manifests = [json.loads(path.read_text()) for path in (
            tree / ".claude-plugin/plugin.json", tree / "plugin.json") if path.exists()]
        identity = {(item["name"], item["version"]) for item in manifests}
        (name, version), = identity
    except (OSError, ValueError, KeyError, TypeError):
        raise ChannelError("the plugin manifests are malformed or disagree") from None
    if name != "pr-pipeline" or not isinstance(version, str) or not _VERSION.fullmatch(version):
        raise ChannelError(f"the plugin manifests name {name} {version}")
    return version


# --- Update, rollback and selection ---


def _verify_tree(tree: Path, revision: str, channel: str, release: str) -> dict[str, Any]:
    """Check a complete tree against its channel's rule. Return its version and evidence."""
    evidence: dict[str, object] = {"verified_at": _now()}
    if channel == EDGE:
        evidence["checks"] = verify_checks(tree, revision)
    else:
        evidence["release"] = release
    version = _tree_version(tree, channel)
    if release and version != release:
        raise ChannelError(f"release v{release} contains version {version}")
    return {"version": version, "evidence": {channel: evidence}}


def _verified_record(store: Store, state: Mapping[str, Any], revision: str, channel: str,
                     release: str) -> dict[str, Any]:
    """Return the record of a complete copy that satisfies the channel's rule now.

    A stored copy saves the download, never the check: CI can rerun and fail
    after the first activation. A copy that is gone is staged again.
    """
    known = state["revisions"].get(revision)
    if known is None or not store.path(revision).exists():
        record = _stage(store, revision, channel, release)
    else:
        store.check_intact(state, revision)
        record = {**known, **_verify_tree(store.path(revision), revision, channel, release)}
    if known is not None:
        record["evidence"] = {**known["evidence"], **record["evidence"]}
    return record


def _stage(store: Store, revision: str, channel: str, release: str) -> dict[str, Any]:
    """Verify a commit and put its complete tree in place. Return its record."""
    env = {key: value for key, value in os.environ.items() if key not in _GIT_LOCATION}
    env["GIT_TERMINAL_PROMPT"] = "0"
    staging = Path(tempfile.mkdtemp(prefix=".staging-", dir=store.revisions))
    # A new object store each time: a killed fetch cannot leave a lock behind.
    objects, tree = staging / "git", staging / "tree"
    env["GIT_INDEX_FILE"] = str(staging / "index")

    def git(*args: str | Path, timeout: int = _API_SECONDS, data: bytes = b"") -> bytes:
        return _output(["git", f"--git-dir={objects}", "-c", f"core.hooksPath={os.devnull}", *args],
                       timeout=timeout, env=env, data=data)

    try:
        tree.mkdir()
        _run(["git", "init", "--quiet", "--bare", objects], timeout=_API_SECONDS, env=env)
        git("fetch", "--quiet", "--no-tags", "--depth=1", UPSTREAM_URL, revision, timeout=_FETCH_SECONDS)
        if git("rev-parse", "FETCH_HEAD^{commit}").strip() != revision.encode():
            raise ChannelError(f"the fetch did not return commit {revision}")
        git("read-tree", revision)  # Refuses a name that leaves the tree.
        _write_committed_files(git, tree)
        record = _verify_tree(tree, revision, channel, release)
        digest = tree_digest(tree)
        final = store.path(revision)
        if final.exists():
            # An update can stop between this move and the state write.
            if tree_digest(final) != digest:
                raise ChannelError(
                    f"the copy of {revision} changed on disk: {final}. When no loop or engine "
                    "uses it, remove that directory and retry")
        else:
            for directory, _, files in os.walk(tree, topdown=False):
                for name in files:
                    if Path(directory, name).is_symlink():
                        continue  # The directory entry holds its content.
                    fd = os.open(Path(directory, name), os.O_RDONLY | os.O_NOFOLLOW)
                    try:
                        os.fsync(fd)
                    finally:
                        os.close(fd)
                _sync_directory(Path(directory))
            os.rename(tree, final)
            _sync_directory(store.revisions)
        return {**record, "digest": digest}
    except OSError as exc:
        raise ChannelError(f"cannot stage {revision}: {exc}") from exc
    finally:
        shutil.rmtree(staging, ignore_errors=True)


def _write_committed_files(git: Callable[..., bytes], tree: Path) -> None:
    """Write every file in Git's index with its committed bytes and mode.

    A checkout would also apply the operator's Git attributes: line endings,
    encodings and filters. The digest would then accept the changed files.
    """
    entries = []
    for item in git("ls-files", "--stage", "-z").split(b"\0")[:-1]:
        entry, name = item.split(b"\t", 1)
        mode, blob, _ = entry.split()
        if mode not in (b"100644", b"100755", b"120000"):
            raise ChannelError(f"not a complete install: {os.fsdecode(name)} is not a file")
        entries.append((mode, blob, tree / os.fsdecode(name)))
    blobs = git("cat-file", "--batch", data=b"".join(blob + b"\n" for _, blob, _ in entries))
    start = 0
    for mode, blob, path in entries:
        # Each answer is "<id> blob <size>", a newline, the content and a newline.
        header, _, _ = blobs[start:start + 200].partition(b"\n")
        if not re.fullmatch(blob + rb" blob \d+", header):
            raise ChannelError(f"git returned no content for {path.relative_to(tree)}")
        start += len(header) + 1
        end = start + int(header.split()[2])
        content, start = blobs[start:end], end + 1
        path.parent.mkdir(parents=True, exist_ok=True)
        if mode == b"120000":
            path.symlink_to(os.fsdecode(content))
        else:
            path.write_bytes(content)
            path.chmod(0o755 if mode == b"100755" else 0o644)


def update(store: Store, channel: str, *, automatic: bool = False) -> tuple[str, str]:
    """Activate the newest verified revision. Return it and the outcome.

    The outcome is ``activated``, ``restored`` when the active copy was gone,
    ``current`` when nothing changed, or ``paused``. Only an ``automatic``
    update respects the pause that a rollback sets. The operator's own command
    ends it.

    Raises:
        ChannelError: The reason. The channel still runs its last revision.
    """
    with store.lock():
        state = store.read()
        entry = state["channels"].get(channel)
        # Decide under the lock: a rollback can finish while this call waits.
        if automatic and entry and entry["hold"]:
            return entry["active"], "paused"
        try:
            release = latest_release() if channel == STABLE else ""
            revision = _commit(f"v{release}" if release else "main")
            if entry is None or entry["active"] != revision:
                outcome = "activated"
            else:
                outcome = "current" if store.path(revision).exists() else "restored"
            if outcome == "current":
                store.check_intact(state, revision)
            else:
                state["revisions"][revision] = _verified_record(store, state, revision, channel, release)
        except ChannelError as exc:
            if entry is not None:
                entry["last_failure"] = {"at": _now(), "reason": str(exc)}
                store.write(state)
            raise
        earlier = entry["earlier"] if entry else []
        if entry and outcome == "activated":
            earlier = [entry["active"], *(item for item in earlier if item != revision)]
        state["channels"][channel] = {
            "active": revision, "earlier": earlier[:_EARLIER_LIMIT], "hold": False,
            "checked_at": _now(), "last_failure": None,
        }
        store.write(state)
        return revision, outcome


def rollback(store: Store) -> tuple[str, str]:
    """Return edge to its previous verified revision and pause automatic updates."""
    with store.lock():
        state = store.read()
        entry = state["channels"].get(EDGE)
        if not entry or not entry["earlier"]:
            raise ChannelError("edge has no earlier verified revision. To leave edge, run "
                               "pr-pipeline channel use stable")
        left, revision = entry["active"], entry["earlier"][0]
        store.check_intact(state, revision, f"Edge keeps {left}. To leave edge, run "
                                            "pr-pipeline channel use stable")
        entry.update(active=revision, earlier=entry["earlier"][1:], hold=True)
        store.write(state)
        return left, revision


def check_before_loop(store: Store) -> None:
    """Look for a newer edge revision before a new loop.

    A failed check does not stop the loop. The caller still refuses a loop
    whose active copy cannot run.
    """
    try:
        revision, outcome = update(store, EDGE, automatic=True)
    except (ChannelError, OSError) as exc:
        entry = store.read()["channels"].get(EDGE)
        _note(f"edge update check failed: {exc}. Edge stays at {entry['active'] if entry else 'no revision'}")
        return
    if outcome == "paused":
        _note("edge updates are paused after a rollback. Run pr-pipeline update to resume")
    elif outcome != "current":
        _note(f"{outcome} edge revision {revision}")


# --- Which revision a command runs ---


@dataclasses.dataclass(frozen=True)
class Choice:
    """The selected revision. Without a root, the host's installed plugin runs."""

    channel: str
    source: str
    revision: str = ""
    root: Path | None = None
    version: str = ""


def selected_channel(repo: Callable[[], str]) -> tuple[str, str]:
    """Return the target's channel and its source.

    ``repo`` names the target, and raises if it cannot. It runs only when a
    repository has its own choice: then an unknown target has no known channel,
    and the operator default can be the wrong one.
    """
    selection = read_selection()
    return selection.for_repo(repo() if selection.repos else "")


def choose(store: Store, repo: Callable[[], str], *, before_loop: bool = False) -> Choice:
    """Resolve the channel for the current target to its active revision.

    ``before_loop`` checks for an edge update first. The update can replace a
    copy that cannot run, so it must not depend on that copy.
    """
    channel, source = selected_channel(repo)
    if not channel:
        return Choice(STABLE, source)
    if before_loop and channel == EDGE and EDGE in store.read()["channels"]:
        check_before_loop(store)
        return choose(store, repo)  # The selection can change during the check.
    return _active(store, channel, source)


def _active(store: Store, channel: str, source: str) -> Choice:
    """Return the channel's revision after a check that its copy is intact.

    Every command and session that follows a channel gets its code and its
    skill text through this check. A stored copy that changed is not the
    revision that was verified.
    """
    state = store.read()
    entry = state["channels"].get(channel)
    if entry is None:
        raise ChannelError(f"the {channel} channel is selected ({source}) but has no active "
                           "revision on this machine. Run pr-pipeline update")
    revision = entry["active"]
    root = store.path(revision)
    other = ", or pr-pipeline channel use stable to leave edge" if channel == EDGE else ""
    if not root.is_dir():
        raise ChannelError(f"the active {channel} revision {revision} is missing: {root}. Run "
                           f"pr-pipeline update {channel} to restore it{other}")
    store.check_intact(state, revision, "When no loop or engine uses it, remove that directory and run "
                                        f"pr-pipeline update {channel}{other}")
    return Choice(channel, source, revision, root, state["revisions"][revision]["version"])


def running_loop(store: Store) -> Choice | None:
    """Return the install that this checkout's live loop runs.

    The loop record is target state, so it never supplies a path to run. It
    can only point to an install that the operator's own state or a host's
    plugin manager already lists, and a stored copy must be intact.
    """
    try:
        common = _run(["git", "rev-parse", "--path-format=absolute", "--git-common-dir"],
                      timeout=_API_SECONDS).strip()
        worktrees = Path(common).parent / ".claude/worktrees"
        path = worktrees / ".tick-state/loop.json"
        # A successor may publish between candidate lookup and classification.
        # Scope can expand in place, but the invocation identity cannot change.
        identity = ("invocation_id", "host", "pid", "process_start_time", "recorded_at", "revision")
        for _ in range(3):
            record = json.loads(path.read_text(encoding="utf-8"))
            choice = _named_revision(store, record, record["revision"]) if "revision" in record else (
                _install_of_process(store, record))
            if choice is None or choice.root is None:
                return None
            observed = json.loads(_run([sys.executable, choice.root / TICK_CODE, "loop-status",
                                        "--wt-root", worktrees], timeout=_API_SECONDS))
            current = observed.get("record")
            if current and any(record.get(key) != current.get(key) for key in identity):
                continue
            if current and observed["state"] == "running" and observed["reason"] == "identity_verified":
                return choice
            return None
        return None
    except _UnreadableState:
        raise
    except (ChannelError, OSError, ValueError, KeyError, TypeError, AttributeError, RecursionError):
        return None


def _named_revision(store: Store, record: Mapping[str, object], revision: object) -> Choice | None:
    if not isinstance(revision, str) or not _SHA.fullmatch(revision):
        return None
    state = store.read()
    known = state["revisions"].get(revision)
    if known is None:
        return None
    root = store.path(revision)
    try:
        store.check_intact(state, revision, f"To use it as it is, set {HOME_ENV} to that directory")
    except ChannelError as exc:
        # Its own loop-status cannot run, so only the process shows that it is live.
        if f"/{revision}/{TICK_CODE} " in _command_of(record):
            _note(f"this command does not use the running loop's code: {exc}")
        return None
    return Choice(next(iter(known["evidence"])), "running loop", revision, root, known["version"])


def _install_of_process(store: Store, record: Mapping[str, object]) -> Choice | None:
    """Find the install of a loop whose record names no revision.

    A release from before channels, and every host plugin, writes such a
    record. Compare the recorded process's command line with the installs that
    this machine lists. A match is still only a candidate: the caller checks
    that the record identifies that process.
    """
    command = _command_of(record)
    if f"/{TICK_CODE} " not in command:
        return None
    try:
        unreadable, revisions = None, store.read()["revisions"]
    except _UnreadableState as exc:
        # The hosts list their plugins without it, so those still match.
        unreadable, revisions = exc, {}
    for revision in revisions:
        if f"/{revision}/{TICK_CODE} " in command:
            return _named_revision(store, record, revision)
    for find in (claude_plugin, codex_plugin):
        root, version = find()
        if root is None:
            continue
        # After an update the host keeps the version that a loop still runs.
        kept = root.parent.iterdir() if root.name == version else ()
        for path in (root, *(item for item in kept if _VERSION.fullmatch(item.name))):
            if any(f" {name}/{TICK_CODE} " in command for name in {path, path.resolve()}):
                return Choice(STABLE, "running loop", "", path, _manifest_version(path))
    if unreadable:
        raise unreadable
    _note("the running loop uses an install that no channel or host plugin lists, so this command "
          f"does not use the loop's code. To use it, set {HOME_ENV} to that install")
    return None


def _command_of(record: Mapping[str, object]) -> str:
    """Return the recorded process's arguments with one space after each, or blank."""
    pid = record.get("pid")
    if type(pid) is not int or not 0 < pid < 2**31 or record.get("host") != platform.node():
        return ""
    try:
        return os.fsdecode(Path(f"/proc/{pid}/cmdline").read_bytes()).replace("\0", " ")
    except OSError:  # Not Linux, or the process is gone.
        try:
            return _run(["ps", "-ww", "-o", "command=", "-p", str(pid)], timeout=_API_SECONDS).strip() + " "
        except ChannelError:
            return ""


def _uses_loop_revision(command: str, arguments: Sequence[str]) -> bool:
    return command in LOOP_HELPERS or command == "tick" and arguments[:1] in [[name] for name in TICK_HELPERS]


def choose_for_command(store: Store, command: str, arguments: Sequence[str]) -> Choice:
    """Resolve one command, checking for an edge update before a new loop.

    A live loop decides for its helpers before the selection is read: what the
    next loop would run, or that it cannot run, does not concern them.
    """
    if _uses_loop_revision(command, arguments):
        # The selection reports an unreadable state, if this target needs it.
        with contextlib.suppress(ChannelError):
            loop = running_loop(store)
            if loop is not None:
                return loop
    return choose(store, target_repo, before_loop=command == "tick" and "--loop" in arguments)


def _handed_over() -> bool:
    """Say whether the launcher or a loop set ``PR_PIPELINE_HOME`` to a selection."""
    return HOME_ENV in os.environ and os.environ[HOME_ENV] == os.environ.get(SELECTED_ENV)


def pinned() -> bool:
    """Say whether the operator chose the install that ``PR_PIPELINE_HOME`` names.

    A host session can repeat the root that the session check printed. A root
    from :func:`_checked_root` exists to be checked, so that pins nothing.
    """
    return (HOME_ENV in os.environ and not _handed_over()
            and not Path(os.environ[HOME_ENV], _CHECKED_CODE).is_file())


def handover(root: Path) -> dict[str, str]:
    """Return the variables that hand a selected install on without pinning it."""
    return {HOME_ENV: str(root), SELECTED_ENV: str(root)}


def override_root() -> Path | None:
    """Return the install that the operator pinned with ``PR_PIPELINE_HOME``, or None."""
    if not pinned():
        return None
    value = os.environ[HOME_ENV]
    root = Path(value)
    if not root.is_absolute() or not (root / "skills/tick/tick.sh").is_file():
        raise ChannelError(f"{HOME_ENV} must be the absolute path of a pr-pipeline install, "
                           f"got {value!r}. Fix it or unset it")
    return root


def stale_reason(root: Path, repo: Callable[[], str], *, before_loop: bool) -> str:
    """Return why a tick from ``root`` must not start for this target, else blank.

    Called once per invocation, never between the ticks of a running loop. An
    operator's ``PR_PIPELINE_HOME`` pins the install that it names, and no
    other. A selection that the launcher hands over is not a pin: it is compared
    with the target's channel again, but the update check is not repeated.

    Raises:
        ChannelError: The initial operator configuration cannot be read.
        ValueError, OSError: ``repo`` could not name the target.
    """
    store = Store()
    selection = read_selection()
    staged = store.staged_revision(root)
    if not selection.table() and not staged:
        return ""
    target = repo() if selection.repos else ""
    if not selection.for_repo(target)[0] and not staged:
        return ""
    try:
        override = override_root()
        if override is not None:
            if override.resolve() == root.resolve():
                return ""
            return _stale(root, override, f"{HOME_ENV} names {override}")
        choice = choose(store, lambda: target or repo(), before_loop=before_loop and not _handed_over())
        if choice.root is None:
            return (f"this session loaded revision {staged}, but no channel is selected for this target. "
                    "Start a new session to use the installed plugin")
        if choice.root.resolve() == root.resolve():
            return ""
        return _stale(staged or root, _checked_root(store, choice.root),
                      f"the target uses {choice.channel} revision {choice.revision}")
    except (ChannelError, OSError) as exc:
        return str(exc)


def _stale(loaded: str | Path, root: Path, selected: str) -> str:
    return (f"this session loaded {loaded}, but {selected}. Nothing was started. Read "
            f"{root}/skills/tick/SKILL.md, follow it with {root} as the install root, and retry")


def target_repo() -> str:
    """Return ``owner/name`` for the working directory.

    Raises:
        ChannelError: The target has no single name. A caller that needs the
            name to select a revision must stop, and never use the default.
    """
    script = _support_script("resolve-target.sh", "resolve-target.sh")
    try:
        return _run(["bash", script], timeout=_API_SECONDS).splitlines()[0]
    except (ChannelError, IndexError) as exc:
        reason = str(exc).removeprefix("bash: target: ")
        raise ChannelError("cannot name the target repository, and [channel.repos] can give it another "
                           f"channel: {reason}") from exc


def _support_script(copied: str, source: str) -> Path:
    """Find a script beside the copied launcher, or in the install's source layout."""
    here = Path(__file__).resolve().parent
    for path in (here / copied, here.parent / source):
        if path.is_file():
            return path
    raise ChannelError(f"{copied} is missing beside {here}; reinstall the launcher")


# --- Releases that cannot refuse a stale tick ---


_CHECKED_ENTRY = """\
#!/usr/bin/env bash
# Written by pr-pipeline for a release that predates channel selection.
set -uo pipefail
here="$(cd "$(dirname "${BASH_SOURCE[0]}")/../tick/channel" && pwd)" || exit 3
. "$here/resolve-python.sh"
if ! interpreter="$(pr_pipeline_resolve_python)"; then
  pr_pipeline_python_requirement_error
  exit 3
fi
exec "$interpreter" -B "$here/channels.py" """


def _checked_root(store: Store, root: Path) -> Path:
    """Return the root for tick and status in a host session or terminal.

    An install with this module refuses a stale tick itself. Release 0.4.0 does
    not, and its skill text runs ``tick.sh`` directly, maybe long after the
    session check. A session therefore gets a view of that release: links to
    its files, with a guarded tick and a dashboard that includes the revision.

    The name covers the whole content, so a view never changes under a session.
    """
    if (root / CHANNEL_CODE).is_file():
        return root
    try:
        directories = ("", "skills", "skills/tick", "skills/status")
        files = {
            Path(f"skills/{skill}/{skill}.sh"):
                (_CHECKED_ENTRY + f'{command} {shlex.quote(str(root))} "$@"\n').encode()
            for skill, command in (("tick", "start-release"), ("status", "status-release"))
        }
        entries = (path.relative_to(root) for part in directories for path in (root / part).iterdir())
        links = sorted(str(path) for path in entries if path.name != "__pycache__"
                       and str(path) not in directories and path not in files)
        for path in (Path(__file__).resolve(), _support_script("resolve-python.sh", "resolve-python.sh"),
                     _support_script("resolve-target.sh", "resolve-target.sh")):
            files[Path(_CHECKED_CODE).with_name(path.name)] = path.read_bytes()
        content = [links, {str(name): hashlib.sha256(text).hexdigest() for name, text in files.items()}]
        version = _manifest_version(root)
        label = version if _VERSION.fullmatch(version) else "release"
        digest = hashlib.sha256(json.dumps(content).encode()).hexdigest()
        view = store.root / "checked" / f"{label}-{digest[:16]}"
        if _holds(view, files, links, root):
            return view
        view.parent.mkdir(parents=True, exist_ok=True)
        staging = Path(tempfile.mkdtemp(prefix=".staging-", dir=view.parent))
        try:
            for path, text in files.items():
                (staging / path).parent.mkdir(parents=True, exist_ok=True)
                (staging / path).write_bytes(text)
                if path.suffix == ".sh" and path.parent.name in ("tick", "status"):
                    (staging / path).chmod(0o755)
            for link in links:
                (staging / link).symlink_to(root / link)
            with _exclusive(view.parent / ".prepare.lock", "another session is preparing the release"):
                if _holds(view, files, links, root):
                    return view
                if view.is_symlink() or view.is_file():
                    view.unlink()
                elif view.exists():
                    shutil.rmtree(view)
                os.rename(staging, view)
        finally:
            shutil.rmtree(staging, ignore_errors=True)
        if not _holds(view, files, links, root):
            raise ChannelError(f"{view} is not complete")
        return view
    except (ChannelError, OSError) as exc:
        raise ChannelError(f"cannot prepare the checked start of {root}: {exc}. Let this command write to "
                           f"{store.root}, or run pr-pipeline update stable from a writable shell") from exc


def _prepare_sessions(store: Store, revision: str) -> None:
    """Write the checked root now, because a sandboxed host session can only read it."""
    with contextlib.suppress(ChannelError):  # The session tries again and reports a failure.
        _checked_root(store, store.path(revision))


def _holds(view: Path, files: Mapping[Path, bytes], links: Sequence[str], release: Path) -> bool:
    """Check the whole view without following a substituted directory or file."""
    try:
        expected = {*files, *map(Path, links)}
        directories = {parent for name in expected for parent in name.parents}
        allowed = expected | directories
        for directory in sorted(directories):
            path = view / directory
            if path.is_symlink() or not path.is_dir():
                return False
            if any(child.relative_to(view) not in allowed for child in path.iterdir()):
                return False
        for name, text in files.items():
            path = view / name
            if path.is_symlink() or not path.is_file() or path.read_bytes() != text:
                return False
        return all((view / name).readlink() == release / name for name in links)
    except OSError:
        return False


def _cmd_start_release(options: argparse.Namespace, store: Store) -> int:
    """Start the tick of an older release, if the target still selects it."""
    root = options.root
    if options.arguments[:1] not in [[name] for name in (*TICK_HELPERS, "config")]:
        override = override_root()
        if override is None:
            def bind_target() -> str:
                # The older controller already checks this name against its
                # own remote lookup. Keep it bound across its startup probe.
                target = target_repo()
                os.environ["PIPELINE_REPO"] = target
                return target

            stale = stale_reason(root, bind_target, before_loop="--loop" in options.arguments)
            if stale:
                raise ChannelError(stale)
        elif override.resolve() != root.resolve():
            raise ChannelError(_stale(root, override, f"{HOME_ENV} names {override}"))
    if not pinned():
        os.environ.update(handover(root))
    os.execvp("bash", ["bash", str(root / "skills/tick/tick.sh"), *options.arguments])


# --- Host plugins ---


def claude_plugin() -> tuple[Path | None, str]:
    """Return the one enabled Claude Code install, by the launcher's own rule."""
    try:
        listed = json.loads(_run(["claude", "plugin", "list", "--json"], timeout=_HOST_SECONDS))
        (record,) = [item for item in listed if item["id"] == PLUGIN_ID and item["enabled"] is True]
        path = Path(record["installPath"])
    except (ChannelError, ValueError, KeyError, TypeError):
        return None, ""
    return (path, str(record.get("version", ""))) if path.is_absolute() and path.is_dir() else (None, "")


def codex_plugin() -> tuple[Path | None, str]:
    try:
        listed = json.loads(_run(["codex", "plugin", "list", "--json"], timeout=_HOST_SECONDS))
        (record,) = [item for item in listed["installed"]
                     if item["pluginId"] == PLUGIN_ID and item["enabled"] is True]
        version = str(record["version"])
    except (ChannelError, ValueError, KeyError, TypeError):
        return None, ""
    home = Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex")
    path = home / "plugins/cache/pr-pipeline/pr-pipeline" / version
    return (path if path.is_dir() else None), version


def _check_fallback(repo: str) -> None:
    """Check that the launcher can run a target that has no channel.

    The launcher names the install, so this check cannot choose another one
    than the next command. The install must also be complete: its own ``tick.sh``
    loads the whole tick to answer ``loop-status``, without starting anything.
    """
    env = {key: value for key, value in os.environ.items() if pinned() or key != HOME_ENV}
    try:
        scope = "operator"
        if repo and not pinned():
            with contextlib.suppress(ChannelError):
                if target_repo().casefold() == repo.casefold():
                    scope = "checkout"
        root = Path(_run(["bash", _support_script("pr-pipeline", "pr-pipeline.sh"), "fallback-root", scope],
                         timeout=_HOST_SECONDS, env=env).strip())
        try:
            _tree_version(root, STABLE)
            answer = _run(["bash", root / "skills/tick/tick.sh", "loop-status", "--wt-root", root],
                          timeout=_API_SECONDS, env=env)
            if "state" not in json.loads(answer):
                raise ValueError
        except ChannelError as exc:
            raise ChannelError(f"{root} cannot run a tick: {exc}") from exc
        except (ValueError, TypeError, RecursionError):
            raise ChannelError(f"{root} cannot run a tick: its tick.sh gave no usable answer") from None
    except ChannelError as exc:
        codex = codex_plugin()[0]
        install = shlex.quote(str(codex)) if codex else "<install root>"
        raise ChannelError(
            f"without it, the launcher has no install to run: {str(exc).rstrip('.')}. Enable the plugin "
            f"in Claude Code, or run export {HOME_ENV}={install}, then retry") from exc
    if pinned():
        _note(f"{HOME_ENV} supplies {root} in this shell only. Keep it set if Claude Code has no enabled plugin")


def _warn_about_hosts() -> None:
    """Name what would keep a host session on another revision."""
    if pinned():
        _note(f"{HOME_ENV} is set in this shell and overrides every channel. Unset it to use the selection")
    for host, find in (("Claude Code", claude_plugin), ("Codex", codex_plugin)):
        path, version = find()
        if path is not None and not (path / CHANNEL_CODE).is_file():
            _note(f"{host}: the installed plugin {version} cannot follow a channel. Stop its loops, run "
                  f"{' && '.join(HOST_INSTALL[host])}, then start a new session")


# --- Commands ---


def _now() -> str:
    return dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds")


def _note(message: str) -> None:
    print(f"pr-pipeline: {message}", file=sys.stderr, flush=True)


def _manifest_version(root: Path) -> str:
    try:
        return str(json.loads((root / ".claude-plugin/plugin.json").read_text())["version"])
    except (OSError, ValueError, KeyError, TypeError):
        return "unknown"


def _checkout_revision(root: Path) -> str | None:
    """Name a development checkout's commit, and whether it has local changes."""
    try:
        if Path(_run(["git", "-C", root, "rev-parse", "--show-toplevel"], timeout=_API_SECONDS).strip()) != root:
            return None
        revision = _run(["git", "-C", root, "rev-parse", "HEAD"], timeout=_API_SECONDS).strip()
        changed = _run(["git", "-C", root, "status", "--porcelain"], timeout=_API_SECONDS).strip()
    except ChannelError:
        return None
    return f"{revision} with local changes" if changed else revision


def describe(store: Store) -> dict[str, Any]:
    """Report the effective revision for the current target."""
    target, unnamed = None, ChannelError()
    try:
        target = target_repo()
    except ChannelError as exc:
        unnamed = exc

    def named() -> str:
        if target is None:
            raise unnamed
        return target

    report: dict[str, Any] = {
        "schema_version": 1, "target": target, "channel": STABLE, "source": "unset",
        "version": None, "revision": None, "root": None, "updates": "host plugin manager",
        "earlier": [], "checked_at": None, "last_failure": None, "loop_revision": None,
        "loop_root": None, "launcher_current": None,
    }
    override = override_root()
    if override is not None:
        report.update(channel="override", source=HOME_ENV, root=str(override), updates="manual",
                      version=_manifest_version(override),
                      revision=store.staged_revision(override) or _checkout_revision(override))
        return report
    choice = choose(store, named)
    report.update(channel=choice.channel, source=choice.source)
    if choice.root is None:
        root, version = claude_plugin()
        report.update(root=str(root) if root else None,
                      version=version or (_manifest_version(root) if root else None))
    else:
        entry = store.read()["channels"][choice.channel]
        report.update(
            root=str(choice.root), version=choice.version, revision=choice.revision,
            updates="paused" if entry["hold"] else "before each loop" if choice.channel == EDGE else "on demand",
            earlier=entry["earlier"], checked_at=entry.get("checked_at"), last_failure=entry["last_failure"])
        report["launcher_current"] = _launcher_matches(choice.root)
    # Without any channel, finding the loop's install only costs time.
    loop = running_loop(store) if choice.root or store.root.exists() else None
    if loop and str(loop.root) != report["root"]:
        report.update(loop_revision=loop.revision or None, loop_root=str(loop.root))
    return report


def _launcher_matches(root: Path) -> bool | None:
    """Compare the copied launcher files with the selected revision's files."""
    installed = Path(__file__).resolve().parent
    if not (installed / "pr-pipeline").is_file():  # Running from an install, not the launcher.
        installed = Path.home() / ".claude/pr-pipeline/bin"
    pairs = (("pr-pipeline", "pr-pipeline.sh"), ("channels.py", "lib/channels.py"),
             ("resolve-python.sh", "resolve-python.sh"), ("resolve-target.sh", "resolve-target.sh"))
    if not (root / CHANNEL_CODE).is_file():
        return None  # A release from before channels has no such launcher.
    try:
        return all((installed / name).read_bytes() == (root / "skills/tick" / source).read_bytes()
                   for name, source in pairs)
    except OSError:
        return False


def _print_report(report: Mapping[str, Any]) -> None:
    print(f"channel:  {report['channel']} ({report['source']})")
    print(f"version:  {report['version'] or 'unknown'}")
    print(f"revision: {report['revision'] or 'not recorded by the host plugin'}")
    print(f"root:     {report['root'] or 'no enabled Claude Code install found'}")
    print(f"updates:  {report['updates']}"
          + (f", last checked {report['checked_at']}" if report["checked_at"] else ""))
    if report["last_failure"]:
        print(f"last update failed {report['last_failure'].get('at')}: {report['last_failure'].get('reason')}")
    if report["loop_root"]:
        print(f"running loop: {report['loop_revision'] or report['loop_root']} until it stops")
    if report["launcher_current"] is False:
        print(f"launcher: differs from this revision. Refresh it: bash {report['root']}/skills/tick/install-launcher.sh")


def _repository(options: argparse.Namespace) -> str:
    """Return the ``--repo`` value, or blank without the option.

    An empty value is not an omitted option. It is what an unset shell variable
    leaves, and the command would then change every repository.
    """
    if options.repo is None:
        return ""
    if not _REPO.fullmatch(options.repo):
        raise ChannelError(f"--repo expects owner/name, got {options.repo!r}")
    return options.repo


def _ensure_stable(store: Store) -> None:
    """Recover a missing release online, but never overwrite an edited tree."""
    stable = store.read()["channels"].get(STABLE)
    if stable is None or not store.path(stable["active"]).exists():
        revision, _ = update(store, STABLE)
        _prepare_sessions(store, revision)
    _active(store, STABLE, "offline return")


def _cmd_channel(options: argparse.Namespace, store: Store) -> int:
    repo = _repository(options)
    if options.action == "show":
        selection = read_selection()
        print(f"operator default: {selection.default or 'unset (stable from the installed plugin)'}")
        for name, channel in selection.repos.items():
            print(f"{name}: {channel}")
        for name, entry in store.read()["channels"].items():
            print(f"{name} revision: {entry['active']}" + (" (updates paused)" if entry["hold"] else ""))
        return 0
    if options.action == "rollback":
        if repo:
            raise ChannelError("rollback applies to every target on edge. To move one repository, "
                               "run pr-pipeline channel use stable --repo owner/name")
        left, revision = rollback(store)
        print(f"edge now runs {revision}. It no longer runs {left}. Running loops are unchanged.")
        print("Automatic edge updates are paused. Run pr-pipeline update to resume.")
        return 0
    read_selection()  # Refuse a malformed table before any download.
    chosen = ""
    if options.action == "use":
        if options.channel is None:
            raise ChannelError("channel use expects stable or edge")
        chosen = options.channel
        # Edge also needs the release here, so that a return to it works offline.
        _ensure_stable(store)
        if chosen == EDGE:
            if EDGE in store.read()["channels"]:
                check_before_loop(store)
            else:
                update(store, EDGE, automatic=True)
    with store.lock(), config_lock():
        current = read_selection()
        repos = {name: value for name, value in current.repos.items() if name.casefold() != repo.casefold()}
        if repo:
            selection = Selection(current.default, {**repos, repo: chosen} if chosen else repos)
        else:
            selection = Selection(chosen, current.repos)
        # The target must be able to run what this change leaves it with: a
        # channel, or else the launcher's fallback. Otherwise keep the choice
        # that still works. An unset that removes nothing takes nothing away.
        channel, source = selection.for_repo(repo)
        try:
            if channel and (chosen or selection != current):
                if channel == EDGE:
                    _active(store, STABLE, "offline return")
                choice = _active(store, channel, source)
            elif selection != current:
                _check_fallback(repo)
        except ChannelError as exc:
            raise ChannelError(f"the channel selection did not change: {exc}") from exc
        _write_selection(selection)
    if chosen:
        _prepare_sessions(store, choice.revision)
    where = repo or "every repository without its own channel"
    if chosen:
        print(f"{where}: {chosen} · version {choice.version} · revision {choice.revision}")
        _warn_about_hosts()
    else:
        print(f"{where}: no channel selected")
    print("Running loops keep the revision they started with.")
    return 0


def _cmd_update(options: argparse.Namespace, store: Store) -> int:
    channel = options.channel or selected_channel(target_repo)[0]
    if not channel:
        version = claude_plugin()[1]
        newest = latest_release()
        if version == newest:
            print(f"stable {version} is up to date. The installed plugin supplies it.")
            return 0
        _note(f"release {newest} is available; Claude Code has {version or 'no enabled install'}. "
              "No channel is selected, so the host installs releases. "
              + " ".join(f"{host}: {steps}." for host, steps in HOST_REFRESH.items()))
        return 1
    entry = store.read()["channels"].get(channel)
    try:
        if channel == EDGE:
            _ensure_stable(store)
        revision, outcome = update(store, channel)
    except ChannelError as exc:
        kept = f"Still running {entry['active']}" if entry else f"No {channel} revision is active"
        raise ChannelError(f"{channel} update failed: {exc}. {kept}") from exc
    _prepare_sessions(store, revision)
    print(f"{channel} " + {"activated": "now runs", "restored": "restored the missing copy of",
                           "current": "is up to date at"}[outcome] + f" {revision}")
    if outcome == "activated":
        print("New loops and sessions use it. Running loops keep the revision they started with.")
    return 0


def _keep_launcher(loaded: Path) -> None:
    """Put the shared launcher back after a release from before channels replaced it.

    That release's installer writes only ``pr-pipeline``. The support files it
    leaves behind show that a launcher with channel commands was there.
    """
    installed = Path.home() / ".claude/pr-pipeline/bin"
    installer = loaded / "skills/tick/install-launcher.sh"
    try:
        if (not (installed / "channels.py").is_file()
                or b"channels.py" in (installed / "pr-pipeline").read_bytes()):
            return
        _run(["bash", installer], timeout=_API_SECONDS)
    except (ChannelError, OSError) as exc:
        _note(f"an older release replaced the launcher, and restoring it failed: {exc}. Run bash {installer}")
        return
    _note("an older release had replaced the launcher. It has its channel commands again")


def _cmd_session(options: argparse.Namespace, store: Store) -> int:
    """Tell a host session whether its loaded skill text matches the target."""
    loaded = Path(__file__).resolve().parents[3]
    setup, repo = options.skill == "setup", _repository(options)
    if repo and not setup:
        raise ChannelError("session --repo expects the setup skill and owner/name")
    _keep_launcher(loaded)
    override = override_root()
    if override is not None:
        choice = Choice("override", HOME_ENV, root=override, version=_manifest_version(override))
    elif setup:
        # Setup names its repositories, so the working directory selects nothing.
        choice = choose(store, lambda: repo)
    else:
        choice = choose_for_command(store, options.skill, ["--loop"] if options.loop else [])
    root = choice.root
    if root is None and store.staged_revision(loaded):
        root = claude_plugin()[0]
        if root is None:
            raise ChannelError("no channel is selected for this target. Start a new session to use the installed plugin")
    # The shared setup steps install the launcher. A release from before
    # channels would install one that has no channel commands.
    keeps_shared_steps = setup and not repo and root is not None and not (root / CHANNEL_CODE).is_file()
    if root is None or root.resolve() == loaded or keeps_shared_steps:
        print(f"session: current\nroot: {loaded}\nchannel: {choice.channel} ({choice.source})")
        if keeps_shared_steps:
            print("The selected release has no channel commands, so the loaded text keeps the shared setup "
                  "steps. Each repository still uses its own revision.")
        return 0
    older = not (root / CHANNEL_CODE).is_file()
    if options.skill == "status" or (options.skill == "tick" and override is None):
        root = _checked_root(store, root)
    skill = root / "skills" / options.skill / "SKILL.md"
    if not skill.is_file():
        raise ChannelError(f"the selected revision has no {options.skill} skill: {skill}")
    print(f"session: {'delegate' if repo else 'switch'}\nroot: {root}\nskill: {skill}\n"
          f"channel: {choice.channel} ({choice.source})")
    if repo:
        print(f"Use this revision only to set up {repo}. Read \"Each repository\" in the skill file above "
              "and follow that step alone, with the root above in place of ${CLAUDE_PLUGIN_ROOT}. Then "
              "return to the loaded skill text. It keeps every other step, and its launcher step comes last.")
    else:
        print("Stop following the loaded skill text. Read the skill file above in full and follow it, "
              "with the root above in place of ${CLAUDE_PLUGIN_ROOT}.")
    if older:
        print("That release has no session check. This check is complete, so do not run one from its root.")
    return 0


def _status_line(root: Path, store: Store) -> str:
    """One dashboard line for the revision that is drawing the dashboard."""
    staged = store.staged_revision(root)
    if pinned():
        revision = staged or _checkout_revision(root) or "unknown"
        return f"override · version {_manifest_version(root)} · revision {revision}"
    line = f"version {_manifest_version(root)} · revision {staged or 'not recorded'}"
    if staged:
        with contextlib.suppress(ChannelError):
            evidence = store.read()["revisions"].get(staged, {}).get("evidence", {})
            if len(evidence) == 1:
                line = f"{next(iter(evidence))} · {line}"
    else:
        line = f"stable · {line}"
    try:
        choice = choose(store, target_repo)
    except ChannelError as exc:
        return f"{line} · the selection for new loops cannot run: {exc}"
    if choice.root is not None and choice.root.resolve() == root.resolve():
        return f"{choice.channel} · version {choice.version} · revision {choice.revision} · {choice.source}"
    if choice.root is None and not staged:
        return (f"{choice.channel} · version {_manifest_version(root)} · revision not recorded · "
                "installed plugin")
    chosen = f"{choice.channel} {choice.revision}" if choice.revision else "the installed plugin"
    return f"{line} · new loops use {chosen}"


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(prog="pr-pipeline")
    commands = parser.add_subparsers(dest="command", required=True)
    channel = commands.add_parser("channel", help="show or select the release channel")
    channel.add_argument("action", nargs="?", default="show", choices=("show", "use", "unset", "rollback"))
    channel.add_argument("channel", nargs="?", choices=CHANNELS)
    channel.add_argument("--repo", help="apply to one owner/name repository")
    updates = commands.add_parser("update", help="activate the newest verified revision")
    updates.add_argument("channel", nargs="?", choices=CHANNELS)
    version = commands.add_parser("version", help="show the effective channel, version and revision")
    version.add_argument("--json", action="store_true")
    session = commands.add_parser("session", help="compare loaded skill text with the selected revision")
    session.add_argument("skill", choices=SKILLS)
    session.add_argument("--loop", action="store_true")
    session.add_argument("--repo", help="the owner/name repository that setup is about to configure")
    resolve = commands.add_parser("resolve")
    resolve.add_argument("arguments", nargs=argparse.REMAINDER)
    for name in ("start-release", "status-release"):
        start = commands.add_parser(name)
        start.add_argument("root", type=Path)
        start.add_argument("arguments", nargs=argparse.REMAINDER)
    line = commands.add_parser("status-line")
    line.add_argument("root", type=Path)
    options = parser.parse_args(argv)
    try:
        store = Store()
        if options.command == "channel":
            return _cmd_channel(options, store)
        if options.command == "update":
            return _cmd_update(options, store)
        if options.command == "session":
            return _cmd_session(options, store)
        if options.command == "start-release":
            return _cmd_start_release(options, store)
        if options.command == "status-release":
            root = options.root
            # A session may retain this command across an edit or a cleanup.
            revision = store.staged_revision(root)
            if revision and not pinned():
                state = store.read()
                if revision not in state["revisions"]:
                    raise ChannelError(f"{store.state_path} no longer lists {revision}. Run pr-pipeline update stable")
                store.check_intact(state, revision)
            print(f"REVISION: {_status_line(root, store)}", flush=True)
            os.execvp("bash", ["bash", str(root / "skills/status/status.sh"), *options.arguments])
        if options.command == "status-line":
            print(_status_line(options.root.resolve(), store))
            return 0
        if options.command == "resolve":
            # Blank output leaves the choice to the launcher's plugin discovery.
            command, *args = options.arguments
            root = choose_for_command(store, command, args).root
            if root and (command == "status" or command == "tick" and not _uses_loop_revision(command, args)):
                root = _checked_root(store, root)
            print(root or "")
            return 0
        report = describe(store)
        if options.json:
            print(json.dumps(report))
        else:
            _print_report(report)
        return 0
    except ChannelError as exc:
        print(f"FAIL: {exc}", file=sys.stderr)
        # A selection or state that cannot be read is a setup problem. A refused
        # update or rollback is an answer: the previous revision still runs.
        try:
            read_selection()
        except ChannelError:
            return 3
        return 1 if options.command in ("update", "channel") else 3
    except OSError as exc:
        print(f"FAIL: channel state: {exc}", file=sys.stderr)
        return 3


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
