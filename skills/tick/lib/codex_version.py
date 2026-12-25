"""Bound the local Codex execution check shared by setup, tick and preflight."""

from __future__ import annotations

import os
import re
import shutil
import signal
import subprocess
import sys
from collections.abc import Mapping
from pathlib import Path

VERSION_TIMEOUT_SECONDS = 5


def anchored_path(path: str | None = None) -> str:
    """Keep the caller's executable search order when a child changes cwd."""
    if path is None:
        path = os.environ.get("PATH", os.defpath)
    entries = path.split(os.pathsep)
    if all(os.path.isabs(entry) for entry in entries):
        return path
    cwd = os.getcwd()
    if os.pathsep in cwd:
        raise RuntimeError(
            f"Cannot anchor relative or empty PATH entries in {cwd!r}. "
            f"Use absolute PATH entries or start in a directory without {os.pathsep!r}."
        )
    # An empty entry denotes cwd. Keep symlink/.. components for the OS to
    # traverse in order (abspath would collapse them before following links).
    return os.pathsep.join(os.path.join(cwd, entry) if entry else cwd for entry in entries)


def _output(argv: list[str], env: Mapping[str, str] | None, timeout: int) -> str:
    # npm spawns a native child. Stop the group on timeout and never wait for
    # inherited pipes to reach EOF after the deadline.
    with subprocess.Popen(
        argv, env=env,
        stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
        encoding="utf-8", errors="replace", start_new_session=True,
    ) as proc:
        try:
            stdout, _ = proc.communicate(timeout=timeout)
        except subprocess.TimeoutExpired:
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except OSError:
                proc.kill()
            raise
        if proc.returncode:
            raise subprocess.CalledProcessError(proc.returncode, argv)
        return stdout.strip()


def _interpreter(launcher: str) -> str:
    """Recognize a pinned interpreter or the common env and env -S forms."""
    try:
        with open(launcher, "rb") as stream:
            first = stream.readline(256)
    except OSError:
        return ""
    words = os.fsdecode(first[2:]).split() if first.startswith(b"#!") else []
    if words and Path(words[0]).name == "env":
        words = words[1:]
        if words[:1] == ["-S"]:
            words = words[1:]
    if not words or words[0].startswith("-") or "=" in words[0]:
        return ""
    return words[0]


def _repair(launcher: str, env: Mapping[str, str] | None) -> str:
    """Only diagnose Node when the launcher actually selects it."""
    interpreter = _interpreter(launcher)
    path = env.get("PATH", os.defpath) if env is not None else None
    resolved = shutil.which(interpreter, path=path) if interpreter else None
    if Path(interpreter).name not in ("node", "nodejs"):
        runtime = f" Interpreter: {resolved or interpreter}." if interpreter else ""
        return f"{runtime} Repair this Codex installation and retry codex --version on the same PATH."

    runtime = f"{interpreter} unavailable"
    if resolved:
        arch = "architecture unknown"
        try:
            value = _output([resolved, "-p", "process.arch"], env, timeout=2)
            if re.fullmatch(r"[a-z0-9_]{1,32}", value):
                arch = value
        except (OSError, subprocess.SubprocessError):
            pass
        runtime = f"{resolved} ({arch})"
    hint = ("Check the Node runtime pinned by the launcher"
            if os.path.dirname(interpreter) else "Check which Node comes first on PATH")
    return (f" Node: {runtime}. {hint} and repair the native Codex package to match "
            "its architecture. Retry codex --version in this environment.")


def probe(launcher: str, *, env: Mapping[str, str] | None = None) -> str:
    """Run the selected launcher. The reviewer owns its minimum version."""
    try:
        version = _output([launcher, "--version"], env, VERSION_TIMEOUT_SECONDS)
    except subprocess.TimeoutExpired:
        problem = f"timed out after {VERSION_TIMEOUT_SECONDS}s"
    except subprocess.CalledProcessError as exc:
        problem = f"exited with status {exc.returncode}"
    except OSError as exc:
        problem = f"could not start ({exc.strerror})"
    else:
        if version:
            return version
        problem = "printed no version"
    raise RuntimeError(f"{launcher} --version {problem}." + _repair(launcher, env))


if __name__ == "__main__":
    try:
        if sys.argv[1:] == ["--path"]:
            print(anchored_path(), end="\0")
        else:
            print(probe(sys.argv[1]))
    except RuntimeError as exc:
        sys.exit(str(exc))
