"""Codex reviewer fixture. The real wrapper owns both atomic renames."""

import json
import os
from pathlib import Path
import sys
import time

# The reviewer receives a scrubbed environment. Resolve the fixture from bin/.
root = Path(__file__).resolve().parents[1] / "consumer"
args = sys.argv[1:]
if args == ["--version"]:
    print("codex-cli 0.171.0")
    sys.exit(0)

assert Path.cwd() == root / ".claude/worktrees/pr-7"
assert args[:3] == ["exec", "--json", "--output-schema"]
assert args[4:10] == ["-s", "read-only", "--ephemeral", "--ignore-user-config", "--ignore-rules", "--model"]
assert args[11] == "-c" and "Review PR #7" in args[13]
assert len(args) == 16 and args[-2] == "-o"
output = Path(args[-1])
assert output.parent == Path.cwd() and output.name.startswith(".tmp-result-")
(root / "engine-started").touch()
deadline = time.monotonic() + 120
release = root / f"release-{os.getpid()}"
while not (root / "engine-exit").exists() and not release.exists():
    if time.monotonic() > deadline:
        sys.exit("fixture release timed out")
    time.sleep(0.05)
output.write_text(json.dumps({
    "report_protocol_version": 2, "verdict": "ready_for_human", "findings": [],
    "reasoning": "No changes requested.", "scope": "Offline fixture.",
    "verification": "Fixture report only.", "risks": "No provider invocation.",
    "observations": "",
}))
# An orphan no longer has a wrapper to report its exit. Acknowledge the
# per-process request so a zombie cannot satisfy the live-child control.
release.unlink(missing_ok=True)
