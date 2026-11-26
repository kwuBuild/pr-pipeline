# Planning and Dependency Design

**Status: proposal.** Nothing here is shipped. For current runtime behavior, see
[architecture](../architecture.md), [internals](pr-pipeline-internals.md), and the
[tick README](../../skills/tick/README.md).

This proposal extends `pr-pipeline` upstream of `ai:available`. An operator
describes a goal, and the pipeline does three things:

1. It drafts the goal as issues, each with its definition of done. When the
   operator agrees the scope, it publishes them on GitHub as a proposal.
2. An independent reviewer checks the published issues as one plan. The plan is
   fixed until the review is clean, and then the operator confirms each issue.
3. `tick` implements the approved issues in dependency order. GitHub's native
   `blockedBy` edges set the order. When an approved issue's blockers are
   complete, the pipeline tells the operator, and the issue starts only after
   the operator confirms it.

Nothing starts without the operator's confirmation, so an unattended loop never
starts work that the operator did not expect.

**A single issue needs none of this.** An operator who creates one issue and adds
`ai:available` gets today's behavior. An issue with no `blockedBy` edges passes
every dependency check. The plan skill is optional.

The labels, Goals, and links already run as a hand-set trial on this
repository's open issues. See [§8](#8-trial-on-this-repository).

## 1. Problem and scope

Today `tick` treats every `ai:available` issue as independent. A goal that
spans several issues has these problems:

- The operator splits the goal into issues and relays them for review by hand.
- `tick` dispatches dependent issues before their prerequisites, or runs them in
  parallel and causes edit collisions.
- No label says "approved, but not started".

**Goals**

- An interactive `/pr-pipeline:plan` skill takes a goal through drafting, scope
  agreement, publication as a proposal, independent review, and per-issue
  confirmation. A plan can create new issues and adopt existing open issues.
- GitHub-native primitives hold the structure and the order: a Goal issue with
  sub-issues, and `blockedBy` edges. `tick` reads GitHub's own blocked status.
  No pipeline label copies it.
- `tick` finds the approved issues that can start, and the operator confirms
  each start. The pipeline separates two situations: every blocker is complete,
  or a blocker was canceled.
- `tick` starts higher-priority ready issues first, within the existing
  `max_in_flight` cap.
- `tick` closes a Goal when all of its sub-issues are complete.
- `ai:blocked` becomes `ai:hold`, so that "blocked" refers only to GitHub
  dependencies.

**Non-goals**

- Projects v2 writes, or a backlog ordering engine. Priority labels order
  dispatch only. A Projects v2 board stays an optional view that the pipeline
  never reads.
- Milestones. The pipeline neither reads nor writes them. A milestone can hold
  several Goals, or a pool of candidates that never completes as a whole.
- A second controller that writes workflow labels. The only label writers are
  `tick`, the plan skill acting for the operator, and the operator.
- Automatic promotion. `tick` never moves an issue toward implementation on its
  own.
