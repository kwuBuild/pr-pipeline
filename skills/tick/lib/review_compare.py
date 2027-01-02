#!/usr/bin/env python3
"""Replay a local command inside the reviewer's sandbox. The controller never runs the command."""

from __future__ import annotations

import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile


def copy_project(source: Path, scrub: Path, base: str, head: str, *earlier: str) -> Path:
    """Copy the pinned histories without a remote, hard links or borrowed objects."""
    pins = (head, base, *earlier)
    if not all(re.fullmatch(r"[a-f0-9]{40}", oid) for oid in pins):
        raise ValueError("A review needs pinned commits")
    project = Path(tempfile.mkdtemp(prefix="project-", dir=scrub))
    env = {
        "HOME": str(scrub), "PATH": os.environ.get("PATH", os.defpath),
        "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_ALLOW_PROTOCOL": "file", "GIT_TERMINAL_PROMPT": "0",
    }
    for args in (
        ["init", "--quiet", "--template="],
        ["fetch", "--quiet", "--no-tags", "--no-recurse-submodules", "--no-write-fetch-head", "--update-shallow",
         source.resolve().as_uri(), *pins],
        ["checkout", "--quiet", "--detach", head],
    ):
        subprocess.run(["git", *args], cwd=project, env=env, stdin=subprocess.DEVNULL,
                       capture_output=True, check=True, timeout=60)
    return project


def compare(command: list[str]) -> int:
    if not command or command == ["--help"]:
        print("Usage: review-compare PROGRAM [ARG ...]  (run from each clean checkout)")
        return 0 if command else 2
    pins = json.loads((Path(__file__).parent.parent / "pins.json").read_text())
    project = Path(pins["project"])
    failed = False
    for role in ("base", "head"):
        oid = pins[role]
        with tempfile.TemporaryDirectory(prefix="comparison-", dir=pins["tmp"]) as tmp:
            checkout = copy_project(project, Path(tmp), oid, oid)
            print(role, oid, flush=True)
            # A direct child such as GNU Make imports PWD without asking
            # the OS for its current directory. Point both at the same pin.
            result = subprocess.run(
                command, cwd=checkout, stdin=subprocess.DEVNULL,
                env={**os.environ, "PWD": str(checkout), "REVIEW_PROJECT": str(project), "TMPDIR": tmp},
            )
            print(role, "exit", result.returncode, flush=True)
            failed |= result.returncode != 0
    return int(failed)


if __name__ == "__main__":
    try:
        sys.exit(compare(sys.argv[1:]))
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        sys.exit(f"Comparison incomplete: {exc}")
