# Control plane

The controller decides when work can start, which results it can publish
and when it must stop. Start with the [architecture overview](overview.md)
for the normal path. For specific decisions, see [cadence](#loop-and-cadence),
[stage transitions](#state-machine), [publication](#publication-ordering),
[round accounting](#iteration-counter) and [custody](#why-custody-is-not-inferred-and-not-yet-proven).

## Two-phase tick model

1. **Harvest.** Read [worker evidence](data-flow.md#file-based-handoff),
   reconcile outstanding dispatches and publish validated results. A
   transition here can make a PR eligible for the next stage in this cycle.
2. **Dispatch.** On a full queue, first [close completed Goals](../../skills/tick/README.md#goal-closure).
   Read eligible work from GitHub and apply the admission checks and local
   concurrency limit. The controller records
   a lease before it [launches a worker](engine-execution.md), records the
   process identity and updates the workflow label.

Workers run independently. The controller can collect their results in a
later cycle. The [worked example](overview.md#end-to-end-example) follows
two issues through both phases.

## Loop and cadence

Each tick computes its next wake from the state it observes. The native
`--loop` waits inside the controller process. The optional harness `/loop`
uses `ScheduleWakeup` between invocations. The default cadence uses two
bands to avoid the 300-second prompt-cache boundary.

| State at end of tick | Next wake |
|---|---|
| Target scopes terminal or closed | stop immediately; [target completion rules](../../skills/tick/README.md#target-completion-and-cadence) |
| [Pending fixer confirmation](../../skills/tick/README.md#delayed-fixer-confirmation) | Cap the active wait at 30s during the first minute, then use the active poll |
| ≥1 in-flight slot, including at capacity | 270s, shortened by the nearest actionable deadline |
| No engine in-flight, actionable queue non-empty | ~270s |
| Quiescent: no supervisable engines or actionable work | ~1800s heartbeat |
| Full queue quiescent for N consecutive heartbeats | stop + notify developer |

The values above are the shipped defaults. Operators tune them per repository
(`loop_short_poll_seconds`, `loop_max_poll_seconds`, `loop_heartbeat_seconds`,
`loop_quiescent_stop_after`); the resolver refuses a configured wake of exactly
300s, so the bands keep their purpose. See the
[tick README](../../skills/tick/README.md#deadlines-stall-limits-routing-and-cadence).

In in-process `--loop` mode these intervals are an upper bound rather than a
fixed schedule. Because every tick re-reads full state, an early wake cannot
change what a tick concludes — only when it runs — so the loop waits on a wake
channel that an advisory watcher can signal on engine-completion evidence, an
operator/external `wake-request` file, or a detected engine stall — a `live`
worker whose progress heartbeat has not advanced past its threshold.
The watcher holds no custody and fails open to the timer.
The tick retains its engine child handles and polls them without blocking before
completion scans. This reaps exited children during the idle wait; zombie PIDs
therefore cannot suppress the completion nudge. The
[completion-wake contract](../../skills/tick/README.md#edge-triggered-wake-up-in---loop-mode)
defines the reaping boundary and the unchanged harvest checks.

The first two are nudges and nothing more, so they exist only in `--loop`,
where there is a sleep to shorten. The stall source also *reports* to the
operator, so it is not scoped that way: every tick runs the same scan before
HARVEST, which is what makes the signal exist in the one-shot mode the skill
prescribes. The two callers share on-disk episode memory, serialized by its own
lock, so normal polls do not repeat one stall episode. A report attempt is
checkpointed before the scan advances; an exit before that post-report write
commits retries the attempt on the next scan instead of silently losing a real
stall. The macOS notification remains best effort. Process completion remains
group-aware: wrapper PID death
alone cannot nudge or release custody while a child in the recorded process
group is alive. If that group outlives its deadline after wrapper identity is
lost, the item escalates to a human while the marker and scratch retain custody
and continues to occupy a concurrency slot until group death can be proved. Such
a marker occupies a slot but no longer paces cadence. Both loop paths scan
`live` and `launching` markers under the same identity checks as HARVEST and
admission. They exclude the deadline of an [unstarted implementer](../reference/pr-pipeline-internals.md#issue-dispatch)
while the controller can prove that launch was forbidden. They also exclude an
identity-matched `hung` engine whose termination failed: retrying `EPERM` or an
already-delivered `SIGKILL` at 1s cannot accelerate death, and the wake watcher
nudges within 5s once both PID and group are gone. A fixed past deadline therefore
cannot pin the loop to the overdue floor. A
nudge observes a 10s floor unless the already-scheduled cadence deadline
arrives first, so the cadence decision remains an upper bound. After the
invocation's first tick, only ticks that followed a full-interval wait count
toward the quiescent stop; nudges do not advance the streak. That gate applies
to the persisted streak shared by native and one-shot ticks within each
requested scope. The streak counts qualifying observations, not elapsed time.
Native mode consumes the tick's emitted cadence decision without a second
observation or stop counter.
Targeted runs stop from target completion; quiet heartbeats alone never mark an
unfinished target as done. See the [counter and completion rules](../../skills/tick/README.md#target-completion-and-cadence).
An `--only` list stops on the first quiet tick where every listed item is
settled (terminal, held, closed, or handed off to its closing PR); otherwise it
uses its own quiet streak. A quiet observation requires that no listed item is
dispatchable and that this machine owns no engine, so a list loop never exits
while it owes a harvest. Before emitting a stop, the native controller checks
for [list additions](../../skills/tick/README.md#add-work-to-a-running-list).
If the list grew, it emits an immediate wake for the new scope. This wake
does not count as a quiet heartbeat. See the [dispatch list rules](../../skills/tick/README.md#dispatch-list---only).
The harness `/loop` + `ScheduleWakeup` path has no in-process sleep to interrupt
and stays purely timer-paced.

Concurrency is bounded by the operator's `max_in_flight` cap (shipped default
3, set per target in the operator config): the dispatch phase never
launches beyond it, and the cadence tightens to ~270s while saturated so slots
free promptly. The full queue reaches quiescence when no supervisable engines
or actionable work remain. It then heartbeats slowly and stops at the configured
quiet threshold. Targeted runs use the target completion rule instead. An
`--only` list bounds new launches. HARVEST, stale reconciliation and
occupancy stay global so unlisted engines still free their slots. Both a
positional target and `--only` skip Goal closure.

`_refresh_ready_queue` returns the clean head and target pair for each
checked PR. An incomplete read or failed escalation prevents quiescence.
For [target completion](../../skills/tick/README.md#target-completion-and-cadence),
both positional and list observations compare the current ready PR with
that tick's pairs. They confirm the target tip with an exact ref lookup
on the selected Git remote after reading the PR identity and labels.
A cache entry from an earlier tick cannot establish which PRs this tick checked.

Admission counts **local dispatch markers only** — those classified `live`,
`launching`, or `hung`, or whose process group is still alive — keyed by
`(kind, number, stage label)`. An authoritative `ai:` in-flight label is shared
workflow state, not a pipeline lease: `ai:implementing` is also the documented
manual pickup label, so counting it let stale hand-set labels starve dispatch
permanently. The cap bounds the engines *this* machine launched and can still
see. Issue `#42` and PR `#42` are different processes, as are overlapping review
and fix dispatches for one PR.

A missing dispatch marker leaves the slot free. If the controller cannot
inspect a candidate worktree or its marker, it blocks new launches and reports
unknown occupancy. A corrupt marker or a non-file at the marker path has the
same effect. Recovery opens the marker without waiting for a pipe writer and
checks the file type on the open descriptor. A path can change after the first
check. HARVEST retains uncertain custody and continues with other worktrees.
Admission checks the paths again on the next scan.

The cost of dropping the union is the cross-machine sum: another host's engine
no longer consumes this host's budget. Per-item exclusion is unaffected, because
the label was never an acquisition lock — see the lease → launch → relabel step
under [reviewer dispatch](data-flow.md#reviewer-dispatch-marker-lifecycle).

Loop supervision is intentionally narrower than admission. An occupied item
carrying the `ai:needs-human-decision` hold still consumes its admission
slot, but is excluded from cadence when — and only when — the pipeline has no
pending action on it. That question is answered by *liveness*, not by the
classify state: while the recorded process or its group is alive, the pipeline
still owes the item a harvest, an archive, or a kill, and it is the only party
that can perform any of them. `_pipeline_actionable` carries that bound in one
predicate — alive, and for a `hung` marker only when identity proved `matched` —
and every held shape outside it is discounted, so an unactionable shape added
later needs no new rule. The ones that exist today: an overdue engine whose
identity cannot be proven is alive but unactionable, because the
escalate-and-leave contract forbids signalling a PID that may have been reused;
a pre-spawn lease is never alive and never becomes so, since it records no PID
and `classify_dispatch` pins it at `launching` without consulting the deadline,
so counting it would keep the loop awake permanently; and a markerless hold has
no process to reach at all.

Published, not harvested: the hold forbids advancing the stage, so a result that
finishes under one cannot advance workflow. After process-group death, the tick
prepares evidence, publishes the validated engine outcome, releases only its
in-flight label, and finalizes the archive. `held_result_published` distinguishes
that sequence from an empty-scratch reclaim; a failed post retains all source
custody and logs `held_result_comment_failed` for retry.
The tick resolves holds with one label read per occupied identity, so open and
terminal items share one contract without a `--state all` scan. The cost tracks
occupancy, and occupancy is this machine's dispatch markers alone: manual
`ai:implementing` pickups and the markerless labels reconciliation
deliberately leaves in place hold no slot and are never read here, so the bound is the live marker set
that admission already gates at `max_in_flight`. No local *custody* receipt is
written. The completed-result publication
uses a short-lived comment receipt for replay suppression, but ownership remains
the remote hold plus the source marker until release succeeds. A failed hold read
cannot prove quiescence and keeps the loop warm.

The hold suspends automation custody; it does not transfer the pipeline's own
bookkeeping to the human. When the recorded process group is proven dead, the
tick releases both the scratch and its in-flight label — the label is an
automation receipt, and retaining it past proven death would strand the item at
a pipeline label no tick clears. It would cost no spend cap: destroying
the marker is what returns the slot. The release is ordered before the
archive so a failed remote mutation leaves the marker behind to re-prove death.
The hold label itself is never a target of any mutation.

The interval between ticks affects how quickly the controller observes a
result. An early wake can reduce this delay without changing any decision.

## State machine

GitHub labels are the source of truth for *pipeline stage* and workflow custody.
Local dispatch markers and result files are evidence used to reconcile a paid
process; they never override a human hold. Controller-owned publication receipts
and terminal intents under the worktree root support replay of already-decided
side effects, but they do not authorize engine custody. A lost or recreated item
worktree therefore cannot forge either a stage transition or a human handoff.

The [workflow guidelines](../guides/pr-guidelines.md#workflow-labels) define
the label vocabulary. Setup provisions it for the target. The transient
labels distinguish a queued request from a worker already in flight.
Setup also provisions the [planning labels](../guides/pr-guidelines.md#planning-labels).
The operator uses these labels before dispatch. The dashboard lists them
separately. An incomplete approval that leaves both `ai:planned` and
`ai:available` on an issue cannot start an implementer.

**Issue states (implementation stage):**

| Label | Meaning | Tick action |
|---|---|---|
| `ai:available` | Issue ready for implementation | Dispatch implementer |
| `ai:implementing` | Implementer dispatched | Wait for result |

**PR states (review/fix loop):**

| Label | Meaning | Tick action |
|---|---|---|
| `ai:implemented` | PR raised, awaiting review | Dispatch reviewer |
| `ai:reviewing` | Reviewer dispatched | Wait for result |
| `ai:changes-requested` | Review found blockers or Git confirmed a conflict | Check whether a conflict still requires a fixer |
| `ai:fixing` | Fixer dispatched | Wait for result |
| `ai:revised` | Revision reported, awaiting re-review | Dispatch reviewer |
| `ai:ready-for-human` | Passed AI review | Check mergeability before settlement |

**Escalation states:**

| Label | Meaning |
|---|---|
| `ai:needs-human-decision` | Human hold or a decision beyond the agent’s authority |
| `ai:max-iterations` | Review/fix cycles exceeded threshold (default 5) |

## Transitions

```
issue:ai:available
    ──[tick dispatches implementer]──▶ issue:ai:implementing
    ──[harvest: IMPLEMENTATION_COMPLETE, publication verified]──▶ creates PR with ai:implemented

pr:ai:implemented
    ──[tick dispatches reviewer]──▶ pr:ai:reviewing

pr:ai:reviewing
    ──[harvest: NO_BLOCKERS and clean merge]──▶ pr:ai:ready-for-human
    ──[confirmed merge conflict below round limit]──▶ pr:ai:changes-requested
    ──[harvest: BLOCKERS_FOUND]──▶ pr:ai:changes-requested
    ──[protocol 2 human decision, invalid or oversized report]──▶ pr:ai:needs-human-decision   (archive + explanation; no completed review round)
    ──[harvest: retarget or changed PR head]──▶ pr:ai:implemented|ai:revised   (discard + re-dispatch)
    ──[dead reviewer + dispatch-bound failure envelope]──▶ pr:ai:needs-human-decision   (archive + terminal route; no redispatch)
    ──[dead PID, no result]──▶ pr:ai:implemented|ai:revised   (revert to pre_label + re-dispatch)
    ──[ai:reviewing with missing/corrupt marker]──▶ pr:ai:reviewing   (retained; no proof of custody)

pr:ai:ready-for-human
    ──[in-scope tick confirms a conflict]──▶ pr:ai:changes-requested

pr:ai:changes-requested
    ──[conflict alone prompted pickup and the merge is now clean]──▶ pr:ai:ready-for-human
    ──[tick dispatches fixer]──▶ pr:ai:fixing   (input: latest operator review, or a newer approved comment/submitted review)

pr:ai:needs-human-decision   (no other ai: label except ai:changes-requested, no local marker)
    ──[unused approved input newer than the last pipeline action, below round cap]──▶ pr:ai:changes-requested   (resume)

pr:ai:fixing
    ──[harvest: FIXES_PUSHED, publication verified]──▶ pr:ai:revised
    ──[harvest: FIXES_PUSHED, publication refused]──▶ pr:ai:needs-human-decision  (owner decision)
    ──[harvest: NO_CHANGES, all findings reasoned, head unchanged]──▶ pr:ai:revised
    ──[harvest: NEEDS_HUMAN]──▶ pr:ai:needs-human-decision
    ──[dead PID, no result]──▶ pr:ai:changes-requested   (revert + re-dispatch)

pr:ai:revised
    ──[tick dispatches reviewer]──▶ pr:ai:reviewing (loops back)
```

The verdict follows the reviewed head and target branch. A new tip on that
branch changes the [merge check](../../skills/tick/README.md#merge-conflicts).
A clean merge preserves either verdict. A conflict uses the same fixer and
round limit as a conflict detected after approval. The resolution commit
gets a fresh review. Required CI checks remain independent.

Before the label edit for an approval, harvest checks the current
discussion. It checks after a successful post and when recovering from
a lost reply. A newer request from an approved author sends the PR to
the fixer even if the merge is clean.

When a conflict or a newer request sends an approved PR to the fixer,
the controller saves `.tick-state/conflict-handoffs/pr-N.json` under
`WT_ROOT` before editing the labels. It binds the repository, PR, head,
target branch and exact review digest to the list of prior
`ai:changes-requested` event IDs. The next addition of that label must
belong to the operator. Reapplying it invalidates the handoff.

For a newer approved request, `approved_request` also binds the source
ID and body digest, even if the merge conflicts too. The same request
must still be current to complete an interrupted edit. If the controller
first sees the request on retry, it adds the two fingerprints to the
original handoff before editing labels. It preserves the direction and
the preceding label events. The check applies even if the earlier edit
added no label or if pickup runs on a later tick. Removing or
replacing that request cannot turn it into a conflict-only handoff that
the controller can reverse. A conflict found on retry does not replace
this proof, including when the round limit applies. The controller then
retains the labels and any review dispatch for the operator.

The controller saves the selected request before posting a limit notice.
At pickup it compares that selection with the live request before checking
the budget, even when the target is clean. If setup asks for a decision,
the controller checks the saved question against the trusted history
before accepting an approved answer. It saves the answer before releasing
the hold. The fixer receipt then takes over the selection.

Before spending a fix round on a ready report, the controller checks the
merge again. Restoring approval requires a clean merge, the original
handoff, the same open PR head and target branch, and confirmation of
the checked tip. The controller checks authenticated conversation comments
and submitted reviews again. A newer approved request goes to the fixer.
An inconclusive read or missing handoff leaves the request in place.

When switching between approval and a request, the controller
saves the source label and the ordered addition events for both labels
in the handoff's `edit` field. This includes a replacement edit that
also removes `ai:reviewing`. If both labels remain after an interruption,
ready refresh must confirm the same
history followed by exactly one addition of the destination. The operator
must own both labels. With no other workflow label or dispatch, refresh
removes only the obsolete label. A conflict or a current request keeps
`ai:changes-requested`. Otherwise the approval stands. Older records
without `edit` can still prove a completed handoff with the request alone.

An interrupted label edit can leave the review source label beside its
destination. Before the edit, harvest records the attempted destination in
`WT_ROOT/.tick-state/review-labels/pr-N.json`. On retry the current merge
check can select a different label. Harvest can remove the earlier destination
only when the record matches this repository, PR, dispatch, head, target
branch, dispatch tip and pickup label. It still requires `ai:reviewing` or
the recorded pickup label. A competing stage or human hold blocks the edit.
The same custody check applies to wrapper failures, stale reverts, escalations
and the attempt cap. With neither source, a review marker grants no
authority over the labels, even if a later stage has two labels.

Before replaying a posted approval, harvest checks for newer requests even
if it lost the post reply. To finish or reverse a partial handoff of an
approval to the fixer, it must also verify the conflict handoff and
operator event described above.
If the source remains beside a review destination and the controller cannot
verify that edit, it retains the marker and terminal intent for retry.
If GitHub rejects an attempt to restore approval, harvest checks the
discussion, target and label ownership again. A confirmed failure uses
the existing attempt counter. At the limit the controller records one
terminal decision and retries that hold. An unconfirmed result leaves
the counter unchanged.
After a successful handoff or terminal archive move, the controller removes
the edit record. A leftover record cannot authorize a different dispatch.

Harvest is **label-driven**, reconciling each PR from both its label and its
marker rather than iterating worktree markers alone. The in-flight labels
(`ai:reviewing`, `ai:fixing`) are deliberately *not* in the dispatch queue's
pickup set, so a process that dies after the label flips would otherwise strand
the PR there permanently; the stale-dispatch recovery below reverts each
in-flight label to its pre-dispatch label so the dispatch phase re-queues it on
the next tick. Because the marker is disposable and the label authoritative,
harvest reconciles every PR in `{labelled ai:reviewing} ∪ {worktree with a
dispatch marker}` and folds the current label into a single tested decision
(`reconcile_dispatch`):

- An `ai:reviewing` PR whose marker is missing or corrupt is invisible to a
  marker-only sweep and is never re-selected by dispatch. It is **not** escalated
  on that basis: markers are machine-local, so a missing one is equally
  consistent with another machine's live dispatch and with a human's manual
  pickup, and escalating on it mass-relabelled healthy work. Reconciliation
  leaves every markerless item alone; the `pr-pipeline:status` dashboard lists
  every open PR and issue by `ai:` label, so a genuinely stranded item is
  visible there for the operator to clear by hand. See
  [Why custody is not inferred, and not yet proven](#why-custody-is-not-inferred-and-not-yet-proven).
- A completed result is harvested whenever the PR is still in pipeline custody —
  `ai:reviewing`, **or** the recorded pre-dispatch label if the post-dispatch
  label edit failed. Without this, a result-gated dedup would let dispatch launch
  a *second* reviewer over the finished result. Dispatch leaves a completed
  reviewer marker to harvest until publication or deliberate discard finishes
  cleanup. If a partial GitHub transition
  leaves multiple `ai:` labels, reconciliation derives custody from the marker's
  in-flight/pre-label pair rather than GitHub's label ordering — for all three
  stages (implement, review, fix), since every stage's harvest converges labels
  the same way. Harvest converges in one `gh edit` mutation (add the target,
  remove every other pipeline label) and verifies the exact remote set before
  deleting scratch; a failed mutation, a verified mismatch, or an unreadable
  confirmation read (logged unverified) all retain the marker for an idempotent
  retry — only a verified read can rule out a hold added concurrently with the
  mutation, and a transition that actually landed completes its bookkeeping
  through the already-converged early return on the next tick. The human hold,
  `ai:needs-human-decision`, outranks the marker: the pipeline only pairs it
  with an in-flight label when its own harvest target is that label, so seeing
  it next to pipeline custody means the hold is *treated as human-set*. It cannot be proven human-set: a dispatched implementer
  or fixer shares the tick's
  GitHub token, so an engine-set label is indistinguishable from a human's down
  to the timeline actor. The engine prompts and `docs/guides/pr-guidelines.md`
  ("Pipeline label authority") close the engine-set route by contract; the
  runtime rule stays **fail closed toward the human**, because a human racing to
  stop a bad run must win. Convergence toward any automation target therefore
  refuses to remove the hold, and a completed marker under a hold is *published,
  not harvested*: after process-group death the tick prepares evidence,
  publishes the validated engine outcome, releases only its in-flight label,
  and finalizes the archive — the exact hold is never mutated. Reconciliation
  does not converge a held item onto `ai:needs-human-decision`: the hold is
  already the human's own writing, and
  converging it would replace that writing with the pipeline's terminal label —
  the authority behavior that was removed. A live or hung engine with dual
  labels keeps custody of its scratch: live defers escalation until the engine
  exits and hung routes to the identity-verified kill path, so evidence is
  archived rather than deleted under a running process. Dispatch applies the
  same rule at pickup: a candidate carrying a hold label next to its
  pre-dispatch label is skipped (never launched), so a hold stops spend before
  it starts, not just at harvest. The pickup queries are label *filters*, not
  eligibility proofs, so before anything mutates — scratch, setup, or a paid
  launch — dispatch point-reads the candidate's complete label set and judges
  it with one pure predicate, `pipeline.resolve_pickup_eligibility`: no hold,
  no in-flight label, no planning label, no stage label for the wrong type
  of item, and **exactly one pickup label counted across every
  stage** for that entity, which must be the calling stage's. A PR with
  both ready and changes requested waits for ready refresh. Counting within
  one stage is not enough: a PR at `ai:implemented` + `ai:changes-requested`
  shows review exactly one of its labels and fix exactly one of its own, so
  both would claim it. An in-flight label is a claim by *some* machine whose
  marker lives on that machine's disk, so a missing local marker cannot
  disprove it; since markerless in-flight items are no longer converged, a
  partial transition (in-flight label added, pickup label not yet removed)
  persists for the life of that engine and keeps matching the pickup query.
  Identities already in the tick's authoritative in-flight set are rejected
  before the read as a cheaper first layer — one list is shared by all three
  dispatchers and appended to on every launch, so it also carries what *this*
  tick already dispatched at an earlier stage — but the point-read is the one
  that holds when GitHub's search index lags the label write. Cadence uses
  the same eligibility rules. Held items, in-flight labels and ambiguous
  pickup labels do not count as actionable work.
  Dispatch and cadence also require that the operator added the
  pickup label on [issues](../../skills/tick/README.md#admission-gate-issue-authors)
  and [PRs](../../skills/tick/README.md#admission-gate-who-added-the-pr-label).
  An issue cannot start if it has sub-issues, an open closing PR or a
  blocker that is open or unreadable. Dispatch repeats these checks just
  before launch.
  The implementer's PR-creation success path
  converges its issue to no pipeline label through the same helper, so a
  partially applied dispatch transition (`ai:implementing` + `ai:available`)
  cannot leave the issue re-dispatchable after its PR exists. Any other sole label means the item has left pipeline custody — a human took over: the
  scratch is cleaned up and the label is never clobbered (a hung process is
  still killed so it cannot pin the cadence). Correspondingly, the dispatch
  dedup blocks on **any** existing marker, not only a result-less one, so
  HARVEST is the sole owner of a marker's lifecycle.

## Publication ordering

Every terminal label transition that *reports an engine
result, or fires before one was launched* publishes its explanation before the
label moves — with two documented exceptions and the open gaps in the
[publication coverage map](../../skills/tick/README.md#escalation-publication-coverage) —
and the post gates the transition: a failed post leaves the label untouched, so
the next tick retries both. What it retains differs by path: the harvest-side
transitions keep their marker and scratch, the ambiguous-marker path keeps the
scratch it could not prove safe to clear, and the setup-failure path removes it —
no engine ran, and a retained lease would be reconciled to the terminal label
before the retry could run. Posting after the relabel would leave a window where
the item shows a new — possibly terminal — label with no stated reason, which is
the audit gap the comment exists to close. This holds for the reviewer verdict
comment, for implementer result escalations, for both terminal fixer outcomes
(`recheck` → `ai:revised`, `escalate` →
`ai:needs-human-decision`), for the transient path's exhaustion escalation, for a
hold found beside a completed result — whose gated mutation is the release of the
pipeline's own in-flight label rather than a move to a terminal one — and for
every pre-launch dispatch escalation. A transient `retry` that reverts to the
pre-dispatch label posts nothing — no outcome has been decided yet.

The scope is load-bearing, not hedging. `ai:needs-human-decision` is still
reachable from transitions the gate does not cover. The publication coverage
map distinguishes implemented gates from unresolved publication gaps, including
invalid legacy reviewer verdicts. Protocol 2 reviewer escalations publish through
the terminal-intent/receipt path. A readable engine result alone does not prove that
its transition publishes an explanation.

The gate holds wherever a failed post can be *bounded*. Transient exhaustion is
the case that makes this explicit: a failed post there discards the prepared
archive and burns a durable attempt, so repeated failure terminates at the
attempt cap instead of retrying the post forever behind a pinned admission slot.

The held completion is bounded by the hold instead of by a counter. It burns no
attempt, so a post that never lands keeps its retained marker — and therefore
its admission slot — indefinitely, with the in-flight label alongside it costing
nothing. That is sound only because the item is already awaiting a human
by construction — the hold is the reason the result is not being harvested — so
the operator resolving it is the release, and the next tick harvests the
completion through the ordinary path. The alternative, releasing custody on a
failed post, is precisely the silent archival this gate was added to end.

The pre-launch dispatch escalations are bounded against the same durable counter,
and they show why gating alone is not enough. Nothing is spent when one fires —
no engine, no admission slot, no marker — so a failed post costs only a held
label and the item waits at its ordinary pickup label. That is precisely the
hazard: an unpostable comment would leave a broken item looking like available
work on every future tick, forever. Burning an attempt per failed post makes the
loop terminate, at which point the label lands unexplained under the same
exemption the attempt cap takes. The counter is the dispatching *stage*'s, not
the entity's, so it is the file that stage's harvest cap reads.

What the landed escalation then retires depends on whether it kept the marker.
The counter is per item, not per purpose, so on the ambiguous-marker path — which
leaves the marker on disk by definition — a mid-retry harvest may be counting
into the same file, and clearing would reset its budget and delay its own
cap-based cleanup of the scratch just retained. That path therefore leaves both
the counter and the harvest's receipt alone, and only the setup-failure path,
which retains nothing, clears.

**Two documented exceptions**, both where nothing is left to bound the retry:

- The **attempt cap** exists because this item's remote writes keep failing, so
  gating its terminal label on one more of them would pin the admission slot
  forever — the outcome the cap was built to prevent.
- The transient path's **attempt-counter write failure** escalates precisely
  because the retry budget could not be persisted; a gated transition would have
  no counter to terminate it.

Both posts are therefore best-effort: the label lands either way and a failure is
logged as `escalation_comment_failed`.

**Silent escalations, stated by complement.** The publishing surface is small and
closed. Exactly three functions in `tick.py` run `gh <entity> comment`:

- `_close_goal` lists the sub-issues before closing a Goal. The
  [marked issue comment](../reference/pr-pipeline-internals.md#goal-closure)
  survives a failed close. On retry the controller corrects a stale list
  in that same comment through GraphQL and verifies the list before closing.
- `_post_review_comment` publishes review verdicts and review-limit notices.
  Reviewer harvest checks the round token before posting a verdict. Both
  reviewer harvest and fixer admission check trusted PR history for the same
  notice before posting. A separate notice keeps the verdict and its finding
  references intact. A retry can post a missing notice without repeating
  the verdict. Before each verdict post, limit notice and label edit, reviewer
  harvest confirms the checked target tip and reads the open PR's head, base
  branch and workflow labels together. The edit uses that label set. A changed
  or uncertain snapshot leaves the marker for reconciliation. A retry checks
  trusted history using the original dispatch tip even if the target moved.
- `_post_harvest_comment` posts engine outcomes and escalations under four receipted
  kinds: `fix-comment` (reviewer and implementer `escalate`, fixer `recheck` and `escalate`),
  `cap-escalation` (new decisions at the attempt cap), `transient-escalation`
  (exhaustion and the counter-write failure), and `dispatch-escalation`
  (setup, policy and ambiguous-marker escalations). A saved fixer escalation
  keeps its `fix-comment` receipt key through the final post at the cap.

**Every other terminal transition publishes nothing.**

That is the durable form of the rule. The silent set was enumerated three times
and undercounted three times — first totalled as four transitions, then as six,
then hand-named as four — because it is large, spread across reconcile, harvest,
and dispatch, and was maintained by hand in three documents at once. Bounding the
publishing side instead is checkable against the source in one pass, so the
complement cannot drift: a new silent path leaves the statement true, and a new
publishing site fails `test_tick_publishes_only_from_documented_sites`.

The escalating side is pinned the other way round, by census:
`test_every_needs_human_transition_is_a_recorded_decision` enumerates every
function that can relabel to `ai:needs-human-decision` and how many such sites it
owns. A new route to the hold label fails until someone records whether it
explains itself, which is the question the previously-silent paths were never
asked.

That census fails *closed*, and has to. Recognising only
`pipeline.LABEL_NEEDS_HUMAN` would have missed both reconcile escalations —
`_reconcile_one` passes the bare string, `_execute_reconcile_actions` a variable
proven equal by an enclosing guard — which is precisely the shape a new silent
path gets written in, since those two are the examples anyone would copy. So a
site passing a *computed* label counts even when it usually resolves to a normal
transition. A false positive costs one recorded line; a false negative is the
accumulating silence the census exists to stop.

Only the *target* label position is read, though, or the classifier would fold
in `from_label` and count every ordinary in-flight relabel. The entries divide
accordingly: sites that provably name the hold label, and sites that pass a
computed one and are counted because the walk cannot rule it out. The second
group includes transitions that are the *opposite* of an escalation —
`_publish_marker_or_revert` reverts to the pre-dispatch label after a confirmed
engine death — so a count there is not evidence of a new silent path.

It also pins the shape of the dispatch phase, where every pre-launch escalation
is funnelled through the two publishing helpers. The one provable site left in
each `_dispatch_one_*` is the post-launch guard, so a *second* provable site
there means a new silent pre-launch path.

**On the third named silent path.** Three silent escalations were originally
named: the dispatch-setup failure, the ambiguous marker, and the stale in-flight
label (`stale_label_escalated`). The first two are closed above. The third no
longer exists to close — `_reconcile_stale_in_flight_labels` now retains every
stale ref and never relabel, because a missing local marker is the steady-state
reading of another machine's live dispatch and cannot prove custody either way.
Its closure condition is therefore met by the two surviving paths plus the
four pre-launch escalations the census found while closing them.

The [silent-transition inventory](../../skills/tick/README.md#silent-transitions)
owns the remaining runtime paths, their evidence locations, and follow-up
ownership. Their recovery requirements differ: a completed engine can publish
its retained outcome, while a possibly live engine still requires custody
checks before cleanup. A missing or invalid result also needs a controller-owned
failure explanation. These gaps cannot all use the implementer result renderer.

## Publication durability

The controller records comment receipts under `WT_ROOT`
alongside `.iter` and `.harvest-evidence`, never inside the item's scratch — a
fixer worktree contains the staged PR, so a tracked file at
the receipt path would forge the "comment landed" proof and let the label move
with nothing published. A receipt is keyed to the run's `dispatch_id` **and** to
the decision it published (target label plus rendered body), because the harvest
point-reads a fresh head and recomputes its decision on every retry: a
dispatch-only key would let a first attempt's escalation comment suppress the
repost while a later attempt lands `ai:revised` under it. Most reports use
at-least-once delivery. A crash between a post and its receipt can cause a
duplicate.

For conflict reports without a matching receipt, harvest checks authenticated
history for the dispatch's `pr-pipeline:merge-conflict` marker. A matching
body proves the comment landed even if GitHub lost the response. A changed
body or unreadable history blocks the handoff. This extra read keeps a retry
from posting another resolution for the same dispatch. The one exception is a
no-change response whose review or approved request then disappears. A single
hold can follow it, because that run published nothing.

The pre-launch `dispatch-escalation` receipt is the one exception to the
`dispatch_id` half, and it inverts the argument above. It has no dispatch to key
to — it fires before a marker exists, or over one whose identity is what could
not be read — and a per-run id would be actively wrong, because every tick
re-attempts the *same* failed setup and would repost under a fresh id. It uses a
constant instead, leaving the decision key to carry the whole contract: the same
failure suppressed, a different one published. That makes it the only kind a
later dispatch cannot fail to match, so unlike the others it must be retired
explicitly rather than aged out by a changing id.

When a ready PR has a confirmed conflict or a fixer fails setup, the
controller saves a separate episode ID before sending the explanation.
The merge cache can be absent, stale or clean. It has no role in this
decision. The `pr-pipeline:conflict-setup` header
binds that ID to the explanation. If GitHub accepts it but the reply is lost,
the next attempt checks authenticated history for the same ID and body.
The controller checks for an accepted notice before reopening a ready PR
or launching a replacement. A new rewrite grant alone cannot release a
pending hold. If the review remains selectable or the notice consumed the
only approved request, the controller still checks the notice against the
local receipt before applying the hold. This also covers a failure to
resolve skills, load settings, get credentials or start Codex. If a label
edit fails before a child starts, the controller clears the unused scratch
lease and keeps the recovery evidence.
If the PR, target tip or explanation no longer matches, the controller
retains the label for retry.
It checks the PR identity and fetched target tip before posting or labeling.
A completed escalation retires the episode. If GitHub accepts the hold
but the response is lost, the controller can still observe the hold at
release. Before releasing it for a fresh approved answer, the controller
retires the setup retry records and keeps the separate publication record.
A later operator reset can produce a new explanation even when the
conflicting commits are unchanged.

Every terminal transition — the attempt cap, transient exhaustion, or a
result-driven stage escalation — records its intent under `WT_ROOT` before any
remote mutation. Its comment states that `ai:needs-human-decision` supersedes
whatever the run itself concluded, so if the relabel or the final archive move
fails the decision has to outlive the tick: the next tick resumes that
transition instead of re-entering ordinary harvest logic, which would otherwise
republish the completed outcome as a held completion under the pipeline's own
terminal label. "Before any remote mutation" includes the stage comment, not
just the relabel: the fixer's run comment names the terminal label, so
publishing it ahead of the record would leave a live explanation with no
recovery owner. The intent is dispatch-bound and typed (`cap`,
`transient_exhausted`, `escalate`), and is retired only after the final archive
move lands — not when the relabel does.

The intent records the decision. The controller checks
[current fixer authority](../../skills/tick/README.md#pending-fixer-escalations)
before each pending escalation post or relabel. A successful comment does
not authorize a new label change. A later workflow owner, hold or completed
handoff suppresses further fixer posts.

Reviewer escalation uses this intent for both protocol 2 notices and silent
legacy results. Only reviewer reconciliation resumes a pending review.
If a protocol 2 notice has no receipt, harvest checks authenticated history
for the exact report or validation notice before posting. Unreadable history
retains the intent. The intent also prevents a failed archive move from
turning the pipeline's own terminal label into a second held-result report.

Before each escalation post and terminal label edit, harvest checks the open
PR's head, target branch and review custody together. This includes the
reviewer's attempt cap. The target tip cannot change the need for a human
decision. A retry that confirms a push or retarget while review still owns
the PR restores the pickup label for a fresh review. Closure or transfer
leaves only local cleanup. A hold permits only the release described below.

The record is controller state that drives a remote mutation, so it is read
back through a closed, kind-specific validator rather than field by field: one
snapshot, every field required and bounded to its own set (a second read of the
same path can disagree with the first, and a defaulted field would execute a
transition nobody decided). Anything the validator rejects — unreadable,
malformed, an unknown kind, a persisted label outside the terminal set — retains
custody for operator inspection instead of falling back to a default path, and
an intent is retired only against a *provable* mismatch: a marker whose dispatch
id cannot be read never retires one.

A recorded relabel or an exact match to the target ends relabeling.
Otherwise the live labels decide whether to retry. The stage can retain
custody under its in-flight label. A fixer can also own its pickup label
when dispatch recorded the marker before changing the labels.
Reviewers also check the recorded pickup label and any
[partial review edit](#transitions) before retrying.
Harvest owns the [missing-report decision](../../skills/tick/README.md#delayed-fixer-confirmation)
even when the dead fixer classifies as `stale`. Dispatch preserves
[unresolved fixer evidence](../../skills/tick/README.md#retained-scratch-and-harvest-evidence)
and pending decisions. A later owner or an empty label set
ends local custody without another label edit. Unreadable labels retain
the decision and scratch.

One source state proves the relabel never ran *and* that it never can: the
in-flight label still present beside a workflow hold. Convergence refuses a hold
by design, so re-attempting it every tick would leave the in-flight label on the
item until the operator lifts the hold — stranding it at a label no tick clears
, though the destroyed marker means it consumes no slot, with no
engine behind it, which is the leak the release exists to prevent. The
transition instead makes the one mutation the hold permits: it releases the
pipeline's own in-flight label and finishes local custody, leaving the exact
hold untouched. This is the same custody rule the held-completion path applies,
reached from the other direction — there the hold is found beside a completed
result, here beside a transition already decided and published. The release is a
gate like any other remote mutation: a failed one retains the marker, the
attempts, the in-flight label, and the intent for the next tick. It carries the
same post-release hold read as the two cleanup releases, so a hold lifted
between the confirmed removal and the archive move puts the in-flight label
back rather than stranding the item with no workflow label — and the restored
label is what lets the following tick read the transition as pending and
converge it as originally decided. The published
comment still names the terminal label the transition decided while the item
carries the operator's hold; both are holds, so the explanation stays true to
what the item now is, and the alternative — a silently pinned slot — was the
worse trade.

The intent write is a required gate — a transition whose decision cannot be
durably recorded is not started at all, because one that starts without a record
and then fails its archive move leaves the next tick with nothing to resume.

## Iteration counter

For [first AI review eligibility](../../skills/tick/README.md#first-ai-review),
`pipeline.has_prior_ai_review` checks trusted review, reviewer escalation
and fixer headers. It also checks the reason in a trusted limit notice.
Only review harvest can report that a review requested changes.
Dispatch also checks [local launch evidence](data-flow.md#reviewer-dispatch-marker-lifecycle).
Approved human requests can consume the fix budget without starting an AI
review. An interrupted or escalated reviewer can consume first-review
eligibility without publishing a round.

The controller limits paid rounds with `max_iterations` (default 5).
`pipeline.count_review_rounds` deduplicates trusted review tokens and
distinct approved input sources. It also accounts for legacy markers and
controller reservations. Two approved comments with identical text can
represent different sources. A publication retry for the same source
counts once. See the [input and replay rules](../../skills/tick/README.md#comment-trust-and-incomplete-history).

Review harvest applies the cap when choosing the next stage. Before a
fixer starts, `tick._fix_within_budget` also checks prior rounds on direct
dispatch and hold release. A reservation for the current unpublished input
can be retried under the attempt limit. A published source stays counted.
The [local iteration cache](data-flow.md#file-based-handoff) cannot authorize
another round.

When a review still requests changes at the limit or a new fixer input
would exceed it, the controller posts a [limit notice](../../skills/tick/README.md#comment-trust-and-incomplete-history)
before relabeling the PR. Before each write, fixer admission confirms the
same authenticated input, open PR identity and workflow owner. Direct
admission verifies the pickup actor and fetched target tip again. An
answered hold requires the same hold and an unused approved answer.
Retry and failure behavior follows the
[publication rules](../../skills/tick/README.md#escalation-publication-coverage).

### Publication before review

The controller owns Git publication. It creates an implementation branch
only if absent. After Git confirms creation, the open PR must match the
published head and destination. This confirmation and
[owner adoption](../../skills/tick/README.md#rewrite-authority-and-recovery)
write the same local ownership record.

Before launching a fixer, dispatch checks ownership and branch policy.
It checks out the fetched base in a detached worktree and stages the pinned
PR with `git merge --squash`. For a [merge conflict](../../skills/tick/README.md#merge-conflicts),
the controller binds the full index digest and ordered conflicting paths
to the dispatch. The unmerged entries must agree with the independent
merge check. Git can append a revision name to a displaced file when
one side adds a directory at the same path. The controller verifies that
`HEAD` is detached at the fetched target, then uses `HEAD` for the left
side of both operations so that Git generates the same paths.
Failure to establish the result cannot authorize a repair.
When no child started, the controller can record an
[unstarted fixer](../../skills/tick/README.md#rewrite-authority-and-recovery).
Dispatch can retry that exact input across a base advance. A pending
publication record also covers fixers that ran, so it cannot prove this
exception. For a failed Codex conflict launch, the controller derives
the setup episode from the dispatch ID. After a successful hold, it can
reconstruct the exact notice from the `unstarted` record and authenticate
a new request under the [recovery rules](../../skills/tick/README.md#rewrite-authority-and-recovery).
A saved conflict record or an unfinished conflict dispatch determines
whether these checks apply. Ready refresh, hold release, fixer pickup and
review harvest [save the record](../../skills/tick/README.md#merge-conflicts).
Each saves it before the step that can consume an input: a setup notice, a
label edit or the squash. The record names the outstanding review, the
selected request and the last setup notice. Before ready refresh or
fixer pickup asks Git to compare the branches, `publication.check_selection`
saves the fetched target and head commits with the selection. If the check
or its final write stops, the next tick checks that pair before it accepts
a different selection.
`publication.record_conflict` owns every replacement. It rejects a lost
or changed request unless a fresh approved one follows that notice.
It rejects a different review unless the
authenticated history shows that it is later than the saved one. An invalid
record stays in place for a human decision until GitHub accepts a new
review. A clean squash on a different target tip cannot retire an unfinished
dispatch or a selection with outstanding work.
Before reporting a clean ready PR as settled, the controller checks for
a pending setup notice, an interrupted comparison, a confirmed record
or an unfinished conflict dispatch. If any exists, it checks ownership
and live history first.
When the conflict was the only work left, the controller retires the
selection so an unrelated later comment cannot reopen it.
If the retry merges cleanly, the controller binds the staged tree and
retains the selected request and any outstanding review findings. It drops
the path references. The controller
[authenticates these inputs](../../skills/tick/README.md#live-input-checks)
against current history before the launch, before the first push and before a
no-change result requests review.

The writer verifies the entire change and makes one local commit.
The controller checks the parent, tree and message structure. The base
fetched at dispatch remains the required parent if its branch advances
during the run. A replacement with the same staged PR tree must change
the message beyond whitespace. Reviewers judge the content.

For both writers, `pipeline.valid_marker` requires `publication`.
`_reconcile_one` passes the validated marker to harvest.
`_reconciled_writer_marker` requires the same marker on disk before
harvest reads the [writer completion](../../skills/tick/README.md#implementer-completion).
`pipeline.harvest_implementation` rejects duplicate JSON fields.
`Publisher.publish` checks the declared candidate
against HEAD and any existing receipt before creating the branch or resuming
a handoff. A different local commit cannot replace the verified candidate.

After the Git update, `Publisher.begin_pr` records the creation attempt
in the dispatch receipt. `Publisher.bind_pr` pins the PR number before
notice edits, ownership records or labels. On retry,
`_implementation_handoff_pr` uses that number. If the response was lost,
it checks the branch across all PR states and refuses an ambiguous match.
`Publisher.check_pr` verifies the open PR against the dispatch on creation
and recovery. Both writers use the same check when reading the live body
immediately before an edit.
The [recovery rules](../../skills/tick/README.md#rewrite-authority-and-recovery)
also cover earlier receipts.

`_implementation_issue_clear` checks
the originating issue again before PR creation, a notice edit or the initial
review label, including on retries. `Publisher.confirm_pr` returns the
workflow labels from the same read that verified the PR identity and head.
If the labels differ from the expected set, harvest retains issue custody
for reconciliation. A stable, nonempty set prevents the initial review label.
GitHub reads and writes are separate requests. A change after the last read
can still race the write.

For both writers, `publication.pin` records the dispatch inputs outside
scratch. The implementer's `create_pr` and the fixer's `recheck` each carry a
candidate commit. Both use `Publisher.publish` to check the target, branch
policy and original lease, record the candidate and verify the remote
update. A rewrite also requires matching ownership and
[fixer custody](../../skills/tick/README.md#rewrite-authority-and-recovery).
A confirmed fix advances ownership to its new head. If Git confirms the
candidate while the same PR still shows its original head, `Publisher.check_pr`
records the first observation in the published receipt. Before each
metadata write it verifies the exact Git ref and managed head again,
even when GitHub reports the candidate. A refusal blocks further writes
including a retry-limit escalation. For a stale head alone, harvest retains the
result and [queues confirmation](../../skills/tick/README.md#delayed-fixer-confirmation)
without counting a failed attempt or a running engine. Recovery cannot repeat
a prepared rewrite if the remote no longer has the candidate. A restored
head can mean another actor reversed an accepted update.

A no-change fix verifies the original head and skips the push. Only after
confirming the PR does tick post the validated report and request another
review. The [operator guide](../../skills/tick/README.md#revision-commits-and-review-scope)
covers adoption and retries.

Fixer dispatches use versioned complete revision reports. Dispatch pins the
qualified finding set and original review digest; harvest checks exact coverage,
head/dispatch binding, verification status and the dedicated outcome. It publishes
a complete report or preserves source and takes a human hold. The report protocol,
size policy and archive ownership have one authoritative
contract in [Complete fixer reports](../../skills/tick/README.md#complete-fixer-reports).

A no-change outcome requires all expected findings to have evidence-backed
no-change dispositions and the pinned head to remain unchanged. The controller
publishes a stable dispatch-derived `pr-pipeline:no-change` token before
relabeling to `ai:revised`. Every fixer report also carries the original
review fingerprint in `pr-pipeline:fix-review`. This is a request for independent
review, never approval or a machine judgment that the reasoning is correct.

Reviewer dispatch reads the latest published recheck summary on revised PRs,
resolves the originating review by that fingerprint from the same comment
snapshot, and checks its current [eligibility](../../skills/tick/README.md#governing-context-the-fixer-is-handed).
It supplies both complete bodies inline or by file for independent evaluation.
The reviewer checks every original finding against the current code, including
those omitted by the fixer. For new reports and legacy no-change rounds, a
missing fingerprint or a deleted, edited or ineligible original retains the PR
for retry. Dispatch skips launch and leaves the label unchanged.
The fingerprint binds the content. The controller checks authorship separately.
On `ai:revised`, `publication.matches_fixer_handoff` checks the trusted
report against the surviving dispatch record before launch. A deleted
report cannot silently select an older local round. See the
[re-review rules](../../skills/tick/README.md#complete-fixer-reports)
for the scope of this check and manual recovery.
Reviewer dispatch pins the accepted fixer's dispatch digest in
[`fix_round`](data-flow.md#file-based-handoff). The wrapper preserves it.
Review dispatch and harvest both use `review_already_posted` with this
identity, the base ref, merge base, base tip and head. A new launch that
would duplicate a posted review requires an owner decision. A retry of
the saved result can finish its label edit without another comment.
If a rewrite restores an earlier commit, the new review still posts its
findings and counts toward `max_iterations`. The same rule covers successive
no-change responses. A retry or duplicate fixer comment keeps the same
identity. Existing markers without `fix_round` retain their previous key.

## Why custody is not inferred, and not yet proven

**Decision (2026-08-02): reconciliation never acts on a
markerless in-flight item, and the pipeline does not attempt to prove custody
at all. Revisit only when a genuine orphan is observed.**

The original rule inferred custody from the *absence* of a machine-local
dispatch marker: an item at an in-flight label with no marker was declared
stranded and escalated to `ai:needs-human-decision`. That inference is invalid
on this control plane. Markers live on local disk, so no tick can ever see
another machine's, and `CLAUDE.md` instructs contributors to move an issue to
`ai:implementing` by hand before writing code. "No marker" is therefore the
steady-state reading of healthy work, not evidence of an orphan.

It fired accordingly. On 2026-08-01 it escalated two issues that were both
being implemented normally — one of them opened its PR two minutes later. Across the
entire tick log to that date the path had recovered **zero** genuine orphans
and produced **two** false positives. Every `escalate` and `cleanup` event
actually recorded was semantic — an engine emitting `NEEDS_HUMAN_DECISION`, or
dying on an expired credential — not a custody event.

The cost is not the two relabels. Every custody escalation in the tick routes to
`ai:needs-human-decision` — `ai:max-iterations` signals exhaustion of the
shared round budget — so that one label carries the whole stop channel; a
signal that fires on healthy work stops being believed, and then it cannot stop
anything.

**Why the fix is a no-op rather than a better proof.** A GitHub-side dispatch
receipt was designed and built once: dispatch posts a
comment carrying the dispatch id, stage, host, and deadline, and reconciliation
binds it to the in-flight label applied within the next 120 seconds. It was cut
before merge. An ordinary issue comment is not an authenticated custody record
— any actor can write the marker, comment bodies are editable so `created_at`
does not prove when the payload appeared, and timestamp proximity across two
independently-consistent endpoints is not a safe mutation precondition. That
design replaces "no proof of custody" with "forgeable proof of custody" and
rebuilds the destructive path on top of it. Making it sound needs a distinct
signed writer (a dedicated GitHub App), a strict receipt schema, an immutable
event identity, and a label epoch — real work, justified by no observed
failure.

**The open-closing-PR exception went with it.** The stale-label sweep used to
keep one mutating branch: a markerless `ai:implementing` issue had its label
removed once `gh search prs --state open "Closes #N"` returned a hit. That is
the same invalid inference in a thinner disguise. The search is full-text, so it
matches drafts, PRs under active revision, and PRs that merely quote the string
— none of which mean implementation stopped. And the branch removed a label
without adding one, leaving the issue with no pipeline label at all, in breach
of the one-pipeline-label-per-item rule the rest of the control plane depends
on. The sweep now has no mutating branch; its only GitHub call is a point-read
used to log an accurate retention.

**What is given up.** An engine that dies without writing a result leaves its
item at an in-flight label indefinitely. Nothing reaps it automatically. It is
visible in `pr-pipeline:status` (in-flight label, no live engine) and the
operator clears it with one `gh issue edit`. At the observed rate of zero, that
is the cheaper side of the trade.

**Reopen the question when** a genuine orphan appears in the tick log — an item
whose dispatch this pipeline made, whose engine is provably gone, and which no
one noticed on the dashboard. Three of those in a month is a real signal, and
by then the log says what the receipt would actually have to prove. Until then,
the correct posture is: act only on proof you hold, and surface the rest.

A valid `launching` lease still in pipeline custody can mean the controller
crashed between spawn and PID publication. That ambiguity escalates to
`ai:needs-human-decision` because a paid engine may still be running.
For an [implementer under the final pickup check](../reference/pr-pipeline-internals.md#issue-dispatch),
an exact match with the controller's `checking` record proves that spawn was
impossible. HARVEST can then retry local cleanup without changing a label.

## Risks and mitigations

**Unusable output.** The controller applies the [stage-specific failure
rules](data-flow.md#sentinel-tokens). A missing reviewer report needs
completion evidence before the controller can classify the failure.

**Runaway review/fix loops:** Reviewer and fixer disagree endlessly.
The [round budget](#iteration-counter) limits automatic repair. At the limit,
the controller explains the stop and applies `ai:max-iterations` when changes
are still needed.

**Stale, failed and hung dispatches.** The controller checks the marker,
process identity and completion evidence. An expired deadline alone cannot
prove that a process group is dead. Follow the [dispatch marker lifecycle](data-flow.md#reviewer-dispatch-marker-lifecycle)
for bounded retry, escalation and cleanup.

**Context window in tick session:** in `/loop` (dynamic self-paced) mode the
ticks run in **one continuing context window**, not a fresh one per tick — the
harness summarizes the conversation as it grows rather than resetting it. So
context accumulates across ticks, and processing 5+ PRs per tick could bloat it.
Mitigation: the tick reads only small structured files (dispatch markers, label
JSON from `gh`), never full diffs or engine output — full output stays on disk
and is referenced by path. If per-tick isolation ever becomes necessary, the
alternative is to run each tick as a separate `claude -p` invocation (fresh
window every tick) instead of `/loop`, at the cost of re-establishing context
each time; the small-reads discipline makes that unnecessary for now.

**Implementer produces bad code:** Inevitable for complex issues. Mitigation:
the review stage catches it; the fix stage addresses it; `max_iterations`
caps spend; `ai:needs-human-decision` is the escape hatch. Start with
well-scoped issues.
