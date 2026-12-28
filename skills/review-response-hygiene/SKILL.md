---
name: review-response-hygiene
description: Use when revising a PR after review feedback or re-reviewing a revised PR so the fix set closes the actual blocker surfaces instead of only the first edited lines
---

# Review Response Hygiene

Use this method on first review, when responding to findings and on re-review.

The purpose is narrow: prevent the common pattern where the main blocker is
fixed, but one adjacent source-of-truth, sibling path, or PR-body claim remains
stale and causes another avoidable review round.

## Investigate the Rule Behind a Finding

On first review, start with the required outcomes and the full change. Derive
the important rules before selecting examples. Ask what must happen, what must
never happen, and which state must survive a failure. Work from each rule to
the code, even when the diff already shows one clear defect. Fixers repeat the
search independently before editing.

1. **Name the rule and its owner.** Write the violated requirement in one
   sentence. Find the code that must enforce it, not only the line where the
   failure appears.
2. **List the cases that the rule governs.** Enumerate callers of the shared
   owner, including those outside the diff. Trace backwards from the write
   or cleanup to catch routes that bypass a wrapper, use defaults or omit
   optional state. Derive reachable decisions from their producers. Follow
   each mode and failure exit forward through its last effect. Combine
   interacting conditions, for example a deadline, a surviving worker and a
   transfer of ownership. Contrast a fully stopped worker. Check authority
   changes during a slow call as well as before it.
   For recovery, start before the first interruption. Trace how the first
   decision is made and saved. Interrupt before and after each durable step,
   including when a remote write may have succeeded but local output is
   absent. Follow both missing and saved state through restart and the next
   pickup. Check what was written, withheld, retained, retried or removed.
3. **Find the valid exceptions.** Include cases that look similar but that the
   contract permits, such as older data or a special mode.
4. **Exercise both sides.** Show the failing cases and the valid controls. A
   simulated fault is acceptable when production can reach it. Say whether the
   failure was reproduced, derived from the code, or observed in production.
5. **Stop at the edge of the rule.** A failure with another cause or remedy is a
   separate finding or repair. Speculative hardening is optional advice.

A reviewer reports all substantiated blockers and majors in the same review.
Group the cases that share one cause and one remedy. Give the rule, owner and
how you enumerated the paths. Explain why a single path is the only one.
Use one line per path with its ID, trigger, `fails`, `holds` or `not checked`,
and concise evidence or the missing check. A claim that a path holds needs a
trace or observation through its final effect.

A fixer checks the list against the code, adds missing routes separately and
repairs the rule at its owner where possible. If every caller has to opt in,
explain why and account for each caller. Answer every path, including additions
and exceptions, with a named test and result or a concrete reason no change is
needed. Mark an unverified required path and its finding unresolved. The proof
has three parts.

- The cited example and other failing cases fail before the change and pass after it.
- The valid controls pass before and after the change.
- Each finding keeps its exact reference and its own disposition, even when one
  repair closes several findings.

A patch that handles only the cited example is incomplete when another governed
case still fails. If the evidence does not support a finding, use the existing
no-change or unresolved response.

### Origin of a new finding on re-review

Start with the exact published list and answers. Look independently for missing
paths and inspect the full PR on every round. A new failure of the same rule
cites the earlier list by finding reference and identifies the missed path.
When a re-review raises a new blocker or
major, compare the earlier reviewed head and state one origin:

| Origin | Evidence |
|---|---|
| Earlier omission | The earlier reviewed head already fails. |
| Regression | The earlier reviewed head passes, and a revision fails. Cite the revision. |
| Incomplete fix | The repair of an earlier finding misses a case of the same rule. Cite that finding's reference. |
| Not attributable | The earlier head or the evidence is unavailable. Say what is missing. |

### Compare late findings with the pinned base

Origin explains the history. Determine scope separately. For a major first
raised after round 1, use the same inputs, preconditions and observable effect
on the pinned diff base (`base_sha`, the merge base) and current reviewed head.
Trace both revisions with read-only Git commands when execution is unavailable.
Record both revisions and effects, distinguishing observations from deductions.
An earlier reviewed head or the current branch tip cannot replace the merge base.

- A new or worsened failure blocks. An inconclusive comparison also blocks.
  Explain what prevented it.
- If the same failure already exists, recheck the governing requirements and
  the current PR's explicit promises. Either commitment keeps it in scope.
  A claim made only by the PR beyond those requirements can be explicitly
  corrected, with the underlying defect tracked separately. Verify that
  correction and scope before downgrading. Silence cannot waive a requirement.
- If neither source promises the behavior and there is no regression, record
  the comparison and scope decision as a nonblocking follow-up in risks.
  Continue reporting every in-scope finding.

## Revision Rules

1. **Re-check the blocker surface, not just the edited hunk**
   - If the finding was about custody, re-check all custody entry points.
   - If it was about docs ownership, re-check every file that now teaches that
     contract.

2. **Update the story surface**
   - PR body, revision comment, README/DEBUG/SKILL ownership notes, and test
     descriptions must match the final live split.
   - A correct diff with a stale reviewer handoff still causes review bounce.

3. **Look for sibling omissions**
   - Review fixes often land on one engine type, one doc file, or one loop path.
   - Explicitly inspect the siblings the original finding implies.

4. **Keep evidence current**
   - Distinguish observed results from conclusions based on inspection.
   - Update the [PR test list](../tick/lib/prompts/pr-body-contract.md#test-evidence)
     for the current change. If no test changed, explain why.

5. **Re-read the issue/contract named by the review**
   - If the review cited an issue or contract, make sure the revised head now
     satisfies that exact contract, not just the illustrative example in the
     comment.

## Revision Pass Checklist

1. Restate each blocker as the violated rule, in one sentence.
2. Name the related cases and sibling surfaces that the rule governs.
3. Answer every path and leave any unverified required case unresolved.
4. Verify the PR body/revision comment still describes the final live change.
5. Run required checks and exercise the repaired cases and valid controls.

## Review Questions

- What adjacent file or sibling path would still teach the old contract?
- Which engine/doc/loop sibling did this fix not touch?
- Does the latest revision comment describe the final head or the previous one?
- If I review only the blocker area named last time, what second-order drift is
  still visible right now?

## Required Output

Follow the [shared report contract](../tick/lib/prompts/pr-body-contract.md).
Give the next reviewer a response to each finding. Link to the PR test list
and other shared evidence from each response that relies on it.

### Dispatched revision reports

When the controller pins a versioned report protocol, use its complete finding
references and response template. Preserve the assessment, disposition, evidence,
and change or concrete no-change reason for every original finding. Explain a
replacement's changed contract, tradeoff and affected surfaces in useful prose;
there is no fixed four-line layout. Record unresolved work explicitly, including
partial pushes and unavailable verification.
The report requests independent review or a human decision; it never grants
approval. See [complete fixer reports](../tick/README.md#complete-fixer-reports)
for controller-owned validation, publication and recovery.

## Common Misses

- Review fix lands in code but not in README/DEBUG/PR body
- First review said "named cross-links"; revision updated links but not the exact
  section names or tests
- One stage/engine path updated, sibling stage still on the old contract
- Revision note claims older verification after a later force-push/rebase