- Unattended multi-issue publication. This is deferred to
  [Phase 3](#7-phase-3-deferred).
- A guarantee against merge conflicts from `## File ownership`. Overlap checks
  are advisory only.

## 2. Labels and state

### 2.1 Label rules

The `ai:` prefix is reserved for the pipeline. Every other label belongs to the
user. `tick` never adds, removes, or reacts to a user label, with one exception:
it reads `priority:*` labels to order dispatch. A user can put any number of
their own labels on any issue or PR.

| Label | Meaning | Added by | Removed by | `tick` use |
|---|---|---|---|---|
| `backlog` | Not approved: an idea, or work that the operator chose not to approve now. It has no priority label (D12). A plan that is still in review uses `ai:proposed` instead. | Operator, plan skill | Operator, plan skill | None. The plan skill can take a backlog issue as its goal. |
| `ai:proposed` | Part of a plan whose scope the operator agreed. The issue waits for the independent review and the operator's confirmation, and it has no priority label yet (D15). On the Goal, it is also the first review stage: the plan waits for a review round (D16). | Plan skill | Plan skill at confirmation; operator | Never dispatched |
| `ai:plan-changes` | Goal review stage: the last review found gaps, and the plan skill has not fixed them yet (D16) | Plan skill | Plan skill; operator | Never dispatched |
| `ai:plan-reviewed` | Goal review stage: the last review is clean, and the issues wait for the operator's confirmation (D16) | Plan skill | Plan skill; operator | Never dispatched |
| `priority:P0` to `priority:P3` | Dispatch order of approved work, P0 first. The operator chooses it when approving. | Operator, plan skill | Operator, plan skill when it moves an item to the backlog | Orders ready issues (§5.4) |
| `ai:planned` | Reviewed and approved, but not started. It starts only after the operator confirms. This covers both a blocked issue and an issue that the operator wants to start later. | Operator, plan skill | Operator, plan skill | Read only. `tick` reports when the issue can start (§5.3). |
| `ai:available` | Approved, and confirmed to start | Operator, plan skill, `tick` (existing requeue only) | `tick` at dispatch; operator; plan skill | Dispatch candidate |
| `ai:owner-task` | Approved work that only the operator does: a decision, a deploy, a manual check, or an outside input (D13) | Operator, plan skill | Nobody. The operator closes the issue when the work is done. | Never dispatched. `tick` reports when its blockers are complete (§5.3). |
| Existing stage labels, from `ai:implementing` to `ai:max-iterations` | Existing pipeline stages | `tick` | `tick` | Unchanged |
| `ai:needs-human-decision` | Hold: the pipeline needs the operator's decision | `tick`, operator, plan skill at the review round limit (§6.1) | Operator, plan skill for the operator (§6.3) | Hold, unchanged |
| `ai:hold` (renamed from `ai:blocked`) | Hold: the operator froze this item | Operator only | Operator, plan skill for the operator (§6.3) | Hold, unchanged |
| `ai:goal` | Goal issue: a container that is never implemented. While its plan is in review, the Goal also has one review stage label. After confirmation, it has its plan's priority label, or `backlog`. | Operator, plan skill | Nobody. It stays after the Goal closes. | Never dispatched. Found for auto-close (§5.5). |

An issue with no `ai:` label is outside the pipeline. It is either not
scheduled, or its labels already moved to its closing PR. `backlog` marks the
first case explicitly.

An `ai:available` issue with open blockers starts automatically when its
blockers complete. Only an operator who adds `ai:available` by hand creates
this case, and that label is the operator's confirmation. To be asked first, use
`ai:planned`. The decision review lists every such issue, so that a label set
before its blockers existed is not forgotten (§6.3).

**Precedence.** `tick` applies the first rule that matches an item's `ai:`
labels:

1. A hold (`ai:hold` or `ai:needs-human-decision`) wins over everything. `tick`
   leaves the item alone.
2. An in-flight label means that an engine holds the item. This is unchanged.
3. `ai:goal` makes the issue a Goal, and `ai:owner-task` makes it work for the
   operator. `ai:proposed`, `ai:plan-changes`, and `ai:plan-reviewed` make it
   part of a plan in review. None of them is ever dispatched, whatever other
   labels the issue carries. An issue that carries `ai:proposed` and an approval
   label is an interrupted confirmation, and the decision review asks about it
   (§6.3).
4. `ai:planned` makes the issue wait for the operator. It wins over
   `ai:available`: an issue that carries both labels is an interrupted change.
   `tick` does not dispatch it, and the decision review asks about it (§6.3).
5. `ai:available` makes the issue a dispatch candidate.
6. Any other `ai:` label is unknown. Status lists an item that carries only
   unknown `ai:` labels as parked. The existing label convergence removes every
   `ai:` label except its target, so an unknown `ai:` label does not survive a
   converged stage change. For their own labels, users choose a prefix other
   than `ai:`.

### 2.2 Issue lifecycle

| From | To | Actor | When |
|---|---|---|---|
| No `ai:` label, or `backlog` | `ai:proposed` | Plan skill | The operator agrees the plan's scope, and the skill publishes the proposal (§6.2) |
| Goal at `ai:proposed` | `ai:plan-changes` | Plan skill | The independent review reports a blocker or a major finding (§6.1) |
| Goal at `ai:plan-changes` | `ai:proposed` | Plan skill | The skill fixes the plan and posts a revision note. The next review round follows. |
| Goal at `ai:proposed` | `ai:plan-reviewed` | Plan skill | The review reports no blocker and no major finding |
| Goal at `ai:plan-reviewed` | `ai:proposed` | Plan skill | A member's body, the member set, or an edge changed after the clean review |
| `ai:proposed`, on a Goal at `ai:plan-reviewed` | `ai:planned`, `ai:available`, `ai:owner-task`, `backlog`, or closed | Plan skill | The operator confirms the issue (§6.1) |
| Goal review stage label | The plan's priority label, or `backlog` | Plan skill | No member has `ai:proposed` any more |
| No `ai:` label, or `backlog` | `ai:planned` | Operator | The operator approves the issue by hand and chooses its priority, but does not start it now |
| No `ai:` label, or `backlog` | `ai:available` | Operator | The operator approves an issue with no pending blocker by hand, chooses its priority, and starts it now, or creates a standalone issue |
| No `ai:` label, or `backlog` | `ai:owner-task` | Operator | The operator approves work that only the operator does, by hand |
| `ai:planned` | `ai:available` | Plan skill, through the decision review | The operator confirms the start (§6.3) |
| A hold | `ai:planned` or `ai:available` | Plan skill, through the decision review | The operator releases the hold (§6.3) |
| `ai:planned` or `ai:available` | `backlog` | Plan skill or operator | The operator withdraws the approval. The priority label goes too. |
| `ai:available` | `ai:implementing`, then the existing PR pipeline | `tick` | Dispatch (§5.4) |
| `ai:owner-task` | Closed | Operator | The operator finishes the work |
| Open Goal | Closed as completed | `tick` | Every sub-issue closed as `COMPLETED` (§5.5) |

`tick` never moves an issue toward implementation on its own.

### 2.3 What GitHub provides, and what `tick` adds

GitHub provides these primitives natively:

- `blockedBy` and `blocking` relationships between issues. The plan skill writes
  them with `gh issue edit --add-blocked-by` (`gh >= 2.94`).
- A Blocked badge in the GitHub UI on every issue that has an open blocker.
- The search qualifiers `is:blocked` and `is:blocking`.
- GraphQL `Issue.blockedBy`, which lists each blocker with its state and
  `stateReason`, and `issueDependenciesSummary`. In that summary, `blockedBy`
  counts open blockers, and `totalBlockedBy` counts open and closed blockers.
- `stateReason`, with four values: `COMPLETED`, `NOT_PLANNED`, `DUPLICATE`, and
  `REOPENED`. `REOPENED` applies to an open issue. A merged PR that closes an
  issue closes it as `COMPLETED`.

`tick` adds three things that GitHub does not provide:

- GitHub counts every closed blocker as done, also one closed as `NOT_PLANNED`
  or `DUPLICATE`. `tick` checks `stateReason` (§5.2).
- `is:blocked` comes from the search index, which can lag behind a change.
  `tick` reads `blockedBy` live before it reports or launches an issue (§5.2).
- GitHub does not close a parent issue when its sub-issues close. `tick` closes
  a complete Goal (§5.5).

## 3. Decisions

| # | Decision | Reason |
|---|---|---|
| D1 | Rename `ai:blocked` to `ai:hold` as a clean cut | One installation exists, so no compatibility code is needed |
| D2 | GitHub's native `blockedBy` edges and blocked status decide readiness. No pipeline label records whether an issue is blocked. | A copy of GitHub's state can drift from GitHub |
| D3 | `ai:planned` records an approved issue that has not started. Only the operator's confirmation moves it to `ai:available`. | An unattended loop must never start work that the operator did not expect. The name says what the issue is, not what it waits for. |
| D4 | The pipeline reports two separate situations: **ready** (every blocker closed as `COMPLETED`) and **not sure** (a blocker was canceled or cannot be read) | A ready issue needs only a yes. A not-sure issue needs the evidence and the choice to re-plan. |
| D5 | Each label change adds the new label first, confirms it, and then removes the old label in a second write. `ai:planned`, the plan review labels, and the holds win over `ai:available`. | `gh` sends the add and the remove as separate mutations. With add-first and this precedence, a partial outcome leaves an extra label that never starts work. |
| D6 | `ai:goal` marks a Goal issue | `tick` never dispatches it, and uses it to find the Goals to close |
| D7 | `tick` closes a Goal when every sub-issue closed as `COMPLETED` | GitHub has no built-in auto-close for a parent issue, and a close starts no work |
| D8 | Dispatch orders ready issues by `priority:*`, then by age, within `max_in_flight` | The operator controls the order and the concurrency cap |
| D9 | The plan skill keeps no state of its own. GitHub holds the state: body markers, review comments with their manifest, relationships, and labels. | The pipeline already uses labels as its source of truth. A second state store would need its own recovery rules. |
| D10 | The plan writes each issue's definition of done: Phase A of the [definition-of-done skill](../../skills/definition-of-done/SKILL.md) | The proof bar is cheapest to set before work starts, and the reviewer checks it together with the plan |
| D11 | The spec reviewer uses the pipeline's review route, not a fixed model | Review is model-agnostic, as implementation is |
| D12 | An issue or Goal in the backlog has no priority label. The operator chooses the priority when approving it. | Priority orders approved work. Work that is not approved is not ordered yet. |
| D13 | `ai:owner-task` marks work that only the operator does | No engine may start it, but its Goal must not close without it |
| D14 | A plan can adopt existing open issues. An adopted issue keeps its body, its history, and any in-flight or held labels. | Most work already exists as issues. Copying it into new issues would lose the history and the links. |
| D15 | After the operator agrees a plan's scope, the plan skill publishes it as a proposal: the Goal and its issues carry `ai:proposed`. An independent reviewer reviews the published plan, and the operator confirms each issue. | Agreeing which issues to create does not prove that the issues are complete or that the edges are right. A reviewer who did not write the plan finds gaps that the author misses. A published plan survives an interrupted session. `backlog` means "not approved", which is not the same as "in review". |
| D16 | The review stage is on the Goal: `ai:proposed`, then `ai:plan-changes` while fixes are pending, then `ai:plan-reviewed`. The members keep `ai:proposed` until the operator confirms them. A clean review records a manifest of the plan. A change after it returns the Goal to `ai:proposed`. | A review checks the whole plan, and a fix can add an issue, remove one, or change an edge between two. The PR stage labels are not reused, because `tick` and status read them as PR stages. The manifest makes the operator confirm the plan that was reviewed. |

## 4. Phase 0: rename `ai:blocked` to `ai:hold`

**Changes**

- `pipeline.py`: rename `LABEL_BLOCKED` to `LABEL_HOLD = "ai:hold"`.
  `HOLD_LABELS` follows.
- Update the hold call sites, the log events, `status.sh`, the prompts, and the
  operator docs that name `ai:blocked`. This includes the target-completion
  rule in the tick README.

**Rollout on a repository**

1. Review each item that carries `ai:blocked`. The label often means "parked",
   not "frozen". Move each parked item to `backlog`: add `backlog`, confirm, and
   remove `ai:blocked` (D5). Remove its priority label (D12). A rename alone
   would give every parked item `ai:hold`, which means "frozen".
2. Stop the loop.
3. Upgrade the plugin.
4. Rename the label: `gh label edit ai:blocked --name ai:hold`. GitHub keeps a
   renamed label on every item that carries it.
5. Start the loop.

On this repository, step 1 is done. On 2026-11-29, #21, #35, #36, #37, and #41
moved from `ai:blocked` to `backlog`. Only #39 still has `ai:blocked`. It is a
tracking issue that the Goals replace, and it waits for the owner to close it.

`labels.verify` refuses every tick while a vocabulary label is missing. A runner
therefore never runs against the other vocabulary.

**Verification.** The existing hold tests pass under the new name.

## 5. Phase 1: dependency-aware `tick`

This phase also applies to issues that an operator links by hand. It does not
need the plan skill. The only new label or state write that `tick` makes is the
Goal close (§5.5).

### 5.1 Order within one tick

DISPATCH gains two steps before implementer dispatch. HARVEST is unchanged.

1. Close complete Goals (§5.5).
2. Find the `ai:planned` and `ai:owner-task` issues that can start, and report
   them (§5.3).
3. Dispatch ready `ai:available` issues in priority order (§5.4).

### 5.2 Dependency check

One shared function decides readiness for dispatch, for the readiness report,
and for cadence. If cadence counted work that dispatch refuses, the loop would
short-poll forever.

**Queries.** The queue queries add `-is:blocked` to their search. A blocked
issue therefore never takes a place in the bounded read of at most 200 matching
issues.

- Dispatch: open `ai:available` issues by the trusted author. This is the
  existing query with the filter added.
- Readiness report: open `ai:planned` and `ai:owner-task` issues by the
  trusted author.

**Live read.** For each candidate, `tick` reads the issue's `blockedBy` list
through GraphQL, not through search. It reads every page, with each blocker's
state and `stateReason`. The first matching row decides the verdict:

| Live read | Verdict | `ai:available` issue | `ai:planned` or `ai:owner-task` issue |
|---|---|---|---|
| The request failed: network error, timeout, 5xx, rate limit, or malformed response | `unknown` | Skip. The loop stays warm and never proves quiescence. | Skip. Report nothing. |
| The read succeeded, but it cannot account for a blocker: a null node, `FORBIDDEN` or `NOT_FOUND` on a blocker, or fewer nodes than `totalCount` after the last page | `unresolvable` | Skip. Report as **not sure**. | Report as **not sure** |
| A blocker is open, because the search result lagged | `waiting` | Skip | Nothing to report |
| A blocker closed as `NOT_PLANNED` or `DUPLICATE`, or with no reason | `canceled` | Skip. Report as **not sure**. | Report as **not sure** |
| No blocker, or every blocker closed as `COMPLETED` | `ready` | Dispatch | Report as **ready** |

`tick` writes nothing for any verdict. A skipped issue keeps its labels, and the
operator answers through the decision review (§6.3).

Before the implementation codes this classifier, it records GitHub's real
response for a blocker that the token cannot read.

The `-is:blocked` filter only keeps blocked issues out of the bounded read. The
live read is the authority. A search result that lags in the other direction
delays a report or a dispatch by one tick.

### 5.3 Readiness report

The report tells the operator which approved issues wait for a confirmation. It
covers the `ai:planned` and `ai:owner-task` issues and the skipped
`ai:available` issues from §5.2, in two groups:

- **Ready:** every blocker closed as `COMPLETED`. A ready owner task is listed
  as work for the operator, not as a start to confirm.
- **Not sure:** a blocker closed as `NOT_PLANNED` or `DUPLICATE`, closed with no
  reason, or cannot be read. The report names each such blocker.

The report reaches the operator in three places:

1. **A notification** when an issue first enters a group. `tick` remembers which
   issues it already reported, and in which group, in
   `.claude/worktrees/.tick-state/readiness-notified.json`. This file is
   bookkeeping only. If it is lost, a notification repeats, and no work starts.
2. **The stop notice.** When the loop stops quietly, the notice lists both
   groups.
3. **`/pr-pipeline:status`**, which shows both groups, read-only.

Neither group is cadence work, because both wait for the operator.

### 5.4 Dispatch order and launch check

Dispatch sorts the ready `ai:available` issues:

1. By priority: `priority:P0` first, then P1, P2, and P3. An approved issue
   with no priority label, such as a standalone issue, counts as P2. An issue
   with more than one priority label uses the highest.
2. Then by age: the oldest issue number first.

Dispatch starts issues in that order until it reaches `max_in_flight`, the
operator's existing concurrency cap. Only implementation dispatch uses priority.
Review and fix keep their current order. A high-priority issue does not raise
the priority of its blocker. The plan skill gives all approved children of one
Goal the same priority.

Dispatch skips an issue that also carries `ai:planned` (§2.1, rule 4).

**Launch check.** After the worktree is ready and before the engine starts,
`tick` repeats the live read for that issue. If the verdict is no longer
`ready`, or the read fails, `tick` cancels the launch through the existing
launch-failure path and leaves the labels unchanged. The next tick decides
again. A blocker added after the engine starts does not stop the engine. To
stop it, the operator applies `ai:hold`.

### 5.5 Goal auto-close

Each full-queue tick reads the open `ai:goal` issues by the trusted author, with
their sub-issues, in a bounded read:

| Sub-issues | Action |
|---|---|
| None | Leave the Goal open |
| One or more are open | Leave the Goal open |
| All closed as `COMPLETED` | Close the Goal as completed, with a comment that lists the sub-issues |
| All closed, and one or more not as `COMPLETED` | Leave the Goal open. The decision review asks the operator (§6.3). |

`tick` leaves a Goal with a hold alone. A failed read changes nothing. Goal
close is not cadence work: a failed close is tried again on the next tick.

An open owner task keeps its Goal open, as every open sub-issue does. A Goal
that expects more work than it lists keeps a placeholder sub-issue open until
that work is planned (§6.1).

### 5.6 Scope, cadence, and restart

**Scope**

- `tick` may read any blocker, parent, or sibling.
- Dispatch and the readiness report cover only items that the run may launch:
  every candidate in a full queue, the listed issues for `--only`, and the
  target issue for a positional target. Goal close runs only in a full-queue
  tick.
- With `--only '#A'`, `tick` refuses `#A` while its blocker `#B` is open. It does
  not launch `#B` instead.
- HARVEST, reconciliation, and admission keep their current scope.

**Cadence.** An issue that waits for a blocker or for the operator is not work.
A `ready` `ai:available` issue is work. An `unknown` verdict keeps the loop
warm.

| The blocker is... | Loop behavior |
|---|---|
| Running an engine | The in-flight poll keeps the loop warm |
| Waiting for a human merge at `ai:ready-for-human`, or for manual work | The quiescent heartbeats apply: one every 1800 seconds, three times by default. If the blocker closes in that window, the next heartbeat reports the dependent as ready. |
| Closed while the loop is stopped | The next tick reports the dependent. Run `tick --loop` again after the merge. |

After the operator confirms a start, the next tick dispatches the issue. A
positional target that waits keeps polling, as every non-terminal target does
today. An `--only` list exits through its quiet streak, and the stop reason
names the waiting issues.

### 5.7 Phase 1 changes and verification

**Changes**

- `pipeline.py`: add `LABEL_PLANNED`, `LABEL_OWNER_TASK`, `LABEL_GOAL`,
  `LABEL_PROPOSED`, `LABEL_PLAN_CHANGES`, and `LABEL_PLAN_REVIEWED` to the
  vocabulary, the dependency verdict and the precedence rules to the
  eligibility decision, and the priority sort key. The plan review labels are
  added in this phase, so that the precedence that keeps a plan in review from
  dispatch exists before Phase 2 writes them.
- `tick.py`: the `-is:blocked` filter, the shared live reader, the readiness
  report and its notification record, Goal close, the launch check, and stop
  notices that list both report groups.
- `status.sh`: show a held item only under its hold, and show both report
  groups, issues waiting for blockers, Goals that cannot close, and the plans
  in review by their Goal's review stage.
- Docs: the tick README (cadence, target, and `--only`), the PR guidelines (the
  label rules in §2.1), internals, and architecture.

**Verification.** The implementation issue lists the individual cases. These
are the acceptance obligations:

- On real GitHub issues: `-is:blocked` excludes a blocked issue and includes it
  after its blocker closes. A blocker closed as `NOT_PLANNED` unblocks the
  issue in search, but the live read returns `canceled`.
- Unit tests: every verdict row, the precedence rules (including an
  `ai:proposed` issue that also carries `ai:available`, which is not
  dispatched), the priority order, and agreement between cadence and dispatch
  on the same input.
- Subprocess tests that run the real `tick.sh` with `gh` shims: each report
  group and its single notification, a ready owner task that is reported and
  never dispatched, no label write for any verdict, each Goal-close row, the
  launch check against a reopened blocker, each run mode, and a restart after a
  quiescent stop.
- End to end on real GitHub: `A` is blocked by `B`, `B` has `ai:available`, and
  `A` has `ai:planned`. `tick` starts `B`. After `B`'s PR merges, `tick` reports
  `A` as ready and does not start it. After the operator confirms `A`, the next
  tick starts `A`. After `A`'s PR merges, `tick` closes the Goal.
- On this repository's trial board (§8): the first Phase 1 tick reports the
  trial's ready issues and dispatches nothing except `ai:available` issues.

## 6. Phase 2: interactive `/pr-pipeline:plan`

### 6.1 Workflow

1. **Intake.** The skill clarifies the scope and the acceptance criteria.
2. **Reconnaissance.** The skill inspects the configured base ref and records
   its SHA. It never assumes `main`. It also reads the open issues and Goals with
   their labels, parents, and `blockedBy` edges, the `## File ownership`
   sections, the files that open PRs change, and the open PRs that reference
   each issue.
3. **Draft.**
   - The skill prefers independent vertical slices. It adds `blockedBy` only
     for a real interface, schema, or sequencing dependency.
   - A one-issue goal becomes one issue that follows the
     [issue-creation guideline](pr-guidelines.md#issue-creation), with no Goal.
   - A larger goal becomes a Goal issue (`ai:goal`, the rationale, the base SHA,
     and a Mermaid graph) and bounded sub-issues with their `blockedBy` edges.
   - A Goal is one outcome that can finish. A milestone, or a pool of
     candidates that never completes as a whole, is not a Goal.
   - The plan adopts an existing open issue when that issue already describes a
     member's work (D14). It does not draft a second issue for the same work.
   - Work that only the operator can do becomes an owner task
     (`ai:owner-task`): for example, a deploy, a check on a real device, a legal
     input, or a scope decision.
   - `blockedBy` links issues only. A blocker that is not an issue becomes one:
     a decision or an outside event becomes an owner task that the operator
     closes, and a PR with no issue becomes the owner task "Merge PR #N".
   - A blocker delays the start of an issue, not its finish. When one step of an
     issue needs other work to complete first, such as a deploy check after
     several features merge, that step becomes its own issue, blocked by all of
     that work.
   - When the Goal needs more work than the plan can draft now, the plan adds a
     placeholder sub-issue in the backlog ("Plan the …"), blocked by the issues
     it depends on. Without it, the Goal closes when its listed sub-issues
     complete (§5.5).
   - Each issue's `## Done when` section carries its definition of done: the
     Phase A declaration (entry point and mode, invariant and owner, shared
     boundary, and engine contract), or the line
     `Definition of done: n/a — <reason>`.
   - The draft has no priority labels. At confirmation, each approved issue
     gets the priority label that the operator chooses. All approved children
     of one Goal share it, and the Goal has it too. An issue or Goal in the
     backlog has no priority label (D12).
   - File-ownership overlaps between issues that can run at the same time are
     shown as advisory warnings. A file that more than a quarter of the open
     issues name would produce a warning on almost every pair. The skill lists
     such a file once, with the number of issues that name it, instead of a
     warning for each pair.
4. **Agree the scope.** The skill shows the Goal and the list of issues, with
   the purpose and the planned blockers of each. The operator agrees, or asks
   for changes, which return to step 3. Agreement approves the list of issues to
   publish. It approves no issue for implementation.
5. **Publish the proposal** under the operator's login, through §6.2. The
   existing author trust check depends on that login. The Goal and every new
   issue get `ai:proposed`, and no issue gets a priority label (D15).
6. **Independent review.** One read-only review covers the whole published
   plan: the Goal, every member, the edges, the definitions of done, and the
   base SHA. The skill reads them back from GitHub for the reviewer (see
   **Reviewer route**). A subagent of the session that wrote the plan does not
   count as independent. The reviewer has no GitHub write authority, so the
   skill posts each result on the Goal as a comment. The Goal's stage then
   follows the result (D16):
   - **A blocker or a major finding:** the Goal moves to `ai:plan-changes`. The
     skill fixes the issues and the edges on GitHub, redraws the Goal's Mermaid
     graph from the live edges, and posts a revision note that answers each
     finding. The Goal then returns to `ai:proposed`, and the review runs again.
     A fix that adds or removes an issue changes the agreed scope, so the skill
     asks the operator first.
   - **No blocker and no major finding:** the Goal moves to `ai:plan-reviewed`.
     The result comment records a manifest in a marker: each member, a digest
     of its body, its `blockedBy` set, and the base SHA. The skill trusts a
     manifest only in a comment that the operator's login posted.
   - **The round limit is reached** and a blocker or a major finding remains:
     the Goal also gets `ai:needs-human-decision`, and the skill stops. The
     decision review shows the open findings (§6.3).

   The session can stop at any stage. A later `/pr-pipeline:plan` run finds the
   Goal by its stage label and continues (§6.3).
7. **Confirm one by one.** The skill first compares the manifest with GitHub. If
   a member's body, the member set, or an edge changed after the clean review,
   the Goal returns to `ai:proposed`, and the review runs again. Otherwise the
   skill shows each issue with its review result. The operator chooses one
   answer per issue:
   - **Start now:** the issue gets `ai:available`. The skill offers this answer
     only when the live read finds no blocker that is still open or not
     complete.
   - **Approve, start later:** the issue gets `ai:planned`.
   - **Owner task:** the issue gets `ai:owner-task`.
   - **Backlog:** the issue gets `backlog` and no priority label. It is not
     approved.
   - **Edit:** the skill makes the change, and the Goal returns to
     `ai:proposed` for another review round.
   - **Drop:** the skill closes a new issue as not planned. An adopted issue
     leaves the Goal: the skill removes its parent link and the edges that the
     plan added, and the issue gets `backlog`.

   The operator chooses the plan's priority at the first approval, and each
   approved issue gets it. When no member has `ai:proposed` any more, the skill
   replaces the Goal's stage label with that priority label, or with `backlog`
   if the operator approved no member.

   An adopted issue that already has an `ai:` label other than `backlog` (an
   approval label, an in-flight stage, or a hold) keeps it. The skill offers
   only **Keep** or **Drop** for it.

   The skill refuses to approve an issue whose planned blocker is in the backlog
   or dropped, unless the operator removes or replaces that edge.

A one-issue plan has no Goal. The issue itself carries the review stage labels,
and its confirmation replaces them with the answer's label.

**Reviewer route.** The spec reviewer uses the PR reviewer's route and
isolation: a scrubbed environment, a read-only sandbox, output accepted only
against a schema, and no GitHub write authority. It receives only issue content
that the operator wrote, as the `trusted_review_candidate` gate requires. Other
open work appears only as its number, title, and file ownership. The plan is on
GitHub during the review, so before each round the skill checks each member's
author and last editor. It stops when either is not the operator. Today the
review stage accepts only `codex` (`_VALID_ENGINES_BY_STAGE`), so the spec
reviewer runs Codex until a second review engine exists. Adding one is a
separate change, shared with the PR reviewer, because each engine needs its own
read-only isolation.

### 6.2 Publication

GitHub has no multi-issue transaction. The skill relies on two facts instead of
its own state:

- `tick` acts only on issues with `ai:` labels. An issue without them is
  outside the pipeline.
- While the skill holds the tick lock (`.claude/worktrees/.tick.lock`), no tick
  runs on this machine. A tick that starts meanwhile exits `5`, and the loop
  retries on its short poll.

The skill saves the agreed plan text to
`.claude/worktrees/.plan-drafts/<plan-id>.md`, so that a rerun publishes the
same text. The file holds content only. GitHub holds the state.

**Steps.** The skill holds the tick lock for all of them.

1. Create each new issue with `--title` and `--body` only. Every body carries
   `<!-- pr-pipeline:plan=<plan-id> member=<key> -->`. Labels stay off, so the
   issue stays outside the pipeline. The type, parent, and dependency flags stay
   off too: in gh 2.94.0 they go in a second request after the create, and gh
   prints the URL only after that request succeeds
   ([source](https://github.com/cli/cli/blob/v2.94.0/pkg/cmd/issue/create/create.go#L409-L424)).
   The skill does not create or edit an adopted issue. The Goal's body lists it,
   and the Goal's marker identifies the plan.
2. If a create fails without a URL, find the issue by its marker through the
   REST issue list
   (`GET /repos/{o}/{r}/issues?creator=<login>&state=all&sort=created`), not
   through search, which lags. Retry the create only when no issue has the
   marker.
3. Add each parent and `blockedBy` relationship that does not exist yet. Then add
   the Mermaid graph to the Goal body. If an adopted issue already has another
   parent, stop and ask the operator. GitHub allows one parent for each issue,
   and moving an issue to another Goal is the operator's decision.
4. Read the whole plan back from GitHub. Each marker matches one issue, each
   new issue's body is as drafted, the Goal's sub-issues are exactly the
   planned issues, each issue's `blockedBy` set is exactly the planned set, no
   new member has an `ai:` label, and each adopted member still has the labels
   that reconnaissance read. If anything differs, stop and show the difference.
5. Apply the proposal labels: `ai:goal` and `ai:proposed` on the Goal, and
   `ai:proposed` on each new issue. An adopted issue with no `ai:` label, or
   with only `backlog`, changes by D5: add `ai:proposed`, confirm, then remove
   `backlog`. An adopted issue with any other `ai:` label keeps it. No issue
   gets a priority label. Read each label back.
6. Release the tick lock.

A rerun repeats the same steps. Each step reads GitHub first and skips work that
is already done, so a crash at any point needs no other recovery. `tick` never
starts an `ai:proposed` issue (§2.1, rule 3), so a crash leaves nothing that
can start early. The edges matter again at confirmation, which reads them live
(§6.1). The skill asks the operator not to edit plan issues during publication
and review.

**Later writes.** The review stage changes, the fixes, and the confirmation
answers (§6.1 steps 6 and 7) follow D5. The skill holds the tick lock while it
writes, and it reads each label back.

**Residual risk.** A create whose response was lost could land after the lookup
in step 2. Step 4 then finds two issues with one marker, and it stops.

### 6.3 Decision review

Running `/pr-pipeline:plan` without a goal starts a decision review. The skill
reads GitHub live, finds every question that waits for the operator, and asks
them in this order:

| Situation | Question | Answers |
|---|---|---|
| **Plan in review:** a Goal with `ai:proposed`, `ai:plan-changes`, or `ai:plan-reviewed` | The skill shows the Goal's stage, its latest review result, and its members. Continue the plan? | **Continue:** run the next step for the stage: a review round, the fixes, or the confirmation (§6.1). **Later:** no change. **Backlog:** each `ai:proposed` member gets `backlog`, and the Goal's stage label becomes `backlog`. **Drop:** close the Goal and its new issues as not planned. Adopted members leave the Goal and get `backlog`. |
| **Ready:** an `ai:planned` issue whose blockers all closed as `COMPLETED` | Start it now? The skill lists all ready issues together, so the operator can start them all at once or one by one. | **Start:** add `ai:available`, confirm, remove `ai:planned`. **Not yet:** no change. **Backlog:** add `backlog`, confirm, remove `ai:planned` and the priority label. **Drop:** close the issue as not planned. |
| **Not sure:** an `ai:planned` or skipped `ai:available` issue with a blocker that was canceled or cannot be read | The skill shows each such blocker, its `stateReason` or error, and its title. Start it anyway, or re-plan? | **Start anyway:** remove each canceled or unreadable blocker edge, because that dependency no longer applies. Then the issue gets `ai:available`, or keeps it. The dependency check then finds no unfinished blocker. **Re-plan:** replace the blocker edge with an edge to the issue that now does that work; the issue keeps or gets `ai:planned`. **Backlog** or **Drop**, as above. |
| **Held:** an open issue, other than a Goal in review, with `ai:hold` or `ai:needs-human-decision` | The skill shows the latest hold or escalation comment, its age, and the state of the issue's blockers. A hold can outlive its cause: for example, a PR with no issue fixes the cause, and no blocker edge records that. Release the hold? | **Start** (only with no open blocker): add `ai:available`, confirm, remove the hold. **Later:** add `ai:planned`, confirm, remove the hold. **Keep:** no change. **Backlog** or **Drop**, as above. |
| **Available while blocked:** an `ai:available` issue with an open blocker | It starts automatically when its blockers complete (§2.1). Keep that, or ask first? | **Keep:** no change. **Ask first:** add `ai:planned`, confirm, remove `ai:available`. |
| **Interrupted change:** an issue with both `ai:planned` and `ai:available`, or with `ai:proposed` and an approval label | Which state is correct? | Keep one label and remove the other |
| **Goal not sure:** a Goal whose sub-issues are all closed, but not all as `COMPLETED` | Close the Goal? | **Close as completed**, **close as not planned**, or **add work**, which returns to planning |

The review also lists the ready owner tasks. It asks nothing about them: the
operator closes each one when the work is done.

A Goal that reached the review round limit carries `ai:needs-human-decision`
and its stage label (§6.1). The skill shows its open findings. Releasing the
hold returns the plan to **Continue**.

Every label change follows D5. The skill holds the tick lock while it writes,
and it reads each label back.

**Duplicate-start guard.** Before it adds `ai:available`, the skill refuses an
issue that already has an open or merged closing PR, so an answer never starts
a second implementation. It also checks the open PRs in the same repository
that reference the issue without closing it, such as a PR whose body says
"Part of #N". GitHub lists them in the issue's timeline as
`CrossReferencedEvent` items with `willCloseTarget: false`. For such a PR, the
skill shows it and asks: continue that PR, or start the issue again. Merged
references are not checked, because most of them only mention the issue. For
example, on 2026-11-29 #19 had one open PR that implements part of it (#66) and
six merged PRs that only mention it.

### 6.4 Phase 2 changes and verification

**Changes**

- `skills/plan/SKILL.md`: the procedures in §6.1 to §6.3.
- `skills/plan/lib/`: a standard-library helper for the tick lock, the marker
  lookup, adoption, the relationship writes, the read-back, the label changes,
  the review manifest, and the duplicate-start guard. The helper makes the publication and answer
  rules testable against `gh` shims.
- `skills/plan/prompts/spec-reviewer.txt` and its output schema.
- `skills/definition-of-done/SKILL.md`: when the issue already carries a Phase A
  declaration, the implementer checks it against the code before the first edit
  and records any correction, instead of writing a new declaration. Phase B is
  unchanged.
- `docs/working/pr-guidelines.md`: the `## Done when` section carries the
  declaration.

**Verification**

- Publication against `gh` shims: a lost create response, a relationship
  failure, a crash between any two steps followed by a rerun, a rerun after full
  success that makes no writes, a stop on a duplicate marker, an adopted issue
  that keeps its body and its in-flight label, a stop on an adopted issue that
  already has a parent, and proposal labels with no priority label on every
  published member.
- Review loop against `gh` shims: each Goal stage change, a fix that adds an
  issue and asks the operator first, the round limit, a changed body or edge
  after the clean review that returns the Goal to `ai:proposed`, a manifest in
  a comment by another login that is ignored, a member edited by another login
  that stops the review, and a stopped session that continues from the Goal's
  stage label.
- Confirmation and decision review: each answer, including **Drop** for a new
  and for an adopted issue, the Goal's stage label replaced after the last
  answer, each decision review situation and answer, a partial label change,
  the refusal when a closing PR exists, and the question when an open PR
  references the issue without closing it.
- End to end on real GitHub: plan a two-issue goal where `A` is blocked by `B`,
  publish it, run a review round, confirm both, and confirm the Phase 1
  end-to-end result. The review loop's fix path is proved against `gh` shims
  with recorded reviewer results, because a real reviewer's findings are not
  repeatable.

### 6.5 Lifecycle example

The operator plans Goal `G` with the sub-issues `A`, `B`, and `C`.

| Event | Result |
|---|---|
| The operator agrees the scope, and the skill publishes the proposal | `G` has `ai:goal` and `ai:proposed`. `A`, `B`, and `C` have `ai:proposed`. No issue has a priority label. `tick` starts nothing. |
| The review finds that `A` uses an interface that `B` adds | `G` moves to `ai:plan-changes`. The skill adds the edge "`A` is blocked by `B`", posts a revision note, and returns `G` to `ai:proposed`. |
| The second review round is clean | `G` moves to `ai:plan-reviewed`, and the result comment records the manifest |
| The operator starts `B` now, approves `A` to start later, and puts `C` in the backlog | `G` has `ai:goal` and its stage label is gone. `B` has `ai:available`, `A` has `ai:planned`, and `C` has `backlog`. `G`, `A`, and `B` have the same priority label. `C` has none. `tick` starts `B`. |
| `B`'s PR reaches `ai:ready-for-human` | `A` waits, and the loop sends heartbeats (§5.6) |
| The operator merges `B`'s PR, and `B` closes as `COMPLETED` | The next tick reports `A` as **ready** and sends a notification. Nothing starts. |
| The operator runs the decision review and starts `A` | `A` gets `ai:available`. The next tick starts it. |
| `B` closes as `NOT_PLANNED` instead | The next tick reports `A` as **not sure** and names `B`. The decision review offers start anyway, re-plan, backlog, or drop. |
| `A` closes as `COMPLETED`, and the operator later approves `C`, gives it `G`'s priority, and completes it | `tick` closes `G` |

## 7. Phase 3 (deferred)

Phase 3 starts only after Phases 0 to 2 are proven in daily use.

- **3A. Read-only visualizer.** A separate tool shows sub-issues, `blockedBy`,
  `stateReason`, labels, and overlap badges. It is needed only if the GitHub UI
  and the Mermaid graphs are not enough. A future UI that changes state calls a
  `pr-pipeline` command. It never writes workflow labels itself.
- **3B. Unattended planning.** This includes `ai:plan-requested` intake. These
  contracts come first:
  1. Engine custody for the Goal review stages of Phase 2 (§6.1): in-flight
     labels and markers in the stage tables, not reused PR review markers.
  2. The Phase 2 review manifest, extended to approvals: a change to any member
     makes the approvals of its siblings stale.
  3. The §6.2 procedure without the human. Each write needs an operation
     identity, and the two cases that Phase 2 gives to the operator need
     automated rules: a lost create with no marker match, and a duplicate
     marker.
  4. The shared `max_in_flight` cap, provider cooldowns, round limits, and
     plan-size limits.
  5. Process-level probes: late holds, drift, a crash after the first write, a
     lost create, mixed labels, and an edge inserted during a running
     implementation.

## 8. Trial on this repository

On 2026-11-29, this repository's open issues were grouped by hand into Goals,
using the labels and links that this proposal defines. `tick` does not support
them yet.

| Goal | Priority | Sub-issues | Blocked-by links |
|---|---|---|---|
| #146 Faster CI feedback | P0 | #143, #144 | None |
| #147 Mission Control monitor | P1 | #116, #119, #120, #121 | #120 by #116 and #121 |
| #148 Independence release gate | P2 | #18, #19, #34, #77, #124 | #19 by #34. #18 and #124 by #19. |
| #149 Safe beyond one operator and one repository | `backlog` | #21, #31, #35, #36, #41 | #36 by #35. #31 by #21. |
| #150 Reconciliation refactor | `backlog` | #28, #38, #145 | #145 by #28 and #38 |

#145 is a new placeholder (§6.1). The other members are adopted issues. Four
open issues are not in a Goal: #127 is in flight, and #26, #37, and #69 are in
the backlog. #39 waits for the owner to close it (§4).

**How the current `tick` treats the trial**

- `ai:planned` and `ai:goal` are unknown `ai:` labels. No dispatch query
  selects an item that carries only unknown `ai:` labels, so these issues stay
  parked.
- `tick` dispatches only `ai:available` issues. #34 is the only one, as it was
  before the trial.
- `tick` ignores `backlog`, the `priority:*` labels, sub-issues, and `blockedBy`
  links. It sends no readiness report, and it closes no Goal.

**Until Phase 1 ships**, the operator follows the trial on GitHub: the Goal
pages, the Blocked badge, and the search
`is:open label:ai:planned -is:blocked`, which lists the planned issues with no
open blocker. To confirm a start, the operator adds `ai:available`, and then
removes `ai:planned`. Today's `tick` does not check blockers, so the operator
confirms only an issue that this search lists.
