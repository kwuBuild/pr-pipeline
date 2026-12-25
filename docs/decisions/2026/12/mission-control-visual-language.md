# Give Mission Control one color rule and two Goals drawings

Decision made on 25 December 2026 for
[issue #176](https://github.com/kwuBuild/pr-pipeline/issues/176).

## Context

The first Goals design had three work views: a Goals board, a plan map and a
Goal filter on the pipeline map. The owner asked to reimagine it before anyone
built it. The page helps new users decide whether to adopt the pipeline, so it
must be clear at one glance and pleasant to open each day.

The owner reviewed several directions as working prototypes.

## Decision

1. **One page, two views.** Goals and Pipeline share a header, a style and the
   selected item.
2. **Two drawings of the Goals.** Simple is the default and reads like a transit
   map. Architect shows each issue as a building at its stage of construction.
   Both use the same data, words and order.
3. **One color rule.** Blue is your turn. Orange is in the way. White is an agent
   at work. Grey is waiting or done. Black is the background.
4. **The pipeline's own words.** The page says Planned, Proposed and No plan. It
   adds no second vocabulary.
5. **The backlog is hidden by default.** The page always says how much it hides.
6. **The existing dark style stays.** The Goals view adopts the style of the
   pipeline map.

The [design](../../../designs/2026/11/mission-control/design.md) owns the rules
that follow from this decision.

## Alternatives

| Alternative | Why it was not chosen |
|---|---|
| Goals board, plan map and Goal filter | The author proposed one view instead, because the answer to one question was spread over three places. |
| A game-like tree, world or city | The owner liked the idea, but found the drawings dated, busy or childish, and slow to search. |
| A plain list | The owner found it better, but not a page to enjoy each day. |
| A new light style for the pipeline map | The owner found it messier than the existing map. |
| Only one Goals drawing | The owner asked for both. The reviews agreed: Simple suits daily use, and Architect is more memorable. |

## Review evidence

Four AI reviewers that had not seen the work compared the new page with the
existing monitor. Both pages held the same data, and the reviewers did not know
which one was new. Two saw pictures only. Two used both pages in a browser.

- All four preferred the new page.
- The reviewer with a list of daily tasks completed all eight on the new page,
  one of them only in part. That reviewer failed five on the existing page.
- Simple scored higher than Architect for daily use. Architect scored highest
  for appeal.
- They found faults that changed the design. The most serious was a search result
  that opened the wrong item.

The state drawings then changed. Two fresh AI sessions matched each drawing,
without its words, to a list of states. One saw only the color sheets and the
other only the grey sheets:

| Drawing | With color | Without color |
|---|---|---|
| Simple | 12 of 14 | 14 of 14 |
| Architect | 16 of 16 | 8 of 16 |

The two errors in Simple swapped Queued and Proposed. The result for Architect is
why the design requires the written state beside each current or blocked item.

**Limits.** No person outside the project tested the page. The two browser
reviewers could read this workspace's instructions. The match test gave a list of
states to choose from and had one run for each condition. It measured accuracy,
not speed. The browser checks used Chromium only.
