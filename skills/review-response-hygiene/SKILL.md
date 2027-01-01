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

### Decide whether the failure belongs to the PR

Run or trace the same trigger on the merge base and on the PR head. The trigger
includes what starts it. Compare the effect that a user or operator sees.

| Result | Decision |
|---|---|
| The head introduces the failure, makes it easier to reach or makes it worse | It belongs to the PR. Report a finding and repair it. |
| The change breaks a requirement or an explicit promise | It belongs to the PR, even if the base fails too. |
| The failure is unchanged, has real impact and falls outside the task | The reviewer nominates a [follow-up](../../docs/reference/reviewer-report-contract.md#follow-up-nominations). The fixer leaves it alone. |
| Evidence for one revision is missing | Investigate. If the gap prevents a defensible verdict, request a human decision. |
| No evidence connects a trigger to an effect | Record an observation. |

For example, an export can run twice after a lost reply. On the base, a person
must press Retry to cause it. The PR adds automatic retry, so the head sends the
second export without anyone acting. A test that retries by hand fails on both
revisions and hides the difference. The duplicate export belongs to the PR.
A wrong date in the same file, with the same effect on both revisions, does not.

A fixer who disputes the scope gives this comparison under the exact finding
reference and uses the no-change disposition. The next independent review checks
it and either resolves that reference or keeps it open. If neither the code nor
the requirements settle a material disagreement, the reviewer states both
positions and requests a human decision. A follow-up or a filed issue never
resolves a finding.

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

4. **Keep evidence current**
   - Distinguish observed results from conclusions based on inspection.
   - Update the [PR test list](../tick/lib/prompts/pr-body-contract.md#test-evidence)
     for the current change. If no test changed, explain why.

5. **Re-read the issue/contract named by the review**
   - If the review cited an issue or contract, make sure the revised head now
     satisfies that exact contract, not just the illustrative example in the
     comment.

### When to suggest a project check

As the fixer, keep the usual regression test for an ordinary first defect
without adding a proposal. Use only evidence already available to you.
Suggest a reusable check if either condition below holds.

- Two distinct, confirmed failures violate the same requirement. They can
  come from different PRs. Repeated comments about one failure and extra
  review rounds alone do not count.
- One confirmed failure risks serious harm, such as an unauthorized push
  or a duplicate worker launch.

Choose at most one suggestion for the whole revision. Trace the decision
from its source to the final effect. Identify where a caller can lose or
bypass it. Reuse an existing check if it covers that path. Otherwise suggest
lint for a rule visible in code or a behavior test for timing or recovery.

In the existing revision note, use the relevant finding's response
(`assessment` in a dispatched report). Name the requirement, the smallest
check that would catch the failure, a valid case it must preserve and where
contributors can run it. The project owner decides what becomes mandatory.
Accepted checks belong in the project's test suite or lint configuration.

## Revision Pass Checklist

1. Restate each blocker as the violated rule, in one sentence.
2. Name the related cases and sibling surfaces that the rule governs.
3. Verify the diff fixes each sibling or explicitly defer it.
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
