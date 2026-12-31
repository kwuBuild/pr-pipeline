"""Validate ladder evidence; absent, invalid, or mismatched evidence fails."""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import re
import shlex
import sys
import tomllib

from session_report import read_session


# Independent expectation: deriving this from the controller's composer would
# accept defects in that composer. Controller changes need explicit review here.
# There is no push grant. Only the controller publishes.
COMMON_GRANTS = {
    "Read", "Edit", "Write", "Bash(git add *)", "Bash(git commit *)",
    "Bash(git status)", "Bash(git status *)", "Bash(git diff *)", "Bash(git log *)",
    "Bash(git rev-parse *)", "Bash(git merge-base *)",
}
HYGIENE = "review-response-hygiene"
STAGE_SKILLS = {
    "implement": ("definition-of-done",),
    "fix": (HYGIENE, "definition-of-done"),
}
CODEX_POLICY = "workspace-write with --approve-for-me"
CODEX_EFFORT = re.compile(r'model_reasoning_effort="(?:low|medium|high|xhigh)"')
# One word of a command line: plain characters, or a quoted string that expands
# nothing. An operator, a redirection or a comment is never part of a word.
SHELL_WORD = r"""(?:[^\s;|&<>()$`\\"'#]|'[^'\n]*'|"[^"$`\\\n]*")+"""


def records(path: Path):
    with path.open() as stream:
        for number, line in enumerate(stream, 1):
            record = json.loads(line)
            if not isinstance(record, dict):
                raise ValueError(f"{path}:{number}: expected an object")
            yield record


def audit(path: Path, checkout: Path, install: Path) -> None:
    checkout = checkout.resolve()
    state = checkout / ".claude/worktrees"
    controller = install.resolve() / "skills/tick/lib/tick.py"
    covered = False
    count = 0
    for entry in records(path):
        cwd, opened = entry.get("cwd"), entry.get("path")
        if not isinstance(cwd, str) or not Path(cwd).is_absolute() or not isinstance(opened, str) or not opened:
            raise ValueError("audit record lacks a usable cwd/path")
        resolved = (Path(cwd) / opened).resolve()
        if resolved.is_relative_to(checkout) and not resolved.is_relative_to(state):
            raise ValueError(f"forbidden target open: {resolved}")
        covered |= resolved == controller and Path(cwd).resolve() == checkout
        count += 1
    if not covered:
        raise ValueError("audit has no installed tick source open from the target checkout")
    print(f"validated {count} opens, including the installed tick source")


def launches(observed: Path, engine: str):
    """Yield the recorded engine sessions of one binary, never its other calls."""
    found = False
    session = {"claude": "-p", "codex": "exec"}[engine]
    for path in sorted(observed.glob(f"{engine}-*.launch.json")):
        entry = json.loads(path.read_text())
        argv = entry.get("argv")
        if not isinstance(argv, list) or not all(isinstance(arg, str) for arg in argv):
            raise ValueError(f"{path}: invalid argv")
        if session not in argv:
            continue  # Startup version probes are not engine sessions.
        if not isinstance(entry.get("cwd"), str) or not Path(entry["cwd"]).is_absolute():
            raise ValueError(f"{path}: missing launch cwd")
        if not isinstance(entry.get("dispatch"), dict):
            raise ValueError(f"{path}: missing dispatch snapshot; rerun with the current observer")
        found = True
        yield Path(str(path).removesuffix(".launch.json")), entry
    if not found:
        raise ValueError(f"no recorded {engine} sessions; rerun with the current observer")


def writers(observed: Path, engine: str, checkout: Path, issue: int, pr: int):
    """Yield each writer launch with its stage, bound to this run's worktrees.

    Both stages must be present: a cycle without a fixer proves nothing.
    """
    worktrees = {"implement": (issue, f"issue-{issue}"), "fix": (pr, f"pr-{pr}")}
    seen = set()
    for stem, entry in launches(observed, engine):
        marker = entry["dispatch"]
        stage = marker.get("stage")
        if engine == "codex" and stage == "review":
            continue
        if stage not in worktrees or marker.get("pr_number") != worktrees[stage][0]:
            raise ValueError(f"{stem.name}: unexpected dispatch stage or item")
        if marker.get("engine") != engine:
            raise ValueError(f"{stem.name}: dispatched for {marker.get('engine')}, not {engine}")
        if Path(entry["cwd"]).resolve() != checkout.resolve() / ".claude/worktrees" / worktrees[stage][1]:
            raise ValueError(f"{stem.name}: launch is outside the expected worktree")
        seen.add(stage)
        yield stem, entry, stage
    if seen != set(worktrees):
        raise ValueError(f"no {engine} {' or '.join(sorted(set(worktrees) - seen))} launch recorded")


