# Planning and Dependency Design

**Status: proposal, partly shipped.** Phase 1 has started: the three planning
labels are in the vocabulary, and the shared pickup rule applies §2.1
precedence rules 1 to 5 (#154). The pure label-actor policy (D18) exists, but
no caller reads label events yet. The rest of this document is not shipped.
For current runtime behavior, see
[architecture](../architecture.md), [internals](pr-pipeline-internals.md), and the
[tick README](../../skills/tick/README.md).

**Revision of 6 Dec 2026.** The owner cut the interactive `/pr-pipeline:plan`
skill and its plan-review choreography, and removed `ai:blocked` instead of
renaming it. [§6](#6-planning-in-interactive-sessions) records what replaces
the skill, and [§3](#3-decisions) lists the withdrawn decisions. The earlier
text is in the history of this file (#128).

This proposal extends `pr-pipeline` upstream of `ai:available` with three labels
and GitHub's own issue relationships. No pipeline component keeps planning
state:

1. An agent in the operator's interactive session drafts a goal as a Goal issue
   with sub-issues and `blockedBy` edges, and labels each draft `ai:proposed`.
2. The operator checks the drafts. An approved issue gets `ai:planned`.
3. The operator confirms each start: `ai:planned` becomes `ai:available`.
   `tick` checks the issue's blockers live before it dispatches it, and closes
   a Goal when all of its sub-issues are complete.
4. The Mission Control Goals view shows all of this, read-only.

Nothing starts without the operator's confirmation, so an unattended loop never
starts work that the operator did not expect.

**A single issue needs none of this.** An operator who creates one issue and adds
`ai:available` gets today's behavior. An issue with no `blockedBy` edges passes
every dependency check.

The labels, Goals, and links already run as a hand-set trial on this
repository's open issues. See [§8](#8-trial-on-this-repository).

## 1. Problem and scope

Today `tick` treats every `ai:available` issue as independent. A goal that
spans several issues has these problems:

- `tick` dispatches dependent issues before their prerequisites, or runs them in
  parallel and causes edit collisions.
- No label says "approved, but not started", and no label keeps a draft out of
  the queue.
- The operator cannot see a goal's progress, its blockers, and the items that
  wait for them in one place.

**Goals**

- Three labels form a funnel on GitHub. An agent in the operator's session,
  or the operator, proposes an issue with `ai:proposed`. Only the operator
  approves it with `ai:planned` and starts it with `ai:available`. No component
  keeps planning state of its own.
- GitHub-native primitives hold the structure and the order: a Goal issue with
  sub-issues, and `blockedBy` edges. `tick` reads them live. No pipeline label
  copies them.
- `tick` never starts a Goal, or an item with `ai:goal`, `ai:proposed`, or
  `ai:planned`. It starts an `ai:available` issue only when the operator added
  the label (D18), every blocker is closed, and no open PR already closes the
  issue.
- `tick` closes a Goal by the trusted author (D6) when all of its sub-issues are
  closed. A dropped issue counts as completed (D19).
- `ai:blocked` is removed. `ai:needs-human-decision` is the only hold, so
  "blocked" refers only to GitHub dependencies.
- The Mission Control Goals view shows each Goal's progress, its blockers, and
  what needs the operator. It writes nothing.

**Non-goals**

- A plan skill with review stages, review manifests, confirmation records, or a
  decision review. §6 replaces them with work in interactive sessions.
- Priority-ordered dispatch. `priority:*` labels are user labels. A view can
  sort by them, and `tick` ignores them.
- Projects v2 writes, or a backlog ordering engine. A Projects v2 board stays an
  optional view that the pipeline never reads.
- Milestones. The pipeline neither reads nor writes them.
- A second controller that writes workflow labels. The only label writers are
  `tick`, the operator, and agents that act for the operator in the operator's
  interactive sessions (§6.2).
- Automatic promotion. `tick` never moves an issue toward implementation on its
  own.
- Unattended planning. This is deferred to [Phase 3](#7-phase-3-deferred).
- A guarantee against merge conflicts from `## File ownership`. Overlap checks
  are advisory only.

## 2. Labels and state

### 2.1 Label rules

The `ai:` prefix is reserved for the pipeline. Every other label belongs to the
user, including `backlog` and `priority:*`. `tick` never adds, removes, or
reacts to a user label. A user can put any number of their own labels on any
issue or PR.

| Label | Meaning | Added by | Removed by | `tick` use |
|---|---|---|---|---|
| `ai:goal` | Goal issue: a container that is never implemented. Optional: an open issue with one or more sub-issues is a Goal without it (D6). The label also marks a Goal that has no sub-issues yet. | Operator; agent in a session | Nobody. It stays after the Goal closes. | Never dispatched. Goal close (§5.5). |
| `ai:proposed` | Draft: an agent or the operator proposed this Goal or issue, and the operator has not checked it yet (D17) | Agent in a session; operator | Operator only: at approval, or to reject the draft | Never dispatched |
| `ai:planned` | Approved by the operator, but not started. It waits for its blockers, for the operator's start, or for both (D3). | Operator only | Operator only | Never dispatched |
| `ai:available` | Approved, and confirmed to start now | Operator; `tick` (existing requeue only) | `tick` at dispatch; operator | Dispatch candidate when the operator's login added it (D18), after the dependency check (§5.2) |
| Existing stage labels, from `ai:implementing` to `ai:max-iterations` | Existing pipeline stages | `tick` | `tick` | Unchanged |
| `ai:needs-human-decision` | The only hold: the pipeline needs the operator's decision, or the operator holds the item (D1). A hold stops `tick` from advancing the item. It does not stop a running engine (§5.4). | `tick`, operator | Operator; `tick` by its existing rules | Hold, unchanged |

An open issue with no `ai:` label is not approved. It is outside the pipeline:
cold backlog, an idea, or work whose labels already moved to its closing PR.
`backlog` and `priority:*` are user labels from now on. They can stay on an
issue, and they change nothing.

Work that only the operator can do, such as a deploy or a decision, is an
ordinary issue. It stays `ai:planned` or unlabeled, and the operator closes it
when the work is done. `tick` never starts it.

**Precedence.** `tick` applies the first rule that matches an item's `ai:`
labels:

1. `ai:needs-human-decision` wins over everything. `tick` leaves the item alone.
2. An in-flight label means that an engine holds the item. This is unchanged.
3. A Goal (D6), and an item that carries `ai:goal`, `ai:proposed`, or
   `ai:planned`, is never dispatched, whatever other labels it carries. An
   issue with one or more sub-issues is a Goal even without `ai:goal`. An issue
   that carries a planning label and `ai:available` is a label change that
   stopped halfway (D5). The planning labels belong on issues: `tick` starts no
   reviewer or fixer for a PR that carries one. Nor does `tick` start an item
   with a stage label that its type cannot carry: a PR stage label on an issue,
   or `ai:available` on a PR. The views show each of these cases as needing the
   operator (§2.4, and
   [component inventory §4.2](mission-control-components.md#42-stage-github-labels)).
4. `ai:available` makes the issue a dispatch candidate when the operator's login
   added it (D18). The dependency check decides whether it starts (§5.2).
5. Any other `ai:` label is unknown. Status lists an item that carries only
   unknown `ai:` labels as parked. The existing label convergence removes every
   `ai:` label except its target, so an unknown `ai:` label does not survive a
   converged stage change. For their own labels, users choose a prefix other
   than `ai:`.

Phase 1 adds `ai:goal`, `ai:proposed`, and `ai:planned` to the pipeline's label
vocabulary, so that status and Mission Control show them as planning labels, not
as parked items (§5.7). They are not stage labels: they never count toward
Mission Control's Conflicting labels rule.

### 2.2 Issue lifecycle

| From | To | Actor | When |
|---|---|---|---|
| No `ai:` label | `ai:proposed` | Agent in a session, or operator | A draft Goal or issue is ready for the operator's check (§6.1) |
| `ai:proposed` | `ai:planned` | Operator | The operator approves the issue |
| `ai:proposed` | No `ai:` label, or closed as not planned | Operator | The operator rejects or defers the draft |
| No `ai:` label | `ai:planned` | Operator | The operator approves an existing issue |
| `ai:planned` | `ai:available` | Operator | The operator confirms the start, usually when the Goals view lists the issue as Ready to start |
| No `ai:` label | `ai:available` | Operator | The operator approves and starts an issue at once, or creates a standalone issue. This is today's behavior. |
| `ai:planned` or `ai:available` | No `ai:` label | Operator | The operator withdraws the approval |
| `ai:available` | `ai:implementing`, then the existing PR pipeline | `tick` | Dispatch, when the operator added the label and every blocker is closed (§5.2, §5.4) |
| Any open item | `ai:needs-human-decision` | `tick` or operator | An escalation, or the operator holds the item |
| Open Goal by the trusted author (D6) | Closed as completed | `tick` | Every sub-issue is closed (§5.5, D19) |

`tick` never moves an issue toward implementation on its own. Each label change
adds the new label first and then removes the old one (D5), in two commands:
`gh issue edit N --add-label <new>`, then `gh issue edit N --remove-label <old>`.
One `gh issue edit` with both flags sends the two mutations at the same time,
so it does not keep this order.

### 2.3 What GitHub provides, and what `tick` adds

GitHub provides these primitives natively:

- `blockedBy` and `blocking` relationships between issues. An agent or the
  operator writes them with `gh issue edit --add-blocked-by` (`gh >= 2.94`).
- Sub-issue links between a parent issue and its children.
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
  or `DUPLICATE`, and `tick` does the same (D19). But a count from
  `issueDependenciesSummary` cannot show a blocker that the token cannot read.
  `tick` reads each blocker node (§5.2).
- `tick` does not use the `is:blocked` qualifier. The search index can lag
  behind a change, and the qualifier does not work on every endpoint: on
  6 Dec 2026, `gh issue list --search 'is:blocked'` returned this repository's
  22 blocked open issues, but the REST `search/issues` endpoint returned none
  for the same qualifier. `tick` reads `blockedBy` live through GraphQL before
  it dispatches or launches an issue (§5.2).
- GitHub does not close a parent issue when its sub-issues close. `tick` closes
  a complete Goal (§5.5).

GitHub also gives each issue a Status: Backlog, Todo, In progress, In review,
Done, Not planned, or Duplicate. The feature is in public preview. Users,
agents, and API clients can set the Status, also when they create an issue, and
GitHub changes it on some events, for example an assignment or a linked PR.
`pr-pipeline` does not read or write Status. The labels in §2.1 are the only
workflow state: a copy in Status would drift from them. An approved issue, or
an issue that a PR is implementing, can show any Status, for example Backlog.

### 2.4 How a view shows plan state

This section is the rule for any view that shows a Goal or the state of an
issue in a Goal, such as the Mission Control Goals view (§7, 3A).

**Sources.** The view reads everything live from GitHub: labels, sub-issue
links, each issue's state and `stateReason`, each issue's open closing PRs with
their labels, who added each `ai:available` label, and the `blockedBy` verdict
from the shared check (§5.2). It keeps no copy, and it does not use GitHub's
Status (§2.3).

**Scope.** The view shows the pipeline's items only: the Goals that the
operator opened, and the operator's issues and PRs that carry an `ai:` label.
`tick` ignores everything else (D6, tick README, "Admission gate: issue
authors"). A Goal's sub-issue that has no `ai:` label, or that someone else
opened, is outside the pipeline. It still keeps its Goal open, so the Goal's
detail lists it in one line (issue row 16). A dropped issue, closed as not
planned or as a duplicate, does not appear (D19).

**Read-only.** A view never writes a label, an edge, or an issue state. It
links each item to GitHub. The operator makes every change on GitHub or in an
interactive session (§6).

**Complete reads.** A view decides from a read that accounts for every item it
shows. For a Goal, that is every sub-issue, open and closed, with its
`stateReason`. For each issue it shows, that is every `blockedBy` edge, with the
blocker's state and `stateReason`. The view identifies every item by its
repository and number, never by its number alone: a blocker, a sub-issue, or a
closing PR in another repository can have the same number as a shown item. An
item from another repository appears with its repository, number, title, and
state, and links to its own repository. When a read fails, or returns fewer items
than GitHub counts, the view says so. The affected Goal's progress and
attention are unavailable, and an issue with an incomplete edge read shows its
edges as unavailable. It never shows a guess.

**What counts as a Goal.** An open issue is a Goal when it carries `ai:goal` or
has one or more sub-issues (D6). A Goal that carries `ai:proposed` is a
proposal, and the view marks it so. Every other open issue that is not a Goal's
sub-issue is a standalone issue. The view lists it in its own section by the
same issue rules, when it is in scope. A Goal is shown as a Goal wherever it appears: a Goal that
is another Goal's sub-issue shows its Goal attention in the parent, not an
issue state.

Each open PR is one item, with its
[Mission Control §4.2](mission-control-components.md#42-stage-github-labels) stage. A PR that closes a Goal appears on the Goal's
row and in its detail. A PR with an `ai:` label that closes no shown issue or
Goal appears in the standalone section. A PR that closes several shown issues
counts once wherever the view counts PRs: at its pipeline station, in its Goal's
counts, and in Needs you when its stage's class is "your turn". Each issue that
it closes still counts toward its Goal's progress.

**A Goal's attention** says whether the Goal itself needs the operator. The
first matching row decides:

| # | Goal | Attention |
|---|---|---|
| 1 | The read is incomplete | Unavailable |
| 2 | `ai:needs-human-decision` on the Goal | Needs you. `tick` leaves the Goal alone (§5.5). |
| 3 | `ai:available` or a PR stage label on the Goal | With `ai:available` and `ai:implementing`, and no PR stage label: None, because an implementer holds the Goal and Mission Control shows its stage. A `tick` before Phase 1 can start a Goal that has no `ai:goal`. Otherwise: Needs you: check labels. `tick` never starts a Goal (§2.1, rule 3), and a Goal cannot carry a PR stage. |
| 4 | No sub-issues | None. The Goal stays open (§5.5). |
| 5 | Every sub-issue closed | Complete. `tick` closes it (§5.5). A dropped sub-issue counts as completed (D19). |
| 6 | Any other Goal | None. Its open sub-issues show their own states. |

A dropped sub-issue counts as completed for the Goal's close and for the issues
that it blocks (D19). The view does not show it, and the Goal's progress does
not count it.

**An issue's state** comes from the issue's own labels, its state, the labels of
its open closing PRs, and the §5.2 verdict. The first matching row decides. The
order follows the precedence in §2.1. "An approval label" is `ai:planned` or
`ai:available`. Rows 3 to 15 apply to the operator's issues; any other open
issue matches row 16.

| # | Issue | State |
|---|---|---|
| 1 | Closed as `COMPLETED` | Done |
| 2 | Closed for another reason: dropped | Not shown. It counts as completed for its Goal's close and for the issues it blocks, and it does not count toward progress (D19). |
| 3 | `ai:needs-human-decision` | Needs you: needs decision |
| 4 | A PR stage label, from `ai:implemented` to `ai:max-iterations` | Needs you: check labels. An issue cannot carry a PR stage, and `tick` does not dispatch it ([component inventory §4.2](mission-control-components.md#42-stage-github-labels), row 4). |
| 5 | No `ai:` label, and one or more open closing PRs | Count every open closing PR, with or without labels. Two or more: Needs you, with each PR. Exactly one with an `ai:` label: the PR's stage, by the Mission Control stage rules ([component inventory §4.2](mission-control-components.md#42-stage-github-labels)). The PR is Needs you when its stage's class is "your turn", and In pipeline otherwise. An unknown `ai:` label beside a stage label does not change the stage (§2.1, rule 5). Exactly one with no `ai:` label: the PR is outside the pipeline, and row 16 decides. |
| 6 | `ai:implementing` | In pipeline |
| 7 | `ai:goal`, `ai:proposed`, or `ai:planned`, together with `ai:available`; or `ai:available` that someone other than the operator added | Needs you: check labels. A label change stopped halfway, or the view names who added the label. `tick` does not start the issue (§2.1, §5.4). |
| 8 | Any other `ai:` label, and one or more open closing PRs | Needs you: check labels. A PR already closes the issue, and the view shows each such PR with its stage. With an approval label, a start would duplicate the work, so `tick` skips the issue (§5.4). With `ai:proposed`, the draft would hide the PR. |
| 9 | `ai:proposed` | Proposal |
| 10 | An approval label, and the verdict is `unknown` | Readiness unknown. The view shows the labels and says that the read failed. It does not count the issue as ready, blocked, or queued. |
| 11 | An approval label, and the verdict is `waiting` | Blocked. An `ai:available` issue starts when its blockers complete (§5.2). |
| 12 | An approval label, and the verdict is `unresolvable` | Needs you: not sure (D4). The view names each blocker that it cannot read. |
| 13 | `ai:planned`, and the verdict is `ready` | Needs you: ready to start |
| 14 | `ai:available`, and the verdict is `ready` | In pipeline: queued |
| 15 | Any other `ai:` label | Needs you, with the exact labels |
| 16 | No `ai:` label, or another author | Outside the pipeline. The view lists it only in its Goal's detail, in one line, because it keeps the Goal open. A standalone issue outside the pipeline does not appear. |

A closed blocker counts as done, whatever its reason (D19). While a blocker is
open, the verdict is `waiting`. A blocker that cannot be read gives
`unresolvable` first (§5.2).

**Board columns.** The Goals board groups the issues by state, in this order:
Proposals, Blocked, In pipeline, Needs you, and Done. Proposals
stay in their own column and their own Goal section, so that a draft never
hides an issue that is ready to merge or ready to start. Needs you collects the
issue rows that say so and the Goal attention rows 2 and 3. An issue at Readiness unknown appears in the Blocked column,
marked Unknown, because `tick` also skips it (§5.2). The column counts it
separately, never as blocked. The view can sort Goals and issues by an
existing `priority:*` label. The label means nothing else.

**Goal sections.** The board lists each Goal in one section. The first
matching rule decides:

1. The read is incomplete: Proposals if the Goal carries `ai:proposed`,
   otherwise Active. The Goal shows Unavailable instead of its progress.
2. Active: the Goal's attention is Needs you, or one of its sub-issues is
   Blocked, In pipeline, or Needs you.
3. Proposals: the Goal carries `ai:proposed`, or one of its sub-issues is a
   Proposal.
4. Complete: the Goal's attention is Complete.
5. Not started: any other Goal.

A Goal that carries `ai:proposed` shows a Proposal marker in every section.

**Mission Control's own stage rules.** The Mission Control
[component inventory](mission-control-components.md#42-stage-github-labels) (§4.2, rows 4, 5, and 13) classifies `ai:goal`,
`ai:proposed`, and `ai:planned` as planning labels, and a Goal by its
sub-issues. It leaves their items to the Goals view, not to Your turn, and
shows a planning label with `ai:available`, or on a PR, as needing the
operator. Phase 0 drops its `ai:blocked` rows (§4).

## 3. Decisions

| # | Decision | Reason |
|---|---|---|
| D1 | Remove `ai:blocked` as a clean cut. `ai:needs-human-decision` is the only hold. | `ai:blocked` meant "waiting on a dependency or decision". `blockedBy` edges and `ai:planned` now carry the first meaning, and `ai:needs-human-decision` carries the second. One installation exists, and no open item carries `ai:blocked` (§4). |
| D2 | GitHub's native `blockedBy` edges decide readiness. No pipeline label records whether an issue is blocked. | A copy of GitHub's state can drift from GitHub |
| D3 | `ai:planned` records an approved issue that has not started. Only the operator sets it, and only the operator moves it to `ai:available`. | An unattended loop must never start work that the operator did not expect. The name says what the issue is, not what it waits for. |
| D4 | The pipeline separates two situations: **ready** (every blocker is closed, D19) and **not sure** (a blocker cannot be read) | A ready issue needs only a yes. A not-sure issue needs the evidence and the choice to re-plan. |
| D5 | Each label change adds the new label first and then removes the old label, in two `gh` commands. `ai:goal`, `ai:proposed`, `ai:planned`, and the hold win over `ai:available`. | With add-first and this precedence, a change that stops halfway leaves an extra label that never starts work. One `gh` command with both flags sends the add and the remove at the same time (`gh` 2.101.0), so it cannot keep the order. |
| D6 | A Goal is an open issue by the trusted author that carries `ai:goal` or has one or more sub-issues. `tick` never dispatches a Goal. | Sub-issue links already show the structure, so a Goal stays out of dispatch with or without the label. The label marks a Goal with no sub-issues yet. |
| D7 | `tick` closes a Goal when every sub-issue is closed (D19) | GitHub has no built-in auto-close for a parent issue, and a close starts no work |
| D9 | No pipeline component keeps planning state. GitHub holds all of it: labels, sub-issue links, and `blockedBy` edges. | The pipeline already uses labels as its source of truth. A second state store would need its own recovery rules. |
| D14 | A Goal can include existing open issues as sub-issues. An included issue keeps its body, its history, and its labels. | Most work already exists as issues. Copying it into new issues would lose the history and the links. |
| D17 | `ai:proposed` is a stateless intake label. An agent that drafts a Goal or an issue for the operator adds it. Only the operator removes it, by approving or rejecting the draft. No label records a review. | A draft must stay out of dispatch and out of the operator's urgent list until the operator checks it. The review itself happens in the operator's session and leaves comments, not state. |
| D18 | `tick` starts work only on a pickup label that the operator's login added: `ai:available` on an issue, and the reviewer and fixer pickup labels on a PR (§5.4). It compares the label's actor with the operator login that already decides which issue authors `tick` trusts. There is no new setting. | Anyone with triage access, and any bot with a write token, can change labels. Without the check, they could start the operator's engines on the operator's own issues and PRs. `tick` writes its own labels under the operator's login, so they pass. |
| D19 | A dropped issue, closed as `NOT_PLANNED` or `DUPLICATE`, counts as completed: for its Goal's close and as a blocker. The views do not show it. | The owner decided this on 6 Dec 2026. Dropping an issue is already the operator's decision, so `tick` does not ask again. |

**Withdrawn on 6 Dec 2026** with the plan skill (§6): D8 (priority dispatch
order), D10 (the plan writes each definition of done), D11 (the spec reviewer's
route), D12 (`backlog` without a priority label), D13 (`ai:owner-task`), D15
(publication as a reviewed proposal), and D16 (the Goal review stages
`ai:plan-changes` and `ai:plan-reviewed`, and the review manifest). The rename
in the former D1 is also withdrawn.

## 4. Phase 0: remove `ai:blocked`

**Changes**

- `pipeline.py`: delete `LABEL_BLOCKED`. `HOLD_LABELS` becomes
  `frozenset({LABEL_NEEDS_HUMAN})`, and `ai:blocked` leaves `WORKFLOW_LABELS`.
- Update the hold call sites, the log events, `status.sh`, the prompts, the
  setup skill, and the tests that name `ai:blocked`.
- Update the operator docs that name `ai:blocked`: the tick README (including
  its target-completion rule), `SKILL.md`, `DEBUG.md`, the PR guidelines
  (workflow labels, the human emergency stop, and the transitions), the
  architecture document and its state-machine image, the top-level README, and
  the library README (its `held` count). A human holds an item with
  `ai:needs-human-decision`.
- The Mission Control documents drop `ai:blocked`: the hold definition, the
  label vocabulary, the Your turn sources (C4), the stage row in
  [§4.2](mission-control-components.md#42-stage-github-labels), the Blocked end in C7 and in the cut list's "four ends", the
  Blocked station in the [design's pipeline map](mission-control-design.md),
  and the Blocked station in the
  [static monitor sample](mission-control-mockup.html).

**Rollout on a repository**

1. List the open issues and PRs that carry `ai:blocked`. Do this first: after
   the upgrade, `ai:blocked` is an unknown label and holds nothing. To release
   an item, remove `ai:blocked`. To keep it held, add `ai:needs-human-decision`,
   then remove `ai:blocked` (two commands, D5). If this stops halfway, the item
   keeps a hold, or it has none and the next tick can start one engine run on
   it. A held PR with a newer operator or approved-reviewer input resumes:
   `tick` reads the input as the answer and starts a fixer (tick README,
   "Comment trust and incomplete history").
2. Stop the loop.
3. Upgrade the plugin.
4. Delete the label: `gh label delete ai:blocked`. Do this only after step 1:
   the deletion removes the label from every item at once.
5. Start the loop.

On this repository, step 1 has no work: on 6 Dec 2026 no open issue or PR
carried `ai:blocked`.

**Verification.** The existing hold tests pass with `ai:needs-human-decision`
as the only hold. A new test shows that an item that carries only `ai:blocked`
is parked as an unknown label and is not held.

## 5. Phase 1: dependency-aware `tick`

This phase also applies to issues that an operator links by hand. The only new
label or state write that `tick` makes is the Goal close (§5.5).

### 5.1 Order within one tick

DISPATCH gains one step before implementer dispatch. HARVEST is unchanged.

1. Close complete Goals (§5.5).
2. Dispatch the `ai:available` issues whose verdict is `ready` (§5.4).

### 5.2 Dependency check

One shared function decides readiness, and one shared pickup rule decides
eligibility (§5.4). Dispatch, the launch check, and cadence all use both. If
cadence counted work that dispatch refuses, the loop would short-poll forever. The Goals view uses the same function for the verdicts that
it shows (§2.4).

**Query.** The dispatch query reads the open `ai:available` issues by the
trusted author, every page. Today it stops at 200 issues. With 200 newer issues
that wait for blockers, a ready older issue would never be read, and the full
page would keep the loop warm forever. Dispatch and cadence read the same
pages. A read that fails part way counts as `unknown` for cadence. The query
does not use the `is:blocked` qualifier (§2.3).

**Live read.** For each candidate, `tick` reads the issue's `blockedBy` list
through GraphQL, not through search. It reads every page, with each blocker's
state and `stateReason`. The same request returns the issue's own state, its
labels, who added its `ai:available` label (D18), its sub-issue count, and its
open closing PRs, which dispatch and the launch check
also use (§5.4). The first matching row decides the verdict:

| Live read | Verdict | `ai:available` issue |
|---|---|---|
| The request failed: network error, timeout, 5xx, rate limit, or malformed response | `unknown` | Skip. The loop stays warm and never proves quiescence. |
| The read succeeded, but it cannot account for a blocker: a null node, `FORBIDDEN` or `NOT_FOUND` on a blocker, or fewer nodes than `totalCount` after the last page | `unresolvable` | Skip |
| A blocker is open | `waiting` | Skip |
| No blocker, or every blocker closed, whatever its reason (D19) | `ready` | Dispatch |

`tick` writes nothing for any verdict. A skipped issue keeps its labels. The
Goals view shows it as Blocked, Not sure, or Readiness unknown (§2.4). For a
blocker that it cannot read, the operator fixes the access or removes the edge
on GitHub.

Before the implementation codes this classifier, it records GitHub's real
response for a blocker that the token cannot read.

### 5.3 Readiness report (deferred)

The readiness report and its notifications (#156) are deferred. `tick` does not
read `ai:planned` issues. The Goals view shows the same verdicts for them:
Ready to start, Blocked, and Not sure (§2.4).

### 5.4 Dispatch order and launch check

Dispatch keeps today's order and today's `max_in_flight` cap. It does not read
`priority:*` labels. It skips:

- a Goal, and an issue that carries a planning label (§2.1, rule 3);
- an item with a stage label that its type cannot carry (§2.1, rule 3), for
  example an issue with `ai:available` and `ai:ready-for-human`, or a PR with
  `ai:revised` and `ai:available`. The shared pickup rule admitted both
  before #154, which added this exclusion;
- an item whose pickup label someone other than the operator added (D18,
  below);
- an issue that an open PR already closes (§2.4, issue row 8);
- an issue whose verdict is not `ready` (§5.2).

These exclusions are part of the shared pickup rule, so reviewer and fixer
admission skip a PR that carries a planning label or an issue stage label, or
whose pickup label someone else added.

**Who added the label (D18).** The pickup label is `ai:available` on an issue,
`ai:implemented` or `ai:revised` on a PR for a reviewer, and
`ai:changes-requested` for a fixer. `tick` reads the item's label events
(GraphQL `timelineItems` with `LABELED_EVENT`): for an issue in the live read
(§5.2), and for a PR at admission. The newest event that added the current
pickup label decides. Its actor must be the operator login that the issue-author
gate uses (tick README, "Admission gate: issue authors"). `tick` writes its own
labels under that login, so its stage changes pass. Another login, a bot, a
deleted account, or an event that the read does not find makes `tick` skip the
item. It writes no label and logs the refusal, and the views show the item as
Needs you: check labels, with the actor. The check covers the label that starts
work. It does not check who removed a hold.

**Launch check.** Today `tick` checks the labels before it reads the issue body
and prepares the worktree. The operator can change them during that setup. So,
after the worktree is ready and before the engine starts, `tick` repeats the
live read for that issue. It starts the engine only when the issue is still a
dispatch candidate: it is open; it carries `ai:available`, added by the
operator, and no hold, in-flight label, planning label, or PR stage label; it is
not a Goal; no open PR closes it; and the verdict is `ready`. Otherwise, or when the read fails, `tick` refuses the launch. It
removes the prepared worktree and its lease marker, writes no label, and logs
the refusal. A refusal is not a launch failure: it does not use either route's
launch-failure path, so it never escalates. (Today a Codex launch failure
escalates to `ai:needs-human-decision`.) The next tick decides again.

Reviewer and fixer launches get the same final check, because today their
worktree setup also runs between admission and the engine start. Just before
the engine starts, `tick` re-reads the PR's state and labels. It starts the
engine only when the PR is open and still passes the shared pickup rule for
that stage. A refusal writes no label and records no receipt, so a fixer's
approved input stays usable for a later start.

A blocker or a hold added after the engine starts does not stop the engine.
`ai:needs-human-decision` stops `tick` from advancing the item, and the engine
runs until it exits or reaches its deadline
([component inventory §4.4](mission-control-components.md#44-flags), "Held,
engine still running").

### 5.5 Goal auto-close

Each full-queue tick reads the open Goals by the trusted author (D6), with
their sub-issues, in a bounded read:

| Sub-issues | Action |
|---|---|
| None | Leave the Goal open |
| One or more are open | Leave the Goal open |
| All closed, for any reason (D19) | Close the Goal as completed, with a comment that lists the sub-issues |

`tick` leaves a Goal with `ai:needs-human-decision` alone. A failed or
incomplete read changes nothing. Goal close is not cadence work: a failed close
is tried again on the next tick.

A Goal that expects more work than it lists keeps an open placeholder
sub-issue, such as "Plan the …", until that work is drafted.

### 5.6 Scope, cadence, and restart

**Scope**

- `tick` may read any blocker, parent, or sibling.
- Dispatch covers only items that the run may launch: every candidate in a full
  queue, the listed issues for `--only`, and the target issue for a positional
  target. Goal close runs only in a full-queue tick.
- With `--only '#A'`, `tick` refuses `#A` while its blocker `#B` is open. It does
  not launch `#B` instead.
- HARVEST, reconciliation, and admission keep their current scope.

**Cadence.** An item is work only when dispatch would start it: cadence
applies every exclusion in §5.4, not only the verdict. So an issue that waits
for a blocker or for the operator is not work, and neither is a Goal, an issue
that an open PR closes, an item with a stage label that its type cannot carry,
or an item whose pickup label someone else added. A `ready` `ai:available` issue that passes §5.4 is work. An `unknown`
verdict keeps the loop warm.

| The blocker is... | Loop behavior |
|---|---|
| Running an engine | The in-flight poll keeps the loop warm |
| Waiting for a human merge at `ai:ready-for-human`, or for manual work | The quiescent heartbeats apply: one every 1800 seconds, three times by default. If the blocker closes in that window, the next heartbeat dispatches a waiting `ai:available` dependent. An `ai:planned` dependent waits for the operator. |
| Closed while the loop is stopped | The next tick decides. Run `tick --loop` again after the merge. |

After the operator confirms a start, the next tick dispatches the issue. A
positional target that waits keeps polling, as every non-terminal target does
today. An `--only` list exits through its quiet streak, and the stop reason
names the waiting issues.

### 5.7 Phase 1 changes and verification

**Changes**

- `pipeline.py`: add `LABEL_GOAL`, `LABEL_PROPOSED`, and `LABEL_PLANNED` to the
  vocabulary, and the dependency verdict, the precedence rules, the type check
  for stage labels, and the label-actor check (D18) to the shared pickup rule.
- `tick.py`: the shared live reader with label events, the label-event read
  at PR admission, the paginated dispatch query, Goal close, the launch check,
  and the final reviewer and fixer check.
- The setup skill: provision the three planning labels.
- `status.sh`: show the planning labels as planning labels, not as parked
  items.
- Docs: the tick README (cadence, target, and `--only`), the PR guidelines (the
  label rules in §2.1), internals, and architecture.

**Verification.** The implementation issues list the individual cases. These
are the acceptance obligations:

- Unit tests: every verdict row, and the precedence rules, including an
  `ai:proposed`, `ai:planned`, or `ai:goal` issue that also carries
  `ai:available`, a Goal without `ai:goal` at `ai:available`, an issue that an
  open PR closes, a PR with a planning label at `ai:revised`, an issue with
  `ai:available` and `ai:ready-for-human`, and a PR with `ai:revised` and
  `ai:available`, an issue whose `ai:available` another login or a bot added,
  a PR whose `ai:revised` another login added, and a label event that the read
  does not find. None is dispatched. A blocker closed as `NOT_PLANNED` gives
  `ready`, and a Goal with a dropped sub-issue closes. Cadence and dispatch
  agree on the same input.
- Subprocess tests that run the real `tick.sh` with `gh` shims: no label write
  for any verdict, each Goal-close row, a Goal without `ai:goal` that has
  sub-issues, the launch check against a reopened blocker and against a hold or
  `ai:planned` added during setup (no engine and no label write, on the Claude
  and the Codex route), the launch check against an issue closed during setup,
  a reviewer and a fixer launch against `ai:planned` added during setup (no
  engine, no label write, and the approved input still unused), a ready issue
  after 200 waiting issues, queues in which every issue waits, or holds only a
  Goal or only an issue that an open PR closes (the loop reaches its quiescent
  stop), each run mode, and a restart after a quiescent stop.
- End to end on real GitHub: `A` is blocked by `B`, `B` has `ai:available`, and
  `A` has `ai:planned`. `tick` starts `B` and not `A`. After `B`'s PR merges,
  `tick` still does not start `A`. After the operator moves `A` to
  `ai:available`, the next tick starts `A`. After `A`'s PR merges, `tick` closes
  the Goal. A second run gives `A` `ai:available` while `B` is open: `tick`
  skips `A` until `B` closes. A third run adds `ai:available` to `A` from a
  second account: `tick` does not start `A`.
- On this repository's trial board (§8): the first Phase 1 tick dispatches only
  `ai:available` issues whose verdict is `ready`, and starts no `ai:proposed`
  or `ai:planned` issue.

## 6. Planning in interactive sessions

The interactive `/pr-pipeline:plan` skill of the earlier revision is cut: its
publication procedure, its review stages and manifest, its confirmation
records, and its decision review. Planning happens in the operator's
interactive sessions, for example with Orca workers and an independent Codex
review. GitHub holds the result, and the labels in §2.1 hold the decisions.

### 6.1 The planning funnel

1. **Draft.** An agent in the operator's session drafts the Goal and its issues
   on GitHub, under the operator's login, because `tick` trusts only issues by
   that author:
   - a Goal issue with the goal's purpose and its sub-issue links. `ai:goal` is
     optional (D6);
   - bounded sub-issues that follow the
     [issue-creation guideline](pr-guidelines.md#issue-creation), each with its
     `## Done when` section;
   - `blockedBy` edges only for a real interface, schema, or sequencing
     dependency. A blocker that is not an issue becomes one, for example "Merge
     PR #N";
   - existing open issues as sub-issues, when they already describe a member's
     work (D14).

   The agent adds `ai:proposed` to each new draft, the Goal included. It does
   not add `ai:proposed` to an issue that already carries another `ai:` label.
2. **Review.** An independent reviewer, such as a Codex worker that did not
   write the plan, checks the drafts and posts its findings as comments. The
   agent fixes the issues and the edges on GitHub. No label records the review.
3. **Approve.** The operator checks each draft. An approved issue gets
   `ai:planned`, and then loses `ai:proposed` (D5). A rejected or deferred draft
   loses `ai:proposed`, or the operator closes it as not planned. On an
   approved Goal, the operator removes `ai:proposed`.
4. **Start.** The operator moves each issue from `ai:planned` to `ai:available`
   when it should start. The Goals view lists the candidates as Ready to start.
   An issue with no open blocker can go straight to `ai:available`.
5. **Run.** `tick` dispatches each `ai:available` issue after the dependency
   check (§5.2), and closes the Goal when all of its sub-issues complete (§5.5).

### 6.2 Rules for agents

An agent that acts for the operator in a session:

- adds `ai:proposed` only to its own new drafts and to unlabeled issues that
  no open PR closes;
- never adds `ai:planned` or `ai:available`, and never removes `ai:proposed` or
  `ai:needs-human-decision`. These are the operator's decisions;
- never changes a label on an item under pipeline custody
  ([PR guidelines](pr-guidelines.md#pipeline-label-authority));
- before the operator starts an issue, checks that no open PR already closes it.
  The Goals view also shows this case (§2.4, issue row 8).

### 6.3 The cut Phase 2 issues

The cut removes the planned work of Goal #165 (#159 to #162, #173) and of Goal
#169 (#167, #168), and #177 under Goal #147. The owner decides whether to close
them. #158, which carries the definition-of-done declaration in each issue's
`## Done when`, does not depend on the plan skill and can proceed on its own.

### 6.4 Lifecycle example

The operator plans Goal `G` with the sub-issues `A`, `B`, and `C`.

| Event | Result |
|---|---|
| An agent drafts `G`, `A`, `B`, and `C`, with "`A` is blocked by `B`" | `G`, `A`, `B`, and `C` have `ai:proposed`. The Goals view shows them as Proposals. `tick` starts nothing. |
| A Codex worker reviews the drafts and finds a missing edge | The agent adds the edge and answers the comment. No label changes. |
| The operator approves `A` and `B`, and defers `C` | `A` and `B` have `ai:planned`. `C` has no `ai:` label: it is outside the pipeline, and `G`'s detail lists it in one line. The operator removes `ai:proposed` from `G`. |
| The operator starts `B` | `B` gets `ai:available`. The next tick starts it. `A` shows as Blocked. |
| `B`'s PR reaches `ai:ready-for-human` | The Goals view shows `B`'s PR as Needs you. `A` waits, and the loop sends heartbeats (§5.6). |
| The operator merges `B`'s PR, and `B` closes as `COMPLETED` | `A` shows as Needs you: ready to start. Nothing starts. |
| The operator moves `A` to `ai:available` | The next tick starts `A` |
| The operator drops `B` instead, closed as not planned | `B` counts as completed and no longer shows (D19). `A` shows as Needs you: ready to start. |
| `A` completes, and the operator completes or drops `C` | `tick` closes `G` |

## 7. Phase 3 (deferred)

3A no longer waits for Phase 3. 3B needs its own design.

- **3A. Goals view in Mission Control.** GitHub's saved views show a Goal's
  progress, but no field in them shows whether an issue is blocked. The
  pipeline also cannot read or create a saved view. So the read-only visualizer
  becomes the Goals view of Mission Control, not a separate tool. It applies
  §2.4 in three views: a Goals board, a plan map of the `blockedBy` edges, and
  the pipeline map with a Goal filter. It writes nothing.
  [mission-control-goals-mockup.html](mission-control-goals-mockup.html) is a
  visual sample with a snapshot of this repository. Its markup is not the
  implementation reference. Goal #147 holds the work:
  - #175 adds the Goals view to the
    [Mission Control design](mission-control-design.md). The stage rules
    already follow §2.4 (component inventory §4.2, rows 4, 5, and 13).
  - #176 builds it, after #120, #155, and #157.
- **3B. Unattended planning.** An engine that drafts, reviews, or promotes plans
  without the operator. The contracts that the earlier revision built for it
  were cut with the plan skill, so 3B starts from a new design.

## 8. Trial on this repository

On 2026-11-29, this repository's open issues were grouped by hand into Goals,
using the labels and links of the earlier revision. `tick` does not support
them yet.

| Goal | Priority | Sub-issues | Blocked-by links |
|---|---|---|---|
| #146 Faster CI feedback | P0 | #143, #144 | None |
| #147 Mission Control monitor | P1 | #116, #119, #120, #121 | #120 by #116 and #121 |
| #148 Independence release gate | P2 | #18, #19, #34, #77, #124 | #19 by #34. #18 and #124 by #19. |
| #149 Safe beyond one operator and one repository | `backlog` | #21, #31, #35, #36, #41 | #36 by #35. #31 by #21. |
| #150 Reconciliation refactor | `backlog` | #28, #38, #145 | #145 by #28 and #38 |

On 6 Dec 2026, #146, #150, and #39 were closed, and no open issue or PR
carried `ai:blocked`. Goals #163, #164, #165, and #169 held the proposal of
this design, at `ai:proposed`. Under this revision, `backlog` and the
`priority:*` labels on the trial issues are user labels, and they can stay.

**How the current `tick` treats the trial**

- Before #154, `ai:planned`, `ai:proposed`, and `ai:goal` were unknown `ai:`
  labels. No dispatch query selects an item that carries only unknown `ai:`
  labels, so these issues stayed parked. From #154 on, they are vocabulary
  labels: the shared pickup rule refuses an item that carries one, and status
  lists it under **PLANNING ITEMS**.
- `tick` dispatches only `ai:available` issues.
- `tick` ignores `backlog`, the `priority:*` labels, sub-issues, and `blockedBy`
  links, and it closes no Goal.

**Until Phase 1 ships**, the operator follows the trial on GitHub: the Goal
pages, the Blocked badge, and the search
`gh issue list --search 'is:open label:ai:planned -is:blocked'`, which lists the
planned issues with no open blocker. On 6 Dec 2026 it listed #19, #77, #116,
and #119. To confirm a start, the operator adds `ai:available` and then removes
`ai:planned`. Today's `tick` does not check blockers, so the operator confirms
only an issue that this search lists.
