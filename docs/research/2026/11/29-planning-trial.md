# Manual planning trial

Historical observations from 29 November and 6 December 2026. See the
[planning design](../../../designs/2026/11/planning-and-dependencies.md) for the proposed rules.

On 2026-11-29, this repository's open issues were grouped by hand into Goals,
using the labels and links of the earlier revision. The trial version of `tick` did
not support these relationships.

| Goal | Priority | Sub-issues | Blocked-by links |
|---|---|---|---|
| #146 Faster CI feedback | P0 | #143, #144 | None |
| #147 Mission Control monitor | P1 | #116, #119, #120, #121 | #120 by #116 and #121 |
| #148 Independence release gate | P2 | #18, #19, #34, #77, #124 | #19 by #34. #18 and #124 by #19. |
| #149 Safe beyond one operator and one repository | `backlog` | #21, #31, #35, #36, #41 | #36 by #35. #31 by #21. |
| #150 Reconciliation refactor | `backlog` | #28, #38, #145 | #145 by #28 and #38 |

On 6 Dec 2026, #146, #150, and #39 were closed, and no open issue or PR
carried `ai:blocked`. Goals #163, #164, #165, and #169 held the proposal of
the planning proposal at `ai:proposed`. The December revision treated
`backlog` and `priority:*` as user labels that could stay on the issues.

**Tick behavior during the trial**

- `ai:planned`, `ai:proposed`, and `ai:goal` were unknown `ai:` labels. No
  dispatch query selected an item that carries only unknown `ai:` labels, so
  these issues stayed parked.
- `tick` dispatched only `ai:available` issues.
- `tick` ignored `backlog`, the `priority:*` labels, sub-issues, and `blockedBy`
  links, and it closed no Goal.

The operator used GitHub Goal pages, the Blocked badge and the search
`gh issue list --search 'is:open label:ai:planned -is:blocked'`, which lists the
planned issues with no open blocker. On 6 Dec 2026 it listed #19, #77, #116,
and #119. To confirm a start, the operator added `ai:available` and then removed
`ai:planned`. The trial version did not check blockers, so the operator confirmed
only an issue that this search listed.