def finished_fixers(observed: Path, engine: str, checkout: Path, issue: int, pr: int):
    """Yield the fixer launches the controller logged that also exited zero."""
    logged = {
        event.get("dispatch_id")
        for path in (checkout.resolve() / ".claude/worktrees/.tick-log").glob("tick-*.jsonl")
        for event in records(path)
        if event.get("action") == "launch" and event.get("stage") == "fix" and event.get("pr") == pr
    }
    for stem, entry, stage in writers(observed, engine, checkout, issue, pr):
        identity = entry["dispatch"].get("dispatch_id")
        if (stage == "fix" and isinstance(identity, str) and identity and identity in logged
                and Path(f"{stem}.exit").read_text().strip() == "0"):
            yield stem, identity


def skill_load(observed: Path, checkout: Path, issue: int, pr: int) -> None:
    """A Claude fixer loaded the hygiene skill through the native Skill tool.

    The `launch` check proves which install `--plugin-dir` names.
    """
    for stem, identity in finished_fixers(observed, "claude", checkout, issue, pr):
        calls, _ = read_session(str(stem) + ".jsonl")
        if any(call["name"] == "Skill" and call["input"].get("skill") == f"pr-pipeline:{HYGIENE}"
               and call["is_error"] is False and call["output"].strip() for call in calls):
            print(f"successful hygiene skill load in fixer {identity}: {stem.name}")
            return
    raise ValueError(f"no successful hygiene skill load bound to PR #{pr}'s fixer dispatch")


def launch(observed: Path, checkout: Path, install: Path, issue: int, pr: int,
           mode: str, verify_tool: str, settings: str) -> None:
    """Compare every Claude writer's whole argv with the launcher's shape.

    An option this does not know, in any position, is a difference in the
    permission boundary and fails.
    """
    count = 0
    for stem, entry, stage in writers(observed, "claude", checkout, issue, pr):
        rest = list(entry["argv"])

        def take(*expected: str) -> None:
            if rest[:len(expected)] != list(expected):
                raise ValueError(f"{stem.name}: expected {' '.join(expected)} at: {' '.join(rest)[:200]}")
            del rest[:len(expected)]

        def value(name: str) -> str:
            take(name)
            if not rest or rest[0].startswith("-"):
                raise ValueError(f"{stem.name}: missing value for {name}")
            return rest.pop(0)

        take("-p", "--permission-mode", mode)
        grants = value("--allowedTools")
        take("--output-format", "stream-json", "--verbose")
        if rest[:1] == ["--model"]:
            value("--model")
        if settings:
            take("--settings", settings)
        if Path(value("--plugin-dir")).resolve() != install.resolve():
            raise ValueError(f"{stem.name}: skills come from outside the install")
        if stage == "fix" and not isinstance(json.loads(value("--json-schema")), dict):
            raise ValueError(f"{stem.name}: invalid report schema")
        if rest:
            raise ValueError(f"{stem.name}: unexpected arguments: {' '.join(rest)[:200]}")
        tokens = re.findall(r"[A-Za-z]+\([^()\r\n]*\)|[A-Za-z]+", grants)
        if " ".join(tokens) != grants:
            raise ValueError(f"{stem.name}: invalid allowedTools serialization")
        expected = COMMON_GRANTS | {f"Bash({verify_tool})"} | {
            f"Skill(pr-pipeline:{name})" for name in STAGE_SKILLS[stage]}
        if set(tokens) != expected or len(tokens) != len(expected):
            raise ValueError(f"{stem.name}: grants differ: extra={set(tokens) - expected}, missing={expected - set(tokens)}")
        count += 1
    print(f"validated the exact argv, mode and grants of {count} launches")


def neighbours(config: Path, target: str) -> dict[str, list[str]]:
    """The other configured targets and the literal part of their grants."""
    repos = tomllib.loads(config.read_text()).get("repos", {})
    others = {
        repo: [tool.removesuffix(" *") for tool in table.get("verify_tools", [])]
        for repo, table in repos.items() if repo.casefold() != target.casefold()
    }
    if len(others) == len(repos):
        raise ValueError(f"{config} does not configure {target}")
    if not others:
        raise ValueError(f"{config} configures only {target}, so target isolation cannot be tested")
    return others


def names(prompt: str, repo: str) -> bool:
    """Whether the prompt names a repository, as a slug or inside a URL or remote.

    A repository name can contain dots, so `owner/b.io` is not `owner/b`. Only
    a `.git` suffix leaves the name the same.
    """
    return re.search(rf"(?<![\w.-]){re.escape(repo)}(?:\.git)?(?!\.?[\w-])", prompt, re.IGNORECASE) is not None


