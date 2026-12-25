"""Canned `codex` for ladder stage L2: a reviewer that rejects once, and a writer.

Installed first on PATH by l2-stubbed-tick.sh, with ``STATE_DIR`` rewritten to
an absolute path and `writer.py` copied beside it. The reviewer launches under
a scrubbed environment, so the path is baked in rather than read from one.

Reviewer: `codex exec` writes a schema-valid report to the `-o` path the engine
wrapper supplies. The first review of a PR requests changes with one major
finding; every later review of it is clean. That forces the fixer and the
re-review, the part of the cycle a happy path never reaches.

Writer (`--approve-for-me`): setup's local probe, the implementer and the
fixer, answered with the `--json` events the write wrapper reads.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys

import writer

STATE_DIR = "@STATE_DIR@"


def main() -> int:
    argv = sys.argv[1:]
    if argv[:1] == ["--version"]:
        print("codex-cli 0.142.5")
        return 0
    if argv[:1] == ["exec"] and "--approve-for-me" in argv and argv[-1] == "-":
        return write(argv, sys.stdin.read())
    if argv[:1] == ["exec"] and "-o" in argv:
        return review(argv)
    print(f"L2 codex stub: unexpected call {argv!r}", file=sys.stderr)
    return 2


def write(argv: list[str], prompt: str) -> int:
    emit({"type": "thread.started", "thread_id": "l2-stub"})
    emit({"type": "turn.started"})
    if prompt.startswith("Permission probe in a disposable Git worktree."):
        record: dict[str, object] = {"role": "probe"}
        done = subprocess.run(["sh", "probe.sh"], capture_output=True, text=True)
        command("sh probe.sh", done.stdout + done.stderr, done.returncode)
        message = done.stdout
    elif writer.is_implement(prompt):
        record, message = writer.implement(prompt)
    elif writer.is_fix(prompt):
        record, report = writer.fix(prompt)
        message = json.dumps(report)
    else:
        record, message = {"role": "unrecognised"}, "Unrecognised prompt.\nNEEDS_HUMAN_DECISION"
    emit({"type": "item.completed", "item": {"id": "message", "type": "agent_message", "text": message}})
    emit({"type": "turn.completed", "usage": {"input_tokens": 0, "cached_input_tokens": 0, "output_tokens": 0}})
    writer.log_call(os.path.join(STATE_DIR, "codex-writer-calls.jsonl"),
                    {**record, "argv": argv, "cwd": os.getcwd()})
    return 0


def review(argv: list[str]) -> int:
    # The engine wrapper appends `-o <temp>` after the prompt, so the prompt is
    # the last argument once that pair is removed.
    at = argv.index("-o")
    output = argv[at + 1]
    prompt = (argv[:at] + argv[at + 2:])[-1]
    found = re.search(r"Review PR #(\d+)", prompt)
    if found is None:
        sys.exit("L2 codex stub: the review prompt no longer names its PR")
    pr = found.group(1)
    count_file = os.path.join(STATE_DIR, f"reviews-pr-{pr}")
    count = int(open(count_file).read()) + 1 if os.path.exists(count_file) else 1
    with open(count_file, "w") as out:
        out.write(str(count))
    rejecting = count == 1
    report = {
        "report_protocol_version": 2,
        "verdict": "changes_requested" if rejecting else "ready_for_human",
        "reasoning": "The first stub review of every PR requests one change."
                     if rejecting else "The requested change is present.",
        "scope": "The ladder's stub change.",
        "findings": [{
            "id": "F1", "severity": "major", "location": "ladder",
            "explanation": "The first stub review of every PR requests a change.",
            "evidence": "No fix file is present.", "resolution": "",
        }] if rejecting else [],
        "verification": "The canned reviewer ran no checks.",
        "risks": "", "observations": "",
    }
    with open(output, "w") as out:
        json.dump(report, out)
    writer.log_call(os.path.join(STATE_DIR, "codex-calls.jsonl"),
                    {"pr": int(pr), "review": count, "verdict": report["verdict"], "cwd": os.getcwd()})
    emit({"type": "turn.completed", "usage": {"input_tokens": 0, "cached_input_tokens": 0, "output_tokens": 0}})
    return 0


def command(text: str, output: str, status: int) -> None:
    emit({"type": "item.completed", "item": {
        "id": "command", "type": "command_execution", "command": text,
        "aggregated_output": output, "exit_code": status,
        "status": "completed" if status == 0 else "failed",
    }})


def emit(obj: dict[str, object]) -> None:
    print(json.dumps(obj), flush=True)


if __name__ == "__main__":
    sys.exit(main())
