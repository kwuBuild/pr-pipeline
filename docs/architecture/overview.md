# PR pipeline architecture

The pipeline moves work from a GitHub issue through implementation, review
and revision. A human decides what to start and whether to merge. The
controller coordinates the handoffs so the operator can supervise several
pull requests without copying results between agents.

For a first run, see the [operator guide](../../skills/tick/README.md).
For code owners, see [pipeline internals](../reference/pr-pipeline-internals.md).
Use [diagnostics](../../skills/tick/DEBUG.md) to investigate a failed run.

## Architecture

A **tick** is one controller cycle. It collects completed work before
starting new workers. Each worker runs in an assigned Git worktree. Its
result is recorded there. The controller can exit between cycles because the next
tick can read GitHub and the local records again.

```text
    GitHub issues and PRs
         |         ^
   read  |         | publish
         v         |
    +--------------------+
    | 1. Harvest results | <---+
    | 2. Dispatch work   |     |
    +--------------------+     |
              |                |
              v                |
      Worker in worktree       |
              |                |
              +--- result -----+
                   next tick
```

The arrows show how a worker’s result reaches a later tick. A local
dispatch record identifies the worker that this machine started.
A GitHub label tells all operators which stage an item occupies. These
answer different questions. For example, a machine that sees a PR under
review but has no local worker cannot assume that the reviewer died.

## Choose a reference

| Question | Where to look |
| --- | --- |
| What runs next, and when does the loop stop? | [Control plane](control-plane.md) |
| Which records survive a restart, and what proves completion? | [Data flow](data-flow.md) |
| How does a worker receive its prompt and run? | [Engine execution](engine-execution.md) |
| Who controls settings, credentials and worker permissions? | [Security](security.md) |

## Who owns each decision?

