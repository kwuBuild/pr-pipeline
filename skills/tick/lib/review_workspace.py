"""Supply the reviewer with its own local Git history, never a linked worktree."""

from __future__ import annotations

from dataclasses import dataclass
import json
import os
from pathlib import Path
import shutil
import sys
import tempfile

import review_compare

MIN_CODEX = (0, 180, 0)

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


def permissions(context: Path, skills: dict[str, str], tools: Path, comparisons: Path) -> list[str]:
    """Permit local commands in the copy and reads of the supplied evidence and tools."""
    paths = {context.resolve(), tools, Path(sys.base_prefix).resolve()}
    if sys.prefix != sys.base_prefix:
        paths.add(Path(sys.prefix).resolve() / "lib")
    for skill in skills.values():
        paths.add(Path(skill).parent.parent)  # scrubbed catalog of links
        paths.add(Path(skill).parent.resolve())
    # The npm launcher starts a native executable within its own package.
    # A standalone binary needs no directory grant.
    if binary := shutil.which("codex"):
        launcher = Path(binary).resolve()
        npm = launcher.parts[-4:] == ("@openai", "codex", "bin", "codex.js")
        paths.add(launcher.parents[1] if npm else launcher)
        if npm:
            # Local npm installs can place the binary package beside the launcher.
            for name in ("codex-linux-x64", "codex-linux-arm64"):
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

    def arguments(self) -> list[str]:
        """Run Codex here. Its wrapper still owns the original worktree."""
        return [
            "-C", str(self.project), "--web-search", "disabled", "--no-subagents",
            "-c", 'approval_policy="never"',
            "-c", "shell_environment_policy.set.TMPDIR=" + json.dumps(str(self.tmp), ensure_ascii=False),
            *self.permissions,
        ]


def prepare(
    source: Path, base: str, head: str, context: Path, skills: dict[str, str], env: dict[str, str],
) -> Workspace:
    scrub = Path(env["HOME"])
    project = review_compare.copy_project(source, scrub, base, head)
    tools = python_tools(scrub)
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
    return Workspace(project, tmp, permissions(context, skills, tools, comparisons))


if __name__ == "__main__":
    # preflight.sh already validated the three numeric components.
    version = tuple(int(part) for part in sys.argv[1].split("."))
    print("disposable" if version >= MIN_CODEX else "read-only")
