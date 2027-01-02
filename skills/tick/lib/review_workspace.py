"""Supply the reviewer with its own local Git history, never a linked worktree."""

from __future__ import annotations

from dataclasses import dataclass
import json
import os
from pathlib import Path
import platform
import shlex
import shutil
import subprocess
import sys
import tempfile

import review_compare

HOSTS = ("Linux", "Darwin")
MIN_CODEX = (0, 180, 0)

# Exact Codex catalog IDs with ultra effort and native subagent support.
# A provider prefix, a similar name or an operator effort string proves neither.
ULTRA_MODELS = {
    "gpt-6-astra", "gpt-6-sol", "gpt-6.1-terra", "gpt-6.1-sol",
    "gpt-6.2-astra", "gpt-6.2-sol", "gpt-6.3-astra",
}


def first_review_fallback(model: str, mode: str) -> str:
    """Share the disposable CLI/host gate and model policy with preflight."""
    if mode != "disposable":
        return mode
    return "" if model in ULTRA_MODELS else "unsupported_model"


LEAD_GUIDANCE = """You are the lead reviewer. You may delegate distinct failure hypotheses to
native subagents. Start each with fork_turns="none" because this ephemeral
session has no saved history. Supply the pins, context file path, offline
restrictions and deadline to each child. Ask for evidence only. Keep experiments
separate. No agent may publish, request escalation or delegate further.
Verify the evidence yourself against the full PR and the unmodified submission.
Stop outstanding work by the deadline. Only you return the single structured
report. The controller handles publication and follow-up triage."""

GUIDANCE = """You have a writable disposable project with the submitted Git history and no
remote. Work offline. Do not publish. Challenge the claim most likely to affect
a user's decision. Use an independent source for the expected result.

When a test might pass even with the wrong behavior, write your own test and
try a targeted mutation. For example, change a condition in the disposable
code and see whether the test catches the fault. A surviving mutation may
be equivalent. You can also vary inputs, instrument code and repeat checks.
Choose experiments that could change the verdict.

Use `review-compare PROGRAM [ARG ...]` to run a command in fresh copies of the
pinned base and head. It prints each commit and exit status. For a local probe,
`review-compare sh -c 'python3 - < "$REVIEW_PROJECT/probe.py"'` reads your script
from the editable project and runs it against each clean copy. You can also use
the project's own tools. The copies are discarded after the command.

A failure caused only by your edits or a change that the tests miss is a reason
to investigate. Confirm the effect on the unmodified submission before blocking.
The fixer cannot see this workspace. Put the smallest reproducer, expected
result and a valid case the repair must preserve in the finding."""


def python_tools(scrub: Path) -> Path:
    """Give test commands a direct interpreter path without exposing the operator's bin directory."""
    tools = Path(tempfile.mkdtemp(prefix="tools-", dir=scrub))
    binary = tools / "bin"
    binary.mkdir()
    python = Path(sys.executable).resolve()
    for alias in ("python", "python3", f"python{sys.version_info.major}.{sys.version_info.minor}"):
        (binary / alias).symlink_to(python)
    if sys.prefix != sys.base_prefix:
        # A venv can point through several home-directory aliases, absent from
        # a minimal filesystem. Reuse its packages without copying or editing it.
        (tools / "lib").symlink_to(Path(sys.prefix).resolve() / "lib", target_is_directory=True)
        (tools / "pyvenv.cfg").write_text(f"home = {python.parent}\ninclude-system-site-packages = false\n")
    return tools


def macos_git(scrub: Path, tools: Path, env: dict[str, str]) -> set[Path]:
    """Put Apple's Git on the command path and return the reads it needs.

    /usr/bin/git is a shim that looks up the developer directory and writes a
    cache. Resolve it here so commands need neither. Homebrew Git would also
    need grants for its separate libraries.
    """
    found = subprocess.run(["xcrun", "--find", "git"], env=env, stdin=subprocess.DEVNULL,
                           capture_output=True, text=True, check=True, timeout=60).stdout.strip()
    git = Path(found).resolve(strict=True)
    # Git finds its helpers relative to the path it was started from.
    # A symlink in our directory would point it at the wrong prefix.
    launcher = tools / "bin/git"
    # Git tolerates missing user configuration but stops when a read is denied.
    # Linux hides these paths. The macOS sandbox denies them, so supply empty ones.
    # The scrub directory can hold files from an earlier run. The tools directory
    # is new for each launch and already readable. Leave any other home alone:
    # the project's tests can select their own.
    home = tools / "git-home"
    (home / ".config/git").mkdir(parents=True)
    (home / ".gitconfig").touch()
    launcher.write_text(
        "#!/bin/bash\n"
        f'[ "$HOME" != {shlex.quote(str(scrub))} ] || export HOME={shlex.quote(str(home))}\n'
        f'exec {shlex.quote(str(git))} "$@"\n')
    launcher.chmod(0o755)
    prefix = git.parents[1]
    return {git, prefix / "libexec/git-core", prefix / "share/git-core"}


