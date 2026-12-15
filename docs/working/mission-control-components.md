# Mission Control: component inventory

This document owns the components, their sources and the pipeline status
vocabulary. The [design document](mission-control-design.md) owns the layout
and visual language. [Planning design §2.4][plan-state] owns plan state.

Issue #120 builds the monitor, including the planning inputs for
[§4.2](#42-stage-github-labels), rows 4, 5 and 13. Issue #176 adds the
[Goals components](#3d-goals-view) and extends that collector after #120,
#155 and #157 ([planning design §7, 3A](planning-and-dependency-design.md#7-phase-3-deferred)).

The data gaps in section 6 map to these issues:

| Gap | Issue |
|---|---|
| 1 and 8 ([status snapshots](../../skills/status/SNAPSHOT.md) and [event reader health](../../skills/status/EVENTS.md#reader-health-version-1)) | #116 |
| 2 (reviewer heartbeat), shipped | #115 (closed by #132) |
| 5 (loop process observation), shipped | #117 (#131) |
| 6 (round count) and 14 (finding counts), shipped | #118 (#133) |
| 7 (outcomes missing from events) | #119 |
| 13 (no resolved configuration) | #123 |

The other gaps have no issue. Gaps 3, 4, 9 and 11 are by design: the heartbeat
stores only an mtime, no engine narrative is kept, history is bounded, and engines
on other machines are not visible. Gaps 10 and 12 are read from GitHub by the
monitor itself. #116 and the Goals design (#175) are prerequisites for #120.
#115, #117, #118 and #123 have shipped. A consumer still treats their fields
as optional observations: a marker written before #115 can lack `stall_seconds` (the shared helper then applies the shipped default thresholds),
and an older retained event can lack the #118 counts. Other signal issues remain
unavailable until implemented. #123 has shipped; its export describes a standalone
invocation and does not prove an existing loop's applied settings.

The cut list in section 7 names the early design mockups (`Main`,
`InstrumentPanel`) where each removed element appeared. Those mockups are not in
the repository. The [monitor](mission-control-mockup.html) and
[Goals](mission-control-goals-mockup.html) mockups are visual samples only.
Use the component contracts here for semantics and accessibility.

## Purpose and scope

This document lists what a Mission Control user needs to see and do, the
components that serve those needs, the states of each component, and the
source of each piece of data. The design document owns the visual design language.
This document does not describe colors, fonts, or materials.

- Mission Control is a read-only monitor. It makes no writes and uses no model
  tokens. It reads GitHub, local files, and existing read-only commands. The
  operator acts on GitHub or in an interactive session
  ([planning design §2.4][plan-state]).
- The Phase 2 actions of earlier drafts are withdrawn (sections 3c and 5).
  Loop stopping is not planned; neither #117 nor #120 implements a stop control.

Current runtime facts were checked against commit `2e4587e`. The engine routes
and provider cooldowns were checked again against `7ee7649`, after #129 added
optional Codex implementation and fixing. #115, #117,
#118 and #123 have shipped. #116 defines the [dashboard snapshots](../../skills/status/SNAPSHOT.md)
and [reader health](../../skills/status/EVENTS.md#reader-health-version-1).
The event additions assigned to #119 remain proposals. Related contracts
include the loop record and classifier
([loop process evidence](../../skills/status/LOOP-STATUS.md)), the review
`rounds`, `max_iterations` and `finding_counts` fields
([event feed](../../skills/status/EVENTS.md#events-and-confirmation)), the
reviewer heartbeat and the 3600-second review deadline
([internals](pr-pipeline-internals.md), stage table), and
`tick config --json` ([configuration export schema](../../skills/status/CONFIG.md)). "GAP" marks missing data; section 6 lists each gap.

### Terms

| Term | Meaning |
|---|---|
| Tick | One run of `skills/tick/lib/tick.py`: HARVEST (collect finished engines), then DISPATCH (start new engines). |
| Loop | `tick --loop`: one process that runs ticks and waits between them. |
| Engine | A headless worker. The reviewer runs `codex exec`. The implementer and the fixer run `claude -p` by default; `impl_engine` and `fix_engine` can route either one to Codex (tick README, "Optional Codex write stages"). |
| Task | One unit of work as the user sees it: an issue, its closing PR, or a PR with no issue. |
| Marker | `.claude/worktrees/{issue,pr}-N/dispatch.json`. It records an engine that **this machine** launched. Markers are machine-local. |
| Heartbeat | `<worktree>/heartbeat`. The implement/fix stream wrapper and the reviewer's bounded JSONL reader update its mtime, at most once per 5 s, when the engine emits output. The mtime is the only content. |
| Pickup label | A stage candidate label; other admission checks still apply: `ai:available` (implement), `ai:implemented` or `ai:revised` (review), `ai:changes-requested` (fix). Source: `pipeline.STAGE_PICKUP_LABELS`. |
| In-flight label | `ai:implementing`, `ai:reviewing`, `ai:fixing`. It means "an engine or a person holds this item". Source: `pipeline.STAGE_IN_FLIGHT_LABELS`. |
| Hold | `ai:needs-human-decision` or `ai:blocked` (`pipeline.HOLD_LABELS`). A human hold outranks every other label. |
| Workflow custody | Who may move labels and advance the stage. A hold moves it to the human. |
| Process custody | Who owns the running process and its deadline. It never leaves the tick. |
| Tick evidence | What retained logs say about ticks. Process identity is a separate observation from the #117 classifier. |
| Event feed | `pr-pipeline events --json` emits [version 1 events](../../skills/status/EVENTS.md#json-lines-version-1) on stdout and [version 1 reader health](../../skills/status/EVENTS.md#reader-health-version-1) on stderr. |

The complete label vocabulary is the 11 `LABEL_*` constants in
`skills/tick/lib/pipeline.py` (`pipeline.WORKFLOW_LABELS`): `ai:available`,
`ai:implementing`, `ai:implemented`, `ai:revised`, `ai:reviewing`, `ai:fixing`,
`ai:changes-requested`, `ai:ready-for-human`, `ai:max-iterations`,
`ai:needs-human-decision`, `ai:blocked`. `labels.py vocabulary` prints this set
as JSON. Planning Phase 1 adds the planning labels `ai:goal`, `ai:proposed` and
`ai:planned` to the vocabulary
([planning design §5.7](planning-and-dependency-design.md#57-phase-1-changes-and-verification)). Until then,
the monitor matches them by name. They are not stage labels, so they never
count toward section 4.2, row 5, or toward Parked items (C12).

## 1. User questions, in priority order

| # | Question | Why this rank | Component that answers it |
|---|---|---|---|
| 1 | Is anything stuck or broken? | A stalled or overdue engine spends money. A dead loop leaves finished work unharvested. | Alarm strip (C3) |
| 2 | Can I trust what I see? | Every other answer is wrong if a source failed or the data is old. | Freshness stamp (S9), Source health (C15) |
| 3 | What needs me? | The pipeline stops and waits at decision, round-limit, ready, and blocked labels. | Your turn list (C4) |
| 4 | Is the pipeline running, and when does the next tick come? | Nothing advances between ticks. | Loop status (C2) |
| 5 | What is running on this machine, and is it producing output? | Shows spend in progress and early stall signs. | Running here (C6) |
| 6 | Where is each task, and what happened last? | The main tracking view. | Pipeline map (C7), Task list (C8), Task row (C9) |
| 7 | What is the full history of one task? | Diagnosis and trust in an outcome. | Task detail (C10), Task timeline (C10a) |
| 8 | Is any work at an in-flight label with no engine here? | These items can strand. No tick ever clears them. | Unattributed in-flight (C11) |
| 9 | What just happened across the pipeline? | Situational awareness without a terminal. | Event feed (C13) |
| 10 | Which provider cooldowns were recorded? | Shows observed provider constraints without predicting a queued item's eligibility. | Cooldown banner (C14) |
| 11 | What did a task cost and how long did it take? | Spend awareness. | Cost and duration readout (S10) |
| 12 | How far has each Goal progressed? What can start, what blocks it and what needs me? | Connects the plan to the tasks at each station. | Goals board (G1), Goal and item details (G2, G3), Plan map (G4), Goal filter (G5) |

## 2. Information architecture

The design document owns the page order
([Page layout](mission-control-design.md#page-layout)). This section maps each
component to a region of that layout. The three work views share one page.

| Design region | Components |
|---|---|
| Toolbar | Header and scope bar (C1), Loop status (C2), Freshness stamp (S9). In #176, links to Goals, Plan map and Pipeline mark the current view with `aria-current`. |
| Large title and summary | Summary counters (C5), written as one sentence |
| Alarm strip | Alarm strip (C3) above all three work views. |
| Work views | Pipeline map (C7) with Stage stations (S6) and Task tokens (S2). Selecting a station opens its Task list (C8). #176 adds the Goal filter (G5) and two alternative views, the Goals board (G1) and Plan map (G4). |
| Running on this machine, and Your turn | Running here (C6), including Unattributed in-flight items (C11) as "Custody unknown" rows; Your turn list (C4) |
| Recent events | Event feed (C13), Cooldown banner (C14) |
| Source health | Source health (C15), Parked items (C12) |
| On selection | Task detail (C10), Goal detail (G2) or item detail (G3) in a sheet over the current view |

"The machinery is broken" (an alarm) and "it is your turn" need different
responses, so the Alarm strip and the Your turn list stay separate regions.

### Server boundary (applies to every region)

- The server is Python 3.11+ standard library only (`http.server`, `json`,
  `subprocess`, `tomllib`).
- It listens on `127.0.0.1` only. It rejects a request whose `Host` header is
  not the loopback address and port (DNS rebinding defense). It rejects a
  request with a cross-site `Origin` or `Sec-Fetch-Site: cross-site`. It sends
  no CORS headers.
- The server serves `GET` only.
- The server runs from the target repository, in the same trust domain that
  launched the engines (sandbox off). Otherwise `kill -0` reads every live
  engine as dead (`skills/status/SKILL.md`, "Run").
- One shared collector polls the [local snapshots](../../skills/status/SNAPSHOT.md#run)
  every 5 s and reads cooldown and counter observations with explicit source
  health. Run one `events --json --follow` child. Drain domain events on stdout
  and `reader_health` records on stderr concurrently. Poll GitHub every 60 s or slower with rate-limit backoff.
- Bound one-shot commands, event-reader shutdown and restart backoff. An idle
  follower is not a failure. A failed GitHub request must not block local reads.
  Suppress identical replay, merge documented launch enrichment, and preserve
  incompatible event-ID reuse as a new collector generation with incomplete
  history, as specified in #120.
- Phase 1 never runs `events --mark` or `--cursor`, because those write a
  cursor file.

## 3. Component inventory

Source paths are relative to the target repository root. "Install" means
`${CLAUDE_PLUGIN_ROOT}`. Commands are the ones `skills/status/status.sh`
already runs.

### 3a. Shared parts

| ID | Name | Question it answers | Data source | States | Interactions | Phase | Accessibility |
|---|---|---|---|---|---|---|---|
| S1 | Status indicator | What condition is this item or source in? | Derived by the rules in section 4 | normal; waiting; your turn; warning; alarm; unknown; stale | Focus or hover shows the rule and source that produced the state | 1 | Always shows a text word. Shape and text carry meaning, not color alone. Unknown has its own word and shape. |
| S2 | Task token | Which item is this? | GitHub REST item `number` and `pull_request` key; marker directory prefix `issue-` or `pr-` | issue; PR; issue with PR; malformed (`?`, marker `pr_number` unreadable) | Activate opens Task detail; secondary link opens GitHub in a new tab | 1 | Accessible name "Issue 439: <title>" or "Pull request 468: <title>". A map token shows no title, to keep stations compact. Every list, alarm and detail heading shows the title (GitHub REST `title`) beside the ID. Use the directory prefix, not marker `pr_number`: `status.sh` prints implementer issue numbers as `PR#`. |
| S3 | Time-ago label | How long ago did this happen? | Event `ts`; heartbeat mtime; marker `start_time` (epoch, set at spawn); server read time | under 1 min; minutes; hours; days; unknown (no timestamp); clock skew (future time, show absolute) | Focus or hover shows absolute local time | 1 | Use `<time datetime>`. Update text at most every 30 s. Never announce updates. |
| S4 | Deadline meter | How long until the tick treats this engine as hung? | Marker `deadline` (epoch) and `start_time`. Defaults: implement, fix and review 3600 s (`*_timeout_seconds`) | within deadline; under 20 % left; overdue (shared classification `hung`); lease (`state: launching`, no PID); no marker (hidden) | None | 1 | Text such as "18 min left of 60". Meter has `role="meter"` and `aria-valuetext`. |
| S5 | Activity bar | Has the engine produced output recently? | Engine snapshot `progress_at` when `progress_source` is `heartbeat`, sampled every 5 s and held in memory only. All three stages. A marker without `stall_seconds` uses the shipped default thresholds. | output seen in interval; no output in interval; no data (before server start or sample gap); not applicable (shared progress source `none`: no heartbeat and no usable `start_time`); unreadable | None | 1 | Text equivalent such as "Output in 9 of the last 15 min; last 2 min ago". "No data" must differ from "no output". Binary per interval only; no counts exist (GAP 3). |
| S6 | Stage station | How many tasks are at this stage? | Label counts from the GitHub read, mapped by section 4.2 | empty; has tasks; has an alarm task (alarm border; every alarm token, including Attention, uses the alarm marker); crowded (more tasks than the token preview shows: "+N more"); selected; unavailable (GitHub read failed) | Activate, or activate "+N more", to open the Task list for this station. The token preview follows the design document ("Crowded stations"). | 1 | A button with a full name such as "Queued: 7 tasks, 2 shown" or "Reviewing: 2 tasks, 1 alarm". The selected station has `aria-pressed="true"`. |
| S7 | Label chip | Which exact label does GitHub show? | GitHub `labels[].name` starting with `ai:`; vocabulary from `labels.py vocabulary` | known workflow label; hold label; unknown `ai:` label; vocabulary unavailable | None | 1 | The visible text is the exact label name. |
| S8 | Engine badge | Which engine and model run this stage? | Marker `engine` (`claude`, `claude-ds`, `codex`) and `stage`; `launch` event `details.model` and `details.effort` | known; model unknown (`null`); no engine | None | 1 | Text only, for example "codex reviewer, gpt-5.5". |
| S9 | Freshness stamp | Is this data current? | Server-side time of the last successful read, per source | current; stale (older than 3 poll intervals); failed (with error class) | Activate opens Source health (C15) | 1 | Text such as "GitHub as of 14:31". Announce a change to stale or failed once, not on every poll. |
| S10 | Cost and duration readout | What did this task cost, and how long did engines run? | `result` events: `details.reported_cost` (`{amount, unit: "USD"}` or `null`), `duration_ms`, `input_tokens`, `cached_input_tokens`, `output_tokens` | subtotal of retained local observations; partial (missing values or unproved history coverage); unknown (no usable values) | None | 1 | Label the value "provider-reported estimate from retained local results". Never imply a complete task total or show `null` as zero. |

### 3b. Monitor components

| ID | Name | Question it answers | Data source | States | Interactions | Phase | Accessibility |
|---|---|---|---|---|---|---|---|
| C1 | Header and scope bar | Which repository and which machine am I looking at? | `skills/tick/resolve-target.sh` (the same resolver as `status.sh`); host name; S9 per source | normal; target resolution failed (resolver exits 2: whole-page error that names the cause); Python 3.11+ unavailable (warning: progress, tick logs, and vocabulary unavailable) | None | 1 | The page heading contains the repository. Permanent text: "Engines shown: this machine only". |
| C2 | Tick outcome and loop evidence | Did the last tick succeed, and what scheduling/process evidence exists? | [`pipeline.py dispatch-scope --log-dir PATH --json`](../../skills/status/SNAPSHOT.md#dispatch-scope-and-tick-evidence) supplies scope, `evidence_state`, timestamps, `tick_state`, `last_successful_tick_completion_at`, `coverage`, `cadence`, `action_counts` and source health. Use current GitHub items for waiting-work counts, `loop_process` for local identity and events for failures and stops. | see section 4.1 | Expand shows scope, source times and recorded action counts. `escalated` and `reverted` count decisions, not confirmed remote changes. | 1 | Announce outcome and activity changes separately in a polite live region. |
| C3 | Alarm strip | Is anything stuck or broken? | The alarm rules in section 4.6 | hidden (no alarm and every source current; the strip never shows "No alarms" text); "Cannot check: <source> unavailable"; list of alarms | Each alarm names its task ID and title, and opens its Task detail or Source health. The strip lists every alarm; it is never truncated. | 1 | `role="alert"` only for a newly added alarm. The heading carries the count. |
| C4 | Your turn list | What needs me? | Every item whose section 4.2 class is your turn, including unsupported, conflicting and parked items, grouped by stage; escalation reason from `terminal` event `details.reason` (can be `null`) | empty ("Nothing waiting for you", only when GitHub is current); unavailable; grouped list | Each item shows its ID and title. Open Task detail; open on GitHub. | 1 | Group headings name each reason in text. Ready-for-you and needs-decision are separate groups. |
| C5 | Summary counters | How much is in each bucket? | Counts from C3, C4, C6, and the issues at Queued (section 4.2, row 14) | number; unknown ("—" with the word "unknown"); stale | Activate moves focus to the section | 1 | Never show 0 for an unknown count. Accessible name such as "Alarms: unknown, GitHub unavailable". |
| C6 | Running here | What is running on this machine, and is it producing output? | [`tick.py engine-progress --wt-root PATH --json`](../../skills/status/SNAPSHOT.md#engine-progress) supplies `engines`, including per-marker classification, identity, progress, effective threshold and nested read health. Resolve PATH from the Git common directory. | see section 4.3; empty ("No engines on this machine"; the text must not say "nothing is running" because other machines are invisible) | Each row shows the task ID and title. Open Task detail; copy the worktree path (to read `stderr.log`) | 1 | A table with row headers. The progress state is text. |
| C7 | Pipeline map | Where is all the work? | Stage counts by section 4.2 | per S6; shows the review and fix loop (`ai:changes-requested` → `ai:fixing` → `ai:revised` → `ai:reviewing`) and four ends (Ready for you, Needs decision, Round limit, Blocked; planning Phase 0 removes Blocked) | A station opens its Task list below the map. Stations keep a fixed size, so the map and its arrows never move when a count changes. | 1 | The map is a list in DOM order. Loop arrows have a text description. |
| C8 | Task list | Where is each task, and what happened last? | Open GitHub items with an `ai:` label, with their `title`; issue-to-PR grouping from `pr_handoff` events (`issue_number`, `pr_number`) or the PR's `closingIssuesReferences` (GitHub GraphQL read); for each issue at `ai:available`, its open closing PRs from the issue's `closedByPullRequestsReferences`, which also returns unlabeled PRs and PRs from other repositories, and who added its `ai:available` label (the issue's `LABELED_EVENT` timeline items); newest event per task from `events --json` | normal; empty (no labeled open items); filtered empty; unavailable; stale | Default sort by S1 class: alarm, your turn, warning, unknown or stale, normal, waiting; within one class, by number. This order is not a queue position. Filter by station; a station's token preview uses the same order. Select opens Task detail. | 1 | Keyboard list or grid. The selected row has `aria-selected`. |
| C9 | Task row | One task at a glance | S2 with the item title, S1 (stage and condition), S8, S3 (last output), S4, and the newest event `message` (display text only; never parsed) | union of sections 4.2 to 4.4 | Select; open on GitHub | 1 | The row reads as one sentence to a screen reader. |
| C10 | Task detail | What is the full state of this task? | The item title (GitHub REST `title`); labels (S7); stage and condition (section 4); marker fields; the recorded failure counter `.claude/worktrees/<N>-attempts` (PR, shared by review and fix) or `.claude/worktrees/issue-<N>-attempts` (section 4.4, "Recorded failure counter"); review round count (GAP 6); cost (S10); worktree path | loading; normal; not in the current open-item snapshot (section 4.2); no retained events | Open issue or PR on GitHub; copy worktree path. | 1 | The panel heading shows the ID and the title. Focus moves to the heading on open. Escape closes the panel and returns focus to the row. |
| C10a | Task timeline | What happened, in order? | `events --json '#N'` and `events --json pr:M`. Kinds: `launch`, `result`, `pr_handoff`, `review_handoff`, `revision_handoff`, `retry`, `cooldown`, `stalled`, `terminal`, `attention`; after #119, `requeued` and `held_result_published` | normal; partial ("History starts at <oldest retained tick>; other machines' events are not included"); none | Expand an entry to show its structured `details` | 1 | Ordered list. Each entry has a time and a text. |
| C11 | Unattributed in-flight items | Is any work at an in-flight label with no engine on this machine? | GitHub items at `ai:implementing`, `ai:reviewing`, or `ai:fixing` with no matching local marker directory | none; list; unavailable | Show the custody runbook text (tick README, "Markerless in-flight items"); open on GitHub | 1 | Text says "may be another machine, a manual pickup, or a dead engine". Never use the words "stuck" or "dead". |
| C12 | Parked items | Does any item carry only unknown `ai:` labels? | GitHub labels compared with `labels.py vocabulary` (the `PARKED ITEMS` rule in `status.sh`), plus the three planning labels, which are never unknown | none; list; vocabulary unavailable (raw labels still shown) | Open on GitHub | 1 | Text says that no dispatch query selects these items. |
| C13 | Event feed | What just happened? | `~/.claude/pr-pipeline/bin/pr-pipeline events --json --follow` (version 1 objects; new lines normally visible within about 10 s) | streaming; replaying history (each reader start replays retained history); retrying a failed poll (`read_failure`), reader exited (1 for unavailable history on a one-shot read, 2 for bad arguments or target, 3 for no supported Python); empty | Filter by task; pause auto-scroll; activate an entry to open its task | 1 | `role="log"`, polite, batched. A "pause updates" control. |
| C14 | Cooldown banner | Which provider cooldown was recorded? | `.claude/worktrees/.engine-cooldowns/<domain>.json` (`domain`, `until`, `reason`); one domain for each write route (`claude`, `claude-ds`, `codex`), shared by implementer and fixer dispatch on that route; `retry` and `cooldown` events (`domain`, `failure_class`, `cooldown_until`) | hidden; recorded cooldown until a time; unreadable (warning) | None | 1 | Name the provider, record time and absolute end time. This does not establish that any particular queued item is blocked. |
| C15 | Source health | Can I trust what I see? | GitHub, vocabulary and Python resolver results, both snapshots’ `source_health`, and [reader health](../../skills/status/EVENTS.md#reader-health-version-1) including `last_successful_poll_at`, `history_complete`, `oldest_retained_at` and `read_failure` | ok; degraded; failed | Expand shows the error class | 1 | Text per source. |

### 3c. Withdrawn: action components

Earlier drafts planned C16 to C22: a work picker, a run list builder, run
controls, a hold control, a guidance composer, a confirmation dialog and an
action result. They are withdrawn because Mission Control is read-only. Their
IDs are not reused.

### 3d. Goals view

Issue #176 uses the [work region and navigation](mission-control-design.md#goals-view)
and the [shared collector](#server-boundary-applies-to-every-region).
All three views use the same in-memory GitHub snapshot on the collector's
existing schedule. Changing views, opening details and filtering are local
operations. Keep the monitor GET-only. Link to GitHub for changes to
labels, dependencies and issue state.

#### Collector inputs

Follow [§2.4, Sources, Scope and Complete reads][plan-state]. Read every
page, including nested connections, and check the results against GitHub's
counts. Record failures by source in C15. A missing page cannot establish
an empty result.

Join items by repository and number. Read each item's URL, title and state,
each issue's `stateReason`, and authors and labels for the items the view
classifies. Use the monitor invocation's [`operator_login`](../../skills/status/CONFIG.md)
for [§2.4 scope][plan-state]. An unresolved login leaves that scope
Unavailable. Gap 13 still applies to existing loops.

| Input | Source and fields |
|---|---|
| Goal and standalone candidates | Reuse the [§4.2 open-item read](#42-stage-github-labels), including issue `sub_issues_summary.total`. Apply [§2.4 scope and Goal identification][plan-state] before grouping. |
| Goal membership and progress | GitHub `Issue.subIssues` for every Goal. Read open and closed children with `stateReason`, author, labels and sub-issue count. Keep the parent link. The count alone cannot supply progress. |
| Closing PRs | For each shown open issue, including Goals, use `Issue.closedByPullRequestsReferences` for all open closing PRs and their labels. Include unlabeled PRs and PRs in other repositories. C8's retained handoffs and PR-side links cannot prove absence. |
| Label actor | Read each issue's GraphQL `timelineItems` for `ai:available` (`LABELED_EVENT`, label, actor login and event order). Use the latest addition per [planning §5.4, D18](planning-and-dependency-design.md#54-dispatch-order-and-launch-check). Keep the actor separate from the author. Gap 13 covers PR pickup labels. |
| Dependency links and readiness | For each shown issue, read `Issue.blockedBy` with each blocker's state and `stateReason`. For [§2.4 approval labels][plan-state], use the shared verdict from #155 ([planning §5.2](planning-and-dependency-design.md#52-dependency-check)). Preserve the verdict separately from the completeness of the edge list. The map never infers readiness from the arrows. |

#### Components

[Planning design §2.4][plan-state] supplies the states, precedence, counts
and section membership below. [§4.2](#42-stage-github-labels) supplies each
PR's stage and class. Use [§4.7](#47-unknown-and-stale-data) for dependent
totals and freshness and [Goal markers and counts](mission-control-design.md#goal-markers-and-counts)
for the visible examples.

| ID and component | Data source and state owner | Interaction and accessibility | Unavailable presentation |
|---|---|---|---|
| G1 Goals board | Candidates, G2 and G3, grouped by [§2.4, Board columns and Goal sections][plan-state]. Optional sort uses existing `priority:*` labels. | Associate each count with its heading, including the separate Unknown count. Keep **No goal** after the Goal sections. | Mark the affected scope or section **Unavailable** and dependent totals unknown. Retain each known Goal's row. |
| G2 Goal row and detail | Goal identity, labels, membership, child states and closing PRs. Use [§2.4, What counts as a Goal and Goal attention][plan-state] for nested Goals, the Proposal marker, progress and PR counts. | The row heading opens the sheet. Give the fraction a text equivalent. Show the author, attention, closing PRs, links to both maps and the [issue row 16][plan-state] entries. | Show **Unavailable** in place of progress and attention when the sub-issue read is incomplete. Name the missing input in the sheet. |
| G3 Issue and PR tokens and detail | Child or standalone item, labels, closing PRs, label actor and shared verdict. Use [§2.4, issue state and PR counting][plan-state]. | Extend S2 and C10 with the reason, exact labels, label actor and each closing PR with its stage. List all related issues in a shared PR's sheet. | Mark an incomplete closing PR or label event read **Unavailable**. For [issue rows 10 and 12][plan-state], show the failed read with **Readiness unknown** or the unreadable blockers with **Not sure**. |
| G4 Plan map and blocker endpoints | Goal lanes from G1, issue nodes from G2 and G3 and the `blockedBy` links. Use [§2.4, Complete reads and D19][plan-state] for endpoints. | Give nodes keyboard focus. Offer the same links in **Waits for** and **Unblocks** lists. Label outside endpoints with repository, number, title and state. | Mark the affected edge set **Unavailable**. Keep known blocker identities visible. |
| G5 Pipeline Goal filter | G1 membership, G2 and G3 closing links and [§2.4 PR counts][plan-state] applied to C7 and C8. | Label the selector **Goal**. Offer **All goals**, named Goals and **No goal**. Announce the scope with station counts and the list. | If membership is incomplete, keep the selection and mark filtered results **Unavailable**. Allow an explicit return to the unfiltered map. |

Use C10's focus and Escape behavior in both sheets. For an item from another
repository, include its repository in the visible ID and accessible name.
Show its title and state and link to its own URL. For an inaccessible item,
show **cannot be read** beside its known identity. Local engine and event
evidence belongs only to the target repository.

[plan-state]: planning-and-dependency-design.md#24-how-a-view-shows-plan-state

## 4. Status vocabulary

A task has one **stage** (from GitHub labels) and, on this machine, at most one
**engine condition** (from local files). Flags (section 4.4) add context. The
UI evaluates each rule list top to bottom; the first match wins.

### 4.1 Tick outcome, scheduling evidence and loop process

Read the [tick snapshot](../../skills/status/SNAPSHOT.md#dispatch-scope-and-tick-evidence) and its source health.
Keep the current schedule separate from the latest completed outcome. The current GitHub snapshot
supplies waiting-work counts. The #117 classifier
([loop process evidence](../../skills/status/LOOP-STATUS.md)) supplies a separate process observation.

#### Last tick outcome

| Order | Shown as | Rule | Class |
|---|---|---|---|
| 1 | Tick outcome unavailable | Relevant snapshot evidence failed or is incomplete | unknown; source failure is reported in C3/C15 |
| 2 | Last tick failed | Newest completed `tick_state.status` is `FAILED`, or retained evidence proves a startup/crash failure has no later successful completion | alarm |
| 3 | Last tick incomplete | Newest completed status is `PARTIAL`, with no unresolved later startup/crash failure | warning; show time and recorded reason when available |
| 4 | Last tick completed | Newest completed status is `ok`, with no unresolved later failure | normal; describes that tick only |
| 5 | Tick outcome unknown | No completed status, or an unrecognized/missing status | unknown |

A failed tick's own `tick_complete` does not clear its fault. A startup/crash
fault resolves only when the tick snapshot reports `last_successful_tick_completion_at`
later than that fault. A null timestamp does not prove that no success occurred.
If retained-evidence coverage or source health cannot establish recovery, show
"Earlier fault recovery unknown" beside the newest completed outcome; do not
invent an unresolved alarm or claim recovery. This uncertainty takes precedence
over the table's normal outcome. Preserve the last outcome while a new tick is
in progress.

#### Scheduling evidence

| Order | Shown as | Rule | Class |
|---|---|---|---|
| 1 | Tick evidence unavailable | Snapshot source health reports a read failure or required evidence is unavailable | unknown |
| 2 | Loop running; tick evidence stale | Evidence is `STALE` and #117 verifies the recorded loop as `running` | alarm |
| 3 | Loop ended without cleanup | Evidence is `STALE`, and #117 reports `not_running` with `record_present: true` | alarm when a local dispatch marker exists or the current pickup count (see [Current work with stale evidence](#current-work-with-stale-evidence)) is above zero; unknown ("Cannot check: <source> unavailable") when that count is unknown; otherwise warning |
| 4 | Tick started; completion not observed | Evidence is `active` with a start but no completion | scheduling evidence; does not clear a failed or partial outcome. The retained-record note of row 5 applies here too |
| 5 | Next tick due by HH:MM | Evidence is `active` with a completion and advertised next wake | scheduling evidence; does not prove a loop runs or that the tick succeeded. When #117 reports `unavailable` with `record_present: false`, show "Next wake advertised HH:MM; no loop record on this machine" instead. When #117 reports `not_running` with `record_present: true`, append "Recorded loop is not running (PID N); recent tick evidence remains" (a note, not an alarm; see the retained-record paragraph below) |
| 6 | Stopped: reason | Evidence is `ended` from a recorded stop or cadence `stop=true` | scheduling evidence; retain the last tick outcome |
| 7 | Tick evidence stale | Evidence is `STALE`, and #117 is absent or reports `unknown` or `unavailable` | alarm while a local dispatch marker exists; otherwise warning with current waiting-work count |
| 8 | No tick evidence | No evidence and the source was read successfully | warning |

"Next tick due by" is an upper bound. A loop wake nudge can start a tick sooner;
do not display a second-by-second countdown. Recent scheduling evidence never
makes a failed, partial or unknown outcome look normal.

Row 3 depends on the #117 record lifecycle
([record ownership](../../skills/status/LOOP-STATUS.md#record-ownership-and-lifecycle)).
Only a new `--loop` replaces or removes the record. A one-shot tick, including
one that a harness schedules repeatedly, neither creates nor removes it. A loop
that exits through its handled paths removes its own record. SIGHUP (a closed
terminal), SIGKILL, the OOM killer or a host reboot leave it behind: `tick.py`
installs stop handlers only for SIGINT and SIGTERM (`_run_loop_locked`). A
retained record with a dead process therefore says that the recorded loop ended
without its own cleanup. It does not say why, and it does not say that the
pipeline is stopped.

The record can outlive its loop while one-shot ticks continue from another
invocation (for example `/loop` with `pr-pipeline:tick`). Fresh `active`
evidence shows only that a tick was recent. It does not show that another
invocation exists, because the recorded loop's own last tick stays `active`
after the loop is killed. Rows 4 and 5 therefore show a neutral note, "Recorded
loop is not running; recent tick evidence remains", and not an alarm. Row 3
requires `STALE` evidence. After a kill, the note remains until the evidence
expires under the shared rules: a completed tick that advertised a next wake
stays `active` until that wake plus a 120 s grace; a start-only record stays
`active` for 1800 s. The delay is therefore the advertised interval plus the
grace, or up to 1800 s for an unfinished tick, not one cadence interval. The tick evidence cannot name the
invocation that wrote it, so row 3 never claims that the stale evidence belongs
to the recorded loop. A future tick record could include the writer's PID
to reduce this delay. If the lifecycle changes, for example by cleaning up on
SIGHUP, review row 3 again.

#### Process observation

Show the classifier's `running`, `not_running`, `unknown` or `unavailable`
result beside tick evidence. Use the engine snapshot's `loop_process`,
which calls the same `classify_loop_process` as `tick.py loop-status`.
Inspect its `reason`, `record_present` and `source_health`. The table in [LOOP-STATUS.md](../../skills/status/LOOP-STATUS.md#shared-read-only-classifier)
owns the states. Do not restate it here.

- `not_running` with `record_present: true` covers `process_dead`,
  `process_zombie` and `identity_mismatch`. It reads "Loop record remains;
  recorded process is not running". It does not prove why the process ended or
  whether it completed its work. Scheduling evidence rows 3 to 5 own its class.
- `unavailable` with `record_present: false` and reason `record_missing` is a
  missing record. It does not prove that no loop exists, so it stays a warning.
- `unavailable` with `record_present: null` (`classifier_unavailable`,
  `record_unreadable`) is unavailable evidence. `record_malformed` has
  `record_present: true`. None of these is `not_running`.
- `unknown` covers an unreadable identity or process state and
  `host_mismatch`. `host_mismatch` has `record_present: true`; the recorded
  process cannot be checked on this host. It never raises row 3.
- There is no `exited` state. A consumer treats an unrecognized `schema_version`
  as unavailable evidence.
- A loop that cannot publish its record exits 4 before it writes a tick summary,
  so "Last tick failed" does not cover that path. The previous record and tick
  evidence stay, and rows 2 to 5 evaluate them as usual.

#### Current work with stale evidence

A one-shot tick records cadence too; its evidence becomes stale without any
loop having failed. Without verified process evidence, current waiting work alone
is a warning, not proof of a dead loop. A local marker, a verified
running-but-stale loop, or stale evidence with a retained loop record whose
process is not running (row 3) raises the alarm described above.

1. Count items currently at Queued, Awaiting review or Waiting for fixer
   (section 4.2), within the last observed dispatch scope. Full queue includes
   all those items; a target or `--only` scope uses its recorded expansion.
   For row 3, use the scope that the accused record holds (`record.scope`: its
   `mode` and `targets`), not the newest tick log's scope, which can belong to
   another invocation. `record.scope` holds the requested tokens, not the
   resolved dispatch scope. Resolve them with the documented expansion
   (`LOOP-STATUS.md`; `_resolve_only_scope`): an issue token also includes its
   open closing PR, so `--only #121` can include PR 122 at Awaiting review.
   Count the resolved items. Show the count as unknown when GitHub cannot
   establish the expansion. Never borrow another invocation's latest expansion. Rows 2 and 7 use the newest tick's scope.
2. Say "N items at a pickup label; no tick since HH:MM". This is not proven
   dispatch eligibility: trust, invocation configuration and admission still
   apply.
3. Show N as unknown when GitHub is not current or the scope/expansion is
   unavailable. Never substitute the last tick's `tick_state.queue` value.

### 4.2 Stage (GitHub labels)

Source: the paginated open-item read that `status.sh` uses
(`gh api repos/<repo>/issues?state=open&per_page=100 --paginate --slurp`).
Only workflow labels count, except that rows 4 and 13 also read the planning
labels and row 13 reads the issue's sub-issue count (REST
`sub_issues_summary.total`). Planning labels are not stage labels, so they never
count toward row 5. Holds are `pipeline.HOLD_LABELS`.

| Order | Shown as | Rule | Class |
|---|---|---|---|
| 1 | Unknown | No successful GitHub read yet, or the item is missing from a read that failed. After a failure, show the last good stage with a stale flag. | unknown |
| 2 | Needs decision | The labels include `ai:needs-human-decision`. It outranks every other label. | your turn |
| 3 | Blocked | The labels include `ai:blocked`. | your turn |
| 4 | Unsupported workflow label for this item type | A known stage label is on an entity that its stage does not accept: implement labels require issues; review/fix labels require PRs. A planning label on a PR is also unsupported: planning labels belong on issues, and from planning Phase 1 on, `tick` starts no reviewer or fixer for such a PR ([planning design §5.4](planning-and-dependency-design.md#54-dispatch-order-and-launch-check)). Show exact labels and explain that this combination is not dispatched. | your turn |
| 5 | Conflicting labels | Two or more non-hold workflow labels, not counting planning labels, except one in-flight label with its own stage's pickup label (a known partial relabel; show the in-flight stage with an "extra label" flag). Also an issue at `ai:available` that an open PR already closes, or whose `ai:available` someone other than the operator added (C8): from planning Phase 1 on, `tick` skips it ([planning design §2.4](planning-and-dependency-design.md#24-how-a-view-shows-plan-state), issue rows 7 and 8; [D18](planning-and-dependency-design.md#3-decisions)). Name who added the label. | your turn |
| 6 | Round limit | `ai:max-iterations`. Reviewer harvest or fixer admission sets it when the round cap (`max_iterations`) is used; approval at the cap still promotes. | your turn |
| 7 | Ready for you | `ai:ready-for-human` | your turn |
| 8 | Fixing | `ai:fixing` | see 4.3 |
| 9 | Reviewing | `ai:reviewing` | see 4.3 |
| 10 | Implementing | `ai:implementing` | see 4.3 |
| 11 | Waiting for fixer | `ai:changes-requested` | waiting |
| 12 | Awaiting review / re-review | `ai:implemented` / `ai:revised` | waiting |
| 13 | Planning | An issue that matches no earlier row and carries `ai:goal`, `ai:proposed` or `ai:planned`, or that has one or more sub-issues (a Goal, [planning design D6](planning-and-dependency-design.md#3-decisions)). It is not a map station: the Goals view shows it by [planning design §2.4](planning-and-dependency-design.md#24-how-a-view-shows-plan-state). With `ai:available` too, show it as Conflicting labels. From planning Phase 1 on, `tick` never dispatches such an issue ([planning design §2.1](planning-and-dependency-design.md#21-label-rules)). The `tick` installed before Phase 1 does not know these rules and dispatches the issue at `ai:available`, so the monitor shows that combination as Conflicting labels either way. | planning; your turn with `ai:available` |
| 14 | Queued | Issue at `ai:available` that no open PR closes and whose label the operator added (row 5 takes the others) | waiting; author eligibility is not asserted in initial Phase 1 (gap 13) |
| 15 | Parked / unsupported combination | Only unknown `ai:` labels, or a labeled item matched no defined stage rule. Keep its raw labels visible. | your turn (owner decides) |
| — | (merged into its PR) | Issue with no `ai:` label and exactly one open closing PR: the PR's stage is the task's stage | — |

An item that is absent from the current open-item read is shown as "not in the
current open-item snapshot". Its labels may have changed, access may have
changed, or it may be closed. Read the item (its `state`, and for a PR its merge
status) before showing "closed" or "merged". If that read fails, keep the last
known state and mark it uncertain.

Unsupported combinations, conflicting labels and parked items are not map
stations. Keep all of them in Your turn and Source health; never silently omit
a labeled item. Holds retain their higher priority.

### 4.3 Engine condition (this machine only)

Use the [engine snapshot](../../skills/status/SNAPSHOT.md#engine-progress) for the shared harvest
classification (`complete`, `failed`, `live`, `stale`, `hung`, `launching`), the
identity result (`matched`, `mismatched`, `unknown`, `dead`), the progress source
(`heartbeat`, `start_time`, `none`) and its age, and source health. This is the
same classification that harvest and the stall watcher use. The UI never
computes a stall, a liveness result or a completion itself. It never infers them
from marker fields, `kill -0` or result-file size: a non-empty result file does
not prove reviewer completion, a wrapperless result also needs process death,
and a failed PID probe does not prove that the process group is dead.

| Order | Shown as | Rule | Class |
|---|---|---|---|
| 1 | Engine evidence unavailable | Source health reports an unreadable/malformed marker or a failed read of heartbeat metadata, completion envelope, result metadata or another required observation | alarm; name the failed source and do not present affected fields as observed facts |
| 2 | Launching | Classification `launching` (a pre-spawn lease, no `pid`) | normal; alarm if `last_completed_tick_at` is newer than observed `marker_mtime` and classification is still `launching`; unknown if either observation is unavailable |
| 3 | Overdue | Classification `hung` | alarm: "The next tick attempts termination if identity is proven; current labels and custody determine subsequent workflow changes" |
| 4 | Completed result awaiting reconciliation | Classification `complete` | normal while fresh tick evidence is active and its known outcome is not failed/partial; otherwise alarm. A hold prevents stage advancement; the tick publishes the held outcome before releasing custody. |
| 5 | Engine failed, awaiting reconciliation | Classification `failed` | waiting; alarm when fresh active tick evidence is absent or the last outcome is failed/partial |
| 6 | Exited without accepted completion | Classification `stale` | waiting ("the next tick reconciles current labels; requeue or escalation requires continuing workflow custody"); alarm when fresh active tick evidence is absent or the last outcome is failed/partial |
| 7 | Stalled N min | Classification `live` and progress verdict `STALLED-Nm` | alarm (advisory: nothing is killed or relabelled) |
| 8 | Progress unknown | Classification `live` and progress verdict `?` | unknown |
| 9 | Last output N min ago | Classification `live`, progress source `heartbeat` | normal. This is the only state that shows recent output (the breathing light). The text never says "healthy" or "working"; `quiet-Nm` is not a health verdict (`skills/status/SKILL.md`, "Progress column"). |
| 10 | No output observed since launch | Classification `live`, progress source `start_time`: no heartbeat yet, so the clock runs from dispatch plus the startup grace | normal |
| 11 | Running, no progress signal | Classification `live`, shared progress source `none`: no heartbeat and no usable `start_time`, so the helper has no clock | normal but visibly unmonitored: show only elapsed time and deadline. A marker without `stall_seconds` is not this row: it uses rows 8 to 10 with the default thresholds. |
| 12 | Custody unknown | In-flight stage (Implementing, Reviewing or Fixing) and no local marker directory | unknown. It is never an alarm and never healthy. |

Identity `unknown` adds the flag "identity not verified" to rows 2 to 11. The
identity check refutes liveness; it does not confirm it.

### 4.4 Flags

| Flag | Rule | Source |
|---|---|---|
| Attention: reason | An open `attention` episode for the item: `kill_failed`, `escalation_comment_retry`, `corrupt_marker_escalate`, `terminal_label_failed`, or `label_convergence_unverified`. A later `launch`, confirmed handoff or `terminal` ends the episode. After #119, `requeued` and `held_result_published` also end the episodes they resolve; a later failure is a new episode. | events |
| Held, engine still running | A hold label and a live local marker. Process custody stays with the tick. | labels, marker |
| Recorded provider cooldown | Show a recorded `retry`/`cooldown` observation with its provider and time, or the provider-wide banner C14. Initial Phase 1 does not predict which queued item is blocked by a current cooldown. | recorded events and cooldown source health; gap 13 |
| Recorded failure counter: N | Show the stored positive counter without a denominator or remaining-attempt estimate. It can increase after dispatch, engine or harvest failures and is shared by review/fix for a PR. Success, held-result publication and terminal cleanup can clear it. It is not a launch ordinal. Unreadable/malformed values are unknown. | `.claude/worktrees/[issue-]<N>-attempts` |
| Re-review | Stage came from `ai:revised` | labels |
| Escalation reason | A `terminal` event for `ai:needs-human-decision` with a non-null `details.reason` | events |

### 4.5 Stall threshold

- The threshold is the marker's `stall_seconds`. Dispatch records the
  operator's `engine_stall_seconds` there. The shipped value is 1800 s (30 min).
  Startup refuses a value of 600 s or less, or a value at or above any of
  the three stage deadlines (implementer, fixer and review).
- Before the first heartbeat exists, the clock starts at `start_time`, and the
  marker's `stall_startup_grace_seconds` (shipped 300 s) is added.
- A stall is reported only for a live engine with identity not refuted. A reused
  PID or an overdue engine renders `quiet-Nm`, not `STALLED`.
- All three stages write a heartbeat and record `stall_seconds`, and all three
  ship a 3600 s deadline. The reviewer can stall in the UI like the other
  stages. A marker without `stall_seconds` (a reviewer leased before #115 was
  installed) uses the default thresholds (1800 s stall, 300 s grace) and the
  heartbeat or `start_time` clock, so it can show `STALLED`. Only progress
  source `none` uses row 11 of section 4.3. Present the exported source and
  verdict; do not recompute them.

### 4.6 What counts as an alarm

An alarm is any of: Last tick failed; a verified running loop with stale tick
evidence; stale tick evidence while a local dispatch marker remains; a loop
that ended without cleanup (stale evidence) while a local dispatch marker remains or current
pickup work exists in its recorded scope (section 4.1, scheduling evidence
row 3); Engine
evidence unavailable; stuck Launching; Overdue; Stalled; a completed, failed
or stale engine awaiting reconciliation without fresh active tick evidence or
after a failed/partial tick; an unresolved Attention flag; a failed required
source. Last tick incomplete is a warning. Other your-turn items are not alarms.

### 4.7 Unknown and stale data

1. Each source has a freshness stamp (S9). Local sources are stale after 15 s
   without a successful read. GitHub is stale after 3 missed polls.
2. A failed source makes its components say "unavailable: <source>". They never
   show an empty list or a zero.
3. A count that depends on a failed source shows "—" and the word "unknown".
4. A zero alarm count, a hidden alarm strip and "Nothing waiting for you"
   appear only when every source they depend on is current.
5. The normal (healthy-looking) indicator never appears for: Unknown, Progress
   unknown, No engine on this machine, Running with no progress signal, or any
   item whose data is stale.
6. Use [reader health](../../skills/status/EVENTS.md#reader-health-version-1) to check idle polling.
   Apply #120's replay rules only to stdout events.
7. Event history is bounded. Tick logs keep 50 existing ticks plus the newest
   one (`tick_log_open(keep=50)`). At the shipped 270 s cadence that is about
   3.8 hours. The timeline says where retained history starts.

## 5. Withdrawn: actions

Earlier drafts planned buttons that queue an issue, start a tick or a loop, add
or release a hold, and post guidance to a fixer. They are withdrawn because
Mission Control is read-only. The operator makes these changes on GitHub, in an
interactive session, or with the `pr-pipeline` command line. Task detail (C10)
links each item to GitHub.

## 6. Data gaps

| # | Gap | Consequence for the UI | Smallest change that closes it |
|---|---|---|---|
| 1 | [Engine snapshot](../../skills/status/SNAPSHOT.md#engine-progress) and [reader health](../../skills/status/EVENTS.md#reader-health-version-1) available (#116) | Display labels alone omit read failures and evidence provenance. | Use the version 1 interfaces for #120. |
| 2 | Shipped (#115): the reviewer writes a heartbeat and records `stall_seconds`. A marker written before the upgrade has neither. | Reviewer rows show output age and stall like the other stages. An older marker is judged with the default thresholds from the heartbeat or dispatch clock (4.3 rows 8 to 10). | None. |
| 3 | The heartbeat is an mtime only. No output rate or history exists. | Per-minute output counts are impossible. The activity bar is binary and starts when the server starts. | None recommended. Use S5 as specified, or cut it. |
| 4 | No live engine narrative ("what is it doing"). | "Latest update" is the newest event plus output age, not engine text. | None in scope. Keeping model output conflicts with the sanitization rules. |
| 5 | Shipped (#117): `tick.py loop-status` classifies the recorded loop process. One-shot ticks also record cadence, so tick evidence alone still cannot establish a running loop. | Use the classifier with tick evidence (4.1). A missing or foreign-host record is not proof that no loop exists. | None. No stop command; loop stopping is deferred. Contract: [LOOP-STATUS.md](../../skills/status/LOOP-STATUS.md). |
| 6 | Shipped (#118): `review_handoff` carries `rounds`, `max_iterations` and `finding_counts`, and `terminal` for `ai:max-iterations` carries `rounds` and `max_iterations`. Older retained events lack them. | "Round N of M" comes from the newest such event. A missing field is unknown, not zero. | None. Fields: [EVENTS.md](../../skills/status/EVENTS.md#events-and-confirmation). |
| 7 | Confirmed requeue and held-result publication are absent from the feed | Recovery can be missing from history and attention can remain open. | #119 projects `revert_confirmed` as `requeued` and confirmed `held_result_published`, with attention recovery. Retention observations and raw decisions stay diagnostic-only. |
| 8 | [Tick snapshot](../../skills/status/SNAPSHOT.md#dispatch-scope-and-tick-evidence) available (#116) | Cadence and completion are separate observations. | Read the version 1 projection. Raw summaries remain internal. |
| 9 | History is bounded and local: 50 retained tick logs plus the newest, this machine only. | Timelines are incomplete for older tasks and for other machines' work. | None required. Show the bound. (Issue #69 tracks harvest-evidence archive retention, which is a separate store.) |
| 10 | Local issue-to-PR linkage is in retained `pr_handoff` events only. | Older tasks need a GitHub read to group issue and PR. | C8 reads PR-side `closingIssuesReferences` for grouping. Use issue-side `closedByPullRequestsReferences` for C8's stage checks and the [Goals view](#collector-inputs). |
| 11 | Other machines' engines are invisible. | An in-flight label with no local marker shows "custody unknown". | None in scope. This is the documented design. |
| 12 | Time at the current label is not available. | The UI cannot say "at `ai:implementing` for 3 days". | Only C11 reads label events for duration. C8 and the [Goals view](#collector-inputs) read issue label events for the actor. |
| 13 | No safe configuration export, and standalone defaults do not prove an existing loop's applied settings | Initial Phase 1 defers the definitive author-eligibility flag, who added a PR's pickup label ([planning design D18](planning-and-dependency-design.md#3-decisions)), and per-item provider applicability; show unknown when needed. A PR whose pickup label someone else added shows its stage, although `tick` skips it. | #123 (shipped: `tick config --json`) exports its own standalone invocation context for configured values. Definitive existing-loop claims would need a separate tick-owned applied-configuration snapshot; #123 does not make them available. |
| 14 | Shipped (#118): `finding_counts` (`blocker`, `major`, `minor`) is in `review_handoff` details, or `null`. | Severity counts (for example "1 blocker, 1 major") are shown from a non-null count of the newest review, with the head it describes. A discarded review's counts describe the discarded result. | None. See gap 6. |

## 7. Cut list

| Mockup element | Where | Why cut | Replacement |
|---|---|---|---|
| Stall after 10 min ("Stall flagged: no output for 10m", `stallMinutes: 10`) | Main | The shipped threshold is 30 min, plus 5 min before first output. Startup refuses 600 s or less, so 10 min cannot be configured. | Show the `engine-progress` verdict and the marker's own threshold. |
| Output bars on the Codex reviewer row | Main, InstrumentPanel | The heartbeat is an mtime only, so bars with heights cannot exist (gap 3). | Output age and the progress verdict from the heartbeat (4.3 rows 7 to 10). "Running, no progress signal" only when the shared progress source is `none`. |
| "OUTPUT PER MINUTE · LAST 30 MIN" bars with heights | InstrumentPanel | Heartbeat is an mtime only. No counts and no history exist. | Binary activity bar since server start (S5), or nothing. |
| "Revision N of 3" and "Stopped after 3 revisions · needs your decision" | Main, InstrumentPanel ("R3") | The cap is `max_iterations`, 5 shipped. At the cap the label is `ai:max-iterations`, not `ai:needs-human-decision`. The count is exported by #118. | "Round limit" stage. "Round N of M" from the `rounds` and `max_iterations` event fields. |
| "Pause loop" / "Resume loop", "Loop paused" | Main | No pause mechanism exists; stopping is deferred. | No control until a separate stop-command contract exists. |
| "Pause this task" | Main | A hold does not pause an engine. The engine keeps running. | No control: Mission Control is read-only. The stage shows a hold that a person adds on GitHub. |
| "Stop engine" | Main | No mechanism. Needs a new tick-owned command. | Nothing until that command exists. |
| "Loop: Healthy", "LOOP OK" | Main, InstrumentPanel | The classifier reports one local process observation, not health. | The classifier state with tick evidence: "Next tick due by HH:MM" (4.1). |
| "Next tick in 1:42" countdown | Main, InstrumentPanel | The interval is an upper bound; nudges start ticks sooner. | "Next tick due by HH:MM". |
| "Engines running · All producing output" | Main | Counts only this machine. A reviewer's heartbeat shows output age only. `quiet-Nm` is not a health verdict. | "Running here" count, and alarms listed separately. |
| Cooldown task in the Implement stage, "Retry in 3m50s" per task | Main, InstrumentPanel (`#136 RETRY`) | After a transient failure the item usually returns to its pickup label. A failed versioned fixer report that names a provider limit escalates its PR to `ai:needs-human-decision` instead, and an implementer that uses its last dispatch attempt also escalates (tick README, "Transient quota and limit results"). The cooldown is provider-wide. | The stage from the item's labels; a retry observation only when the event feed records one; the provider-wide C14 banner. No prediction of per-item applicability. |
| Queue positions and `Next up: #155` | Main | The full-queue pick order has no priority. Only an `--only` list has an order, and only within each stage. | Show no queue position. |
| "Picked up from the queue" timeline entry | Main | No such event exists. The first event is `launch`. | Start the timeline at `launch`. |
| "Tick finished · nothing to harvest yet" feed entries | Main | Tick summaries are not events. They are also noise. | Show the last tick in C2 only. |
| "Changes requested · 2 blocking findings" | Main | Counts are by severity (`blocker`, `major`, `minor`) and can be `null`. "Blocking" is not a recorded term. | "Changes requested" from `review_handoff` `details.label`, with the severity counts when `finding_counts` is non-null. |
| Free-text task narratives ("Fixing 2 blocking findings from the first review") | Main | No engine narrative exists. | Newest event `message`. |
| Linear track Issue → Implement → Review → Fix → Ready | Main | After a fix, the PR returns to review, not to Ready. Four ends exist, not one (three after planning Phase 0 removes Blocked). | The pipeline map loop and ends (C7). |
| "Waiting on you = decision + ready" as one number | Main | It merges two different responses. | Separate groups in C4. |
| Duplicate counters (TASKS, RUNNING, STALLED, WAITING) beside the station map | InstrumentPanel | Repeats the map counts. | One set: C5. |
| Issue picker that lists every unlabelled issue | Main | Issues by other authors are never dispatched. | No picker: Mission Control is read-only. |
