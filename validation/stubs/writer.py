"""The work both L2 writer stubs do, with real local Git effects.

The two stubs differ only in transport: `claude` returns stream events and a
structured report, `codex` returns JSONL and a JSON final message. The prompt
is the same contract, so its interpretation lives here once. A prompt element
that no longer matches stops the stub, so a prompt change fails L2 loudly.

A writer never pushes. It leaves one local commit whose only parent is the
fetched base, and the controller publishes that commit.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys

WAIVER = "VERIFICATION_UNCONFIGURED_WAIVER"
# An issue body carrying this token makes the implementer escalate instead,
# which is the path that archives harvest evidence.
ESCALATE = "L2-ESCALATE"


def is_implement(prompt: str) -> bool:
    return prompt.startswith("Implement GitHub issue #")


def is_fix(prompt: str) -> bool:
    return prompt.startswith("Fix the following review findings on PR #")


def implement(prompt: str) -> tuple[dict[str, object], str]:
    """Do an implementer's work. Return the call record and the final message."""
    issue = must(r"Implement GitHub issue #(\d+)", prompt)[0]
    record: dict[str, object] = {"role": "implementer", "issue": int(issue)}
    if ESCALATE in prompt:
        return ({**record, "escalated": True},
                "The issue asks for a decision this engine cannot make.\nNEEDS_HUMAN_DECISION")
    base = must(r"with fetched \S+ at ([0-9a-f]{40}) as its only parent", prompt)[0]
    body_file = must(r"write `([^`]+)` in the worktree root", prompt)[0]
    must(r"Do not push\.", prompt)
    change = f"ladder/issue-{issue}.txt"
    commit(change, f"L2 stub implementation for issue #{issue}.\n", base,
           f"feat: add the L2 stub change for issue {issue}")
    with open(body_file, "w") as out:
        out.write(
            f"feat: add the L2 stub change for issue {issue}\n\n"
            f"## Summary\n\nCloses #{issue}\n\nThe ladder needs a real PR.\n\n"
            "## Why this approach\n\nOne committed file is the smallest real change.\n\n"
            f"## What changed\n\nAdds `{change}`. Nothing outside the ladder changes.\n\n"
            "## Test coverage\n\nDefinition of done: n/a — a canned engine wrote this change.\n\n"
            "### New and changed tests\n\nNone. The L2 stage asserts the pipeline's handling.\n\n"
            "## Test plan\n\nNo manual checks remain.\n"
        )
    lines = [f"Implementation head: {head()}", "IMPLEMENTATION_COMPLETE"]
    if f"output the exact line {WAIVER}" in prompt:
        lines.insert(1, WAIVER)
    return {**record, "committed": head()}, "\n".join(lines)


def fix(prompt: str) -> tuple[dict[str, object], dict[str, object]]:
    """Do a fixer's work. Return the call record and the revision report."""
    pr = must(r"Fix the following review findings on PR #(\d+)", prompt)[0]
    base = must(r"detached\s+HEAD at freshly fetched \S+ \(([0-9a-f]{40})\)", prompt)[0]
    staged = must(r"`git diff --cached --quiet ([0-9a-f]{40}) --`", prompt)[0]
    git("diff", "--cached", "--quiet", staged, "--")
    references = json.loads(must(r"from the exact report above:\n(\{.*\})", prompt)[0])
    binding = json.loads(must(r"controller binding fields exactly:\n(\{.*\})", prompt)[0])
    skill_doc = must(r"\(installed source `([^`]+/review-response-hygiene/SKILL\.md)`\)", prompt)[0]
    with open(skill_doc) as doc:
        skill_read = doc.read(200).startswith("---")
    commit(f"ladder/pr-{pr}-fix.txt", f"L2 stub fix for PR #{pr}.\n", base,
           f"feat: add the revised L2 stub change for PR {pr}")
    report = {
        **binding, "published_head": head(), "outcome": "FIXES_PUSHED_RECHECK_NEEDED",
        "revision_summary": f"Adds ladder/pr-{pr}-fix.txt.",
        "findings": [{
            "reference": reference, "disposition": "repair",
            "assessment": "The first stub review always requests one change.",
            "evidence": "The file was absent from the staged PR.",
            "change": f"Added ladder/pr-{pr}-fix.txt.",
        } for reference in references["finding_refs"]],
        "verification": "The canned engine ran no checks.",
        "verification_status": "passed",
        "verification_waiver": WAIVER if f"Set verification_waiver to {WAIVER}" in prompt else "",
        "documentation": "None needed.", "remaining_work": "None.",
    }
    record = {"role": "fixer", "pr": int(pr), "skill_doc": skill_doc,
              "skill_read": skill_read, "committed": head()}
    return record, report


def commit(path: str, text: str, base: str, subject: str) -> None:
    """Commit the staged work plus ``path`` as one commit on top of ``base``."""
    if head() != base:
        sys.exit("L2 writer stub: the worktree does not start at the prompt's base")
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w") as out:
        out.write(text)
    git("add", path)
    git("commit", "-q", "-m", f"{subject}\n\nWhat:\n- Add {path}.\n\n"
        "Why:\n- The ladder needs a real change to publish.")


def must(pattern: str, prompt: str) -> tuple[str, ...]:
    """Return the groups of a prompt element the stub depends on, or stop."""
    found = re.search(pattern, prompt)
    if found is None:
        sys.exit(f"L2 writer stub: the prompt no longer matches {pattern!r}")
    return found.groups()


def git(*args: str) -> None:
    # stdout belongs to the engine's event stream.
    subprocess.run(["git", *args], check=True, stdout=sys.stderr)


def head() -> str:
    return subprocess.run(
        ["git", "rev-parse", "HEAD"], capture_output=True, text=True, check=True,
    ).stdout.strip()


def log_call(path: str, record: dict[str, object]) -> None:
    with open(path, "a") as log:
        log.write(json.dumps(record) + "\n")
