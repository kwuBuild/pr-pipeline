"""Check that a dashboard really read and rendered an empty queue.

No queue row is not evidence of an empty queue: a dashboard that stops after
its title has none either. ``problem`` returns why an output does not prove an
empty queue, or None. As a command, it checks one saved output.
"""

from __future__ import annotations

from pathlib import Path
import sys

TITLE = "PR PIPELINE "
QUEUES = (
    "PIPELINE STATE (open PRs by ai: label)",
    "PIPELINE STATE (open issues by ai: label)",
)
# status.sh prints these after the queues, in this order. The last one shows
# that the output was not cut short.
LATER = ("HANDED-OFF ISSUES (", "PLANNING ITEMS (", "PARKED ITEMS (", "LAST TICK AUDIT LOG", "SKILLS (")


def problem(output: str) -> str | None:
    lines = output.splitlines()
    at = -1
    starts = []
    for heading in (TITLE, *QUEUES, *LATER):
        found = [i for i, line in enumerate(lines)
                 if (line == heading if heading in QUEUES else line.startswith(heading))]
        if len(found) != 1 or found[0] <= at:
            return f"expected one section {heading.rstrip(' (')!r}, in order; found {len(found)}"
        at = found[0]
        starts.append(at)
    # A queue with no item is a heading and a blank line. A row, or the reason
    # that the queue is unavailable, is indented below the heading.
    for heading, start, end in zip(QUEUES, starts[1:], starts[2:]):
        if rows := [line.strip() for line in lines[start + 1:end] if line.strip()]:
            return f"{heading} is not empty: {rows[0]}"
    for line in lines[starts[1]:]:
        if line.startswith("  (unavailable"):
            return f"a section was not read: {line.strip()}"
    return None


def main() -> int:
    if len(sys.argv) != 2:
        print("usage: dashboard.py <saved output>", file=sys.stderr)
        return 2
    try:
        reason = problem(Path(sys.argv[1]).read_text())
    except (OSError, ValueError) as error:
        reason = str(error)
    if reason:
        print(reason)
    return 1 if reason else 0


if __name__ == "__main__":
    sys.exit(main())
