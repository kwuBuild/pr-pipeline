#!/usr/bin/env python3
"""Run the real pr-pipeline controller on one task, without GitHub.

``run`` turns the task into issue 1, starts the unmodified controller loop, waits
until the PR settles, and leaves the final change uncommitted in the task
checkout. Run it under ``timeout``: SIGTERM stops every process and keeps the
latest change. Three wrappers stand in front of the controller:

* ``gh`` is ``github_mock.py``: an issue, its PR, labels and comments in one file.
* ``git`` sends fetch, push and ls-remote to a local bare repository.
* ``codex`` gives every role the model settings of ``--codex-config`` and turns
  off Codex's own approval checks. Use it only inside a disposable sandbox.

Only the engines contact a network. Linux, Python 3.11+, standard library only.
"""

from __future__ import annotations

import argparse
import contextlib
import ctypes
import fcntl
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))  # python -I leaves this folder out
from github_mock import REPO, URL, VERSION, bare, gh, git, github

# Files the controller can add to a worktree after Codex has started.
LATE_FILES = ["dispatch.json", "heartbeat", "result.json", "completion.json", "stderr.log", "exit", "child-exit"]


# --- Codex wrapper ---


def codex(root: Path, args: list[str]) -> int:
    settings = json.loads((root / "settings.json").read_text())
    if args[:1] != ["exec"]:
        os.execv(settings["codex"][0], [*settings["codex"], *args])
    tree, repo = Path.cwd(), Path(settings["repo"])
    # The marker file can appear after Codex starts, so read the role from the worktree name.
    stage = "review" if "--output-schema" in args else "implement" if tree.name.startswith("issue-") else "fix"
    link_local_files(repo, tree)
    with (root / "github.lock").open("w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        run = root / "out" / f"{len(list((root / 'out').glob('*/run.json'))) + 1}-{stage}"
        run.mkdir()
        alive = (run / "alive").open("w")  # locked for as long as this process lives, however it ends
        fcntl.flock(alive, fcntl.LOCK_EX)
        record = {"stage": run.name, "tree": str(tree), "started": time.time(),
                  "scratch": sorted(untracked(tree) - {""})}
        save(run / "run.json", record)
    home = run / "codex-home"
    home.mkdir()
    shutil.copy(root / "codex.toml", home / "config.toml")
    (home / "auth.json").symlink_to(root / "auth.json")  # a link, because this folder can end up in the results
    skills = Path(os.environ["HOME"]) / ".agents/skills"
    if skills.is_dir():
        (home / "skills").symlink_to(skills)
    command = [*settings["codex"], "exec", "--dangerously-bypass-approvals-and-sandbox", "--skip-git-repo-check",
               "--enable", "unified_exec", *same_permissions(args[1:])]
    process = subprocess.Popen(command, stdout=subprocess.PIPE, env={
        **os.environ, **task_environment(settings["environment"], repo, tree),
        "CODEX_HOME": str(home), "GIT_CONFIG_GLOBAL": str(root / "gitconfig")})
    with (run / "codex.txt").open("wb") as log:
        for line in process.stdout:
            log.write(line)
            log.flush()
            sys.stdout.buffer.write(line)
            sys.stdout.buffer.flush()
    code = process.wait()
    record |= {"ended": time.time(), "exit": code}
    save(run / "run.json", record)  # before the snapshot, which can take a while and be interrupted
    if stage != "review":
        try:
            record |= state(record)  # now, because harvest can delete the worktree
        except subprocess.CalledProcessError as error:  # not the engine's fault, so the pipeline goes on
            record["problem"] = str(error)
    save(run / "run.json", record)
    return code


def keep_unsaved_work(root: Path) -> None:
    """Save what an engine left if it was killed together with its wrapper.

    The controller deletes the worktree of a dead engine, but it always asks
    GitHub first. So the ``gh`` stand-in calls this before every answer.
    """
    with (root / "github.lock").open("w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        for path in (root / "out").glob("*/run.json"):
            record = json.loads(path.read_text())
            if "result" in record or record["stage"].endswith("review"):
                continue
            with path.with_name("alive").open() as alive, contextlib.suppress(OSError, subprocess.CalledProcessError):
                fcntl.flock(alive, fcntl.LOCK_EX | fcntl.LOCK_NB)  # fails while the wrapper runs
                save(path, record | state(record))


def state(record: dict) -> dict:
    """What a writer left: its commit, and its full change as a tree."""
    tree = Path(record["tree"])
    return {"commit": git(tree, "rev-parse", "HEAD"), "result": snapshot(tree, record["scratch"])}


def same_permissions(args: list[str]) -> list[str]:
    """Drop the options that would give a role other settings than A and B use.

    The nested command sandbox cannot start in a container, the automatic
    approval reviewer is a different model, and ignoring the config would turn
    provider-side web search back on. Session files are kept because Harbor
    prices them.
    """
    kept, rest = [], iter(args)
    for arg in rest:
        if arg in ("-s", "--sandbox"):
            next(rest)
        elif arg not in ("--approve-for-me", "--ignore-user-config", "--ignore-rules", "--ephemeral"):
            kept.append(arg)
    return kept


def task_environment(image: dict[str, str], repo: Path, tree: Path) -> dict[str, str]:
    """The image's own environment, with paths into the checkout moved to the worktree.

    Many task images set PYTHONPATH to the checkout. Unchanged, tests in a
    worktree would import the original code and pass or fail for the wrong reason.
    """
    env = {key: re.sub(rf"(?<![^:=\s]){re.escape(str(repo))}(?=[/:\s]|$)", lambda _: str(tree), value)
           for key, value in image.items() if key not in ("PWD", "OLDPWD")}
    probe = subprocess.run(["python3", "-c", "import sys; print(chr(10).join(sys.path))"], cwd="/",
                           capture_output=True, text=True, env=image) if shutil.which("python3", path=image["PATH"]) else None
    known = [path for path in env.get("PYTHONPATH", "").split(":") if path]
    for path in probe.stdout.splitlines() if probe and probe.returncode == 0 else []:
        if Path(path).is_relative_to(repo) and (moved := str(tree / Path(path).relative_to(repo))) not in known:
            known.append(moved)  # an editable install
    return env | ({"PYTHONPATH": ":".join(known)} if known else {})


def link_local_files(repo: Path, tree: Path) -> None:
    """Give a new worktree what Git does not copy: dependencies, build output and submodules."""
    names = [name.rstrip("/") for name in git(repo, "ls-files", "-oz", "--directory").split("\0")[:-1]
             if not name.startswith(".claude/") and "__pycache__" not in name and not name.endswith(".pyc")]
    for entry in git(repo, "ls-files", "-sz").split("\0"):
        if entry.startswith("160000 "):
            module = entry.split("\t", 1)[1]
            names += [f"{module}/{child.name}" for child in (repo / module).glob("*") if child.name != ".git"]
    for name in names:
        source, target = repo / name, tree / name
        if os.path.lexists(target) or not target.parent.is_dir():
            continue
        if source.name == "node_modules" and not source.is_symlink():
            mirror_modules(source, target)
        else:
            target.symlink_to(source)
    # Ignore the links too. A pattern such as "build/" matches a directory but not a link to it.
    exclude, raw = git_dir(repo) / "info/exclude", {"encoding": "utf-8", "errors": "surrogateescape"}
    known = exclude.read_text(**raw).splitlines()
    with exclude.open("a", **raw) as out:
        out.writelines(f"/{name}\n" for name in names if f"/{name}" not in known)


def mirror_modules(source: Path, target: Path) -> None:
    """Link each package. Copy workspace links, so they resolve to the worktree's own packages."""
    target.mkdir()
    for entry in source.iterdir():
        if entry.is_symlink():
            (target / entry.name).symlink_to(os.readlink(entry))
        elif entry.name.startswith("@") and entry.is_dir():
            mirror_modules(entry, target / entry.name)
        else:
            (target / entry.name).symlink_to(entry)


# --- Driver ---


def run(args: argparse.Namespace) -> int:
    started = time.time()
    adopt_orphans()
    root, repo = args.root.resolve(), args.repo.resolve()
    git_path = shutil.which("git")
    original = dict(os.environ)
    base, metadata = git(repo, "rev-parse", "HEAD"), git_dir(repo)
    before, refs = untracked(repo), references(repo)
    settings, exclude = metadata / "config", metadata / "info/exclude"
    exclude.parent.mkdir(exist_ok=True)
    exclude.touch()
    saved = {path: path.read_bytes() for path in (settings, exclude)}

    for folder in ("bin", "out", "home/.codex", "remote.git"):
        (root / folder).mkdir(parents=True)
    git(root / "remote.git", "init", "-q", "--bare")
    # Borrow the checkout's objects instead of copying its history.
    (root / "remote.git/objects/info/alternates").write_text(f"{metadata / 'objects'}\n")
    if (metadata / "shallow").exists():
        shutil.copy(metadata / "shallow", root / "remote.git")
    bare(root, "update-ref", "refs/heads/main", base)
    bare(root, "symbolic-ref", "HEAD", "refs/heads/main")
    if "origin" in git(repo, "remote").split():
        git(repo, "config", "--remove-section", "remote.origin")
    git(repo, "remote", "add", "origin", URL + ".git")
    # The pipeline's skill keeps working notes in tmp/ and expects Git to ignore it.
    notes = "" if git(repo, "ls-files", "tmp") else "/tmp/\n"
    exclude.write_text(exclude.read_text().rstrip("\n") + "\n/.claude/worktrees/\n" + notes)
    # Codex runs commands in a login shell, which can reset PATH and so skip the git stand-in below.
    (root / "gitconfig").write_text(
        f'[include]\n\tpath = {original.get("GIT_CONFIG_GLOBAL") or Path.home() / ".gitconfig"}\n'
        f'[url "{root / "remote.git"}"]\n\tinsteadOf = {URL}.git\n')

    login = root / "auth.json"
    shutil.move(args.login, login)
    login.chmod(0o600)
    (root / "home/.codex/auth.json").write_text("{}")  # the reviewer launcher expects the file
    shutil.copy(args.codex_config, root / "codex.toml")
    python = [str(Path(sys.executable).resolve()), "-I"]  # -I: task modules must not shadow the standard library
    binary = str(args.codex.resolve())
    launch = [*python, binary] if binary.endswith(".py") else [binary]
    save(root / "settings.json", {"repo": str(repo), "environment": original,
                                  "codex": launch,
                                  "wake": str(repo / ".claude/worktrees/.tick-state/wake-request")})
    here = Path(__file__).resolve()
    # The controller asks for the versions again and again, and gives up if an answer takes five seconds.
    versions = {"gh": VERSION, "codex": subprocess.run([*launch, "--version"], check=True, capture_output=True, text=True).stdout}
    for name, version in versions.items():
        script(root / "bin" / name, f"[ \"$*\" = --version ] && echo '{version.strip()}' && exit\n"
                                    f'exec "{python[0]}" -I "{here}" {name} "{root}" "$@"')
    script(root / "bin/git", GIT_WRAPPER.format(git=git_path, url=URL, remote=root / "remote.git"))

    sys.path.insert(0, str(args.skills / "tick/lib"))
    import pipeline  # the installed controller defines the label vocabulary
    save(root / "labels.json", sorted(pipeline.WORKFLOW_LABELS))
    with github(root) as hub:
        issue = hub.open("issue", "Complete the task described below", args.task.read_text())
        hub.edit(issue, {"--add-label": [pipeline.LABEL_AVAILABLE]})

    identity = {f"GIT_{who}_{what}": value for who in ("AUTHOR", "COMMITTER")
                for what, value in (("NAME", "bench"), ("EMAIL", "bench@example.invalid"))}
    stopped, cut_off = threading.Event(), set()

    def deadline(*_) -> None:
        if not stopped.is_set():
            stopped.set()
            with contextlib.suppress(OSError):  # it only explains the record, so it must not stop the shutdown
                cut_off.update(at_work(root))
        end(loop.pid, signal.SIGKILL)

    controller_env = {key: value for key, value in original.items() if not key.startswith("PYTHON")}
    with (root / "out/controller.log").open("w") as log:
        loop = subprocess.Popen(
            [sys.executable, str(args.skills / "tick/lib/tick.py"), "--loop", "#1"], cwd=repo, stdout=log, stderr=log,
            stdin=subprocess.DEVNULL, start_new_session=True,
            env={**controller_env, **identity, "PATH": f"{root}/bin:{original['PATH']}", "HOME": str(root / "home"),
                 "PR_PIPELINE_CONFIG": str(args.config.resolve()), "PIPELINE_REPO": REPO})
        signal.signal(signal.SIGTERM, deadline)
        while (ended := os.waitpid(-1, 0))[0] != loop.pid:
            pass  # an orphan that this process adopted
        code = loop.returncode = os.waitstatus_to_exitcode(ended[1])
    stop_everything()  # before the answer is read, because a background program can still change it
    login.unlink(missing_ok=True)
    keep_unsaved_work(root)
    runs = recorded(root)

    with github(root) as hub:
        pull = hub.items.get("2")
        head = hub.head(pull["branch"]) if pull else ""
        labels = (pull or hub.items["1"])["labels"]
    final = latest_answer([record for record in runs if not record["stage"].endswith("review")], head) or base
    outcome = "timeout" if stopped.is_set() else next(
        (label.removeprefix("ai:") for label in labels if label in (
            pipeline.LABEL_READY_FOR_HUMAN, pipeline.LABEL_NEEDS_HUMAN, pipeline.LABEL_MAX_ITERATIONS)),
        f"controller_exit_{code}")
    # Results that could not be saved. A lost log must never cost the answer, and a lost change must be visible.
    lost = [f"{record['stage']}/change: {record.get('problem', 'the worktree is gone')}" for record in runs
            if not record["stage"].endswith("review") and "result" not in record]
    for name in ("tick-log", "harvest-evidence"):  # what the controller did, and why it handed a stage to a human
        with noted(lost, name):
            if (folder := repo / f".claude/worktrees/.{name}").is_dir():
                shutil.copytree(folder, root / "out" / name, symlinks=True, ignore=shutil.ignore_patterns("scratch"))

    # Leave the checkout as an agent working directly in it would: same HEAD, change uncommitted.
    shutil.rmtree(repo / ".claude/worktrees", ignore_errors=True)
    with contextlib.suppress(OSError):
        (repo / ".claude").rmdir()
    git(repo, "worktree", "prune")
    for path, content in saved.items():
        path.write_bytes(content)
    for name in untracked(repo) - before:
        path = repo / name
        shutil.rmtree(path, ignore_errors=True) if path.is_dir() and not path.is_symlink() else path.unlink()
    git(repo, "read-tree", "-u", "--reset", final)
    git(repo, "reset", "-q")
    for name, commit in references(repo).items():
        if refs.get(name) != commit:
            git(repo, "update-ref", *([name, refs[name]] if name in refs else ["-d", name]))

    stages = []
    for record in runs:
        folder = root / "out" / record["stage"]
        completed = record.get("exit") == 0
        # Only the deadline's own victim is excused. An engine that failed earlier has failed, also in a trial that timed out.
        interrupted = not completed and record["stage"] in cut_off
        stages.append({"stage": record["stage"], "completed": completed, "interrupted": interrupted})
        # Nobody saw the end of an engine that was killed together with its wrapper.
        if ended := record.get("ended", time.time() if interrupted else None):
            stages[-1] |= {"wall_sec": round(ended - record["started"], 1), "ended_sec": round(ended - started, 1)}
        with noted(lost, f"{record['stage']}/sessions"):
            if (sessions := folder / "codex-home/sessions").is_dir():
                sessions.rename(folder / "sessions")
        shutil.rmtree(folder / "codex-home", ignore_errors=True)
        (folder / "alive").unlink(missing_ok=True)
        with noted(lost, f"{record['stage']}/model.patch"):
            if "result" in record:  # the change so far, so that the replay can score every stage
                with (folder / "model.patch").open("wb") as patch:
                    subprocess.run(["git", "-C", repo, "diff", "--binary", base, record["result"]], check=True, stdout=patch)
    with noted(lost, "github.json"):
        shutil.copyfile(root / "github.json", root / "out/github.json")

    unexpected = root / "out/unexpected.log"
    save(root / "out/workflow.json", {"workflow": "C", "outcome": outcome, "stages": stages, "not_saved": lost,
                                      "unsupported_calls": unexpected.read_text().count("\n") if unexpected.exists() else 0,
                                      "wall_sec": round(time.time() - started, 1)})
    return 124 if stopped.is_set() else 0


# The controller pins its own URL rewrites. Replace them only for commands that contact the remote.
GIT_WRAPPER = """for word in "$@"; do
  case "$word" in
    fetch|push|ls-remote)
      unset GIT_CONFIG_COUNT
      exec "{git}" -c 'url.{remote}.insteadOf={url}.git' "$@" ;;
  esac
done
exec "{git}" "$@\""""


@contextlib.contextmanager
def noted(lost: list[str], name: str):
    try:
        yield
    except (OSError, shutil.Error, subprocess.CalledProcessError) as error:
        lost.append(f"{name}: {error}")


def recorded(root: Path) -> list[dict]:
    """Every engine run so far, oldest first."""
    return sorted((json.loads(path.read_text()) for path in (root / "out").glob("*/run.json")),
                  key=lambda record: record["started"])


def at_work(root: Path) -> set[str]:
    """The stages whose engine is running now: its wrapper holds the lock and has recorded no exit."""
    found = set()
    for path in (root / "out").glob("*/run.json"):
        with path.with_name("alive").open() as alive:
            try:
                fcntl.flock(alive, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                if "exit" not in json.loads(path.read_text()):
                    found.add(path.parent.name)
    return found


def latest_answer(writers: list[dict], head: str) -> str:
    """The newest version that a writer left, published or not. Prefer the PR when it is that version."""
    for record in reversed(writers):
        if "result" in record:
            return head if record.get("exit") == 0 and record["commit"] == head else record["result"]
        if head:
            break  # this version could not be read, so the PR has the newest one that can
    return head


def git_dir(repo: Path) -> Path:
    return Path(git(repo, "rev-parse", "--absolute-git-dir"))


def untracked(repo: Path) -> set[str]:
    return set(git(repo, "ls-files", "-oz", "--exclude-standard").split("\0"))


def references(repo: Path) -> dict[str, str]:
    lines = git(repo, "for-each-ref", "--format=%(refname) %(objectname) %(symref)").splitlines()
    return {name: commit for name, commit, symbolic in (line.split(" ") for line in lines) if not symbolic}


def snapshot(tree: Path, scratch: list[str]) -> str:
    """Write a worktree's full state, committed or not, without the pipeline's own files."""
    index = git_dir(tree) / "index"
    env = {**os.environ, "GIT_INDEX_FILE": str(index) + ".snapshot"}
    shutil.copy(index, env["GIT_INDEX_FILE"])
    tracked = set(git(tree, "ls-files", "-z").split("\0"))
    # Take them out afterwards. `git add` fails if it must leave out a file that .gitignore covers too.
    git(tree, "add", "-A", env=env)
    ours = [name for name in set(git(tree, "ls-files", "-z", env=env).split("\0")) - tracked
            if name in {*scratch, *LATE_FILES} or name.startswith(".pr-")]
    git(tree, "update-index", "--force-remove", "--", *ours, env=env)
    return git(tree, "write-tree", env=env)


def adopt_orphans() -> None:
    """Make this process the parent of every descendant whose own parent ends, so that none can escape."""
    if ctypes.CDLL(None, use_errno=True).prctl(36, 1, 0, 0, 0):  # PR_SET_CHILD_SUBREAPER
        raise OSError(ctypes.get_errno(), "cannot adopt orphans")


def stop_everything() -> None:
    """Stop all descendants, also those that started a session of their own."""
    started = time.monotonic()
    while family := descendants(os.getpid()):
        for pid in family:
            end(pid, signal.SIGTERM if time.monotonic() - started < 1 else signal.SIGKILL)
        with contextlib.suppress(ChildProcessError):
            while os.waitpid(-1, os.WNOHANG)[0]:
                pass
        if time.monotonic() - started > 15:  # `timeout -k 30` would end this process before the answer is saved
            break
        time.sleep(0.05)


def descendants(ancestor: int) -> list[int]:
    children: dict[int, list[int]] = {}
    for path in Path("/proc").glob("[0-9]*/stat"):
        with contextlib.suppress(OSError):  # it just ended
            parent = path.read_bytes().rpartition(b")")[2].split()[1]
            children.setdefault(int(parent), []).append(int(path.parent.name))
    found = [ancestor]
    for pid in found:
        found += children.get(pid, [])
    return found[1:]


def end(pid: int, how: signal.Signals) -> None:
    with contextlib.suppress(ProcessLookupError):
        os.kill(pid, how)


def script(path: Path, body: str) -> None:
    path.write_text(f"#!/bin/sh\n{body}\n")
    path.chmod(0o755)


def save(path: Path, value) -> None:
    """Replace the file in one step, because this process can be killed at any moment."""
    temporary = path.with_name(f"{path.name}.{os.getpid()}")
    temporary.write_text(json.dumps(value, indent=1) + "\n")
    temporary.replace(path)


def main() -> int:
    if sys.argv[1:2] == ["codex"]:
        return codex(Path(sys.argv[2]), sys.argv[3:])
    if sys.argv[1:2] == ["gh"]:
        keep_unsaved_work(Path(sys.argv[2]))
        return gh(Path(sys.argv[2]), sys.argv[3:])
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("command", choices=["run"])
    for name, helped in (("root", "new directory for state and logs"), ("repo", "task checkout"),
                         ("task", "file with the task text"), ("skills", "pr-pipeline skills directory"),
                         ("config", "pr-pipeline settings"), ("codex-config", "Codex config.toml"),
                         ("login", "Codex auth.json; it is removed after the run"),
                         ("codex", "real codex binary")):
        parser.add_argument(f"--{name}", type=Path, required=True, help=helped)
    return run(parser.parse_args())


if __name__ == "__main__":
    sys.exit(main())
