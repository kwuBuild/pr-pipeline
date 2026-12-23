---
name: review-response-hygiene
description: Use when revising a PR after review feedback or re-reviewing a revised PR so the fix set closes the actual blocker surfaces instead of only the first edited lines
---

# Review Response Hygiene

Use this skill after review feedback lands and before declaring a revision done.

The purpose is narrow: prevent the common pattern where the main blocker is
fixed, but one adjacent source-of-truth, sibling path, or PR-body claim remains
stale and causes another avoidable review round.

## Investigate the Rule Behind a Finding

A finding usually cites one example. The defect is a rule that the code does not
enforce. Reviewers use this method before they report a material failure.
Fixers use it before they edit.

1. **Name the rule and its owner.** Write the violated requirement in one
   sentence. Find the code that must enforce it, not only the line where the
   failure appears.
2. **List the cases that the rule governs.** Include the other callers, modes,
   input combinations and failure outcomes. When code checks a decision that
   other code makes, derive the possible and impossible cases from the code
   that makes the decision.
3. **Find the valid exceptions.** Include cases that look similar but that the
   contract permits, such as older data or a special mode.
4. **Exercise both sides.** Show the failing cases and the valid controls. A
   simulated fault is acceptable when production can reach it. Say whether the
   failure was reproduced, derived from the code, or observed in production.
5. **Stop at the edge of the rule.** A failure with another cause or remedy is a
   separate finding or repair. Speculative hardening is optional advice.

A reviewer reports all substantiated blockers and majors in the same review.
Group the cases that share one cause and one remedy.

A fixer repairs the rule at its owner. The proof has three parts:

- The cited example and other failing cases fail before the change and pass after it.
- The valid controls pass before and after the change.
- Each finding keeps its exact reference and its own disposition, even when one
  repair closes several findings.

A patch that handles only the cited example is incomplete when another governed
case still fails. If the evidence does not support a finding, use the existing
no-change or unresolved response.

### Origin of a new finding on re-review

Inspect the full PR on every round. When a re-review raises a new blocker or
major, compare the earlier reviewed head and state one origin:

| Origin | Evidence |
|---|---|
| Earlier omission | The earlier reviewed head already fails. |
| Regression | The earlier reviewed head passes, and a revision fails. Cite the revision. |
| Incomplete fix | The repair of an earlier finding misses a case of the same rule. Cite that finding's reference. |
| Not attributable | The earlier head or the evidence is unavailable. Say what is missing. |

The origin explains the history. It does not change the severity, and a late
valid finding still needs a repair.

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

4. **Preserve verification truth**
   - The revision note must say what was actually rerun and what stayed review-only.
   - Do not inherit the earlier PR-body test story if the final revision changed
     the scope or ownership.

5. **Re-read the issue/contract named by the review**
   - If the review cited an issue or contract, make sure the revised head now
     satisfies that exact contract, not just the illustrative example in the
     comment.

## Revision Pass Checklist

1. Restate each blocker as the violated rule, in one sentence.
2. Name the related cases and sibling surfaces that the rule governs.
3. Verify the diff fixes each sibling or explicitly defer it.
4. Verify the PR body/revision comment still describes the final live change.
5. Re-run only the checks that actually prove the repaired surface, then report
   them exactly.

## Review Questions

- What adjacent file or sibling path would still teach the old contract?
- Which engine/doc/loop sibling did this fix not touch?
- Does the latest revision comment describe the final head or the previous one?
- If I review only the blocker area named last time, what second-order drift is
  still visible right now?

## Dispatched revision reports

When the controller pins a versioned report protocol, use its complete finding
references and response template. Preserve the assessment, disposition, evidence,
and change or concrete no-change reason for every original finding. Explain a
replacement's changed contract, tradeoff and affected surfaces in useful prose;
there is no fixed four-line layout. Record unresolved work explicitly, including
partial pushes and unavailable verification. Additional context is welcome.
The report requests independent review or a human decision; it never grants
approval. See [complete fixer reports](../tick/README.md#complete-fixer-reports)
for controller-owned validation, publication and recovery.

## Required Output

Structure the pass in these buckets:

1. Blocker-surface repairs
2. Sibling-surface gaps
3. PR-body / revision-note drift
4. Verification truth
5. Residual risks

## Common Misses

- Review fix lands in code but not in README/DEBUG/PR body
- First review said "named cross-links"; revision updated links but not the exact
  section names or tests
- One stage/engine path updated, sibling stage still on the old contract
- Revision note claims older verification after a later force-push/rebase
