"""Canned `claude` for ladder stage L2: real git effects, no model call.

Installed first on PATH by l2-stubbed-tick.sh, with ``STATE_DIR`` rewritten to
an absolute path and `writer.py` copied beside it. It plays each role that the
pipeline launches `claude -p` for, chosen by the prompt the pipeline wrote:

- setup's route probe: `dontAsk` is denied, `auto` really runs the command;
- the implementer and the fixer: see `writer.py`. The fixer returns its report
  as ``structured_output``, as Claude Code does for ``--json-schema``.

Every call is appended to ``STATE_DIR/claude-calls.jsonl``. An unrecognised
prompt ends in NEEDS_HUMAN_DECISION, so a prompt change fails the stage loudly.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys

import writer

STATE_DIR = "@STATE_DIR@"


def main() -> int:
    argv = sys.argv[1:]
    if argv[:1] == ["--version"]:
        print("2.1.283 (Claude Code)")
        return 0
    prompt = sys.stdin.read()
    mode = argv[argv.index("--permission-mode") + 1] if "--permission-mode" in argv else ""
    record: dict[str, object] = {"role": "unrecognised"}
    if prompt.startswith("This is a permission probe."):
        record["role"] = "probe"
        probe(mode)
    elif writer.is_implement(prompt):
        record, message = writer.implement(prompt)
        finish(message)
    elif writer.is_fix(prompt):
        if "--json-schema" not in argv:
            sys.exit("L2 claude stub: the fixer was launched without its report schema")
        record, report = writer.fix(prompt)
        finish("The report is in the structured output.", structured_output=report)
    else:
        finish("Unrecognised prompt.\nNEEDS_HUMAN_DECISION")
    writer.log_call(os.path.join(STATE_DIR, "claude-calls.jsonl"),
                    {**record, "argv": argv, "cwd": os.getcwd(), "mode": mode})
    return 0


def probe(mode: str) -> None:
    command = "git init"
    emit({"type": "assistant", "message": {"content": [
        {"type": "tool_use", "id": "toolu_1", "name": "Bash", "input": {"command": command}},
    ]}})
    if mode == "dontAsk":
        denial = "Permission to use Bash with command git init has been denied."
        tool_result(denial, True)
        emit({"type": "result", "result": denial, "permission_denials": [
            {"tool_name": "Bash", "tool_use_id": "toolu_1", "tool_input": {"command": command}},
        ]})
        return
    done = subprocess.run(command.split(), capture_output=True, text=True)
    tool_result(done.stdout + done.stderr, done.returncode != 0)
    emit({"type": "result", "result": done.stdout, "permission_denials": []})


def emit(obj: dict[str, object]) -> None:
    print(json.dumps(obj), flush=True)


def tool_result(text: str, is_error: bool) -> None:
    emit({"type": "user", "message": {"content": [
        {"type": "tool_result", "tool_use_id": "toolu_1", "content": text, "is_error": is_error},
    ]}})


def finish(text: str, **fields: object) -> None:
    emit({"type": "result", "subtype": "success", "is_error": False, "result": text, **fields})


if __name__ == "__main__":
    sys.exit(main())
