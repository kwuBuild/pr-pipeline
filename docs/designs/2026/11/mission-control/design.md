# Mission Control Design

Mission Control is a planned local web page. It shows the operator how far
each Goal has progressed, what blocks the work and where tasks are in the
pipeline. Alarms remain visible in every view.

This document owns the layout and visual language. The [component
inventory](components.md) owns the data sources, pipeline
stages and accessibility requirements. [Planning design §2.4][plan-state]
owns all Goal and issue states, grouping and counts.

Open the [sample page](mockup.html) in a browser. It holds both views with
fixed data and needs no build or network. Add `?example` to the address to see
the same page with agents working and one overdue. The sample settles the look.
Where it differs from this document, this document decides.
The [visual language decision](../../../../decisions/2026/12/mission-control-visual-language.md)
records why the owner chose this layout and what the reviews found.

## Scope

Mission Control is a read-only monitor. It spends no model tokens and makes no
writes. The operator acts on GitHub or in an interactive session. The actions
of earlier drafts are withdrawn
([component inventory, section 5](components.md#5-withdrawn-actions)).

The [Pipeline map](#pipeline-map) and the [Goals view](#goals-view) share one
page, one color rule and one collector. Include the [stage reads](components.md#42-stage-github-labels)
for planning labels and the [Goals inputs](components.md#collector-inputs).

The page uses GitHub data and the pipeline's own classifications from
[`skills/status/SKILL.md`](../../../../../skills/status/SKILL.md) and
[`skills/status/EVENTS.md`](../../../../../skills/status/EVENTS.md).
The component inventory covers unknown and stale data
([section 4.7](components.md#47-unknown-and-stale-data)) and
limitations of the available signals
([section 6](components.md#6-data-gaps)).

## Principles

1. **Truth before polish.** Name missing or old evidence. Keep it distinct
   from a confirmed empty result.
2. **Clear at one glance.** Each color has one meaning in every view
   ([Color](#color)). Most of the page is grey, so blue and orange stand out.
   A word names the state of every current or blocked item.
3. **Content first, depth for hierarchy.** The map and the lists sit on solid
   surfaces. Frosted glass is used only for floating controls. Each layer up
   adds light, not heavier borders.
4. **Motion reports real change.** A breathing light follows the heartbeat-backed
   state in [component section 4.3](components.md#43-engine-condition-this-machine-only).
   A token glides only after a confirmed handoff event. Every decorative
   animation loop can be paused.

These principles borrow the approach of Apple's Human Interface Guidelines
(content first, depth for hierarchy, purposeful motion). The page does not copy
Apple's interface components or materials.

## Page layout

The page has two views, **Goals** and **Pipeline**. A switch beside the name
changes the view and marks the current one. The regions appear in this order:

| Order | Region | Goals | Pipeline |
|---|---|---|---|
| 1 | Header | Name, repository, view switch, search. The status line gives the loop state, the agents working on this machine, the last tick, the next tick, the alarm count, the GitHub read time and what this loop takes. | Same |
| 2 | Alarm strip | One line for each alarm, or "Cannot check" when a failed source prevents an alarm check. Hidden when there is no alarm and every source is current. It never shows "No alarms" text. | Same |
| 3 | Work | [Goals](#goals-view), in Simple or Architect | [Pipeline map](#pipeline-map) |
| 4 | Your turn | Ready for you, Planned, and every other item that waits for the operator, grouped by reason. It stays above the agents, because it matters most when many agents work. | Same |
| 5 | Agents working | Not shown. The Goals drawing marks these items. | Each local agent with its stage, title, progress verdict and deadline. Hidden when no agent runs here. |
| 6 | Done | Issues closed as completed in the last 24 hours | Same |
| 7 | Recent events | Not shown | The newest events from the local event log |
| 8 | Sources | The freshness of each source and the start of the retained history | Same |

The [selected item](#selected-item) opens in a panel at the bottom of the window,
over any region. The summary "no agent working on this machine" never claims that
nothing runs elsewhere. The [component inventory](components.md#2-information-architecture)
maps each component to these regions.

### Links between the views

The address holds the view and the selected item, for example `#goals/176`,
`#pipeline/176` or `#goals/g147` for a Goal. The switch keeps the selection, so
the operator can see one item in both views. Back and Forward work. An item's
detail also links to the other view.

### Search

Search accepts an issue number, a PR number, a title or a Goal title. `/` moves
the focus to it, the arrow keys move through the results, Enter opens one and
Escape closes the list. The list covers everything under it, so a click cannot
reach the page behind. Each result shows its number, title, state and Goal. A
search also finds backlog items. Opening one shows the backlog.

### Selected item

Select an item in any list, map or drawing to open its detail. The page keeps its
place. It scrolls only when the panel would cover the item. Closing the panel
returns the focus to the item. The detail shows:

1. The state, the review round and whether it is a re-review.
2. The issue title, the issue and PR numbers, the Goal, and the PR's own title
   when there is one. Lists and drawings use the issue title in both views.
3. A warning when something is in the way: "Don't merge yet, conflicts with
   main", "Overdue", or the reason and actor for a label problem.
4. "Not in this loop, so it won't be picked up", when the loop's recorded scope
   leaves the item out.
5. The first paragraph of the PR body's Summary, or of the issue's Summary when
   there is no PR, as plain text. Leave it out when there is none.
6. For a PR, the changed files, added and removed lines, and check results.
7. **Open PR**, **Issue**, **Copy start command** for a Planned issue, and
   **Show in Goals** or, for an item on the map, **Show in Pipeline**.
8. The item's history, **Waits for**, **Unblocks**, the last agent
   and the exact labels.

**Copy start command** copies the two label commands from the
[planning design](../planning-and-dependencies.md#21-label-rules). The operator
runs them in a terminal. When the running loop takes only listed work, the copied
text also adds the issue to that loop with
[`enqueue`](../../../../../skills/tick/README.md#add-work-to-a-running-list). The
page itself writes nothing.

A Goal's detail shows its progress and every sub-issue with its state, including
the ones in the backlog. In the Pipeline view, selecting a Goal dims the tokens
that belong to other Goals.

## Goals view

The Goals view answers three questions for each Goal: how far it is, what is
happening now, and what comes later. [Planning design §2.4][plan-state] decides
every state and count. This section decides how they look.

The operator chooses one of two drawings of the same data. The page remembers
the choice on that browser.

| Drawing | Use |
|---|---|
| **Simple** (default) | A line for each Goal, like a transit map. It is the faster one to read and shows how Goals depend on each other. |
| **Architect** | A model for each Goal, in which every issue is a building at its stage of construction. It gives the product its own look. |

Both show the same items, words, order and colors. Selecting an item does the
same thing in both.

### Goal order

1. A Goal that other Goals wait for comes before them.
2. Then Goals with an item that is your turn.
3. Then Goals with other current work.
4. Then the rest, by number.
5. **No Goal** is last. It holds the standalone issues and PRs.

### Simple

Read each line from left to right:

| Part | Content |
|---|---|
| Name | The Goal's title and "5 of 7 done", with "2 in backlog" when it applies |
| **Done** | A small check for each completed issue, with its number |
| **Now** | A card for each item that is with the operator or with the agents. When a Goal has no such item, its first Blocked issue takes the card, so the Goal says why it is not moving. A card shows the marker, title, state, issue and PR numbers, and facts such as "9 of 40 min", "re-review" or "not in this loop". |
| **Later** | A marker and number for every other open issue. The title shows on hover and focus. |

- A card sits on its Goal's line. The line ends at the left edge and starts
  again at the right edge, so it never crosses the text. A title takes up to two
  lines. The state and warnings are never cut.
- A solid line joins items inside a Goal in dependency order. A dotted arrow
  joins a blocker to an issue in another Goal. Remove a link that a longer path
  already implies.
- **No Goal** puts its cards in a grid, because its items share no line. Its
  Proposed and No plan issues stay in the **Later** columns.
- The marker has one sign for each kind of work: dots for Queued, a pencil for
  Implementing, a magnifier for review and a turning arrow for fixes. A filled
  disc is happening now, ready or done. A grey ring waits.
- On a phone, each Goal's line comes first and its cards sit under it.

### Architect

Each Goal is a tray that holds one building for each issue. The building shows
the stage:

| State | Building |
|---|---|
| Done | Solid grey building |
| Ready for you | Solid blue building with light windows |
| Don't merge yet | Grey building split by an orange band |
| Planned | Flat blue plan |
| Blocked | Flat plot with a striped orange barrier |
| Queued | Short stack of grey slabs |
| Implementing | White frame under construction |
| Awaiting review | See-through grey outline of a whole building |
| Reviewing | The same outline in white with one bright floor, where the reviewer is |
| Waiting for fixer, Fixing | The same outline with one corner missing, white while an agent fixes it |
| Proposed | Faint outline of a plan |
| No plan | Faint corner marks |
| Backlog | Faint dashed plot |

- Always write the number and state beside every item that is current or
  blocked, such as "#176 Blocked, waits for #155". Shape alone does not separate
  every state here: without color, Ready for you looks like Done. Write only the number beside the others.
  A completed building shows its number on hover and focus.
- A building's shape comes from its issue number, so it stays the same between
  visits. Its height grows with the number of issues that depend on it, up to a
  limit. Neither one is a state.
- Draw dependency lines when an item is selected, hovered or focused.

### Backlog

The backlog is hidden by default. The heading says what is hidden, for example
"Backlog hidden: 4 Goals, 17 issues", beside a **Show** button. A Goal is hidden
when it carries `backlog` and none of its issues is current. The Goal's own
count always names its backlog issues, so hiding them never changes progress.

### Missing data

Follow [§2.4, Complete reads][plan-state]. The examples below show the visible
result:

| Result | Visible treatment | Count example |
|---|---|---|
| Unavailable | Keep the Goal's name. Replace its line or tray and its progress with a dotted ring and **Unavailable**. Name the failed read in the detail. | **— unknown** for each affected total ([inventory §4.7](components.md#47-unknown-and-stale-data)). Keep independent counts. |
| Edges unavailable | Keep the issue at the end of its line with **Edges unavailable**. Do not guess its place. | None |
| Readiness unknown | A dotted grey ring with **?** and **Readiness unknown**. The detail names the failed read. | It counts as neither blocked, planned nor queued. |
| Not sure | An orange marker and **Not sure**. The detail names each blocker that cannot be read. | It counts in Your turn. |

[plan-state]: ../planning-and-dependencies.md#24-how-a-view-shows-plan-state

## Pipeline map

The map has one station for each stage in the
[component inventory, section 4.2](components.md#42-stage-github-labels),
which owns the label for each stage. Each station shows its exact GitHub label
names, the exact count of its tasks, and a bounded preview of their tokens
([Crowded stations](#crowded-stations)). Section 4.2 places unsupported,
conflicting and parked items outside the stations. They appear in Your turn.
Planning items appear in the [Goals view](#goals-view).

The stations sit on a grid of five columns and two rows:

| Row | Column 1 | Column 2 | Column 3 | Column 4 | Column 5 |
|---|---|---|---|---|---|
| 1 | Queued | Implementing | Awaiting review | Reviewing | Ready for you |
| 2 | Needs decision | (empty) | Fixing | Waiting for fixer | Round limit |

The map draws these transitions as arrows:

1. Queued to Implementing, when an engine is dispatched.
2. Implementing to Awaiting review, when the PR is opened.
3. Awaiting review to Reviewing, when a reviewer is dispatched.
4. Reviewing to Ready for you, when the review approves.
5. Reviewing to Waiting for fixer, when the review requests changes.
6. Waiting for fixer to Fixing, when a fixer is dispatched.
7. Fixing to Awaiting review, when the fix is pushed and the PR is labeled
   `ai:revised`.

The map does not draw an arrow into Needs decision or Round limit:

- A human hold can apply at any stage, so the hold station sits apart with the
  label "An agent can stop at any stage and ask you".
- More than one path sets the round limit, so its station carries the caption
  "Stops after 5 rounds", with the configured limit, instead of an arrow.
  Section 4.2 owns when the label is set.

An item token shows the issue number (`#131`) or the PR number (`PR 151`) and
one short fact: the review round ("round 3/5"), "re-review", the minutes that an
agent has worked, "overdue" or "conflicts". It carries no title, so that a
station stays compact. The title is in the token's accessible name and tooltip,
and in every list and detail. The component inventory owns the token states, the
title rule and the issue-to-PR grouping
([S2](components.md#3a-shared-parts),
[section 4.2](components.md#42-stage-github-labels)).

| Token | Meaning |
|---|---|
| Blue fill | Your turn |
| Orange outline | Something is in the way: conflicts, overdue, or a label problem |
| White outline and a white dot | An agent is working on it now |
| Grey fill | Waiting for the next tick |
| No fill, grey text | Not in this loop, so it won't be picked up |

A color key above the map names the token kinds that are on the page. The
station count is the exact total and stays white, because one station can hold
both safe and blocked items. The text beside **Ready for you** in Your turn
separates them, for example "2 to merge, 1 in the way".

A PR that conflicts with its base keeps its station, because its label has not
changed. It never looks ready to merge: its token and its row are orange, and
its **Open PR** button is not blue. Read the conflict from GitHub's `mergeable`
field. When GitHub has not computed it, show "Merge check unknown" in the row.

### Crowded stations

Every station has a fixed size, so the map and its arrows do not move when a
count changes:

1. A station in the first row shows up to five tokens. A station in the second
   row shows up to two. Each token has its own row.
2. When there are more, the last row is a "+N more" control. Activate it to open
   the full list with titles.
3. Tokens follow the Task list's default order
   ([C8](components.md#3b-monitor-components)), so alarms come first. Inside one
   class, items that this loop can take come before the others.
4. When hidden items include alarms, the control names them, for example
   "+5 more, 2 alarms". The alarm strip lists every alarm, so a preview never
   hides one.
5. Text never overflows a station. When text is larger, shorten in this order:
   the caption, the label names, then the number of tokens. The name and the
   exact count are never cut. The accessible name keeps the full text.

The five columns narrow with the window. Below 1060 px, the stations become one
list in stage order without arrows, so no stage is ever out of sight. An empty
station shrinks to one line. The color key stays.

## Design language

### Layers

| Layer | Value | Use |
|---|---|---|
| L0 backdrop | `#0A0B0D`, with one soft radial light pool | The page. Never patterned. |
| L1 content surface | `#131417`, radius 24, a 1px top highlight | The map and the lists. |
| L2 module | White at 3.5% over the surface, a white line at 8%, radius 16 | Stations and readouts. |
| L3 floating glass | Graphite at 55% with a 24px blur, and an opaque fallback | The header, the search results and the detail panel only. |

### Color

Each color answers one question. The rule is the same in the Pipeline, in both
Goals drawings, in the lists and in the detail:

| Color | Meaning | Value |
|---|---|---|
| Blue | Your turn | Fill `#2F6BF2` with white text (4.6:1). Text and lines `#7FABFF` (about 8:1). |
| Orange | Something is in the way | `#FF9147` (about 8:1) |
| White | An agent is working now. Also primary text. | `#F2F2F0` (about 16:1) |
| Grey | Waiting or done. Also secondary text. | `#A3A3A8` for text (7.3:1). Darker greys are for shapes only. |
| Black | Background | See [Layers](#layers) |

- **When two colors apply, orange wins.** A PR that is ready but conflicts with
  main is orange.
- **Orange covers alarms and blocked work.** An alarm also appears in the alarm
  strip and in the header count. Blocked work does not. The words separate them.
  [Section 4.6](components.md#46-what-counts-as-an-alarm) decides what is an
  alarm.
- Blue marks items and the control that acts on them. The view switches, links
  and focus rings are white or grey.
- Do not add another color. A new state must use one of these meanings.
- Color is never the only cue. Simple gives each state its own marker. Architect
  depends on the [written state](#architect).

### State words

The page uses the pipeline's own words. [Planning design §2.4][plan-state]
decides which row applies.

| Word on the page | §2.4 issue row, or stage | Color |
|---|---|---|
| Done | 1 | Grey |
| Ready for you | `ai:ready-for-human` | Blue, or orange with "Don't merge yet" when it conflicts |
| Needs decision, Round limit | 3, and the matching stages | Blue |
| Planned | 13 | Blue |
| Check labels | 4, 7, 8 and 15 | Orange |
| Not sure | 12 | Orange |
| Blocked | 11 | Orange |
| Queued, Awaiting review, Waiting for fixer | 14, and the matching stages | Grey |
| Implementing, Reviewing, Fixing | The matching stages | White, or orange when overdue or stalled |
| Readiness unknown | 10 | Grey |
| Proposed | 9 | Grey |
| Backlog, No plan | 16 | Grey |

White needs evidence of an agent on this machine. An item at Implementing,
Reviewing or Fixing with no local agent is grey, with "Custody unknown"
([section 4.3](components.md#43-engine-condition-this-machine-only), row 12).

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

Each state has a marker shape and a word. The tables for
[Simple](#simple), [Architect](#architect) and the
[map tokens](#pipeline-map) own the shapes in each drawing.
The [component inventory, section 4](components.md#4-status-vocabulary)
owns the pipeline states, their rules and their words, and
[section 4.6](components.md#46-what-counts-as-an-alarm) owns
which states are alarms. The agent list, sources and detail use these markers:

| State | Marker |
|---|---|
| Last output N min ago | breathing white dot |
| No output observed since launch | still white dot |
| Running, no progress signal | still, dim dot |
| Stalled, Overdue | orange dot, with the quiet time or the deadline |
| Completed result awaiting reconciliation | white ring |
| Engine failed, Exited without accepted completion | grey ring |
| Custody unknown | dotted ring |
| Waiting (a pickup label) | grey ring |
| Recorded provider cooldown observation | dashed ring and recorded end time |
| Attention | orange square |
| Unknown or stale | dotted ring with "?" and the word "Unknown" |

The cooldown marker describes recorded evidence or the provider-wide banner.
It does not mark a queued item as currently blocked.

An alarm colors its token, its time and its progress bar. The rest of its row
and its station stay neutral, so one alarm does not color the whole page. The
[alarm strip](#page-layout) names the item. An Attention flag on an item whose
stage is your turn shows orange, not blue.

### Motion

| Motion | Duration | Rule |
|---|---|---|
| Feedback | 160 ms | Hover and press. Ease out. |
| Entrance | 600 ms | Panels rise in once on load, 60 ms apart. |
| Handoff | 280 ms | A token glides to its new station once, only after a confirmed handoff event. |
| Live signal | 2.4 s loop | Breathing only on the "Last output N min ago" state ([section 4.3](components.md#43-engine-condition-this-machine-only), row 9). |
| Pause | control beside Agents working | "Pause motion" appears while an agent runs, because no other element loops. It stops decorative animation loops. While paused, it reads "Resume motion" and shows a pressed state. Reduced Motion also suppresses decoration. Neither control stops data refresh, a pipeline loop or an engine. |

The page has no blinking and no travelling lights. The pipeline does not stream
work along the map's edges, so the map must not suggest that it does.

### Accessibility

- Text contrast is at least 4.5:1. Secondary text is 7.3:1 on the surface.
- Every current or blocked item shows its state as a word beside the marker.
  Every other marker has its word in the color key, its tooltip and its
  accessible name. Markers are `aria-hidden`.
- Controls are real buttons with a visible focus ring and a 36px or larger hit
  area. One exception applies: map tokens and the "+N more" control are 28px
  high, so that five rows fit in a fixed station. They are separated by 5px
  gaps and do not overlap, so they meet the 24px minimum of WCAG 2.2 success
  criterion 2.5.8. The same task opens from its station's task list, whose
  rows meet the 36px rule.
- Updates are announced once, when a state changes, never on every poll.
- On a narrow screen, stack the stations, cards and lists. The page never scrolls
  sideways.
- The sample page is a visual sample only. Build the semantics and keyboard
  interactions from the [component inventory](components.md#3-component-inventory).

### Avoid

- Data the pipeline does not record, such as output history, loop health or a
  queue position.
- Words that overclaim: "healthy" or "next in 1:42". "Agent working" means that
  a local engine is live, not that it makes progress. Its row gives the progress
  verdict.
- A color outside its [one meaning](#color), such as a blue link or an orange
  heading.
- Glass on content, such as the map or the lists.
- Looping motion without a pause control.
- A state shown by color alone.
- A cut warning, state or number.

## Decisions and deferred work

- **Review deadline and stall limit.** The reviewer writes a
  heartbeat and records `stall_seconds`, and all three stage deadlines default
  to 3600 seconds. Startup rejects a stall limit at or above any stage
  deadline. A reviewer marker written before the upgrade has no
  `stall_seconds`; the shared helper judges it with the default thresholds from
  the heartbeat or dispatch clock.
- **Light theme.** Outside this design.
- **Goals board, plan map and Goal filter.** Withdrawn on 25 December 2026. The
  [visual language decision](../../../../decisions/2026/12/mission-control-visual-language.md)
  gives the reasons.
- **No actions.** Mission Control is read-only, so the Phase 2 actions of
  earlier drafts are withdrawn. Process observation excludes loop control.
