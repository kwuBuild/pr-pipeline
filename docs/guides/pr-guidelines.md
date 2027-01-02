# PR Guidelines

Use this document when preparing a manual pull request in this repository.

## Before opening the PR

- `git fetch origin main` to get the latest base before any branch surgery
- Confirm the branch diff against the base branch contains only the intended task changes
- Confirm the branch history against the base branch contains only the single intended task commit
- Prepare the initial commit under the [history policy](commit-guidelines.md#default-history-shape).
  Use `git rebase -i origin/main` when consolidation is needed (do not use
  `git reset --soft origin/main` — soft-reset moves HEAD without applying
  the new base's changes to the working tree, so files that changed on
  main since the branch diverged end up as unintended reverts in the
  squashed commit)
- If the initial branch was already pushed, rewrite only an authorized branch
  and use `--force-with-lease=<ref>:<expected-head>` after rebasing
- Run the relevant tests before opening the PR
- After creating the PR, update workflow labels per the [Workflow labels](#workflow-labels) section below: remove `ai:implementing` from the issue and add `ai:implemented` to the PR
- When posting a PR review or revision comment via `gh pr comment --body-file`:
  write the body file to `tmp/` at the project root. Run `mkdir -p tmp` first — the
  directory may not exist in a fresh clone. The project-level `tmp/` should be
  gitignored and inside the sandbox write allowlist. Clean up the temp file after
  the comment is posted.

## Revising and merging

Follow the [history policy](commit-guidelines.md#default-history-shape) for
each changed revision and the owner's final squash merge. Before manual work,
record the PR repository, base, head branch and remote head SHA. Fetch the
base and reapply the complete change. Check the resulting tree and refresh
the whole merge message. Only replace a branch you own and have permission
to rewrite, or one the owner explicitly authorized. Use
`git push --force-with-lease=refs/heads/<branch>:<original-sha> <remote> HEAD:refs/heads/<branch>`.
Stop if the head moved, policy forbids the update or Git rejects the lease.
Never reset the expectation to a newer SHA. Confirm the published commit and
sole parent. Retain the revision explanation in the discussion.

Dispatched writers commit locally and identify the verified commit in their
completion. The [controller](../../skills/tick/README.md#revision-commits-and-review-scope)
checks and pushes it. A no-change fix leaves the original head in place.
The owner can [adopt an existing PR](../../skills/tick/README.md#rewrite-authority-and-recovery)
before the first pipeline fix. A message-only fix also requires a full review.
Each review round assesses
the complete current PR under the [review scope](../reference/reviewer-report-contract.md#review-scope),
with the previous findings and fixer report as supporting context.

## PR body template

Use the [shared PR report contract and template](../../skills/tick/lib/prompts/pr-body-contract.md).
The controller includes it in the implementer, reviewer and fixer prompts.
Keep the body current for the person merging the PR. Use all five template
sections. Additional context is optional.

Harvest checks closure authority and publication size mechanically. A missing
or hidden primary reference receives a marked controller reference to the known
target while the full authored report survives. Formatting alone does not fail
the handoff; explicit conflicting authority remains invalid. Missing
non-control sections produce a metadata/layout notice while the complete report
survives. A missing Impact bullet is accepted prose variation. The contract
above owns closure syntax, accepted heading variants, and normalization rules.

## Section intent

### Summary

Lead with the problem and the outcome that matters to the person merging the PR.

### Why this approach

This section is required. Do not hide the reasoning inside the file-by-file change list.

This section is not just a high-level slogan. It should explain the key decisions behind the implementation.

Cover the important decisions, such as:

- Why the code is organized this way
- What alternative was intentionally avoided
- Why the chosen approach fits the current architecture and conventions
- Any tradeoffs or known limits the reviewer should understand

Good prompts:

- Why does this primitive belong in the CLI rather than the skill?
- Why is explicit failure better than a fallback here?
- Why are these tests mocked at this layer instead of shelling out?
- Why is this the simplest approach that still preserves correctness?

### What changed

Explain how the affected components work together and what changes for their users.

### Test coverage

Include the [completion evidence or exemption](../../skills/definition-of-done/SKILL.md#required-output)
and keep the [single test list](../../skills/tick/lib/prompts/pr-body-contract.md#test-evidence)
current across revisions.

### Test plan

Use the [template](../../skills/tick/lib/prompts/pr-body-contract.md#pr-body-template)
to report check exceptions and any remaining manual checks.

## Issue creation

Use this section when creating GitHub issues manually or drafting issue breakdowns. Issues must explain why the work exists before listing what to build. The goal is for an agent to understand the architectural role of the task, what capability it unlocks, and what goes wrong if the work is skipped.

### Issue body template

Issue descriptions must include these sections:

````md
## Summary
- What needs to be built.

## Why this matters
- Why the project needs this capability.
- What architectural role it plays.
- What problem remains unsolved without it.

## Failure mode if skipped
- If we do not build this, <specific consequence> happens.

## Scope
- Concrete implementation scope.

## File ownership
- Expected files/modules.

## Implementation references
- Planning, architecture, prior issues, or review notes.

## Done when
- [ ] <Observable result and conditions for success>

Replace the declaration with `Definition of done: n/a — <reason>` only
when the change makes no runtime or workflow claim.

```text
Claim:      <what will be true>
Entry:      <user or operator entry point and authoritative mode>
Invariant:  <rule that must hold and who enforces it>
Boundary:   <shared decision or operation affected>
Controller: <required inputs, tools, policy and validator, or n/a if no engine>
Acceptance: <source of the criteria above>
Proof plan: <existing checks and missing evidence>
Excluded:   <what this change leaves alone>
```

## Out of scope
- Explicit boundaries.
````

### Issue section intent

#### Summary

Keep this brief and outcome-focused. It should tell a reader what capability the issue adds without turning into a file-by-file plan.

#### Why this matters

This section is required. It is not the same as implementation rationale in a PR. The issue should answer the earlier question: why do we need to build this at all?

Cover the important reasons, such as:

- Why this belongs in the current architecture
- What later work depends on it
- What role it plays in the system reliability or user experience
- Why deferring it would block, distort, or weaken the surrounding plan

#### Failure mode if skipped

Name the concrete consequence. Prefer "without this, X cannot happen" or "if we skip this, Y will drift/break/leak/fail" over vague importance claims.

Good prompts:

- What user-visible flow remains impossible?
- What architectural assumption would become false?
- What later task would be forced to duplicate or work around this?
- What bug, ambiguity, or operational risk will keep recurring?

#### Scope

List the buildable work. Keep this separate from the rationale so implementers can scan both the reason and the execution boundary.

#### File ownership

Name expected files or modules when known, especially for agent-parallel work. Use this to reduce merge friction, not to prevent better local judgment.

#### Implementation references

Point to the smallest relevant planning or architecture context. Do not require agents to load large documents when a focused section or line range is enough.

#### Done when

Keep verifiable criteria even for an exempt change. Include the
[Phase A declaration](../../skills/definition-of-done/SKILL.md#phase-a--declare-the-contract-before-you-edit)
or the [reason for exemption](../../skills/definition-of-done/SKILL.md#scope).
Name the user outcome, affected consumers and known failure outcomes.
Say how to observe each result, including any valid exception. Mark
assumptions about the code for inspection. The implementer chooses the cases
and records the checkout baseline. Remove the template instructions.

#### Out of scope

State what the issue should not grow to include. This is especially important when the rationale is broad but the implementation slice is deliberately small.

## Workflow labels

Tasks are tracked as GitHub Issues and PRs with workflow labels. Keep exactly one current workflow label on each work item whenever possible. Label names use the `ai:` namespace. `pipeline.py`'s `LABEL_*` constants are the vocabulary: a label not defined there is not part of the workflow, and an item moved to one goes dark, because no dispatch query selects it.

Issue states:
- `ai:available` — ready for an agent to pick up
- `ai:implementing` — an agent is actively implementing

PR states:
- `ai:implemented` — PR raised, awaiting review
- `ai:reviewing` — reviewer claimed (transient until verdict posts)
- `ai:changes-requested` — review found issues requiring fixes
- `ai:fixing` — fixer claimed (transient until harvest)
- `ai:revised` — revision reported, re-review needed
- `ai:ready-for-human` — passed AI review; ready for owner merge

Escalation and hold states:
- `ai:needs-human-decision` — scope/design decision beyond agent remit; also
  the only hold, which a human adds to stop work on an item
- `ai:max-iterations` — review/fix cycles exceeded threshold

Planning states (issues only, before `ai:available`; see [Planning labels](#planning-labels)):
- `ai:goal` — a Goal issue: a container that is never implemented
- `ai:proposed` — a draft that the operator has not checked yet
- `ai:planned` — approved by the operator, but not started

Required transitions:
- **Before starting work:** Run `gh issue list --label "ai:available"` to see open tasks.
- **When picking up a task:** Replace `ai:available` with `ai:implementing` on the issue:
  ```bash
  gh issue edit <number> --remove-label "ai:available" --add-label "ai:implementing"
  ```
- **If blocked before a PR exists:** Replace the issue's current label with `ai:needs-human-decision` and comment with what is blocked:
  ```bash
  gh issue edit <number> --remove-label "ai:available" --remove-label "ai:implementing" --add-label "ai:needs-human-decision"
  gh issue comment <number> --body "<what is blocked and what would unblock it>"
  ```
- **When raising the PR:** Push the branch, create a PR that references the issue (`Closes #N`), then remove the issue's workflow labels and label the PR `ai:implemented`:
  ```bash
  gh issue edit <number> --remove-label "ai:available" --remove-label "ai:implementing"
  gh pr edit <pr-number> --add-label "ai:implemented"
  ```
- **When an AI reviews the PR:** The reviewer picks the terminal label based on verdict (see [AI review posting](#ai-review-posting)):
  - If the review has blocker/major findings or open questions requiring code changes → `ai:changes-requested`
  - Otherwise (no blockers/majors) → `ai:ready-for-human` directly; do not stop at an intermediate label
  - Confirm that the chosen label is the only AI workflow label on the PR.
- **When an AI responds to review comments and pushes a new revision:** Comment with what changed, push the revision, and replace the PR's AI workflow label with `ai:revised`:
  ```bash
  gh pr edit <pr-number> --remove-label "ai:implemented" --remove-label "ai:reviewing" --remove-label "ai:changes-requested" --remove-label "ai:ready-for-human" --add-label "ai:revised"
  ```
- **When escalating to human:** Replace the current label with the appropriate escalation label (`ai:needs-human-decision` or `ai:max-iterations`) and comment with context.

Do not use `ai:ready-for-human` if there are unresolved `blocker` or `major` review findings, failing required checks, known test failures, or open questions that require code changes.

## AI review posting

When an agent reviews a PR, this section covers finding the diff, formatting the output, picking the right terminal label, and posting. It does NOT prescribe review methodology or depth — that is the reviewing agent's judgment.

Interactive reviewers must post the review as a PR comment. Apply the verdict
when [label authority](#pipeline-label-authority) permits it.

Workflow:
1. Identify the target PR. If not given, use `gh pr view --json number` on the current branch.
2. Find the diff. Typical starting point: `gh pr diff <number>`, or `git diff $(gh pr view <number> --json baseRefName -q .baseRefName)...HEAD` if checked out. The reviewing agent may read files, check git history, or investigate however it sees fit.
3. Conduct the review under the [full-PR scope](../reference/reviewer-report-contract.md#review-scope).
   Choose the investigation and checks needed to assess that scope.
4. Pick the terminal label based on verdict:
   - Blocker/major findings or open questions requiring code changes → `ai:changes-requested`
   - No blockers/majors → `ai:ready-for-human`
   Nits alone do not warrant `ai:changes-requested`.
5. Replace `<number>` with the PR number in each example. Write the review
   to a local file and post it as a PR comment.

   ```bash
   mkdir -p tmp
   REVIEW_FILE="tmp/ai-review-pr<number>.md"
   # write review content to $REVIEW_FILE
   gh pr comment <number> --body-file "$REVIEW_FILE"
   ```

   Clean up the temp file after posting.

6. After the comment posts, recheck [label authority](#pipeline-label-authority)
   and the current labels. If the pipeline owns the PR, a hold is present, or
   ownership is unclear, skip to step 8. Otherwise, run **exactly one** of the
   following commands for the verdict from step 4. See [Transitions](#transitions).

   **Changes requested**

   ```bash
   gh pr edit <number> \
     --remove-label "ai:implemented" \
     --remove-label "ai:reviewing" \
     --remove-label "ai:revised" \
     --remove-label "ai:ready-for-human" \
     --add-label "ai:changes-requested"
   ```

   **Ready for human review**

   ```bash
   gh pr edit <number> \
     --remove-label "ai:implemented" \
     --remove-label "ai:reviewing" \
     --remove-label "ai:revised" \
     --remove-label "ai:changes-requested" \
     --add-label "ai:ready-for-human"
   ```

7. Confirm that the chosen label is the only AI workflow label, even if the
   edit reported an error. If the check fails or the labels differ, recheck
   ownership and holds before retrying.

   ```bash
   gh pr view <number> --json labels -q '.labels[].name'
   ```

8. Report the comment URL to the user. Explain any skipped or unconfirmed
   label change.

Follow the [reviewer report contract](../reference/reviewer-report-contract.md#report-content)
for content and order. Manual reviewers can write Markdown directly. Dispatched
reviewers return the versioned JSON report. Lead with the verdict and findings.
Use `ai:needs-human-decision` when required evidence, authority,
or access prevents a defensible conclusion, and explain the missing input.
Mechanical report validation does not certify review quality.

This posting + labeling action is pre-authorized — it is not a destructive remote op and does not need per-PR confirmation. It does NOT override the owner-only rule for deletes, closes, merges, or force-pushes to others' branches.

## Pipeline label authority

A pipeline label is a *final-state* signal: it says who the item is waiting for
right now. Who may move it depends on the actor and on whether the item is under
pipeline custody — that is, whether it holds a dispatch marker.

| Actor | May move labels on | Notes |
|---|---|---|
| `pr-pipeline:tick` | Any item holding a dispatch marker | Owns every stage transition on marker-owned work: both the dispatch flip and the harvest flip |
| A human | Any item, at any time | Normal workflow transitions on items with no dispatch marker, **plus** an emergency hold on marker-owned work — see below |
| An interactive agent working by hand | Any item with no dispatch marker | This is how work enters the queue; the commands under [Transitions](#transitions) are written for this actor |
| A dispatched engine (implementer, fixer, reviewer) | Nothing | Reports its outcome through the completion protocol pinned by dispatch and described in its prompt |

**Checking for a dispatch marker.** A marker is a `dispatch.json` in the item's
worktree — `.claude/worktrees/issue-<N>/dispatch.json` for an issue,
`.claude/worktrees/pr-<N>/dispatch.json` for a PR. If one exists, the item is
under pipeline custody and only the tick moves its label (a human emergency hold
excepted, below). This is a local check: markers live on the machine running the
tick, so an agent working somewhere else cannot see them and should treat any
item it did not queue itself as potentially owned.

**A human may stop a dispatched run at any time.** Adding
`ai:needs-human-decision` to an item that is currently under
pipeline custody is the emergency stop, and the tick honours it deliberately:
dispatch skips a held candidate before it spends anything, and reconcile lets the
hold outrank even a *completed* engine result — the hold wins, the completion is
not harvested, and the tick publishes the validated engine outcome before it
releases its in-flight label and archives the output locally. A failed post leaves
the marker, result, scratch, attempts, and in-flight label intact for retry. This
is the one label move that is legitimate on marker-owned work, and it is why the
engine prohibition below has to be a contract: the tick cannot detect and ignore
an engine-set label without also ignoring the human's stop.

**A dispatched engine must never add, remove, or change an `ai:` label** — not on
its own work item, and not on any other. Its prompt names a completion sentinel
(`IMPLEMENTATION_COMPLETE`, `FIXES_PUSHED_RECHECK_NEEDED`, or
`NEEDS_HUMAN_DECISION`); that envelope is the engine's only outcome channel, and
the tick performs the matching transition when it harvests.

The reason is that the two channels have different lifetimes. The sentinel is
written once, at exit, and reflects the run's final state. A label is written
immediately and cannot be retracted — so an engine that hits a wall mid-run,
labels itself `ai:needs-human-decision`, then recovers and finishes successfully
leaves behind a hold that contradicts its own envelope. Reconcile cannot tell
that hold apart from the human emergency stop above — engines run with the tick's
own GitHub token, so even the timeline actor matches — so it fails closed toward
the human, and the successful run is archived locally rather than published on
the item. Removing the label channel from engines is what makes the remaining
holds genuinely human.

The controller publishes commits and manages labels. The implementer
and fixer inherit the operator's GitHub credentials, so their prompts
forbid pushes and label edits. The reviewer runs with a scrubbed environment
and no GitHub token. Its prompt also forbids `gh`. Experiments in a
[disposable project](../../skills/tick/README.md#reviewer-access) cannot
replace a submitted revision.

Because dispatched engines read this repository's workflow docs alongside their
prompt, the label commands throughout this document are for interactive agents
and humans only.

## Workflow labels

Issues and PRs each carry exactly one pipeline label at a time. Every label is an `ai:` namespace label. Each represents a "waiting for someone" state — transient work happens between labels, not as a label.

An issue being actively implemented MUST carry `ai:implementing`. The label transition is the first implementation step — run the `gh issue edit` command before writing code.

### Issue states (implementation stage)

| Label | Meaning | What happens next |
|---|---|---|
| `ai:available` | Ready for implementation | Agent picks it up |
| `ai:implementing` | Agent working on it | PR opens → label removed; the PR's label carries the stage |
| `ai:needs-human-decision` | Waiting on an owner decision, or held by a human | Owner decides or releases the hold |

### Planning labels

Three planning labels sit upstream of `ai:available`. They record a draft, an
approval, and a Goal on GitHub, so no pipeline component keeps planning state.
They are part of the label vocabulary, but they are not stage labels: `tick`
never adds one, and never picks up an item that carries one. The
[planning design](../designs/2026/11/planning-and-dependencies.md#21-label-rules) gives the
reasons.

**Use a hold to stop existing work.** A planning label prevents new pickups.
It cannot stop a running worker. When harvest reaches label convergence,
`tick` removes every other `ai:` label, including planning labels. For
example, after a transient implementation failure, the issue can return to
`ai:available` without `ai:planned` and become eligible after cooldown.
A fixer can also lose permission to publish before convergence because
`publication.fixer_custody` rejects extra workflow labels. Do not rely on
that check to stop the workflow. Use `ai:needs-human-decision` as described
in [Pipeline label authority](#pipeline-label-authority).
An item's labels do not show whether `tick` holds it, so check its dispatch
markers first, as
[Check custody before a planning-label repair](#check-custody-before-a-planning-label-repair)
describes. The **Removed by** column below names who removes a label by
decision. This harvest convergence is the one exception to it.

| Label | Meaning | Added by | Removed by |
|---|---|---|---|
| `ai:goal` | A Goal issue: a container that is never implemented. It also marks a Goal that has no sub-issues yet. | Operator; an agent in the operator's session | Nobody. It stays after the Goal closes. |
| `ai:proposed` | A draft Goal or issue that the operator has not checked yet | An agent in the operator's session; operator | Operator only: at approval, or to reject the draft |
| `ai:planned` | Approved by the operator, but not started | Operator only | Operator only |

The `ai:` prefix is reserved for the pipeline. Every other label, such as
`backlog` or `priority:*`, belongs to the user, and `tick` ignores it.

#### Check custody before a planning-label repair

A dispatch marker, not a label, shows that `tick` holds an item. Dispatch
writes the marker before it changes the label, so an item under pipeline
custody can still carry its pickup label, such as `ai:available` or
`ai:changes-requested`. A relabel that stops halfway leaves the item in that
state. Harvest can set the item's next label, remove the
planning label and dispatch the next engine in the same tick. An in-flight label without a marker, on the other hand, can
be valid manual custody (see
[Manual pickup is valid custody](#manual-pickup-is-valid-custody)).

So do this check before you change a label on an item that carries a planning
label. After an upgrade to the first release with planning labels, do it before
you run `tick` again, in one-shot or loop mode, because an earlier release
dispatched planning-label items.

1. List the open issues and PRs that carry a planning label. The status
   dashboard's **PLANNING ITEMS** section shows each one with all of its `ai:`
   labels.
2. On each machine and checkout that runs `tick` for the repository, look for
   each item's marker: `.claude/worktrees/issue-<N>/dispatch.json` for an issue,
   or `.claude/worktrees/pr-<N>/dispatch.json` for a PR. Check every item from
   step 1, whatever its other labels are, not only an item with an in-flight
   label. `pr-pipeline:status` on that machine lists one row for each of its
   markers under **IN-FLIGHT ENGINES**, also for an engine that has exited.
3. For an item with a marker, `tick` holds the work. If the operator meant that
   work to run, leave the item alone. If not, add `ai:needs-human-decision`,
   and change no other label on the item.
4. For an item with an in-flight label (`ai:implementing`, `ai:reviewing`, or
   `ai:fixing`) and no marker on any machine, confirm with the person who
   picked it up by hand. `tick` never acts on a markerless in-flight item, so
   its labels stay until that person or the operator changes them. The tick
   README's runbook for markerless in-flight items gives the steps.
5. Repair only an item that has no marker and no in-flight label. For an issue
   that also carries `ai:available`, use the repair table under
   [Which label wins](#which-label-wins).

The hold in step 3 stops the workflow. Dispatch skips the item, and harvest
does not advance its stage or remove its planning label. When the engine has
exited, `tick` posts a completed result on the item instead of harvesting it,
removes only its own in-flight label if the item has one, and leaves the hold
for the operator. The hold does not stop an engine that is already running.
The engine continues until it exits, or until `tick` stops it at its dispatch
deadline, and anything that it does before then, such as a push to the PR
branch, stays. The "Held engines" and "Two custody tracks" sections of the
tick README explain this split.

#### Which label wins

`tick` applies the first rule that matches an item's `ai:` labels.
`pipeline.resolve_pickup_eligibility` owns rules 1 to 4, and dispatch and
cadence share it, so they always agree:

1. A hold label wins over everything (see the hold states above). `tick`
   leaves the item alone.
2. An in-flight label means that an engine holds the item.
3. `tick` never picks up an item that carries `ai:goal`, `ai:proposed`, or
   `ai:planned`, whatever other labels it carries. This applies to an issue
   and to a PR: `tick` starts no reviewer or fixer for a PR that carries a
   planning label. Nor does `tick` pick up an item with a stage label that its
   type cannot carry: a PR stage label on an issue (for example
   `ai:available` with `ai:ready-for-human`), or `ai:available` on a PR.
4. Exactly one pickup label makes the item a dispatch candidate. A PR
   with both `ai:ready-for-human` and `ai:changes-requested` must first
   resolve the [interrupted handoff](../architecture/control-plane.md#transitions).
5. Any other `ai:` label is unknown. Status lists an item that carries only
   unknown `ai:` labels as parked.

Rule 3 makes a label change that stops halfway safe. Each change adds the new
label first and then removes the old label, in two commands. If the second
command never runs, the extra planning label keeps the item out of dispatch.
One `gh issue edit` with both `--add-label` and `--remove-label` sends both
changes at the same time, so it does not keep this order.

To repair an issue that carries `ai:available` and a planning label, the
operator first checks that no machine holds the issue under a dispatch marker
([Check custody before a planning-label repair](#check-custody-before-a-planning-label-repair)).
An issue with a marker gets a hold, not a repair. The operator then decides
what the issue is. The repair depends on the planning label, and a planning
label is removed only to record that decision. Never remove `ai:goal` to start
work.

| Planning label | Operator's decision | Repair |
|---|---|---|
| `ai:goal` | None: a Goal is never implemented | Keep `ai:goal`. Remove `ai:available`. |
| `ai:planned` | Start the approved issue now | Remove `ai:planned`. |
| `ai:planned` | Do not start it yet | Remove `ai:available`. |
| `ai:proposed` | Approve the draft and start it now | Remove `ai:proposed`. |
| `ai:proposed` | Approve the draft, or reject it, but do not start it | Remove `ai:available`, then follow the [issue lifecycle](#issue-lifecycle). |

When the issue carries `ai:goal` and another planning label, it is a Goal: use
the `ai:goal` row. Before you remove `ai:planned` or `ai:proposed` to start an
issue, check that the issue has no sub-issues. An issue with sub-issues is a
Goal even without `ai:goal`. The [issue admission gate](../../skills/tick/README.md#admission-gate-issue-authors)
refuses it. For both issues and [PRs](../../skills/tick/README.md#admission-gate-who-added-the-pr-label),
`tick` checks who added the pickup label at admission and again just before
the engine starts. Only the operator's login can authorize a start.

#### Issue lifecycle

| From | To | Actor | When |
|---|---|---|---|
| No `ai:` label | `ai:proposed` | An agent in the operator's session, or the operator | A draft Goal or issue is ready for the operator's check |
| `ai:proposed` | `ai:planned` | Operator | The operator approves the issue |
| `ai:proposed` | No `ai:` label, or closed as not planned | Operator | The operator rejects or defers the draft |
| No `ai:` label | `ai:planned` | Operator | The operator approves an existing issue |
| `ai:planned` | `ai:available` | Operator | The operator confirms the start |
| No `ai:` label | `ai:available` | Operator | The operator approves and starts an issue at once. This is the behavior for a standalone issue. |
| `ai:planned` or `ai:available` | No `ai:` label | Operator | The operator withdraws the approval |
| `ai:available` | `ai:implementing`, then the PR pipeline | `tick` | Dispatch by the shared pickup rule |
| No `ai:` label, or `ai:available` | `ai:implementing` | An agent in the operator's session | The operator asks the agent to implement the issue itself, by the manual pickup under [Transitions](#transitions). The agent adds no other label first. |

For example, the operator approves a draft with two commands, in this order:

```bash
gh issue edit <number> --add-label ai:planned
gh issue edit <number> --remove-label ai:proposed
```

#### Rules for agents that plan

An agent that drafts or plans work for the operator in an interactive session:

- adds `ai:proposed` only to its own new drafts, and to unlabeled issues that
  no open PR closes;
- never adds `ai:planned` or `ai:available`, and never removes `ai:proposed` or
  `ai:needs-human-decision`. These are the operator's decisions;
- never changes a label on an item under pipeline custody (see
  [Pipeline label authority](#pipeline-label-authority));
- before the operator starts an issue, checks that no open PR already closes it.

To draft issues from the bugs that a review left out of a PR, follow
[follow-up triage](../reference/reviewer-report-contract.md#follow-up-triage).

An agent that implements an issue itself follows the manual pickup under
[Transitions](#transitions). That pickup moves the issue to `ai:implementing`
directly. It never adds `ai:available` first, because `tick` can dispatch an
issue at `ai:available` before the second command runs.

### PR states (review pipeline)

| Label | Meaning | What happens next |
|---|---|---|
| `ai:implemented` | PR opened, awaiting review | Reviewer looks at it |
| `ai:changes-requested` | Review found issues or the controller confirmed a conflict | Author or dispatched fixer prepares a revision |
| `ai:revised` | Revision reported, awaiting re-review | Reviewer looks again |
| `ai:ready-for-human` | Passed AI review | Owner follows the [squash-merge policy](commit-guidelines.md#default-history-shape) |

### Pipeline automation states (pr-pipeline:tick)

The `pr-pipeline:tick` skill ([state machine](../architecture/control-plane.md#state-machine)) introduces
four labels the human workflow does not need. They mark "an engine is dispatched"
(transient work the human convention treats as happening *between* labels) and two
escalation terminals with no human-workflow equivalent. A human reviewing manually
never sets these.

| Label | Meaning | What happens next |
|---|---|---|
| `ai:reviewing` | Reviewer engine dispatched | Tick harvests the verdict |
| `ai:fixing` | Fixer engine dispatched | Tick harvests the result |
| `ai:needs-human-decision` | Scope/design decision beyond agent remit | Owner decides |
| `ai:max-iterations` | Review/fix cycles exceeded threshold (default 5) | Owner intervenes |

The in-flight labels (`ai:reviewing`, `ai:fixing`) are **not** in the dispatch
pickup set; if an engine dies after the label flips, the tick reverts the label to
its recorded pre-dispatch state (`ai:reviewing`→`ai:implemented` *or* `ai:revised`
depending on which the PR carried before review, `ai:fixing`→`ai:changes-requested`,
issue `ai:implementing`→`ai:available`) to re-queue the work.

#### Manual pickup is valid custody

An `ai:` label is a **workflow state, not a pipeline lease**. A human — or a
human-directed agent — who follows the pickup step below and moves an issue to
`ai:implementing` holds valid manual custody of that work, and the tick must leave
it alone.

Dispatch markers live on the dispatching machine's disk, so a missing marker
proves nothing — every tick on every other machine sees exactly that, and so does
every tick looking at your manual pickup. Reconciliation therefore **never** acts
on a markerless in-flight item. The item stays where it is and appears in the
`pr-pipeline:status` dashboard, grouped by `ai:` label.

The consequence is deliberate: an engine that dies without writing a result
leaves its item at an in-flight label until the owner clears it by hand. The
dashboard makes that item visible, but it does not identify it — it reads shared
GitHub labels plus only the local machine's markers, so an in-flight label with
no engine row is equally consistent with another machine's live dispatch and
with your own manual pickup. Confirm with the dispatch host before relabelling
anything; the runbook is in the `pr-pipeline:tick` skill README under
"Markerless in-flight items". Stranding is still cheaper than the alternative,
which relabelled healthy work and burned down the
credibility of `ai:needs-human-decision` — the label every custody escalation in
the tick routes to. The controller reserves `ai:max-iterations` for the
[shared round budget](../architecture/control-plane.md#iteration-counter)
and posts a [limit notice](../../skills/tick/README.md#comment-trust-and-incomplete-history).
See [why custody is not inferred](../architecture/control-plane.md#why-custody-is-not-inferred-and-not-yet-proven).

Automation transitions (driven by the tick, not by a human):

```
pr:ai:implemented / ai:revised ──[dispatch reviewer]──▶ pr:ai:reviewing
pr:ai:reviewing ──[verdict ready_for_human and clean merge]──▶ pr:ai:ready-for-human
pr:ai:reviewing / ai:ready-for-human ──[confirmed merge conflict below limit]──▶ pr:ai:changes-requested
pr:ai:reviewing ──[verdict changes_requested]──▶ pr:ai:changes-requested
pr:ai:reviewing ──[changes_requested at iteration cap]──▶ pr:ai:max-iterations
pr:ai:changes-requested / ai:needs-human-decision ──[fixer admission at limit]──▶ pr:ai:max-iterations
pr:ai:changes-requested ──[dispatch fixer]──▶ pr:ai:fixing
pr:ai:fixing ──[revision reported]──▶ pr:ai:revised
any ──[scope/design question]──▶ ai:needs-human-decision
```

See [merge conflicts](../../skills/tick/README.md#merge-conflicts) for target
scope, rewrite authority and independent re-review.

### Transitions

These commands are for humans and interactive agents. If you are a dispatched
pipeline engine, run none of them — see
[Pipeline label authority](#pipeline-label-authority).

When replacing a label, use `--add-label` for the new label and `--remove-label`
for each old one. **Never put the same label in both lists.**
[GitHub CLI 2.101.0](https://github.com/cli/cli/blob/v2.101.0/pkg/cmd/pr/shared/editable_http.go#L12-L35)
sends the requests concurrently, so GitHub can remove the label it just added.
On [PR #122](https://github.com/kwuBuild/pr-pipeline/pull/122), GitHub added
and removed `ai:changes-requested` in the same second. Until someone restored
it, the fixer queue could not find the PR.

Check the result with `gh pr view <number> --json labels` or
`gh issue view <number> --json labels`.

- **When picking up a task — label it first:**
  ```bash
  gh issue edit <number> --add-label ai:implementing --remove-label ai:available
  ```
  This is the first implementation step. Do it before writing code.
  Discover available tasks with `gh issue list --label ai:available`.
  If the issue has no `ai:` label, pick it up only when the operator has asked
  you to implement it, and add `ai:implementing` directly:
  ```bash
  gh issue edit <number> --add-label ai:implementing
  ```
  Never add `ai:available` first. That label makes the issue a dispatch
  candidate, so a `tick` that runs at the same time can start an implementer
  for it, and an interrupted change leaves it in the queue without the
  operator's decision to start it. Do not pick up an issue that carries a
  planning label (`ai:goal`, `ai:proposed`, or `ai:planned`); the operator
  starts it first (see [Planning labels](#planning-labels)).
  If the issue is held at `ai:needs-human-decision`, pick it up only after
  the owner releases the hold.
- **If blocked before a PR exists:** Add `ai:needs-human-decision`, remove the current issue label, and comment with what is waiting:
  ```bash
  gh issue edit <number> --add-label ai:needs-human-decision --remove-label ai:available --remove-label ai:implementing
  gh issue comment <number> --body "<what is blocked and what would unblock it>"
  ```
- **When raising the PR:** Push the branch, create a PR that references the issue (`Closes #N`), then add `ai:implemented` to the PR and remove `ai:implementing` from the issue. This keeps exactly one pipeline label on the work. The issue then has no `ai:` label, so no dispatch query selects it again. Its open closing PR carries the task's stage until the merge closes the issue; see [target completion](../../skills/tick/README.md#target-completion-and-cadence). Removing the label frees no concurrency budget, because the pipeline's spend cap counts the dispatch markers on the machine running the tick, never labels:
  ```bash
  gh pr edit <pr-number> --add-label ai:implemented
  gh issue edit <issue-number> --remove-label ai:implementing
  ```
- **When reviewing a PR:** Follow [AI review posting](#ai-review-posting) to
  replace `ai:implemented` on the first review or `ai:revised` on a re-review
  with the verdict label.
- **When an AI pushes fixes in response to review:** Comment with what changed, push the revision, then add `ai:revised` and remove the current PR label:
  ```bash
  gh pr edit <pr-number> --add-label ai:revised --remove-label ai:changes-requested
  ```

Do not use `ai:ready-for-human` if there are unresolved `blocker` or `major` review findings, failing required checks, known test failures, or open questions that require code changes.

## Related guidance

- Commit rules: `docs/guides/commit-guidelines.md`
- Repo context and Claude Code-specific overrides: `CLAUDE.md`
