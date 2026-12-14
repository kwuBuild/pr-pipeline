# Mission Control Design

Mission Control is a planned local web page. It shows the operator how far
each Goal has progressed, what blocks the work and where tasks are in the
pipeline. Alarms and local engines remain visible across views.

This document owns the layout and visual language. The [component
inventory](mission-control-components.md) owns the data sources, pipeline
stages and accessibility requirements. [Planning design §2.4][plan-state]
owns all Goal and issue states, grouping and counts.

Open the [monitor sample](mission-control-mockup.html) or the
[Goals sample](mission-control-goals-mockup.html) directly in a browser.
Both are visual samples with fixed data. Neither needs a build or network.

## Scope

Mission Control is a read-only monitor. It spends no model tokens and makes no
writes. The operator acts on GitHub or in an interactive session. The actions
of earlier drafts are withdrawn
([component inventory, section 5](mission-control-components.md#5-withdrawn-actions)).

Issue #120 builds the page, shared collector and unfiltered pipeline map,
including the [stage reads](mission-control-components.md#42-stage-github-labels)
for planning labels. Issue #176 adds the [Goals view](#goals-view) and its
GitHub reads to that same page and collector after #120, #155 and #157
([planning design §7, 3A](planning-and-dependency-design.md#7-phase-3-deferred)).

The page uses GitHub data and the pipeline's own classifications from
[`skills/status/SKILL.md`](../../skills/status/SKILL.md) and
[`skills/status/EVENTS.md`](../../skills/status/EVENTS.md).
The component inventory covers unknown and stale data
([section 4.7](mission-control-components.md#47-unknown-and-stale-data)) and
the signals that do not exist yet
([section 6](mission-control-components.md#6-data-gaps)).

## Principles

1. **Truth before polish.** Name missing or old evidence. Keep it distinct
   from a confirmed empty result.
2. **Calm until it matters.** Normal states use graphite and white. Signal
   orange marks alarms only, when the machinery needs a look. Items that wait
   for the operator use white markers.
3. **Content first, depth for hierarchy.** The map and the lists sit on solid
   surfaces. Frosted glass is used only for floating controls. Each layer up
   adds light, not heavier borders.
4. **Motion reports real change.** A breathing light follows the heartbeat-backed
   state in [component section 4.3](mission-control-components.md#43-engine-condition-this-machine-only).
   A token glides only after a confirmed handoff event. Every decorative
   animation loop can be paused.

These principles borrow the approach of Apple's Human Interface Guidelines
(content first, depth for hierarchy, purposeful motion). The page does not copy
Apple's interface components or materials.

## Page layout

The regions appear in this order, top to bottom:

| Order | Region | Why it is here |
|---|---|---|
| 1 | Toolbar | It names the repository, states "Engines: this machine only", shows the last tick outcome separately from scheduling and process evidence, the data freshness and the Pause motion control. Every reading below depends on these facts. |
| 2 | Large title and summary | One sentence of counts: tasks, alarms, items waiting for the operator, engines on this machine. |
| 3 | Alarm strip | Shown when an alarm exists, or when a failed source prevents an alarm check ("Cannot check"). With no alarm and every source current, it is hidden; it never shows "No alarms" text. A missed alarm costs the most. |
| 4 | Work views | The pipeline map occupies this region by default. Selecting a station opens its Task list below the map. The Goals board and plan map use the same space, one view at a time. |
| 5 | Running on this machine, and Your turn | Side by side. Local engines with their progress verdict and deadline. Items that wait for the operator, grouped by reason. |
| 6 | Recent events | The newest events from the local event log. |
| 7 | Source health | The freshness of each source and the start of the retained history. |

The toolbar switches the work region between **Goals**, **Plan map** and
**Pipeline**. Mark the current view. Only region 4 changes, so the summary
and alarm strip always cover the repository. The component inventory maps
each component to these regions
([section 2](mission-control-components.md#2-information-architecture)).

## Goals view

Use the [Goals sample](mission-control-goals-mockup.html) for the board,
lanes and detail sheets. Its snapshot omits cases such as incomplete reads
and external endpoints. Use [planning design §2.4][plan-state] for every
state and the [Goals components](mission-control-components.md#3d-goals-view)
for the inputs and accessible interactions.

1. Open **Goals** to compare progress. Select a Goal heading to open its
   detail sheet, or a token to inspect the issue or PR.
2. From Goal detail, choose **Plan map** to highlight that Goal's lane and
   follow its dependencies, or **Pipeline** to select it in the Goal filter.
3. Choose **All goals** on either map to clear its selection. **Goals**
   returns to the board. Closing a sheet returns focus to the opener.

### Goals board

Read the board across for one Goal and down for one kind of work. Follow
[§2.4, Board columns and Goal sections][plan-state] for placement and totals.

- Across the top, put the Goal heading first, then **Proposals**, **Blocked**,
  **In pipeline**, **Needs you** and **Done**, each with its count.
- Down the page, group Goal rows under **Active**, **Proposals**, **Complete**
  and **Not started**, in that order. Follow with **No goal** for the
  [standalone issues and PRs][plan-state]. An optional sort by an existing
  `priority:*` label orders Goals within a section and issues within a cell.
  It leaves dispatch order alone.
- Put the Goal number, title, Proposal marker, attention and closing PRs in
  the row heading as applicable. Pair a thin progress bar with a numeric
  sub-issue fraction. Use [§2.4's progress and PR counts][plan-state] for
  the row, column headings and detail. For example, Goal #147 in the
  sample shows **0/8** with seven tokens. Its sheet accounts for the
  eighth sub-issue under **Outside the pipeline**.
- Group compact tokens in each cell. The sheet expands them into titled
  items with reasons and GitHub links. Keep the Goal's own attention
  distinct from the reasons on its children. On phones, stack a Goal's
  cells in reading order and repeat their column names.

### Plan map

Give each Goal a horizontal lane in board order. Place standalone issues in
the last lane. Apply [§2.4, Scope and D19][plan-state] before layout so
dropped issues leave no node, endpoint or arrow.

Draw each `blockedBy` link **from the blocker to the issue it blocks**, even
across lanes. Place each issue at its depth in the displayed graph. Start
at column zero and put a dependent one column beyond its deepest blocker.
For example, with A → B → C and A → C, C sits at depth two. A closing PR
can appear on the issue's node without adding a dependency.

Give a blocker outside the shown items its own endpoint at the left of the
graph. Label it with its repository and number, title and state, and link
to its own GitHub issue. Keep these endpoints separate from board totals.
For example, the sample annotates issue #31 with "after #21". The live
design draws `kwuBuild/pr-pipeline#21` → `#31`.

If an [incomplete read][plan-state] prevents placement, keep the affected
issues visible beside the lane heading with the
[missing data marker](#goal-markers-and-counts). Do not assign them depth zero.

Selecting a node highlights its incoming and outgoing paths. Keep links
across a highlighted lane legible. The sheet lists **Waits for** and
**Unblocks** so the operator can follow the same links without tracing
arrows or scrolling across a wide map.

### Goal filter on the pipeline map

Put a **Goal** selector above the [existing stations](#pipeline-map).
**All goals** restores the unfiltered map. Choosing a Goal selects its
work and associated closing PRs. **No goal** selects standalone work.
Update station counts, token previews, "+N more" and the open Task list
together. Keep the station positions and arrows fixed.

Use [§2.4][plan-state] for membership, readiness and shared PR counts.
Keep the [§4.2 stations](mission-control-components.md#42-stage-github-labels)
for pipeline stages. Below the stations, show **Ready to start**, **Blocked**
and **Proposals** for the same selection in a separate strip. A dependency
adds no station. The repository's **Your turn** list keeps its stage-based
scope when the operator filters the map.

### Goal markers and counts

Use the [status grammar](#status-grammar) on both maps, the board and the
sheets. Use a dashed outline for a Proposal, a quiet outline for Blocked,
a ring for In pipeline, a white square with a reason for Needs you and a
check for Done. Pair each with text. Reserve orange for alarms.

The examples below illustrate [§2.4, Complete reads, issue rows 10 and 12
and Board columns][plan-state]. The first row concerns missing data. The
other two show issue states and can appear alongside a missing edge set.

| Result | Visible treatment | Count example |
|---|---|---|
| Unavailable | Keep the affected Goal or section heading. Replace missing progress and attention with a dotted ring and **Unavailable**. Label a missing edge set **Edges unavailable**. Name the failed read in detail. | Use **— unknown** for each affected total per [inventory §4.7](mission-control-components.md#47-unknown-and-stale-data). Leave independent counts visible. |
| Readiness unknown | In Blocked, show a dotted ring with **?** and **Unknown**. Detail shows **Readiness unknown**, the labels and the failed read. | **Blocked 3 · Unknown 1** keeps the fourth item separate from blocked, ready and queued totals. |
| Not sure | In Needs you, show the white square and **Not sure**. Identify each unreadable blocker as **cannot be read** with the available identity. | **Needs you 2** includes a Not sure item and one other item. |

[plan-state]: planning-and-dependency-design.md#24-how-a-view-shows-plan-state

## Pipeline map

The map has one station for each stage in the
[component inventory, section 4.2](mission-control-components.md#42-stage-github-labels),
which owns the label for each stage. Each station shows its exact GitHub label
names, the exact count of its tasks, and a bounded preview of their tokens
([Crowded stations](#crowded-stations)). Section 4.2 places unsupported,
conflicting and parked items outside the stations. Its Planning row points
to the [Goals board](#goals-board).

The stations sit on a grid of five columns and two rows:

| Row | Column 1 | Column 2 | Column 3 | Column 4 | Column 5 |
|---|---|---|---|---|---|
| 1 | Queued | Implementing | Awaiting review | Reviewing | Ready for you |
| 2 | Needs decision | Blocked | Fixing | Waiting for fixer | Round limit |

The map draws these transitions as arrows:

1. Queued to Implementing, when an engine is dispatched.
2. Implementing to Awaiting review, when the PR is opened.
3. Awaiting review to Reviewing, when a reviewer is dispatched.
4. Reviewing to Ready for you, when the review approves.
5. Reviewing to Waiting for fixer, when the review requests changes.
6. Waiting for fixer to Fixing, when a fixer is dispatched.
7. Fixing to Awaiting review, when the fix is pushed and the PR is labeled
   `ai:revised`.

The map does not draw an arrow into Needs decision, Blocked or Round limit:

- A human hold can apply at any stage, so the two hold stations sit apart with
  the label "Human holds · can apply at any stage".
- More than one path sets the round limit, so its station carries the caption
  "No further automatic fix round" instead of an arrow. Section 4.2 owns when
  the label is set.

A task token shows the issue number (`#131`) or the PR number (`PR 151`), its
state marker and a short fact such as the quiet time. A token carries no title,
so that a station stays compact. Lists, alarms and detail headings show the
title beside the ID. The component inventory owns the token states, the title
rule and the issue-to-PR grouping
([S2](mission-control-components.md#3a-shared-parts),
[section 4.2](mission-control-components.md#42-stage-github-labels)).

### Crowded stations

Every station has the same fixed size, so the map and its arrows never move
when a count changes. A station holds as many tokens as fit, and never more:

1. A station shows at most three token rows, one token per row.
2. When a station holds more tasks than its rows show, the last row is a
   "+N more" control instead of a token. The count in the station heading is
   always the exact total.
3. Tokens follow the Task list's default order
   ([C8](mission-control-components.md#3b-monitor-components)), which ranks
   the S1 classes, so alarm tokens come first.
4. When a station holds more alarm tasks than it shows, the control names them:
   "+5 more · 2 alarms". If that text is wider than the station, use the short
   form "+125 · 2 alarms". The accessible name always has the full text, such
   as "Show all 127 queued tasks, 2 alarms not shown". The alarm strip lists
   every alarm, so a preview never hides one.
5. Activating "+N more", or the station itself, selects the station and opens
   its task list below the map. The list shows every task with its title.

A station is 168 by 204 px, so its content box is 142 by 182 px. The largest
case uses all 182 px: the heading, two lines of label names, three 28 px token
rows and one caption line. The widest two-digit control, "+99 more · 99
alarms", uses all 142 px. Neither dimension has spare space, so the station
keeps its content inside the box in this order when text gets larger (a
fallback font, a user minimum font size or a third label line):

1. The heading and its exact count are never clipped.
2. The caption clips to one line with an ellipsis. If no line remains, it is
   hidden. Its text stays in the station's accessible name and in the task
   list.
3. Label names clip to two lines with an ellipsis. The full label names stay
   in the accessible name.
4. The preview shows fewer token rows. The last visible row stays the "+N
   more" control while any task is hidden, and N counts every hidden task.

Station content never overflows the box. On a narrow screen the map keeps this
size and scrolls horizontally. The mockup shows a crowded Queued station,
selected, with its task list open, and the largest case in Awaiting review.

## Design language

### Layers

| Layer | Value | Use |
|---|---|---|
| L0 backdrop | `#0A0B0D`, with one soft radial light pool | The page. Never patterned. |
| L1 content surface | `#131417`, radius 24, a 1px top highlight | The map and the lists. |
| L2 module | White at 3.5% over the surface, a white line at 8%, radius 16 | Stations and readouts. |
| L3 floating glass | Graphite at 55% with a 24px blur, and an opaque fallback | The toolbar, sheets and notices only. |

### Color

| Role | Value | Contrast on the surface |
|---|---|---|
| Primary text, live light, your-turn marker | `#F2F2F0` | about 16:1 |
| Secondary text | `#A3A3A8` | 7.3:1 |
| Decoration only, never text | `#6E6E74` | not used for text |
| Signal, alarms only | `#FF7A1A` | about 7:1 |

Every state has a shape and a word, so color is never the only cue.

### Type

The page uses the system font: San Francisco on Apple devices and Segoe UI on
Windows. Numbers, task IDs and exact label names use the system monospace. The
page loads no web fonts.

| Style | Size and line height | Weight |
|---|---|---|
| Large title | 34/40 | bold, −2% tracking |
| Title | 22/28 | semibold |
| Headline | 15/20 | semibold |
| Body | 14/20 | regular |
| Caption | 12/16 | medium |
| Label | 11/14, capitals, +8% tracking | semibold |

### Shape and spacing

Corner radii are 24 for surfaces, 16 for modules, 10 for tokens, and a pill for
controls. A nested element near an edge takes the outer radius minus its inset,
so curves stay parallel. Spacing steps are 4, 8, 12, 16, 24 and 32.

### Status grammar

Each state has a marker shape and a word. For [planning states][plan-state],
see [Goal markers and counts](#goal-markers-and-counts). The
[component inventory, section 4](mission-control-components.md#4-status-vocabulary)
owns the pipeline states, their rules and their words, and
[section 4.6](mission-control-components.md#46-what-counts-as-an-alarm) owns
which states are alarms.

| State | Marker |
|---|---|
| Last output N min ago | breathing white dot |
| No output observed since launch | still white dot |
| Running, no progress signal | still, dim dot |
| Stalled, Overdue | orange triangle and the quiet time or the deadline |
| Completed result awaiting reconciliation | white ring |
| Engine failed, Exited without accepted completion | grey ring |
| Custody unknown | dotted ring |
| Waiting (a pickup label) | grey ring |
| Recorded provider cooldown observation | dashed ring and recorded end time |
| Your turn | white square and the reason word |
| Attention | orange square |
| Unknown or stale | dotted ring with "?" and the word "Unknown" |

The cooldown marker describes recorded evidence or the provider-wide banner.
It does not mark a queued item as currently blocked.

When a state is an alarm, its marker uses signal orange and the task also
appears in the alarm strip. This includes an Attention flag on an item whose
stage is a your-turn state: the map token takes the orange Attention marker,
not the white your-turn marker, and its station takes the alarm border.

### Motion

| Motion | Duration | Rule |
|---|---|---|
| Feedback | 160 ms | Hover and press. Ease out. |
| Entrance | 600 ms | Panels rise in once on load, 60 ms apart. |
| Handoff | 280 ms | A token glides to its new station once, only after a confirmed handoff event. |
| Live signal | 2.4 s loop | Breathing only on the "Last output N min ago" state ([section 4.3](mission-control-components.md#43-engine-condition-this-machine-only), row 9). |
| Pause | toolbar control | "Pause motion" stops decorative animation loops. While paused, it reads "Resume motion" and shows a pressed state. Reduced Motion also suppresses decoration. Neither control stops data refresh, a pipeline loop or an engine. |

The page has no blinking and no travelling lights. The pipeline does not stream
work along the map's edges, so the map must not suggest that it does.

### Accessibility

- Text contrast is at least 4.5:1. Secondary text is 7.3:1 on the surface.
- Every marker has a visible word. Markers are `aria-hidden`; the word carries
  the meaning.
- Controls are real buttons with a visible focus ring and a 36px or larger hit
  area. One exception applies: map tokens and the "+N more" control are 28px
  high, so that three rows fit in a fixed station. They are separated by 6px
  gaps and do not overlap, so they meet the 24px minimum of WCAG 2.2 success
  criterion 2.5.8. The same task opens from its station's task list, whose
  rows meet the 36px rule.
- Updates are announced once, when a state changes, never on every poll.
- On a narrow screen, scroll wide maps inside the work region. Stack lists
  and open detail as a bottom sheet.
- Both mockups are visual samples only. Build the semantics and keyboard
  interactions from the [component inventory](mission-control-components.md#3-component-inventory).

### Avoid

- Data the pipeline does not record, such as output history, loop health or a
  queue position.
- Words that overclaim: "healthy", "working", "next in 1:42".
- Color on a normal state, or orange on anything but an alarm.
- Glass on content, such as the map or the lists.
- Looping motion without a pause control.
- A state shown by color alone.

## Decisions and deferred work

- **Review deadline and stall limit (shipped in #115).** The reviewer writes a
  heartbeat and records `stall_seconds`, and all three stage deadlines default
  to 3600 seconds. Startup rejects a stall limit at or above any stage
  deadline. A reviewer marker written before the upgrade has no
  `stall_seconds`; the shared helper judges it with the default thresholds from
  the heartbeat or dispatch clock.
- **Light theme.** Not designed yet.
- **No actions.** Mission Control is read-only, so the Phase 2 actions of
  earlier drafts are withdrawn. Loop stopping is not planned; #117 shipped
  read-only process observation and #120 provides no actions.
