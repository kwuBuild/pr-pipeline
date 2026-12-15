# Documentation index

Start with the [project README](../README.md) for installation and a first run.
The guides and references below describe this branch. Check the
[changelog](../CHANGELOG.md) for your installed version.

## Run the pipeline

| Task | Read |
| --- | --- |
| Connect a target repository | [Setup](../skills/setup/SKILL.md) |
| Configure, start or stop a run | [Operator guide](../skills/tick/README.md) |
| Inspect the queue and local workers | [Status](../skills/status/SKILL.md) |
| Diagnose a failure or recover interrupted work | [Diagnostics](../skills/tick/DEBUG.md) |

## Understand current behavior

- [Architecture](architecture/overview.md) explains who owns each decision and why.
- [Pipeline internals](reference/pr-pipeline-internals.md) maps those decisions to code.
- [Reviewer report contract](reference/reviewer-report-contract.md) defines review scope and evidence.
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
- [Interactive planning decision](decisions/2026/12/06-interactive-planning.md) explains why the operator controls starts.
- [Mission Control](designs/2026/11/mission-control/design.md) describes the monitor and Goals views.
  Its [component inventory](designs/2026/11/mission-control/components.md) defines data sources and display rules.

## Read trial records

- [22 November 2026 · Codex write stages](research/2026/11/22-codex-write-stage-validation.md) records one host's implementation and repair trial.
- [29 November 2026 · Manual planning](research/2026/11/29-planning-trial.md) records the original Goal groupings and a December follow-up.
