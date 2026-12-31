#!/usr/bin/env python3
"""Scripted stand-in for ``codex``: walks pr-pipeline through a full cycle with no model call.

It implements, asks for changes once, fixes, then approves. The offline tests
use it, and so does ``--ak rehearsal=true``, which checks the adapter in a real
task image before a real model runs. The tests set REHEARSAL to pick another
ending: ``hang-<role>``, ``killed-<role>``, ``crash-<role>``, ``garbled-fix`` (a
committed fix whose report the controller refuses), ``never-approve``,
``ask-human``, ``awkward`` (files that are not UTF-8, and results that cannot be
saved), ``unsaved`` (the driver cannot save the implementer's change), ``helper``
and ``helper-hang-<role>`` (a background program keeps running), or
``killed-once-hang-<role>`` (only the first engine is killed).
"""

import json
import os
import signal
import subprocess
import sys
import time
from pathlib import Path


PLAY = os.environ.get("REHEARSAL", "")
AWKWARD = {b"latin1.txt": b"caf\xe9\n", b"caf\xe9.txt": b"name\n", b"image.bin": bytes(range(256))}


def main() -> None:
    args = sys.argv[1:]
    if args == ["--version"]:
        print("codex-cli 0.155.1")
        return
    prompt = sys.stdin.read() if args[-1] == "-" else args[-1]
    marker_file = Path("dispatch.json")
    while not marker_file.exists():  # published just after launch
        time.sleep(0.1)
    marker = json.loads(marker_file.read_text())
    role = "review" if "--output-schema" in args else "fix" if marker["stage"] == "fix" else "implement"
    note = Path("REHEARSAL.txt")
    if role == "implement":
        note.write_text("implemented\n")
        Path("tmp").mkdir(exist_ok=True)  # the pipeline's skill keeps working notes here
        Path("tmp/notes.md").write_text("not part of the change\n")
        if PLAY == "awkward":
            for name, content in AWKWARD.items():
                Path(os.fsdecode(name)).write_bytes(content)
    if role == "fix":
        note.write_text("implemented\nfixed\n")
        if PLAY == "awkward":  # the driver wants to write files here
            Path(os.environ["CODEX_HOME"]).with_name("model.patch").mkdir()
            (Path(os.environ["CODEX_HOME"]).parents[1] / "tick-log").write_text("in the way")
            (Path(os.environ["CODEX_HOME"]).parents[1] / "github.json").mkdir()
    if "helper" in PLAY:  # a background program that outlives the engine and keeps changing the checkout
        checkout = subprocess.check_output(["git", "rev-parse", "--path-format=absolute", "--git-common-dir"], text=True)
        subprocess.Popen(["sh", "-c", "for i in $(seq 900); do date >> generated.txt; sleep 0.1; done"], start_new_session=True,
                         cwd=Path(checkout.strip()).parent, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                         stderr=subprocess.DEVNULL)
    record_session(args, role, prompt)
    if PLAY.endswith(f"hang-{role}"):
        time.sleep(600)
    first = Path(os.environ["CODEX_HOME"]).parent.name.startswith("1-")
    if PLAY == f"killed-{role}" or PLAY.startswith("killed-once") and first:
        os.killpg(0, signal.SIGKILL)  # as when the machine runs out of memory: nothing can clean up
    if PLAY == f"crash-{role}":
        sys.exit("rehearsed failure")
    message = {"implement": implement, "review": review, "fix": fix}[role](marker, note)
    if PLAY == "unsaved" and role == "implement":  # the driver wants to write a file here
        private = subprocess.check_output(["git", "rev-parse", "--absolute-git-dir"], text=True).strip()
        Path(private, "index.snapshot").mkdir()
    if "-o" in args:
        Path(args[args.index("-o") + 1]).write_text(message)
    print(json.dumps({"type": "thread.started", "thread_id": "rehearsal"}))
    print(json.dumps({"type": "turn.started"}))
    print(json.dumps({"type": "item.completed", "item": {"type": "agent_message", "text": message}}))
    print(json.dumps({"type": "turn.completed", "usage": USAGE}))


def implement(marker: dict, note: Path) -> str:
    if PLAY == "ask-human":
        return "The task is ambiguous.\nNEEDS_HUMAN_DECISION"
    head = commit(str(note), *(map(os.fsdecode, AWKWARD) if PLAY == "awkward" else ()))
    Path(".pr-body.md").write_text(
        "Rehearsal change\n\n## Summary\nCloses #1\n\n## Why this approach\nRehearsal.\n\n"
        "## What changed\nOne file.\n\n## Test coverage\nDefinition of done: n/a — rehearsal only\n\n"
        "### New and changed tests\n- none\n\n## Test plan\nNone.\n")
    return f"Implementation head: {head}\nIMPLEMENTATION_COMPLETE"


