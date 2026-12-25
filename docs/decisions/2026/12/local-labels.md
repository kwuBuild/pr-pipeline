# Keep pipeline labels on the operator's computer for shared repositories

Decision made on 23 and 24 December 2026 and recorded in
[the local mode Goal](https://github.com/kwuBuild/pr-pipeline/issues/235).

## Context

The pipeline needs 13 `ai:` labels on its target repository and changes them at
every stage. In a repository that the operator shares with a team, those labels
are visible to everyone, and adding them changes a space that the operator does
not own alone. The operator wanted the same pipeline without that step.

## Decision

The operator can choose, for each repository, where the `ai:` labels are kept. In
a label repository they stay on GitHub. In a local repository they are in a file
on the operator's computer.

The owner also decided that:

- the pipeline still pushes branches, opens PRs and posts comments on GitHub in
  both modes, and uses the same workers;
- the operator approves people and not issue texts. One list says whose issues
  the pipeline can work on, and another says whose comments the fixer acts on.
  The operator can also accept a single issue. If a person who is not approved
  changes an issue's title or description, the work waits until the operator
  accepts the new text;
- in a local repository, an issue starts by itself when its author is approved
  and an approved person assigned it to the operator;
- the operator moves local issue labels on the dashboard. In a label repository,
  the dashboard links to GitHub instead;
- an issue that the operator implements in their own session can join the pipeline
  for review and fixing;
- a failed implementation still comments on the issue.

The [design](../../../designs/2026/12/local-mode.md) describes the behavior.

## Consequences

This makes exceptions to earlier decisions, for local repositories only:

| Earlier rule | Exception |
|---|---|
| GitHub holds all planning and workflow state ([planning design](../../../designs/2026/11/planning-and-dependencies.md#3-decisions), D9) | The label file holds the labels. Sub-issues and blockers stay on GitHub. |
| Only a label that the operator added starts work (D18), and nothing is promoted automatically | An assignment by an approved person can also start work |
| Mission Control is read-only ([component inventory](../../../designs/2026/11/mission-control/components.md#5-withdrawn-actions), section 5) | The Goals view can change local issue labels. It never writes to GitHub. |

A second place for state needs its own recovery rules. A lost file loses plans
and holds, which GitHub cannot restore. A local repository can run on only one
computer and in one checkout, and a second computer that is set up separately
cannot be detected before it publishes.

Two alternatives were rejected. Keeping all work private until the operator
publishes it would have needed a second path for branches, reviews and fixes.
Showing an issue's text for approval and saving a copy would have asked the
operator to approve texts when the real question is which people to trust.
