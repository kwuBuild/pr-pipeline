# Documentation index

Start with the [project README](../README.md) for installation and a first run.
The guides and references below describe this branch. Check the
[changelog](../CHANGELOG.md) for your installed version.

## Run the pipeline

| Task | Read |
| --- | --- |
| Connect a target repository | [Setup](../skills/setup/SKILL.md) |
| Configure, start or stop a run | [Operator guide](../skills/tick/README.md) |
| Choose stable or edge, update or roll back | [Release channels](../skills/tick/README.md#release-channels) |
| Inspect the queue and local workers | [Status](../skills/status/SKILL.md) |
| Monitor the pipeline in a local browser | [Mission Control](../skills/status/MONITOR.md) |
| Diagnose a failure or recover interrupted work | [Diagnostics](../skills/tick/DEBUG.md) |

## Understand current behavior

Start with the [architecture overview](architecture/overview.md) for a walkthrough
from issue pickup to human review.

| Question | Reference |
| --- | --- |
| What can run next, and when does the loop stop? | [Control plane](architecture/control-plane.md) |
| Which records prove that a worker finished? | [Data flow](architecture/data-flow.md) |
| How does each worker receive instructions and start? | [Engine execution](architecture/engine-execution.md) |
| Who controls credentials, permissions and settings? | [Security](architecture/security.md) |

- [Pipeline internals](reference/pr-pipeline-internals.md) maps those decisions to code.
- [Reviewer report contract](reference/reviewer-report-contract.md) defines review scope and evidence,
  and the [triage of follow-ups](reference/reviewer-report-contract.md#follow-up-triage) into draft issues.
- [Dashboard snapshots](../skills/status/SNAPSHOT.md), [events](../skills/status/EVENTS.md),
  [loop status](../skills/status/LOOP-STATUS.md) and [configuration export](../skills/status/CONFIG.md)
  describe the data available to monitoring tools.

## Contribute and release

- [PR guidelines](guides/pr-guidelines.md) cover issues, reviews and workflow labels.
- [Commit guidelines](guides/commit-guidelines.md) explain how to prepare history.
- [Release process](guides/release-process.md) covers versioning and validation.

## Explore design intent

Designs describe intended behavior. Check [GitHub issues](https://github.com/kwuBuild/pr-pipeline/issues)
for delivery status.

- [Plugin distribution](designs/2026/09/plugin-distribution.md) defines trust boundaries and independence criteria.
- [Planning and dependencies](designs/2026/11/planning-and-dependencies.md) proposes how Goals, blockers and operator approval interact.
- [Interactive planning decision](decisions/2026/12/interactive-planning.md) explains why the operator controls starts.
- [Release channels decision](decisions/2026/12/release-channels.md) explains where edge and stable revisions live and what verifies them.
- [Local mode](designs/2026/12/local-mode.md) proposes keeping the `ai:` labels on the operator's computer for shared repositories.
  Its [decision record](decisions/2026/12/local-labels.md) lists the exceptions to earlier rules.
- [Mission Control](designs/2026/11/mission-control/design.md) describes the monitor and Goals views.
  Its [component inventory](designs/2026/11/mission-control/components.md) defines data sources and display rules.
- [Mission Control visual language decision](decisions/2026/12/mission-control-visual-language.md) explains the two Goals drawings and the color rule.

## Read trial records

- [22 November 2026 · Codex write stages](research/2026/11/codex-write-stage-validation.md) records one host's implementation and repair trial.
- [29 November 2026 · Manual planning](research/2026/11/planning-trial.md) records the original Goal groupings and a December follow-up.