- **The operator** selects the target, configures routes and permissions,
  and can hold work for a human decision. See [configuration ownership](security.md#configuration-ownership).
- **GitHub** records issues, branches, pull requests and workflow labels.
  The [state machine](control-plane.md#state-machine) defines transitions.
- **The controller** checks eligibility and local capacity, starts workers,
  validates their results and publishes workflow changes. The controller
  runs from the installation and keeps worktree state in the target.
- **The workers** implement, review or fix the selected change. Each role
  receives a [stage prompt](engine-execution.md#prompt-assembly).
  A worker reports its outcome to the controller.
- **The dashboard** reads local evidence and GitHub state. It cannot
  release a hold or prove that a remote worker has stopped.

## Goals

- Eliminate manual relay between implement, review, and fix stages
- Support 5+ concurrent PRs without proportional developer attention
- Developer only reviews PRs that reach `ai:ready-for-human`
- Drive ticks on a state-aware cadence: poll fast while engines are
  in-flight, back off when idle, and stop at quiescence
- Keep author and reviewer sessions separate. The default Claude/Codex routes
  use different model families; optional Codex writing does not guarantee this.

## Non-Goals

- Multi-repo orchestration (one tick drives one target repository)
- Autonomous merging (human merge gate always)
- A persistent daemon (the native loop exits when its stop condition holds,
  and the status page that it starts exits when nobody views it)
- CAS-style claim logic (single orchestrator)
- CI integration (read `gh pr checks` but don't replace CI)

## Usage

The [tick procedure](../../skills/tick/SKILL.md#run-procedure) covers setup,
preflight and invocation. A typical run follows this sequence.

1. The operator marks an issue ready for pickup with `ai:available`.
2. The operator invokes `/pr-pipeline:tick` for one cycle or starts the
   [native loop](../../skills/tick/README.md#looped-autonomous-polling) for
   unattended operation. The optional [harness loop](../../skills/tick/SKILL.md#running-under-loop)
   schedules separate ticks.
3. The controller harvests completed work before dispatching eligible workers.
   An implementation can produce a PR at `ai:implemented`. Review can return
   the PR for fixes at `ai:changes-requested`. The fixer hands a revision back
   at `ai:revised` for another review.
4. The operator checks GitHub for holds and review outcomes. The
   [status dashboard](../../skills/status/SKILL.md) adds local observations
   such as worker liveness and deadlines.
5. A human reviews the final diff and decides whether to merge.

## End-to-end example

In a normal cycle, the controller runs HARVEST before DISPATCH. HARVEST reaps whatever engines
finished since the last tick (advancing labels); DISPATCH then launches new
engines for whatever is now actionable, up to `max_in_flight`. Engines run
*between* ticks as detached processes; the tick itself never waits on one.

The walkthrough below follows two issues (#50, #51) through the pipeline with
the default `max_in_flight = 3`. "in-flight" is this machine's own dispatch markers — those
classified `live`, `launching`, or `hung`, or whose process group is still
alive — keyed by `(kind, number, stage label)`. A shared `ai:` in-flight label
holds no slot. See [loop and cadence](control-plane.md#loop-and-cadence).

| Tick | HARVEST (reap finished) | DISPATCH (launch new) | State after tick |
|---|---|---|---|
| 1 | nothing in-flight | #50, #51 are `ai:available` → launch 2 implementers, each in its own worktree | #50, #51 `ai:implementing`, 2 in-flight |
| 2 | both still running | at cap-aware idle; nothing new actionable | unchanged, 2 in-flight; wake ~270s |
| 3 | **#50's** `result.json` has `IMPLEMENTATION_COMPLETE` → create PR #100, label `ai:implemented`; #51 still running | PR #100 `ai:implemented` → launch reviewer (Codex) | #100 `ai:reviewing`, #51 `ai:implementing`, 2 in-flight |
| 4 | **both** finished this interval: #51 → PR #101 `ai:implemented`; #100's `review.json` verdict `changes_requested` → post review comment, then label `ai:changes-requested` | #101 → reviewer; #100 → fixer | #100 `ai:fixing`, #101 `ai:reviewing`, 2 in-flight |
| 5 | #100 fixer → `FIXES_PUSHED_RECHECK_NEEDED`, post the fixer-run comment, label `ai:revised`, bump iter→1 | #100 `ai:revised` → reviewer again | #100 `ai:reviewing`, #101 `ai:reviewing` |
| 6 | #100 review → verdict `ready_for_human` → `ai:ready-for-human`; #101 review → verdict `ready_for_human` → `ai:ready-for-human` | nothing actionable | both terminal, **quiescent** → heartbeat ~1800s |

**Two results in tick 4.** The reviewer for PR #100 writes
`.claude/worktrees/pr-100/review.json`. The implementer for issue #51
writes `.claude/worktrees/issue-51/result.json`. Harvest checks the two
records independently. Once both handoffs succeed, dispatch can use the
freed slots for the next review and fix.

## When a handoff fails

| Observation | Controller response |
| --- | --- |
| A worker has written output but its process group is still live | Keep custody until the [completion checks](data-flow.md#file-based-handoff) pass. |
| A label indicates work in flight but no local marker exists | Leave the label alone. See [custody limits](control-plane.md#why-custody-is-not-inferred-and-not-yet-proven). |
| A human places a hold on an item | Respect the hold. Local cleanup still requires evidence that the process has stopped. |
| Another fix would exceed the round budget | Stop automatic repair and signal `ai:max-iterations`. |

The [control plane](control-plane.md#risks-and-mitigations) explains
the recovery decisions. The [data flow](data-flow.md#reviewer-dispatch-marker-lifecycle)
describes what evidence those decisions require.

## Repo strategy

The pipeline was incubated inside its first target repository and now lives in
its own repository as the source of truth. That order was deliberate: the
unknowns were behavioral, not structural — whether the `--output-schema` verdict
capture worked end-to-end against the installed Codex, whether the dynamic
cadence converged instead of thrashing, whether the state machine ever stranded
work, whether spend stayed bounded before the iteration cap. Those are only
answerable by running the loop against real PRs, and that learning cycle was far
cheaper with everything in one repo. Extracting earlier would have forced a
multi-repo abstraction to be designed before anyone knew where the real
target-vs-generic seams were.

Two properties made the extraction cheap when it came, and both are still
load-bearing constraints on new work:

1. **Runtime code lives under `skills/`.** The tick skill carries the `lib/` CLI; the status skill is a
   thin read-only sibling. No pipeline logic is scattered elsewhere.
2. **Nothing target-specific is hard-coded inline.** Verification commands,
   review checklists, and the target's own conventions are configuration or
   prompt-level deferrals — see [ownership](security.md#what-belongs-to-the-target-repo-and-what-belongs-to-the-pipeline). The
   moment a stack name appears in engine or tick logic, the pipeline is
   installable in one repo again.

## Adoption boundaries

The pipeline assumes a single orchestrator per target. Multiple orchestrators
would need an atomic claim protocol. Keep GitHub operations in the Python CLI
where possible so tests can exercise them independently of shell launchers.

Configuration lives outside the plugin install, and the target comes from local Git remotes.
Installation alone does not establish that a foreign repository can complete
a full cycle. The [distribution design](../designs/2026/09/plugin-distribution.md#10-validating-the-independence-claim)
defines the validation criteria. Follow the [independence release gate](https://github.com/kwuBuild/pr-pipeline/issues/148)
for evidence and outstanding work, including the [offline process harness](https://github.com/kwuBuild/pr-pipeline/issues/34).