def proves(command: str, verify: str) -> bool:
    """Whether a zero exit of a recorded command proves that ``verify`` passed.

    Codex records the shell that it used, as in `/bin/bash -lc 'make test'`.
    The verification must be the whole script or the start of an `&&` list. An
    earlier command could end the script, and any other operator can hide a
    failure.
    """
    invocation = r"[ \t]+".join(map(re.escape, verify.split()))
    then = rf"[ \t]*&&[ \t]*{SHELL_WORD}(?:[ \t]+{SHELL_WORD})*"
    return re.fullmatch(rf"\s*{invocation}(?:{then})*\s*", script(command)) is not None


def script(command: str) -> str:
    """The script of a recorded command, without the shell that Codex ran it with."""
    try:
        argv = shlex.split(command)
    except ValueError:
        return command
    if len(argv) == 3 and Path(argv[0]).name in ("bash", "sh", "zsh") and argv[1] in ("-c", "-lc"):
        return argv[2]
    return command


def names_link(command: str, cwd: str, link: str) -> bool:
    """Whether a command has ``link`` in the dispatch directory as an argument.

    The path that the command gives counts, and not the file it resolves to: a
    read of the installed file does not show that the engine used the link. The
    worktree is gone when this runs, so nothing here can follow the link.
    """
    lexer = shlex.shlex(script(command), posix=True, punctuation_chars=True)
    lexer.whitespace_split = True
    try:
        words = list(lexer)
    except ValueError:
        return False
    moves = {"cd", "pushd"} & set(words)
    for word in words:
        # A relative path means another file after a change of directory.
        path = os.path.normpath(os.path.join(cwd, word))
        if (path.endswith(f"/{link}") and (os.path.isabs(word) or not moves)
                and Path(path.removesuffix(f"/{link}")).resolve() == Path(cwd).resolve()):
            return True
    return False


def instructions(prompt: str, stage: str, head: str) -> str:
    """The controller's own text in a writer prompt, on one line.

    An issue body, a review, a PR body and an issue contract are quoted between
    two controller lines. Quoted text can repeat the closing line, so its last
    occurrence ends the quotation.
    """
    opening, closing = {
        "implement": ("\nIssue body:\n", f"\nYou are on branch {head}. "),
        "fix": ("\n## Review Findings\n", "\n## Revision workflow\n"),
    }[stage]
    start, end = prompt.find(opening), prompt.rfind(closing)
    if not 0 <= start < end:
        raise ValueError(f"the {stage} prompt has no {closing.strip()!r} after {opening.strip()!r}")
    return " ".join((prompt[:start] + prompt[end:]).split())


def has_command(text: str, command: str) -> bool:
    """Whether the text names a command, and not a longer word that holds it."""
    return re.search(rf"(?<![\w./-]){re.escape(command)}(?![\w-])", text, re.IGNORECASE) is not None


def codex_commands(path: Path) -> list[dict]:
    """The successful commands of one completed `codex exec --json` stream."""
    commands, completed = [], False
    for event in records(path):
        kind = event.get("type")
        if kind == "turn.failed":
            raise ValueError(f"{path.name}: the turn failed")
        if kind in ("turn.started", "turn.completed"):
            completed = kind == "turn.completed"
        item = event.get("item")
        if (kind == "item.completed" and isinstance(item, dict) and item.get("type") == "command_execution"
                and item.get("status") == "completed" and type(item.get("exit_code")) is int
                and item["exit_code"] == 0 and isinstance(item.get("command"), str)
                and isinstance(item.get("aggregated_output"), str)):
            commands.append(item)
    if not completed:
        raise ValueError(f"{path.name}: no completed turn")
    return commands