def permissions(context: Path, skills: dict[str, str], tools: Path, comparisons: Path,
                reads: set[Path] = frozenset()) -> list[str]:
    """Permit local commands in the copy and reads of the supplied evidence and tools."""
    paths = {context.resolve(), tools, Path(sys.base_prefix).resolve(), *reads}
    if sys.prefix != sys.base_prefix:
        paths.add(Path(sys.prefix).resolve() / "lib")
    for skill in skills.values():
        paths.add(Path(skill).parent.parent.resolve())  # scrubbed catalog of links
        paths.add(Path(skill).parent.resolve())
    # The npm launcher starts a native executable within its own package.
    # A standalone binary needs no directory grant.
    if binary := shutil.which("codex"):
        launcher = Path(binary).resolve()
        npm = launcher.parts[-4:] == ("@openai", "codex", "bin", "codex.js")
        paths.add(launcher.parents[1] if npm else launcher)
        if npm:
            # Local npm installs can place the binary package beside the launcher.
            for name in ("codex-linux-x64", "codex-linux-arm64", "codex-darwin-x64", "codex-darwin-arm64"):
                peer = launcher.parents[2] / name
                if peer.is_dir():
                    paths.add(peer.resolve())
    if rg := shutil.which("rg"):
        paths.add(Path(rg).resolve())
    roots = ['":minimal"="read"', '":workspace_roots"={"."="write"}']
    roots.append(json.dumps(str(comparisons), ensure_ascii=False) + '="write"')
    for path in sorted(paths):
        roots.append(json.dumps(str(path), ensure_ascii=False) + '="read"')
    return [
        "-c", 'default_permissions="review"',
        "-c", "permissions.review.network.enabled=false",
        "-c", "permissions.review.filesystem={" + ",".join(roots) + "}",
    ]


@dataclass(frozen=True)
class Workspace:
    project: Path
    tmp: Path
    permissions: list[str]

    def arguments(self, *, delegate: bool = False) -> list[str]:
        """Run Codex here. Its wrapper still owns the original worktree."""
        return [
            "-C", str(self.project), "--web-search", "disabled",
            *(["--subagents", "-c", "agents.max_depth=1"] if delegate else ["--no-subagents"]),
            "-c", 'approval_policy="never"',
            "-c", "shell_environment_policy.set.TMPDIR=" + json.dumps(str(self.tmp), ensure_ascii=False),
            *self.permissions,
        ]


def prepare(
    source: Path, base: str, head: str, context: Path, skills: dict[str, str], env: dict[str, str],
    *earlier: str,
) -> Workspace:
    # The macOS sandbox matches physical paths. /var and /tmp are links there.
    scrub = Path(env["HOME"]).resolve()
    env["HOME"] = str(scrub)
    project = review_compare.copy_project(source, scrub, base, head, *earlier)
    tools = python_tools(scrub)
    reads = macos_git(scrub, tools, env) if platform.system() == "Darwin" else set()
    env["PATH"] = str(tools / "bin") + os.pathsep + env["PATH"]
    tmp = Path(tempfile.mkdtemp(prefix=".review-tmp-", dir=project))
    # Test runners can discover configuration in parent directories.
    # Neither the edited project nor its TMPDIR may be a parent of a replay.
    comparisons = Path(tempfile.mkdtemp(prefix="comparisons-", dir=scrub))
    compare = tools / "bin/review-compare"
    shutil.copyfile(review_compare.__file__, compare)
    compare.chmod(0o755)
    (tools / "pins.json").write_text(json.dumps({
        "base": base, "head": head, "project": str(project), "tmp": str(comparisons),
    }))
    return Workspace(project, tmp, permissions(context, skills, tools, comparisons, reads))


if __name__ == "__main__":
    # preflight.sh already validated the three numeric components.
    version = tuple(int(part) for part in sys.argv[1].split("."))
    print("disposable" if platform.system() in HOSTS and version >= MIN_CODEX else "read-only")
