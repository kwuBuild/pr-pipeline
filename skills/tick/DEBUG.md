# PR Pipeline Tick — Debugging & Recovery Reference

Read this when a tick fails, an engine stalls, or the operator SOP says "inspect
DEBUG.md." For normal operation, use `SKILL.md` (the injected SOP). For usage
examples and observability, use `README.md`.

## Offline loop smoke tests

In the pipeline source checkout, [set up the test environment](../../AGENTS.md#implementation-and-verification).
Run the command at the top of [`test_smoke_loop.py`](lib/test_smoke_loop.py).
The module takes several minutes in serial. The timer fallback case waits for
one real heartbeat. For a faster local run, add
`--ignore=skills/tick/lib/test_smoke_loop.py` to the full suite command. Keep
the module in final verification.

The fixture runs `tick.py --loop` in a temporary Git
checkout. It needs no GitHub login or engine subscription. The tests compare
completion and file-triggered wakes with the preceding `tick-cadence:` deadline.
They also check that a second tick cannot take the lock, a parked target keeps
waiting and a terminal target stops. One case interrupts the review wrapper.
The surviving child must retain the slot through a forced tick. Only its exit
permits a retry. For the timer fallback case, the child process raises a
fixture error in the finished-engine scan between ticks. The real watcher
must stop and the loop must run the next scheduled tick. The test does not
depend on how the controller reads a damaged marker.

On failure, inspect `consumer/` in the temporary directory for the failed test.

- `tick.stderr` records the native loop's cadence and stop reason. Use
  `-s` to see the elapsed time for successful early wakes.
- `argv.jsonl` records each shim's arguments, working directory and process
  identifiers. `unexpected` identifies a rejected call. For writer calls,
  compare the options with the [fixture contract](../../docs/reference/pr-pipeline-internals.md#offline-loop-test-boundary).
  A refusal must happen before `engine-started` or any result event.
  Teardown uses the launch log and dispatch markers to find engine groups. If a record is
  unreadable, teardown reports it after it tries to reap all known groups.
- `.claude/worktrees/.tick-log/` records the controller's decisions.
  Match the dispatch ID to the marker and archived completion. A failed
  watcher logs `wake_watcher_failed` and leaves the wake request untouched.

See the [offline test boundary](../../docs/reference/pr-pipeline-internals.md#offline-loop-test-boundary)
for what the shims replace.

## Operational invariants

1. **HARVEST then DISPATCH** — every tick runs both phases in order.
2. **Fail closed on every external read** — a failed `gh`/`git` call never becomes
   valid empty state.
3. **Lease-before-label** — the dispatch marker lease is written and confirmed
   before the GitHub label is flipped.
4. **Kill only on proven identity** — `os.kill()` is only called when process
   identity verification returns `"matched"`.
5. **can_dispatch_now fails CLOSED** — one corrupt marker blocks the entire
   dispatch phase.
6. **Scratch deletion gated on label edit** — keep the dispatch marker through
   an uncertain label response. [Rejected pickup](#unconfirmed-pickup) permits
   local rollback only after the tick verifies ownership and group exit.
7. **Admission counts this machine's engines** — the spend ceiling counts local
   dispatch markers only. A shared `ai:` in-flight label never occupies a slot,
   so a manual pickup or another host's dispatch cannot starve this one.
8. **`gh` exits 0 on empty results** — non-zero exit means error, not "nothing
   found."
9. **Archive before scratch deletion** — retained or escalated scratch is deleted
   only after every evidence copy and diagnostic snapshot succeeds.
10. **Targeted ticks do not mutate unrelated work** — admission still counts
    every engine this machine launched, but HARVEST, stale-label reconciliation, and
    DISPATCH side effects remain scoped to the requested issue or PR. An `--only`
    list bounds new launches. HARVEST, stale reconciliation and occupancy
    stay global, so the tick still harvests and relabels unlisted engines.
    Both modes skip [Goal closure](README.md#goal-closure).
11. **Successful reads still validate shape** — authoritative admission queries
    must return lists of positive integer item numbers. A malformed exit-zero
    response skips dispatch exactly like a transport failure.
12. **Wake nudges are advisory only** — the `--loop` wake watcher may change
    *when* a tick runs, never what it concludes. It holds no custody, makes no
    state transition, and fails open to the cadence timer.
13. **Stall detection is detection only** — an `engine_stalled` entry never
    kills, relabels, requeues, or shortens a deadline. A stalled engine keeps
    its full timeout and every custody rule above still applies unchanged.

## Wake watcher (`--loop` only)

In `--loop` mode a daemon thread polls every 5s and ends the inter-tick sleep
early on engine-completion evidence or a
`.claude/worktrees/.tick-state/wake-request` file (consumed by unlink). The tick
that follows is the normal full HARVEST → DISPATCH re-read.

Debugging notes:

- The watcher appends `wake_watcher_failed` to the newest tick log. This
  can be a concurrent invocation's pre-lock failure log. Between ticks the
  entry can follow the prior tick's `tick_complete`. A new log is created only
  when none exists yet (the thread-start-failure path before the first tick).
  It means the watcher is gone for the rest of that loop process. This is
  **not** an incident: the loop keeps running on its cadence schedule, only
  without early wakes. Restart the loop to restore them.
- Completion evidence is a wrapper-published `completion.json`/`review.json`
  (reviewers **only** — a wrapperless engine could write either one itself, so
  neither is read for implement/fix), or a marker whose recorded PID **and**
  process group are dead; the liveness check runs for every stage, and only
  validated positive identifiers are
  probed. A dead wrapper PID does not release custody while its paid child group
  lives. An overdue group with unprovable wrapper identity escalates to
  `ai:needs-human-decision` without an unsafe kill; later ticks retain its
  marker and scratch and count it against `max_in_flight` until group death is
  proved. That escalation also records the engine as **held**, which is what
  lets the loop stop instead of supervising a slot forever — see
  [Held engines](#held-engines). A non-empty `result.json` is
  deliberately *not* evidence: it is a stdout redirect written in place with
  no atomic rename, so a read can catch a partial write and it never proves
  exit. It also matches what harvest requires — a wrapperless result counts
  only alongside proven process-tree death.
- Each dispatch identity nudges at most once per loop process, so a marker that
  cannot be harvested (corrupt, custody-retained) cannot hold the loop in a hot
  cycle. It will still be revisited on the normal cadence.
- A nudge-initiated tick waits out a 10s floor from the end of the previous
  tick unless the scheduled cadence deadline arrives first. That deadline
  remains the upper bound. The nudged tick does not advance its scope file
  under `.tick-state/quiescent-counters/`, which supplies the quiet streak for
  both native and one-shot ticks. A quiescent stop means the configured number
  of qualifying quiet ticks was counted, including the invocation's first tick
  and any retained streak. It does not prove that N full intervals elapsed in
  this process. Terminal targets instead stop immediately; see the authoritative
  [counter and completion rules](README.md#target-completion-and-cadence).
- Suspect the watcher is over-nudging? `jq -s '[.[] | select(.action=="tick_complete")]' .claude/worktrees/.tick-log/tick-*.jsonl`
  and check tick spacing; nudged ticks appear as normal ticks closer together
  than the preceding `cadence.next_wake_seconds`.

## Engine progress heartbeats (`engine_stalled`)

`kill -0` proves an engine process exists; it does not prove the engine is doing
anything. An engine wedged on a network call that never returns, a permission
wait, or a silent retry loop passes every liveness probe and burns its whole
deadline (all three stage deadlines ship at 60 minutes) before the pipeline reacts.

Each stage's wrapper owns the engine's stdout and bumps the mtime of a
`heartbeat` file beside its result (`review.json` for reviewers) as
output events arrive (throttled to at most one write per 5s; the mtime *is* the
whole payload). A heartbeat write failure is swallowed — it must never affect
whether the engine's result reaches harvest.

A marker whose engine is still `live` but whose heartbeat has not moved for
the stall threshold is reported as a stall. The threshold is the marker's
`stall_seconds`: the operator's `engine_stall_seconds` (**30 minutes** shipped)
recorded at dispatch. A marker written before the limits were recorded uses the
shipped values (`ENGINE_STALL_SECONDS`, `ENGINE_STALL_STARTUP_GRACE_SECONDS`).

**Both loop paths produce this signal.** Every tick runs the scan at the start
of its body, so one-shot ticks scheduled from the `tick-cadence:` line — the
mode `SKILL.md` prescribes — report a stall exactly like `--loop` does. Under
`--loop` the wake watcher additionally polls the same scan every 5s, which only
gets the tick there sooner. That is the split throughout: the nudge half is
`--loop` only, the reporting half is not.

That threshold is 3x the longest silence a *healthy* engine can produce
(`MAX_LEGITIMATE_ENGINE_SILENCE_SECONDS`). Engines emit stream events only at
message boundaries, so heartbeat silence is *at least* tool-call duration —
the model turn that consumes the tool result and any internal 429/529 backoff
add to it — and Claude Code caps a single `Bash` call, the operator's
verification commands being allowlisted, at 10 minutes. A threshold set *at* that bound would report
a healthy engine on its longest legal call; the multiple is what absorbs the
turn latency stacked on top of it.

Debugging notes:

- `engine_stalled` carries `progress_age_seconds`, `progress_source`,
  `seconds_to_deadline`, and the marker's `identity`, so the entry alone says
  which engine, how long it has been quiet, and how much deadline is left:

  ```bash
  jq -s '[.[] | select(.action=="engine_stalled")]' .claude/worktrees/.tick-log/tick-*.jsonl
  ```

- It is **advisory**. Nothing is killed, relabelled, requeued, or deadline-
  shortened; the tick that the stall wakes reaches exactly the conclusions it
  would have reached on its normal schedule. Acting on a stall changes spend and
  custody semantics and is deliberately not part of this signal. The operator's
  move is to read that worktree's `stderr` file and decide.
- **Steady-state de-duplication per stall episode.** The progress timestamp
  already evaluated is remembered per dispatch identity in
  `.claude/worktrees/.tick-state/stall-episodes.json`, so a wedged engine does
  not re-notify every 5s poll — or, under one-shot ticks, once every cadence
  interval (~270s shipped) for the time left on its deadline. Refused verdicts
  are remembered too, so a quiet marker whose engine is *not* live costs one
  `ps` probe rather than one per scan for as long as the directory survives. If
  the heartbeat starts advancing again, detection re-arms — a later silence at
  a newer timestamp reports as a fresh episode.

  Report attempts use at-least-once retry semantics across process death. A
  live-stall timestamp is checkpointed only after its operator report returns,
  then before the scan advances to another marker. That closes the later-marker
  replay window without turning an exit before the post-report checkpoint
  commits into a permanently silent stall; the attempt can therefore retry on
  the next scan. The macOS notification itself remains best effort.

  The file is on disk for the same reason as the per-scope quiescent counters:
  the two executable loop paths are different process models, and in-process memory
  cannot dedupe across one-shot ticks. It needs no pruning rules of its own —
  each scan drops entries for dispatches that no longer exist, so it stays
  bounded by in-flight work. Delete it freely: the cost is at most one repeated
  advisory report, which is also what an unreadable or malformed file gets.

  Under `--loop` the watcher and the tick both reach the scan, so the
  read-modify-write is serialized by `stall-episodes.lock` beside it. A caller
  that cannot take that lock skips the pass — the caller holding it is running
  the identical scan — so a busy lock is not an error and never appears in the
  log.
- **`stall_scan_failed` means the scan died, not the watcher.** The scan reads
  arbitrary marker input, so it is wrapped at both call sites: a raise leaves
  the tick, the completion nudges, and the wake-request channel all running.
  The watcher logs one entry per exception class rather than one per 5s poll,
  so a marker that raises the same way forever costs one line while a new
  failure still surfaces; the tick logs at most one per tick. Contrast
  `wake_watcher_failed`, which means the watcher is gone and `--loop` is back
  on its bare cadence timer.
- **No heartbeat file is not a stall.** It means the engine has not reached its
  first output event, or the marker predates heartbeats. Those fall back to the
  marker's `start_time` plus the startup grace on top of the threshold (the
  marker's `stall_startup_grace_seconds`, from `engine_stall_startup_grace_seconds`;
  5 minutes shipped).
- **All three stages.** Implementers and fixers use the stream wrapper;
  reviewers use the existing bounded Codex JSONL reader in `engine_wrapper.py`
  and `reviewer_observability.py`. The reader updates the heartbeat before
  parsing each event and retains only sanitized observations. It stores no raw
  event content. Review completion still requires `review.json` and the validated
  completion envelope. The shipped review deadline is 3600 seconds (60 minutes).
  Startup requires `engine_stall_seconds` to be less than all three engine
  deadlines, including an explicitly configured `review_timeout_seconds`.
- The stall check runs only after the cheap mtime test says something is wrong,
  and then uses the same identity-verified classification harvest trusts. A
  reused PID or an already-`hung` marker is somebody else's business and is not
  reported as a stall. The identity proof is *refutation*, not confirmation: if
  `ps` cannot be read at all, `_classify_marker` records `identity: "unknown"`
  and still counts the marker live, so a stall can be reported on a liveness
  that was merely never disproved. The entry carries that `identity` field for
  exactly this reason — check it before trusting the row.
- **The dashboard shows the same verdict, not its own.**
  `pr-pipeline:status` shells out to `tick.py engine-progress --wt-root PATH`
  rather than re-deriving one in bash, which could prove neither process
  identity nor the thresholds. That call takes no pipeline lock and makes no
  pipeline state transition, and needs no package manager to sync a venv behind
  it, so it is safe against a live tick and is genuinely write-free. A `?` in
  its progress column means the call failed — the dashboard is declining to
  guess, not reporting a healthy engine. Reproduce it by hand with:

  ```bash
  ~/.claude/pr-pipeline/bin/pr-pipeline tick engine-progress \
    --wt-root .claude/worktrees
  ```

  Add `--json` to inspect each marker's classification, clock and read
  failures. Use the [snapshot instructions](../status/SNAPSHOT.md#run) to
  resolve the main checkout's marker root from a linked worktree.

  Run it through `tick.sh`, not a bare `python3`: tick.py needs 3.11+ for
  `tomllib` and the ambient `python3` may be older (macOS ships 3.9), which
  fails the call and renders `?` on every row. `tick.sh` and the dashboard share
  one resolver (`resolve-python.sh`), so reproducing by hand cannot land on a
  different interpreter than the dashboard used.

- Seeing `engine_stalled` for engines that finish fine? The threshold is below
  the longest legitimate silence for your workload. Raise `engine_stall_seconds`
  in the operator config (`[defaults]` or the repository's section); nothing
  else depends on it. It applies to engines dispatched after the change — the
  dashboard and the watcher read each engine's recorded limit through the
  command above. Startup refuses a threshold at or below
  `MAX_LEGITIMATE_ENGINE_SILENCE_SECONDS` (600s, Claude Code's Bash cap; not
  configurable) or at or above either engine deadline, because such a stall
  either reports healthy engines or can never be reported before `hung`
  escalates. Keep threshold plus startup grace under the deadline too, or the
  pre-first-output fallback can never fire.

## Unconfirmed pickup

If a worker started but the label edit failed or the tick stopped during the
request, check the dispatching checkout before requeueing. From its root, run

```bash
grep -hE '"action": "pickup_(confirmed|pending|timeout|rejected|exhausted)"' .claude/worktrees/.tick-log/*.jsonl
```

Under `.claude/worktrees/`, compare `pr-N/dispatch.json` or
`issue-N/dispatch.json` with the dispatch ID in the log. The matching
`.tick-state/pickup-pr-N.json` or `.tick-state/pickup-issue-N.json` protects
the item across restarts. Keep both files and the worktree together.

A `reserved` entry contains a dispatch ID, a digest of the launch contract
(`lease`) and the attempt number this start will cost (`charge`). The
controller creates it before spawning a worker and replaces it before asking
GitHub for a label. An unreadable attempt counter prevents the launch.

If the tick cannot record a started worker, it stops the group, adds
`stopped: true` and counts the attempt before it archives the worktree and
releases the entry. `launch_rolled_back` reports a finished rollback. If the
count cannot be saved, `pickup_pending` gives the reason and the entry and
worktree stay in place. Repair access to the counter and rerun the same
target. The tick counts that start once and finishes the rollback when the
original label and work are unchanged.

If a stop fails, the controller keeps the original process identity and
deadline. It retries the PID write only if the original reservation and
launching lease still match. If it cannot read the marker, it leaves the
file in place. Restore access and rerun the same target to resume deadline
supervision for a verified worker.

If both PID writes failed, `dispatch.json` can still show `launching`.
The tick accepts a saved stop only for the matching dispatch ID and
launch contract. After the last attempt it retains the files for the
operator and frees the slot once the stop and charge are both proven.
The lease alone cannot prove that the worker stopped.

An entry without `stopped` or a matching count means the tick was interrupted.
The entry alone identifies no process and cannot claim a busy label. If
`dispatch.json` matches its dispatch and contract, and the recorded process is
still the same one, the tick stops the group at its deadline, even under a
hold. It keeps the hold, both files and the attempt count. Check the
original process group, dispatch ID and archive with the operator. Keep the
reservation until the group has exited and the owner has accounted for any
retained work. An unrelated busy label still belongs to its current owner.

- `pickup_confirmed` means the controller recorded the editor start
  (`edit_started: true`, or an older `edit_exit`) and GitHub
  shows the expected operator's in-flight label on the same work. Normal
  harvest resumes. Pickup ignores labels outside the workflow vocabulary,
  such as `ai:blocked`. [Harvest and publication](../../docs/reference/pr-pipeline-internals.md#8-label-vocabulary-and-setup)
  have separate label checks.
- `pickup_pending` gives the reason the tick cannot confirm or roll back.
  Restore read access and retry the same target. Check for a changed head,
  issue body, owner, stage or hold. The tick compares issue text using the
  same line endings as the launch read. Resolve conflicting ownership
  with the operator before touching anything.
  - `cannot confirm the live review wrapper's start time` means the
    controller could read neither the OS start time nor a matching
    wrapper marker. It kept the reservation without requesting a label
    change. Restore read access and retry the same target so the tick can
    supervise the matching worker's deadline. Verify the original launch
    with the operator before releasing the reservation.
  - `label edit outcome unknown` means the original label is still present
    and the tick cannot prove that the request failed before transmission.
    The editor can outlive the tick. GitHub can also finish the request
    after the editor exits with an error. Repeated reads and an older
    record's `edit_exit` cannot prove rejection. Keep the files in place
    and rerun the same target to detect a late success. If the original
    label persists, ask the operator to verify the outstanding edit and
    worker before any manual recovery. Never add rejection evidence by hand.
  - `in-flight label cannot belong to this dispatch` means the controller
    has no proof the edit started, or rollback already began (a positive
    `attempt`). If the start record is missing, the controller can prove
    neither transmission nor rejection. Check for a competing pickup under
    the same login. Leave its label in place and keep the local files for
    the operator.
  - If the edit could have run but the in-flight label history is unavailable, the
    full queue and `--only` keep polling even after the worker finishes.
    Restore access to the label history. The tick can then confirm the
    request and harvest the saved result. A human hold or closed item
    still permits a quiet stop after the worker exits.
- `pickup_timeout` means the tick stopped an overdue group while pickup
  remained unresolved. It verified the local dispatch, leader start time
  and group before signalling. The labels, evidence and attempt count stay
  in place. A failed closing-PR lookup for `#N` still allows this local check
  for issue `N` only. If a harvest label query fails to start or exits with
  an error, the tick still checks local deadlines in scope. It skips new
  launches and reports a failed tick with `stop=false`.
- `pickup_rejected` means the tick recorded that the OS could not execute
  `gh` for the label edit (`edit_not_started: true`), verified
  the operator's original label on the same work, confirmed that the whole
  process group exited and archived the worktree under
  `.harvest-evidence/`. The next dispatch can retry. If the tick stopped
  after moving the worktree, keep the archive and pickup file in place.
  Rerun the same target. The tick can finish retirement from a matching
  prepared archive with the original `scratch/dispatch.json`, a matching
  counter, unchanged ownership and a dead group. It charges no second
  attempt for that dispatch.
- `pickup_exhausted` stops automatic launches at the existing dispatch
  attempt limit. The last stopped dispatch stays in place. A verified
  exhaustion permits the full queue and `--only` to count quiet heartbeats.
  Unfinished positional targets keep waiting. Fix the label
  edit failure first. Stop the loop, confirm the recorded PID and process
  group are gone, and check the live item and other hosts for a new owner.
  For an authorized fresh attempt, move the retained worktree, pickup file
  and counter (`N-attempts` for PRs, `issue-N-attempts` for issues) to a
  recovery directory outside the worktree root. Preserve the publication
  records. Rerun the same target and verify a single new dispatch.

## Retained scratch recovery

`retained_scratch` identifies a worktree directory with no live engine.
Redispatch archives it under `.claude/worktrees/.harvest-evidence/` before cleanup;
markerless directories use the `retained-markerless` suffix (plus a numeric suffix
for later incidents). Every completed bundle contains the original tree under
`scratch/`, so unknown and untracked recovery files survive alongside the copied
top-level evidence. `archive_failed` means the source remains authoritative and
must not be deleted. Reviewer archives must contain `review.json` and
`completion.json` when present. Repair disk space or permissions, rerun the tick,
and confirm the archive before clearing anything. A bundle without `scratch/` is
an incomplete pre-transition copy, not proof that the source can be removed.

A fixer can still need recovery before it has a terminal decision. If
dispatch reports `unresolved fixer evidence without a readable dispatch marker`,
inspect `pr-N/dispatch.json`, `result.json` and the
[publication record](#delayed-fixer-confirmation). A crash can leave only
the worktree and a pending record before the lease or after a lost report.
Verify process exit and the remote head with the owner. Restore access to
the original evidence before retrying. Keep the worktree if its origin
or the push outcome is uncertain.

Corrupt or unclassifiable markers retain custody because process identity is
unknown. On a pickup item, dispatch normally moves the item to
`ai:needs-human-decision` and keeps the scratch. Unresolved fixer evidence,
a pending pickup, a pending fixer decision or an unreadable PR intent
blocks this second escalation. Inspect the marker and process state. Resolve custody before
relabeling for redispatch.

A dispatch file with invalid UTF-8, an integer beyond the JSON reader's
limit or excessive nesting also counts as corrupt. Startup logs
`retained_scratch` and lets harvest inspect other worktrees. A corrupt
marker can still block new dispatches with `admission_error`. Preserve
the original file and check the worker's identity before recovery.
If the file lookup or read fails, startup records `unreadable dispatch marker`.
Check access to the directory and file before retrying.

`terminal_intent_unresolved` means the controller cannot confirm a saved
transition. The intent under `.claude/worktrees/.terminal/` can exist before
the first comment. An unreadable record, malformed intent, unverified
dispatch or failed fixer authority check retains the intent and scratch.
Ordinary harvest waits until the check succeeds or the owner resolves it.
A PR still at `ai:changes-requested` can belong to that same fixer.
If the marker or scratch is missing, check the
[pending decision](README.md#pending-fixer-escalations) and the original
archive before restoring the dispatch. An unreadable or unverifiable
decision needs operator inspection.

```bash
grep -hE '"action": "(terminal_intent_unresolved|terminal_intent_failed|terminal_relabel_ambiguous|terminal_relabel_held)"' \
  .claude/worktrees/.tick-log/tick-*.jsonl
```

Compare the intent, dispatch, comments, receipts and live labels. Keep the
intent through final archive cleanup. A visible comment alone cannot
confirm a label change. See [fixer recovery](#delayed-fixer-confirmation)
for a pending fixer write. On `terminal_intent_failed`, the controller
could not save the decision and retries ordinary harvest on the next tick.

`terminal_relabel_ambiguous` means a later actor owns the label.
`terminal_relabel_held` means the controller releases only its own
in-flight label. In both cases the fixer skips pending comments and
completes local cleanup. An earlier comment can already be visible.

Stale in-flight labels are reconciled only when the local marker scan and required
GitHub reads succeed. An `ai:implementing` issue loses that label only after an
open closing PR is confirmed. A failed lookup is logged as `side_effect_failed`;
an invalid response shape is logged as `stale_reconcile_skipped`. Both leave the
label unchanged for the next tick.

A dispatch-bound failed reviewer completion is terminal evidence, not a redispatch
candidate. HARVEST first archives `completion.json`, then routes the PR from
`ai:reviewing` to `ai:needs-human-decision`; it must not be redispatched. On archive failure,
keep the in-flight label and scratch authoritative. On relabel failure,
keep both the evidence archive and scratch under pipeline custody; rerun the tick
after the remote failure clears. If final archive completion fails after relabel,
the terminal label remains authoritative and scratch is retained for recovery.

## Held engines

GitHub's `ai:needs-human-decision` label is the durable record
that a dispatch is awaiting a human decision. There is no local receipt: on every
cadence observation the tick re-reads the labels of each occupied identity with a
bounded `gh <kind> view --json labels`, which resolves open, closed, and merged
items alike.

A held slot keeps counting against `max_in_flight` (a paid process may still be
running under it) but is excluded from loop quiescence, so a queue of only held
items can still reach the terminal stop. The stop notification, the
`loop_quiescent_stop` entry, and the `tick-cadence:` reason all name the held
items — the last of those is what the one-shot `/loop` path notifies from, and it
names them on any wedged tick, not just a stop.

The exclusion is narrower than "carries a hold". Only a held item the pipeline
has *no pending action on* is discounted, and that is decided by liveness
rather than by the classify state. While the recorded process or its group is
alive the loop stays awake — its result must be harvested or its process
terminated, and stopping would strand it with nobody to collect it. That
includes a `complete` marker whose group is still running: the envelope is
published but the hold defers the archive until death is proven.

The bound is stated on the awake side, in one predicate: `_pipeline_actionable`
keeps a held item counting only while its recorded process or group is alive
and — for a `hung` marker — only when identity proved `matched`. Everything else
a hold covers is discounted, so a new unactionable shape needs no new rule. The
ones that exist today: the escalate-and-leave `hung` (alive, but never
signallable), a pre-spawn `launching` lease (it records no PID, so death can
never be proven and the state never changes), and markerless scratch.

A hold transfers **workflow** custody, not **process** custody. While it is
active the tick will not escalate the item, mutate its labels, advance its
stage, or archive/remove scratch, even if a later probe re-proves the PID —
`workflow_hold_retained` records that gate firing.

Two actions record a refusal, at two different layers, and they are easy to
confuse. `workflow_hold_retained` is the reconcile gate above: the tick saw a
hold and left the item alone. `human_hold_retained` is one layer down in label
convergence — a mutation was actually attempted and refused because a hold was
already on the remote. The second also fires when the target *is* the hold that
is already present: automation cannot prove it created that hold, so it reports
failure rather than continuing into scratch cleanup on a human's label. A held
item whose bookkeeping stalls that way is completed by the group-death cleanup
path, not by a later escalation.

It will still terminate an *overdue* engine whose identity is proven `matched`
(`hung_engine_killed_under_hold`). The operator never held process custody: they
have no PID and cannot signal it, so a hold cannot silently extend the dispatch
deadline. The kill advances no decision — labels and scratch are untouched, so
all evidence and the pending choice survive. An overdue engine whose identity is
*unprovable* is still left alone under the escalate-and-leave contract,
because its PID may have been reused.

An [unconfirmed pickup](#unconfirmed-pickup) keeps its labels and scratch even
after group death. The tick logs a successful deadline stop in this case
as `pickup_timeout`. For ordinary held work, release requires proven group
death. For resultless scratch, the tick emits a
pure `--remove-label` for the pipeline's own in-flight label
(`in_flight_label_released`) before it archives and removes the scratch. For a
completed result, it first prepares evidence and publishes the validated engine
outcome, then performs the same pure removal, then finalizes the archive. The hold
is never named in that mutation. The removal is confirmed by a read-back; if
either the edit or its confirmation fails, the tick logs `label_release_failed`,
keeps the source marker, and retries next tick, because the marker is the only
thing that can re-prove death.

Every release names the hold that justifies it, on all three paths — resultless
cleanup, held-result publication, and a terminal transition a hold has taken the
label of. That hold is point-read immediately before the removal and again in
the read-back after it, so a release decided a tick ago never lands on an item
whose hold has since been lifted. A release with no hold to name is refused
outright rather than falling back to an unguarded removal: `label_release_failed`
with `details.required_hold_label` empty means a decision reached the release
without the provenance that makes it legitimate, and that is a bug to report
rather than an operator action.

Past the release a refusal is no longer free — the in-flight label is already
gone. So when an operator lifts the hold inside that window, the tick puts the
released label back and confirms it, logging `label_release_failed` with
`details.in_flight_restored`. It skips the restore only when the read names some
other workflow label already owning the item; re-adding `ai:fixing` on top of a
human's transition would manufacture a dual-label state. `in_flight_restored:
false` is the one to chase: the removal landed, the restore did not, and the
item may be sitting with no workflow label at all.

All three release paths read the hold once more before the local custody move
that destroys the marker, because the release's own read-back proves only that
the hold outlived the removal — not that it outlives the archive and delete that
follow. The completed-result path needs the read for a second reason: with an
empty `release_label` there is no release, and so no read-back to stand in for
it at all. On the terminal-transition path the restore does more than prevent an
unlabelled item: with the hold gone and the in-flight label back, the next tick
reads the transition as pending again and converges it as originally decided.

The hold forbids advancing the stage, so an engine that *finished* under one is
not harvested. Its validated outcome is nevertheless published before the
in-flight label is released. `held_result_published` records the outcome after
the archive lands; `held_result_comment_failed` means the post failed and all
source custody was retained for retry. For an `unrecognized` implementation
under a hold, check the retained marker, the dispatched adapter's exit status
and the [completion lines](README.md#implementer-completion), including any
required waiver. A success token alone cannot prove completion.

Admission identities are `(kind, number, stage label)`, so same-number issues and
PRs—and accidentally overlapping reviewer/fixer dispatches—remain separate paid
slots. Cadence discounts only occupied identities whose `(kind, number)` has a
durable human hold.

```bash
# Which reconciliations left a held item alone, and which killed a runaway?
# human_hold_retained is the convergence-layer refusal — include it, or an
# item left alone by a refused mutation looks like nothing happened at all.
grep -hE '"action": "(workflow_hold_retained|human_hold_retained|hung_engine_killed_under_hold)"' \
  .claude/worktrees/.tick-log/tick-*.jsonl

# Which held slots were returned to the cap, and which releases failed?
grep -hE '"action": "(in_flight_label_released|label_release_failed)"' \
  .claude/worktrees/.tick-log/tick-*.jsonl

# Which held items published an unharvested result, or retained it after a post failure?
grep -hE '"action": "(held_result_published|held_result_comment_failed)"' \
  .claude/worktrees/.tick-log/tick-*.jsonl
```

Reading `tick-state: ... in_flight=0 ... held=1` means the loop has nothing
to supervise while one slot is still held by a process a human owns. Resolve it
by dealing with the escalated item; once the recorded process group dies, the
marker classifies `stale` and ordinary cleanup archives the scratch, which is
what returns the slot to the cap — the in-flight label is released alongside
it and holds nothing of its own. Remove or replace
the GitHub hold only when the operator has made the corresponding custody
decision.

If `held` equals `max_in_flight` the pipeline cannot dispatch at all, even
though `in_flight` reads 0 — the `tick-cadence:` reason names the holders in
that state, so match them against the log and resolve one to unblock dispatch.
A held item whose scratch is already gone (`identity: markerless`) keeps its
in-flight label on purpose: with no marker there is nothing to probe, so death
cannot be proven. Clearing the hold hands it back to ordinary stale-label
reconciliation.

## Why `dangerouslyDisableSandbox: true`

The tick invocation must use `dangerouslyDisableSandbox: true`. The Bash tool's
command-pattern allowlist and the OS-level sandbox (macOS `sandbox-exec`) are
separate concerns — subprocesses bypass the allowlist (spawned from Python, not
the Bash tool) but inherit the OS-level sandbox. Under the default sandbox:

1. **Process identity is unverifiable.** `ps -o lstart=` is denied, so
   `verify_identity` returns `"unknown"` for every marker, and Invariant 4
   blocks all reaping.
2. **Kill signals are undeliverable.** Cross-boundary `SIGTERM`/`SIGKILL` via
   `os.killpg` is denied, so timeout enforcement cannot terminate anything.
   `pid_is_alive` treats `PermissionError` as alive, so engines appear live
   forever.
3. **Engines inherit the sandbox.** Dispatched engines lose network access to
   non-allowlisted LLM endpoints and `~/.codex` writes, so they stall silently
   after the label flip.

Scope: the tick process and its children, not the entire session.

## Permission requirements for unattended runs

Add these to `.claude/settings.local.json` (`permissions.allow`), **with the
install's absolute path substituted for `<INSTALL>`**:

```jsonc
// The tick itself — one launcher call for one-shot or --loop mode
"Bash(bash <INSTALL>/skills/tick/tick.sh *)",
// Preflight check after install or Codex version change
"Bash(bash <INSTALL>/skills/tick/preflight.sh)",
```

Without these, a one-shot tick triggers a permission prompt and unattended loops
stall.

**A permission rule is matched against the command text, and neither `<INSTALL>`
nor a variable expands inside one.** `SKILL.md` hands the agent a command in
which `${CLAUDE_PLUGIN_ROOT}` has *already* been replaced with the install's
absolute path, so that absolute path is what the rule has to contain. A rule
written as `Bash(uv run python $PR_PIPELINE_HOME/...)` matches nothing once the
skill is invoked from a plugin install — it is not an error, it just silently
fails to grant, and the symptom is a permission prompt on every tick rather than
anything in the tick log.

Get the path from `/pr-pipeline:tick` itself: run the skill and read the
resolved path out of the command it gives you. After `/plugin marketplace
update` installs a new cache version the path changes, so the rules need
updating with it — see "The install path resolves in two different places".

## Reviewer sandbox posture

On Linux, use `bash skills/tick/preflight.sh --sandbox-only` from the pipeline
checkout. A failure such as `bwrap: loopback: Failed RTM_NEWADDR: Operation not
permitted` can occur **before** a command starts. An absent output file alone
cannot distinguish this from a denied write. Check the system Bubblewrap
package and ask the host administrator to check the kernel audit log for
AppArmor namespace or capability denials. CI exercises its own Ubuntu and
macOS runners. It cannot attest to a different host's policy.

On macOS, use the same command in [disposable mode](README.md#reviewer-access).
If it reports that `xcrun` failed, install Apple's tools with
`xcode-select --install`. If a command reports `Operation not permitted`,
the profile lacks a path that the selected Python or Git needs. Run
`xcrun --find git` and check which Python preflight uses. Set
`PR_PIPELINE_PYTHON` to try another supported interpreter.

Keep host policy intact. For the loopback denial, see
[automatic approval](README.md#automatic-approval-for-review-commands).
Stop dispatch until preflight passes on this host with the intended policy.
A successful opt-in probe leaves the native failure visible. Do not retry
an approval denial or substitute a partial review.

Check `details.workspace` on the reviewer's `model_resolved` event against
[reviewer access](README.md#reviewer-access). In disposable mode the local
probe edits a synthetic candidate and verifies both original revisions with
`review-compare`. It also checks the discussion, a skill, a temporary file
and an inaccessible sample. Check disk space, the selected CLI, local Git
and the Python runtime if this fails. A setup failure requests a human
decision. Avoid attributing an unavailable tool to the PR.

The wrapper runs bare `codex exec` unattended. It captures the verdict
separately. Harvest posts the review comment and changes the labels.

The reviewer also passes `--ignore-rules`, `--ignore-user-config`, a scrubbed
`HOME`, a fresh `CODEX_HOME` with an authentication link, and explicit model/reasoning
settings. Bare `codex exec` is deliberate: on the pinned CLI, the review
subcommand writes prose into every output channel and ignores `--output-schema`.
The base SHA travels in the prompt rather than `--base` because `--base` is
review-subcommand-only.

Explicit automatic approval can allow commands outside the sandbox.
Read-only commands can still read files. Exercise only trusted projects.
The reviewer client needs a login and harvest can publish review text.
Keep the trusted-author and repository checks in place.

## Startup failure diagnostics

`startup_labels_invalid` exits 3 before HARVEST or DISPATCH when labels are
missing or their GitHub read fails. For missing labels, run the provisioning
command printed in stderr from the named target repository; it creates only
missing vocabulary labels. For read errors, restore GitHub access and retry.
The check repeats each tick, and `--loop` stops on failure. Unknown `ai:` labels
do not block startup; inspect the dashboard's **PARKED ITEMS** section.

`startup_repo_unconfigured` exits 6 before the label check, HARVEST, and
DISPATCH. The resolved target has no `[repos."owner/name"]` section in the
operator config. Run `/pr-pipeline:setup` for that repository. Do not add the
section by hand unless you also probe the route: an empty section says setup
chose this repository's grants and permission mode. Under `--loop` the entry's
reason says the repository was skipped; restart the loop after setup. See
[unconfigured targets](README.md#unconfigured-targets).

Every tick log starts with:

- `startup_context` — Python version, cwd, PATH directories, tick PID.
- `startup_probe` — where `gh`, `git`, and `codex` resolved on PATH and any
  `codex_problem` from running the selected launcher.

A `startup_probe_failed` entry exits with code 3 before HARVEST. For a
[Git access failure](README.md#git-access-at-startup), check the named
transport from the loop's launch environment. A working GitHub API login
alone does not verify a Git fetch. Fix access and restart the same command.

Setup prerequisites, Codex writer probes, tick startup and preflight give
`codex --version` five seconds to exit successfully with a nonempty version.
If the launcher fails, run the reported path
with `--version` from the same directory and shell. Repair that installation
or its interpreter. The pipeline never tries another Codex.

The tick resolves relative PATH entries from the directory where you started
it. An empty entry means that directory. The startup log shows the resulting
absolute entries. If the directory name contains `:`, the pipeline cannot
put it in PATH as one entry. Use only absolute PATH entries or start from
a directory without `:`. This error stops the tick before it opens the log.

If the launcher's first line selects Node, the diagnostic gives that
interpreter up to two seconds to report `process.arch`. On Apple
Silicon, an Intel Node reports `x64` and needs a different native package
from an `arm64` Node. If the launcher uses `env node`, put the intended Node
first on PATH. If it pins a path, check that interpreter. Make sure the
installed native Codex package matches the runtime. Retry prerequisites
and preflight from the environment that will start the tick. If setup's
route probe failed, rerun it before `write-config`.

If the tick log is empty or missing, the process never reached `main()`.
Check OS-level spawn failures such as E2BIG. Code 3 with no log and a message naming
Python >= 3.11 is `tick.sh` refusing to launch: no interpreter on PATH satisfies
the floor, so nothing ran. That is a PATH-precedence problem more often than a
missing install — a box can have 3.13 and still resolve `python3` to a 3.9 —
so export `PR_PIPELINE_PYTHON` with the path to a >= 3.11 interpreter rather
than reinstalling Python.

A `WARN: PR_PIPELINE_PYTHON (...) is not a usable Python >= 3.11` on a tick that
then runs normally means the pin was discarded and the interpreter came from
`PATH` instead — a typo'd path and a pin below the floor both land here. The
tick is not wrong, but the setting is not doing what it was set to do: fix the
path or unset it, or the next box where `PATH` resolves differently runs on an
interpreter nobody chose.

### The install path resolves in two different places

`SKILL.md` anchors its commands at `${CLAUDE_PLUGIN_ROOT}`, which is substituted
into plugin skill *content* as Claude loads it — the agent reads an absolute
path and never sees the variable. This file and `README.md` use the standalone
`~/.claude/pr-pipeline/bin/pr-pipeline` launcher. It resolves the current enabled
plugin using `claude plugin list --json` each time, so a shell command needs no
install-root variable. `CLAUDE_PLUGIN_ROOT` is not exported into a Bash tool
call's environment. `PR_PIPELINE_HOME` is an optional absolute development
checkout override; unset it to use the installed plugin again.

- **The standalone launcher is missing.** Run the launcher installation step
  described in [the quick start](README.md#quick-start-checklist), or rerun
  `/pr-pipeline:setup`, then retry.
- **The launcher prints a setup error.** Check `claude plugin list --json` for
  exactly one enabled `pr-pipeline@pr-pipeline` install. Fix missing/disabled or
  duplicate installs, ensure `claude` and `jq` are on PATH, or fix/unset an
  invalid `PR_PIPELINE_HOME`. An unreadable or removed cache path is an error;
  the launcher does not guess a different cached version.
- **An old command runs against `/skills/...`.** Replace the copied command
  with the standalone launcher; an empty shell variable is not an install root.
- **A session that is already running holds a stale `CLAUDE_PLUGIN_ROOT`.**
  The substitution happened once, when the session loaded the skill, so after
  `/plugin marketplace update` installs a new cache version that session keeps
  running the *previous* version's `tick.py` — with no error and no version
  mismatch to notice. Restart the session (or reinvoke the skill in a fresh
  one) before concluding that an upgrade did not take effect.

## Debugging pointers

| What | Where |
|---|---|
| Decision logic | `lib/pipeline.py` docstrings |
| Orchestrator | `lib/tick.py` |
| Process control | `lib/process_control.py` |
| Tick audit trail | `.claude/worktrees/.tick-log/tick-*.jsonl` |
| Engine or wrapper stderr | Per-worktree `stderr.log`; reviewer has bounded sanitized wrapper diagnostics only, while implementer/fixer engine stderr remains available |
| Dashboard | `/pr-pipeline:status` or `~/.claude/pr-pipeline/bin/pr-pipeline status` |
| Startup failures | First two entries of the latest tick log (see above) |
| OS-level spawn failures | `dmesg` for E2BIG, `ulimit -a` for arg limits |

The wrapper discards raw reviewer events and candidate output. It keeps
normalized skill-file identities, parse counters and [delegation and usage
evidence](README.md#per-attempt-token-usage) in `review-observation.json`.
Match the `reviewer_skill_observation` tick entry to its launch by dispatch ID,
including [reviews archived without a handoff](../status/EVENTS.md#events-and-confirmation).
The skill list identifies successful command references. It cannot confirm
that a skill ran. Reviewer child stderr still goes to
`DEVNULL`, so `stderr.log` contains only a bounded startup error class or fixed
`EngineExitError`.
Use `completion.json` for structured failure evidence. Implementer/fixer engine stderr
is still captured in `stderr.log`.

For missing skill observations, compare the audit log's `skill_context` requests
with `engine_result_summary` (Claude) or `reviewer_skill_observation` (Codex).
No observation means use is unknown; it is not proof of missing guidance. Inspect
the normal result/envelope for failures. See [skill observations](README.md#skill-observations).

## Delayed fixer confirmation

If a finished fix remains at `ai:fixing` or `ai:changes-requested`, inspect
the tick log and
`.claude/worktrees/.tick-state/publication/fix-N.json` in the target checkout.

1. Match the receipt's dispatch ID to `.claude/worktrees/pr-N/dispatch.json`.
   Compare the candidate in a `prepared` or `published` receipt with the
   local commit, exact Git ref and open PR. Replace the number, remote,
   branch and repository below with those in the dispatch.

   ```bash
   git -C .claude/worktrees/pr-42 rev-parse HEAD
   git ls-remote --refs origin refs/heads/fix
   gh pr view 42 --repo OWNER/REPO --json state,labels,headRefName,headRefOid,baseRefName,headRepositoryOwner,headRepository,isCrossRepository
   ```
2. If Git has the candidate and only the PR head is stale, leave the label,
   worktree, result, ownership and receipt intact. Keep the loop running or
   restart the same tick. The [confirmation window](README.md#delayed-fixer-confirmation)
   starts at `stale_since`. After a minute, `fixer_confirmation_delayed`
   explains the wait. Do not push or launch a replacement fixer.
3. On `fixer_confirmation_recovered`, check for `revision_handoff` to verify
   that the report and label transition also succeeded. On
   `fixer_confirmation_blocked`, check the recorded reason. If the receipt
   or local commit is unreadable, restore access before retrying. Keep the
   original result and receipt. A `prepared` receipt can survive an
   accepted push, even if the PR still shows the original head. Ask the
   owner to investigate missing or inconsistent evidence.
4. A later check can stop the handoff even after confirmation. Inspect the
   live description and comments for writes that already landed. Compare
   `pr-N.json` beside the receipt with the candidate. After confirmation
   the managed head must match it. Ask the owner to resolve a different
   head, destination or ownership record. Respect a hold or transfer to
   another stage.
5. For a [pending fixer escalation](README.md#pending-fixer-escalations),
   compare the archived `dispatch.json` and `fix-manifest.json` under
   `.claude/worktrees/.harvest-evidence/pr-N-DISPATCH_ID/` with the original
   dispatch and PR head. If the prepared archive is unavailable, restore
   access to the original evidence. Do not copy current scratch into it.
   Resume the same tick when the records and live PR agree.

## Fixer input escalations and resumed holds

The selection rule is in
[Comment trust and incomplete history](README.md#comment-trust-and-incomplete-history).
Use these tick-log entries to find which branch a PR took:

| Entry (`stage: fix`) | Meaning | Action |
|---|---|---|
| `fixer_input` | The fixer selected an input; admission and launch can still fail. `details.kind` is `review` or `approved`, and `details.author` names the comment author. | None. |
| `escalate`, reason `no trusted pipeline review comment or approved reviewer comment found — nothing to fix` | No operator review exists, and no approved comment is newer than the last pipeline comment. | Post a PR conversation comment or submit a change-request/comment review from the operator login or `approved_reviewers`. Only one leading review marker is allowed; inline-only threads do not start fixes. |
| `resume` | A newer approved comment moved the PR from `ai:needs-human-decision` to `ai:changes-requested`. | None; the fixer runs when admission allows. |
| `hold_retained` | The held PR kept its hold: another `ai:` label (known or unknown) other than `ai:changes-requested`, an `ai:changes-requested` that the operator did not add, a local `dispatch.json` or pending pickup, unreadable labels or label events, a PR that closed or lost its hold while `tick` read its comments, a failed relabel, an unreadable `.receipts/pr-<N>-approved-inputs.json`, a newest approved input that already started a fix, or the configured round cap (`ai:max-iterations`). | Remove the named label or resolve the marker; for an already-used comment, post a new comment. A failed read retries next tick. |
| `comment_history_refused` | History was incomplete, changed between reads, or an approved comment had unknown edit provenance. | Retry; no label changed and no engine started. |

An unreadable approved-input receipt also emits `hold_retained` at `stage: review`
and retains the reviewer marker and result. Inspect the receipt before retrying;
deleting it would erase local silent-attempt accounting. All fixer inputs and
reviewer harvest use the [shared round budget](README.md#comment-trust-and-incomplete-history).

An approved comment that was posted before the escalation comment does not
resume the PR: the pipeline already answered it. Post a new comment. A comment
from a login outside the approved list, or an approved comment that another
user edited, never starts a fix. Each distinct approved input counts as a
review round, so the PR can still reach `ai:max-iterations`.

## `--only` dispatch lists

The authoritative contract is README "[Dispatch list](README.md#dispatch-list---only)".
Use these log entries to check what a list-scoped tick did:

| Entry | Meaning |
|---|---|
| `only_scope_resolved` | The list was expanded after HARVEST. `details.only` is the parsed list; `details.scope` is the expanded dispatch scope, including each listed issue's open closing PR |
| `tick_scope_requested` | Logged by every tick that takes the lock, right after `startup_context` and before any startup check. `details.mode` is `full`, `target` (`details.target`), or `only` (`details.only`). A later resolved or unreadable record supersedes it; without one, the tick stopped before resolving its scope and started no engine |
| `skip` (`listed PR unreadable` / `listed PR is not an open PR with readable labels`, or the issue equivalents) | A direct read failed, returned a closed item or gave a malformed response. The next tick reads it again. List dispatch reads blockers without adding them to the list. |
| `only_scope_unreadable` | Expansion failed after HARVEST and stale reconciliation. No engine started; exit `2`; the next tick reads again. `reason` holds the GitHub or validation error |
| `loop_only_stop` | `--loop` stopped for the list. `--only list settled` in `reason`: every listed item was terminal, held, closed, or handed off on a quiet tick. `--only list exhausted`: the list's quiet streak reached the threshold. Work outside the list may still be queued |

Triage:

```bash
# What scope did each tick request, and did list expansion succeed or fail?
jq -c 'select(.action=="tick_scope_requested" or .action=="only_scope_resolved" or .action=="only_scope_unreadable") | {ts, action, reason, details}' .claude/worktrees/.tick-log/tick-*.jsonl
# Why was a listed item not dispatched?
jq -c 'select(.action=="launch_cleanup_failed" or (.phase=="dispatch" and (.action=="skip" or .action=="launch_refused")))' .claude/worktrees/.tick-log/tick-*.jsonl
```

- A listed item that never launches is ineligible or unreadable: look for its
  `skip` entry (hold, in-flight label, planning label, a stage label that its
  type cannot carry, untrusted author, a pickup label that the operator did
  not add, a blocker, admission, or a direct read that failed). `details.blocking_labels`
  names the labels that refused it, and `details.actor` names who added a refused
  pickup label. A `launch_refused` entry means that the item no longer qualified
  after worktree setup or that the final read failed. Check `reason` for the
  cause. For `launch_cleanup_failed`, check the error and dispatch ID before
  retrying. See the [issue gate](README.md#admission-gate-issue-authors) and
  [PR label actor gate](README.md#admission-gate-who-added-the-pr-label).
  A stage silently skips a PR that carries another stage's pickup label.
- A banner that shows `(requested; scope not resolved; no engine started)`
  means the newest tick stopped at startup, target resolution, or harvest
  before it resolved its scope. Check that tick's startup and
  `skip_reconcile_failed` entries.
- Repeated `only_scope_unreadable` with the same ambiguity reason (for
  example, multiple open closing PRs) will not clear by itself. The loop stays
  warm and harvests; resolve the ambiguity or restart without that item.
- The status banner reads tick logs. `STALE` there means no tick has run since
  the advertised next wake, so the list shown is history, not a live loop.

## Constants and boundaries

- Worktree root: `.claude/worktrees`
- Tick log directory: `.claude/worktrees/.tick-log`
- Tick mutex: `.claude/worktrees/.tick.lock`
- Wake-request file: `.claude/worktrees/.tick-state/wake-request`
- Quiescent streak: `.claude/worktrees/.tick-state/quiescent-counters/{queue,issue-N,pr-N,only-<key>}.txt`
  (counts qualifying quiet observations — see the
  [counter rules](README.md#target-completion-and-cadence))
- Wake watcher poll: 5s; nudge debounce floor: 10s, capped by the scheduled
  cadence deadline (`--loop` only)
- Engine progress heartbeat: `<worktree>/heartbeat` (mtime only), written at
  most once per 5s by each stage's existing stdout reader
- Stall threshold: `engine_stall_seconds`, 1800s shipped (3x the 600s longest
  legitimate silence, `MAX_LEGITIMATE_ENGINE_SILENCE_SECONDS`); plus
  `engine_stall_startup_grace_seconds`, 300s shipped, when no heartbeat file
  exists yet. Both are recorded per engine in `dispatch.json`.
- Admission cap: `max_in_flight` from the operator config (shipped default 3),
  read once at tick startup
- Timeouts: `review_timeout_seconds` 3600s, `implementer_timeout_seconds`
  3600s, `fixer_timeout_seconds` 3600s shipped; each engine's is its marker
  `deadline`
- Round limit: `max_iterations`, 5 shipped
- Engine skill bindings: `tick.FIXER_SKILLS` and `tick.IMPLEMENTER_SKILLS`,
  resolved as `<install>/skills/<name>/SKILL.md` before launch — the install's
  own copy, not the engine worktree's, so a target repository needs no copy of
  its own. Native discovery loads the existing installed `pr-pipeline` plugin;
  the Codex optional catalog is `native_skills.REVIEW_SKILLS`.
  Unreadable means the install is missing a file its prompt names. The tick
  checks once before DISPATCH: a `skill_unresolved` entry with `pr: null` names
  `blocked_stages` and `probe_paths`, those stages do not dispatch, labels stay
  unchanged, and the tick exits `2`. A `skill_unresolved` entry with an item
  number is the per-item launch backstop, which escalates that item (see README
  "Prompt-bound skills")
- Reviewer/fixer context: inspect the prompt's `.pr-pipeline-context-*/discussion.json`
  and any selected-report files in the stage worktree. They contain eligible
  text only. Check `discussion_filtered` for omission counts. If dispatch
  refuses a governing source, verify its repository, author, last body editor
  and latest title change on GitHub. `bodyParts`, `diffHunkParts`
  and `textParts` concatenate without separators. A required read/page or file
  failure logs its cause as a dispatch `skip` and retains the pickup label for
  retry. See the [governing-context contract](README.md#governing-context-the-fixer-is-handed)
  for source selection, pagination, attribution and excerpt budgets
- For fixer reports, inspect `report_protocol_version`, `report_transport`,
  `review_handoff`, and `review_sha256` in the marker, then `result.json`,
  `fix-rendered.md` and `fix-manifest.json` in scratch or `.harvest-evidence/`.
  With `report_transport="structured_output"` the report is `result.json`'s
  `structured_output`; prose in `result` is ignored. "Missing structured revision
  report" means that object is absent or not an object (check `is_error`,
  `subtype` and `stderr.log`). "Missing or malformed JSON revision report" occurs
  only for a marker without `report_transport` (Codex or older Claude dispatches).
  Its final message must be the JSON report. See [report transport](README.md#report-transport). The manifest records
  complete source/rendered digests and validation reason. A malformed or
  oversized report takes a human hold; do not rerun code merely to repair prose.
  See [complete fixer reports](README.md#complete-fixer-reports) for limits,
  outcomes and operator recovery.
- If writer harvest logs `corrupt_marker_escalate`, preserve
  the worktree and compare `dispatch.json` with the controller's
  [publication record](README.md#rewrite-authority-and-recovery). Check the
  dispatch ID, branch and base before retrying. Do not remove either record to
  resume a PR. If a hold interrupted handoff, inspect both the issue and the
  PR. The branch or PR can already exist without a review label. If the
  PR's workflow labels changed during confirmation, leave them in place
  and let the next tick reconcile the handoff.
- If an implementation PR is missing on retry, check `handoff_pr` in the
  [publication record](README.md#rewrite-authority-and-recovery). Inspect
  the recorded PR by number. If the value is `"creating"` or absent on a
  published record, run `gh pr list --head agent/issue-7 --state all`
  in the target repository with the actual issue number in place of `7`.
  Preserve the receipt and archived result for
  the owner if creation is ambiguous or the original PR has closed.
- If dispatch reports missing rewrite permission, inspect the live PR and
  follow the [adoption steps](README.md#rewrite-authority-and-recovery).
  No fixer ran. If a push was interrupted, preserve the publication and
  ownership records and retry the same tick to confirm what landed. If
  the branch is back at its original head, ask the owner before a new
  dispatch. A merge to the same base branch alone does not block the push.
- If `ai:revised` persists without a reviewer, compare the live head and
  trusted discussion with `fix-N.json` in the
  [publication directory](README.md#rewrite-authority-and-recovery).
  An `already reviewed` setup failure means the requested round would
  reuse an existing review. Switching to `ai:implemented` can lose the
  fixer identity.
  Follow the [re-review recovery steps](README.md#complete-fixer-reports).
- For a refused implementation publication, compare the
  [completion](README.md#implementer-completion) in `result.json` with
  `git rev-parse HEAD` in the issue worktree and the candidate in any
  [prepared or published receipt](README.md#rewrite-authority-and-recovery).
  Preserve the evidence if they differ. An owner must resolve the mismatch.
- Initial PR metadata: inspect `.pr-publications/issue-<N>-<dispatch-id>/`
  for the original `.pr-body.md` and `decision.json`. `pr_metadata_retry` means
  a source, staging, or retention I/O operation failed; scratch remains under
  the bounded harvest retry policy. Conflicting closure authority or oversized
  content uses the normal human-decision escalation with the reason and source
  archive. Missing/hidden primary references use a marked controller header and
  preserve the report; inspect `controller_reference` in the decision. A
  successful-create retry uses the existing PR, preserving human
  content and applying any required notice through the guarded body update.
- Fixer PR-body revision: engine writes `<fixer worktree>/.pr-body-revision.md`
  after its final commit, first line `pr-body-revision: <dispatch_id>`, second line
  `pr-body-revision-head: <candidate OID>`; the harvest validates it against the
  marker's `pr_body` provenance block (`digest`, `summary_closes`, `closes`,
  `truncated` — all four or the block is corrupt), re-reads labels/head/body
  immediately before the write, and applies it with `gh pr edit --body-file`
  before the `ai:revised` relabel. A hold stops the handoff. A changed head
  or body defers the edit. Check `pr_body_revision_withheld` and the
  [fixer confirmation events](#delayed-fixer-confirmation). Body
  staged under `.claude/worktrees/.receipts/`, never the worktree. Max body
  length `tick._PR_BODY_MAX_CHARS=65536`, enforced against both the character
  count and the UTF-8 byte length; the classifier reads at most
  `tick._PR_BODY_REVISION_READ_LIMIT`
- Trusted reviewer gate: `[operator] login` from
  `~/.claude/pr-pipeline/config.toml` (env override `PIPELINE_TRUSTED_AUTHOR`)
  and the repository resolved from Git. `PIPELINE_REPO` must match exactly one
  local remote; fetch and push destinations must agree. Failed resolution logs
  `startup_target_invalid`; a missing login or target outside `[scan] repos`
  exits 3 before GitHub access, including in `--loop` mode.
- Worktree target validation: `launch_failed` with a target error on stderr
  means the implementer/fixer's effective remote differs from startup's target.
  Reviewer harvest logs `target_context_invalid` and retains its marker and
  result before fetching. Inspect `git remote get-url --all <remote>` and
  `git remote get-url --push --all <remote>` in that worktree, including its
  `includeIf`, worktree settings and engine `GIT_CONFIG_*` environment. Correct
  the configuration and rerun the tick; do not discard retained review evidence.
- Configuration errors: a malformed `first_review`, `base_ref`, `permission_mode`,
  `[operator] login`, `approved_reviewers`, `verify_tools`, `checklist_paths`, `[scan] repos`, engine
  route (`impl_engine`, `impl_model`, `fix_engine`, `fix_model`, `impl_effort`,
  `fix_effort`, `review_model`, `review_effort`, or the matching flag), or any deadline, stall, round,
  cooldown or cadence key exits 3 with `startup_config_invalid` naming the key —
  none of them has a reading that is both conservative and the one the operator
  wrote. An integer key holding a boolean, float or string, a value below its
  minimum, a wake of exactly 300s, or a stall threshold that is not between
  600s and all three engine deadlines is refused this way. A malformed
  `allow_touching` does: it logs `startup_config_warning`, resolves to the
  closed gate, and the tick runs. A container declared as a non-table
  (`[[defaults]]`, `[[scan]]`) and a relative `$PR_PIPELINE_CONFIG` /
  `$CLAUDE_CONFIG_DIR` are errors too. Grep the tick log for `startup_config_`
  when a setting looks ignored
- If `startup_config_invalid` names `impl_model` or `fix_model` after an
  engine change, check the repository and `[defaults]`. A blank repository
  model can still select a shared default that setup probed on the previous
  engine. Choose a [compatible replacement](README.md#deadlines-stall-limits-routing-and-cadence)
  before running setup again.
- `startup_route_unprobed` reports other changes to a writer's engine or
  model, or a Codex writer with no measurement for that stage. Rerun setup
  to refresh both stage records. A Codex permission conflict stops the tick.
- Reviewer Codex floor: `codex-cli 0.142.5`

## Reviewer report failures

For a protocol 2 reviewer escalation, inspect `review-manifest.json` at the
`.harvest-evidence/` location named in the notice. `validation_reason` separates
invalid or oversized output from a valid `needs_human_decision` report.
`review.json` retains original bytes; `review-rendered.md` retains the complete
render, including oversized content. Do not truncate the source to force
publication. A failed archive, post, or relabel retains the marker and source
for retry. A missing or mismatched completion version is not accepted as legacy
completion. See the [report contract](../../docs/reference/reviewer-report-contract.md)
for recovery ownership and compatibility.

## Codex write-stage failures

Inspect `stderr.log`, `result.json`, and the dispatch/harvest log before retrying.
Confirm `codex --version` from the target environment; a Node wrapper can select
a different architecture or installation there. Codex 0.171.0 supports the
write adapter. Do not combine `--sandbox` with `--approve-for-me`. A sandbox
filesystem refusal can require the normal automatic approval request; an
approval-review denial must end the run with an explicit blocked outcome.
Never bypass policy to make a probe pass.

Missing native skill links, empty guidance, or catalog collisions require
repair of the installation/target. Do not replace user-owned skill directories.
A result file or heartbeat never overrides live process custody. Preserve
markers and evidence after publication failure, then let the next tick retry.
See [Optional Codex write stages](README.md#optional-codex-write-stages) for
the policy and native acceptance requirements.

## Admission errors

If an eligible item cannot start, look for `admission_error` in
`.claude/worktrees/.tick-log/*.jsonl`. A corrupt marker blocks dispatch
across the checkout. The skip reason names the affected `dispatch.json`,
which can belong to a different item. Preserve that file, the worktree and
any result. Check the file type first. If the path is a pipe or another
special file, leave it in place and ask the owner to check the worktree.
For a regular file, check the stage and compare it with the controller's
[publication record](README.md#rewrite-authority-and-recovery).

Implementers and fixers require `publication`. If the run predates this
field, follow the [upgrade steps](../../CHANGELOG.md#writer-publication-upgrade)
to finish it with a compatible controller. If the marker changed or its
origin is uncertain, stop and ask the owner to reconcile the records.
Do not invent fields or delete a marker to release a slot.