def codex(observed: Path, checkout: Path, install: Path, config: Path, target: str,
          issue: int, pr: int, head: str, verify_command: str) -> None:
    """Check both Codex writers: argv, destination, isolation and real work."""
    others = neighbours(config, target)
    skills = install.resolve() / "skills"
    commands = {}
    for stem, entry, stage in writers(observed, "codex", checkout, issue, pr):
        argv, marker = entry["argv"], entry["dispatch"]
        rest = argv[5:]
        if rest[:1] == ["--model"] and len(rest) > 1 and not rest[1].startswith("-"):
            rest = rest[2:]
        if rest[:1] == ["-c"] and len(rest) > 1 and CODEX_EFFORT.fullmatch(rest[1]):
            rest = rest[2:]
        if argv[:5] != ["exec", "--json", "--color", "never", "--approve-for-me"] or rest != ["-"]:
            raise ValueError(f"{stem.name}: unexpected writer argv: {' '.join(argv)[:300]}")
        if marker.get("permission_policy") != CODEX_POLICY:
            raise ValueError(f"{stem.name}: unexpected recorded policy {marker.get('permission_policy')!r}")
        destination = marker.get("publication")
        if (not isinstance(destination, dict) or destination.get("branch") != head
                or destination.get("remote") != "origin"
                or str(destination.get("repo")).casefold() != target.casefold()):
            raise ValueError(f"{stem.name}: the dispatch publishes elsewhere: {destination}")

        prompt = Path(f"{stem}.prompt").read_text()
        own = instructions(prompt, stage, head)
        needed = {
            "implement": [f"You are on branch {head}. ",
                          "Do not push. Only the controller can publish the verified commit to origin. "],
            "fix": [f"the full PR from {head} at ",
                    "Do not push. Only the controller can publish the verified revision to origin. "],
        }[stage]
        if missing := [text for text in needed if text not in own]:
            raise ValueError(f"{stem.name}: the controller's instructions lack {missing}")
        # A notice that commands are configured does not name this target's.
        if not has_command(own, verify_command):
            raise ValueError(f"{stem.name}: the controller's instructions do not name `{verify_command}`")
        # Review text reaches the fixer, and a reviewer may name any command.
        # Only the implementer's prompt is free of other engines' prose.
        leaked = [repo for repo in others if names(prompt, repo)]
        leaked += [tool for tools in others.values() for tool in tools
                   if has_command(prompt if stage == "implement" else own, tool)]
        if leaked:
            raise ValueError(f"{stem.name}: the prompt names another target's {leaked}")

        for name in STAGE_SKILLS[stage]:
            link = entry.get("skill_links", {}).get(f"pr-pipeline-{name}/{name}")
            if link != str(skills / name):
                raise ValueError(f"{stem.name}: skill link {name} resolves to {link}, not the install")
        if Path(f"{stem}.exit").read_text().strip() != "0":
            continue
        ran = codex_commands(Path(f"{stem}.jsonl"))
        if any(proves(item["command"], verify_command) for item in ran):
            commands[stage] = True
    if set(commands) != set(STAGE_SKILLS):
        raise ValueError(f"no successful `{verify_command}` in a completed "
                         f"{' or '.join(sorted(set(STAGE_SKILLS) - set(commands)))} session")

    doc = skills / HYGIENE / "SKILL.md"
    link = f".agents/skills/pr-pipeline-{HYGIENE}/{HYGIENE}/SKILL.md"
    text = [line.strip() for line in doc.read_text().splitlines() if len(line.strip()) >= 40]
    for stem, identity in finished_fixers(observed, "codex", checkout, issue, pr):
        cwd = json.loads(Path(f"{stem}.launch.json").read_text())["cwd"]
        for item in codex_commands(Path(f"{stem}.jsonl")):
            if (names_link(item["command"], cwd, link)
                    and any(line in item["aggregated_output"] for line in text)):
                print(f"validated both Codex writers; hygiene read in fixer {identity}: {stem.name}")
                return
    raise ValueError(f"no successful hygiene read through {link} bound to PR #{pr}'s fixer dispatch")


def config(path: Path, targets: list[str]) -> None:
    """Require saved operator state that an upgrade could lose."""
    document = tomllib.loads(path.read_text())
    if not document.get("operator", {}).get("login"):
        raise ValueError(f"{path} has no operator login")
    configured = [repo for repo, table in document.get("repos", {}).items() if table]
    if not configured:
        raise ValueError(f"{path} configures no target")
    known = {repo.casefold() for repo in configured}
    if missing := [target for target in targets if target.casefold() not in known]:
        raise ValueError(f"{path} does not configure {', '.join(missing)}")
    print(f"{path} configures {', '.join(configured)}")


def main() -> int:
    parser = argparse.ArgumentParser(description=(__doc__ or "").splitlines()[0])
    sub = parser.add_subparsers(dest="check", required=True)
    run = [("observed", Path), ("checkout", Path)]
    checks = {
        "audit": (audit, [("path", Path), ("checkout", Path), ("install", Path)]),
        "skill-load": (skill_load, [*run, ("issue", int), ("pr", int)]),
        "launch": (launch, [*run, ("install", Path), ("issue", int), ("pr", int),
                            ("mode", str), ("verify_tool", str), ("settings", str)]),
        "neighbours": (neighbours, [("config", Path), ("target", str)]),
        "config": (config, [("path", Path), ("targets", [str])]),
        "codex": (codex, [*run, ("install", Path), ("config", Path), ("target", str), ("issue", int),
                          ("pr", int), ("head", str), ("verify_command", str)]),
    }
    for name, (_, fields) in checks.items():
        command = sub.add_parser(name)
        for field, kind in fields:
            if isinstance(kind, list):
                command.add_argument(field, type=kind[0], nargs="*")
            else:
                command.add_argument(field, type=kind)
    args = vars(parser.parse_args())
    check = args.pop("check")
    try:
        checks[check][0](**args)
    except (OSError, ValueError, TypeError, AttributeError, KeyError) as error:
        print(f"invalid {check} evidence: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