def review(marker: dict, note: Path) -> str:
    fixed = "fixed" in note.read_text() and PLAY != "never-approve"
    finding = {"id": "F1", "severity": "major", "location": "REHEARSAL.txt:1", "explanation": "Not fixed yet.",
               "evidence": "Read the file.", "resolution": ""}
    return json.dumps({
        "report_protocol_version": 2, "verdict": "ready_for_human" if fixed else "changes_requested",
        "reasoning": "Rehearsal.", "scope": "Rehearsal.", "findings": [] if fixed else [finding],
        "verification": "Read the file.", "risks": "", "observations": ""})


def fix(marker: dict, note: Path) -> str:
    if PLAY == "garbled-fix":
        commit(str(note))
        return "Fixed."
    return json.dumps({
        "report_protocol_version": marker["report_protocol_version"], "dispatch_id": marker["dispatch_id"],
        "pinned_head": marker["head_sha"], "published_head": commit(str(note)),
        "review_sha256": marker["review_sha256"], "outcome": "FIXES_PUSHED_RECHECK_NEEDED",
        "revision_summary": "Rehearsal fix.",
        "findings": [{"reference": ref, "disposition": "repair", "assessment": "Correct.",
                      "evidence": "Read the file.", "change": "Added the missing line."}
                     for ref in marker["review_handoff"]["finding_refs"]],
        "verification": "Read the file.", "verification_status": "passed", "verification_waiver": "",
        "documentation": "None needed.", "remaining_work": "None."})


def commit(*files: str) -> str:
    subprocess.run(["git", "add", *files], check=True)
    subprocess.run(["git", "commit", "-q", "-m", "Rehearsal change\n\nWhat:\nAdd one file.\n\nWhy:\nRehearsal."],
                   check=True, stdout=sys.stderr)
    return subprocess.check_output(["git", "rev-parse", "HEAD"], text=True).strip()


USAGE = {"input_tokens": 1000, "cached_input_tokens": 400, "output_tokens": 100, "total_tokens": 1100}


def record_session(args: list[str], role: str, prompt: str) -> None:
    """Write the session file that Harbor prices, plus what the tests inspect."""
    folder = Path(os.environ["CODEX_HOME"]) / "sessions/2026/01/01"
    folder.mkdir(parents=True)
    stamp = "2026-01-01T00:00:00Z"
    events = [
        ("session_meta", {"id": role, "cli_version": "0.155.1"}),
        ("turn_context", {"model": args[args.index("--model") + 1]}),
        ("response_item", {"type": "message", "role": "assistant", "content": [{"type": "output_text", "text": role}]}),
        ("event_msg", {"type": "token_count", "info": {"total_token_usage": USAGE, "last_token_usage": USAGE}}),
        ("rehearsal", {"role": role, "args": args, "cwd": os.getcwd(), "prompt": prompt, "files": files("."),
                       "skills": files(".agents/skills") + files(os.environ["CODEX_HOME"] + "/skills"),
                       "env": {k: os.environ.get(k) for k in ("HOME", "PYTHONPATH", "OPENAI_API_KEY") if k in os.environ},
                       "has_login": (Path(os.environ["CODEX_HOME"]) / "auth.json").exists(),  # never the login itself
                       "fetches": shell_can_fetch(),
                       "config": (Path(os.environ["CODEX_HOME"]) / "config.toml").read_text()}),
    ]
    (folder / "rollout-1.jsonl").write_text("".join(
        json.dumps({"timestamp": stamp, "type": kind, "payload": payload}) + "\n" for kind, payload in events))


def shell_can_fetch() -> bool:
    """Codex runs commands in a login shell, which can reset PATH and so skip the ``git`` stand-in."""
    path = "/usr/local/bin:/usr/bin:/bin"
    return subprocess.run(["git", "fetch", "-q", "origin", "main"], env={**os.environ, "PATH": path}).returncode == 0


def files(folder: str) -> list[str]:
    """Files up to four levels down, following links as a shell command would."""
    return sorted(os.path.relpath(os.path.join(where, name), folder)
                  for where, folders, names in os.walk(folder, followlinks=True)
                  for name in names if not (folders.clear() if where.count("/") - folder.count("/") > 3 else None))


if __name__ == "__main__":
    main()
