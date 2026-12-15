# Data flow

The [controller](control-plane.md) and [workers](engine-execution.md)
exchange files in a target worktree. A later tick must be able to tell
which dispatch produced a result and whether that dispatch has finished.

1. Prepare a [worktree](#worktree-management) and record a launch lease.
2. Bind the worker identity and output to the dispatch. See the
   [handoff files](#file-based-handoff) for the records each role uses.
3. Check the process group and completion evidence before interpreting
   [the result](#sentinel-tokens). A result file alone cannot release custody.
4. Publish the decision under the [publication rules](control-plane.md#publication-ordering).
   Preserve recovery evidence if a step fails.

## Worktree management

The controller creates worktrees under `.claude/worktrees/` in the target
repository. It starts each worker in the assigned worktree. The reviewer
uses that directory directly.

**Implementation worktrees:** The tick creates a worktree via
`git worktree add .claude/worktrees/issue-<N> -b agent/issue-<N> <base-sha>`.
The base SHA is fetched from the configured `base_ref`, or from the canonical
target's GitHub default branch when the setting is blank. Dispatch pins the
branch and SHA in its marker; harvest uses that branch when creating the PR.
After a successful handoff, harvest cleans up the issue scratch directory.
PR dispatch uses a separate path keyed by the PR number.

**PR worktrees (fix stage):** `.claude/worktrees/pr-<N>/` persists across
fix cycles. The fixer's worktree is (re)created as a detached checkout of
`<remote>/<head-ref>` — never a named-branch checkout, so a stale implementer
worktree still holding the branch cannot collide with fixer dispatch.

**PR worktrees (review stage):** `codex exec` runs with its cwd set to
`.claude/worktrees/pr-<N>`, checked out detached at the pinned PR head SHA.
The reviewer runs under `-s read-only`, so no writes to the worktree occur.

Worktree creation uses `git worktree add`. Cleanup happens when a tick sees
a worktree for a merged/closed PR (`git worktree remove`). When the scratch
tree is archived instead of removed in place, the shared archive finalizer
*moves* the directory into the evidence tree and immediately runs
`git worktree prune`; terminal harvest and stale/markerless redispatch recovery
all cross that boundary. Failure is logged as deferred metadata garbage
collection because the evidence has already moved into archive custody.

## File-based handoff

Each worktree contains pipeline state files:

```
.claude/worktrees/pr-100/
├── dispatch.json      # Published around engine start; carries process identity
│                      # {engine, pid, start_time, pgid, stage, deadline, dispatch_id,
│                      #  pr_number, base_ref, base_sha, head_sha, pre_label,
│                      #  base_tip_sha (review only: base tip freshness anchor;
│                      #  base_sha is then the merge-base diff anchor),
│                      #  fix_round (review only, after a no-change fixer),
│                      #  review_sha256 (fix only: originating review fingerprint)}
├── completion.json    # Reviewer-only wrapper exit proof and HARVEST gate
│                      # {dispatch_id, exit_status, wrapper_pid, start_time,
│                      #  result_valid, error_class (required on failure only)}
├── result.json        # Claude engines (implement/fix): JSON envelope
│                      # written via --output-format json
├── review.json        # Codex reviewer: typed verdict + findings, atomically placed
│                      # by engine_wrapper.py after schema validation
├── review-observation.json
│                      # bounded sanitized reviewer skill-file evidence
├── stderr.log         # Reviewer: bounded sanitized wrapper diagnostics only;
│                      # implementer/fixer engine stderr remains captured
├── prompt.txt         # The prompt that was dispatched
└── (repo files...)    # The actual code
```

After a successful recheck handoff the fixer harvest can increment
`.claude/worktrees/.iter/pr-<N>`. This best-effort cache is outside the
worktree. The [round budget](control-plane.md#iteration-counter) uses
trusted history and approved input records.

Marker and reviewer-completion files are written **temp-then-rename** so every read
sees a complete object — under the tight adaptive cadence a tick can fire while a
marker is mid-write.

**Reviewer completion authority.** The Codex reviewer runs through
`engine_wrapper.py`. HARVEST requires both a non-empty `review.json` and a valid,
dispatch-bound `completion.json` proving successful exit and schema validation. A
bare reviewer result is stale, never complete. Separately, the wrapper always
publishes a strict dispatch-bound failure envelope when startup/spawn fails or the
reviewer exits non-zero: it has `result_valid=False`, a non-empty `error_class`, and
no authoritative review result. Once the recorded reviewer is proven dead, that
envelope classifies as `failed` and terminally routes to human decision rather than
spending another reviewer run.

**Failed reviewer evidence custody.** The terminal branch is archive before relabel:
copy and validate the dispatch evidence first, then relabel `ai:reviewing` to
`ai:needs-human-decision`, then clear the attempt counter, then finalize the archive
by moving scratch. The counter clears before the move so a crash between the two
cannot strand a stale durable count after the marker is gone. Archive failure before
relabel retains scratch and the in-flight label. Relabel failure retains both the
pre-transition archive and scratch so a later tick retries the terminal route without
redispatch. If final archive completion fails after relabel, the terminal label
remains authoritative and the pipeline retains scratch for operator recovery.

**Reviewer output suppression and observability.** Reviewer JSONL stdout is drained
through a bounded sanitizer; raw events, prompts, messages, commands, output, and
absolute paths are discarded. `review-observation.json` retains only normalized
`SKILL.md` identities referenced by successful command events and fixed counters.
Dispatch records requested skill names separately in the audit log; see
[skill observations](../../skills/tick/README.md#skill-observations).
The current CLI exposes no explicit invocation event, so this is command-reference
evidence, not proof that the file was opened or the skill was semantically invoked.
Missing or malformed observation is non-authoritative
and never changes completion, custody, relabeling, or cleanup. Reviewer child stderr
is redirected to `DEVNULL`. The reviewer's per-worktree `stderr.log` contains only a
bounded sanitized startup error class or fixed `EngineExitError` marker. Structured
failure details remain in `completion.json`. This boundary does not apply to Claude
stages: implementer/fixer engine stderr remains captured in their per-worktree
`stderr.log`.

**Wrapperless implementer/fixer completion authority.** Claude implementers and
fixers write `result.json` directly and do not produce `completion.json`. Once the
recorded process is proven dead, a non-empty `result.json` is ready for harvest in
memory. The tick does not persist a synthetic envelope or claim a verified zero exit
status. A zero-byte result remains stale. Missing sentinels are then classified as a
known transient quota/limit result or a genuine escalation; transient results share a
provider-domain cooldown and consume at most `MAX_DISPATCH_ATTEMPTS`.

**Strict marker validation (fail closed).** Atomic rename prevents torn writes but does
not prove a marker carries the fields recovery acts on. Before any liveness check, kill,
cleanup, revert, or label transition, the marker is validated by *type, enumeration, and
identity* (`valid_marker`): it must carry the full provenance set (`engine`, `stage`,
`pr_number`, `deadline`, `base_ref`, `base_sha`, `head_sha`, `pre_label`) with no unknown
fields, a known stage-appropriate engine (`codex` for review; `claude`, `claude-ds`, or `codex`
for implement/fix), a known `stage` matching the directory's PR/stage, a finite
`deadline`, a `pre_label` that is one of the real pre-dispatch labels
(`ai:implemented`/`ai:revised`, never an arbitrary or terminal label a revert would
promote to), and **exactly one**
ownership signal (a usable `pid` XOR a `launching` state). The optional
`base_tip_sha` (review markers only; the two-SHA freshness anchor) is likewise
validated as provenance when present — it must be a canonical 40-hex commit OID,
since a malformed value would silently degrade the drift guard to the merge-base
fallback. The optional `fix_round` is also review-only and must be a lowercase
64-hex token. The optional `review_sha256` is fix-only and must also be a
lowercase 64-hex fingerprint; it pins the review handed to that fixer.
`approved_input_sha256`, when present, is fix-only, lowercase 64-hex, and requires
an approved-comment handoff (version 3). It pins the GraphQL source identity
independently of body text. Harvest preserves it in the controller header;
re-review resolves that exact source and body. See the authoritative
[selection and round rules](../../skills/tick/README.md#comment-trust-and-incomplete-history).
An invalid marker is treated as marker-less, and marker absence is
never evidence: reconciliation **retains** the `ai:reviewing` label and takes no
action rather than driving an incorrect revert from a corrupt record. The one
place a corrupt marker still escalates is *dispatch* — an item selected from a
pickup label whose worktree holds an unreadable marker moves to
`ai:needs-human-decision` and keeps the marker for inspection, because there the
tick is about to spend money and cannot prove no engine is already running. That
exception is about imminent spend, not about custody inference. It is reached
only for a candidate that cleared the label eligibility gate: an item also
carrying an in-flight label is skipped before its marker is read, so a partial
transition on another machine cannot be escalated on this one. It is also
narrowed by stage: one item has one scratch directory, so a fix-stage dispatch
can find a *reviewer's* marker there. A marker that is structurally valid for
the item but records another stage is that stage's custody, not corruption —
dispatch skips and leaves it to its own harvest. Only a marker this stage could
plausibly have written may be judged corrupt. Neither branch strands the loop: a
live sibling engine is engine-occupied, so the admission marker scan counts it
and cadence stays warm on its deadline; a dead one is in its own stage's
reconcile set (HARVEST unions local markers with the label query) and is cleaned
there.

## Reviewer dispatch marker lifecycle
0. Label eligibility, before the marker is even read: dispatch point-reads the
   candidate's complete label set and requires exactly one pickup label across
   all stages — this stage's — with no hold and no in-flight label, rejecting
   identities already in the tick's shared authoritative in-flight set first.
   The marker scan below answers "did *this* machine already launch?"; only the
   label set can answer "did *any* machine?", and a partial transition elsewhere
   leaves both labels in place for the life of that engine. The shared list is
   the third answer — "did this *tick* already launch, at any stage?" — and it
   is the only one that survives a GitHub read that lags within one DISPATCH
   phase.
0b. Replay safety: before launching, dispatch skips any PR whose worktree already has a
   live `dispatch.json` with no result file — an engine is already in-flight. A prior
   tick may have written the marker and launched the engine but failed to flip the
   label before returning, leaving the PR in the pickup set; without this guard the
   next tick would launch a duplicate engine into the same worktree and double-spend.
   An unreadable or unclassifiable marker retains custody and moves a pickup item to
   `ai:needs-human-decision`; it is never deleted or skipped indefinitely.
1. Tick writes a `launching` lease (`dispatch.json` with `state: "launching"` and
   `dispatch_id` but no PID), spawns the engine, and *then* flips the label to
   `ai:reviewing`. The order is **lease → launch → relabel** in all three stages
   (reviewer `tick.py:5942`→`5994`, implementer, fixer), not lease → relabel →
   spawn. This is deliberate — a relabel that lands before a failed spawn strands
   the item at an in-flight label with nothing running — but it means **the label
   is not a pre-spend acquisition lock**. Two ticks that select the same item
   before either relabel lands will both spawn a paid engine; the loser's relabel
   then fails and it terminates its engine (see the failure branch below), so the
   spend is real but bounded. Closing that window needs compare-and-swap
   acquisition, which is out of scope here and deserves its own measurement.
2. The engine wrapper (`engine_wrapper.py`) leads a dedicated process group
   (`start_new_session=True` at dispatch; `os.setpgrp` only when not already the
   leader), then replaces the lease with a full ownership marker carrying
   `pid` + `start_time` (OS-reported) + `pgid` (= wrapper PID, since it is the group
   leader) + `dispatch_id` before spawning codex. The child inherits the process group.
3. The wrapper validates exit status and the dispatch-pinned report protocol,
   then atomically retains the original output. Protocol 2 captures invalid
   reports too, so harvest can explain a protocol failure without repeating code
   work. Legacy and nonzero-exit rejected bytes use `review-rejected.json`.
4. The next tick validates dispatch identity and protocol binding in
   `completion.json`. Legacy completion requires exit 0 and `result_valid=True`;
   protocol 2 requires exit 0 and captured output, with validity recorded
   separately. Harvest validates again, archives source/render/manifest, publishes
   the report or escalation, and cleans up only after the required remote
   transition. A bare result without a valid completion envelope is not harvested.
5. A dispatch-bound failure envelope (`exit_status != 0`, `result_valid=False`,
   non-empty `error_class`) plus a dead reviewer classifies as `failed`. HARVEST
   archives evidence, terminally relabels to `ai:needs-human-decision`, and finalizes
   cleanup under the custody rules above. It never reverts for reviewer redispatch.
5a. If `dispatch.json` exists but no valid success or failure envelope and the PID
   is dead (identity `mismatched` or process gone) → stale dispatch: tick reverts the in-flight label to
   its pre-dispatch label so the next dispatch phase re-queues it. Liveness uses
   three-valued identity verification (matched/mismatched/unknown); `unknown` retains
   custody (never treated as dead). **Bounded:** each revert increments a durable
   per-PR attempt counter; once it would reach `MAX_DISPATCH_ATTEMPTS`, reconcile
   escalates to `ai:needs-human-decision` instead of reverting.
5b. If the marker is a `launching` lease (written pre-spawn, real PID never published
   because the tick crashed between spawning codex and rewriting the marker) → the
   paid child's liveness is unprovable, so reconcile **escalates** rather than treating
   it as stale and re-dispatching (which would double-spend).
6. If the PID is still alive but `deadline` has passed → hung engine: tick kills the
   entire process group (`terminate-group` via `os.killpg`), escalates to
   `ai:needs-human-decision`, frees the slot, and excludes the dispatch from the
   in-flight cadence input so it cannot pin the loop at "busy". Kill only fires when
   identity is `matched` — never on `unknown` or `mismatched`.
7. Terminal-PR cleanup (merged/closed while reviewer runs) also uses identity-verified,
   group-aware termination before dropping the scratch.
8. Retained or completed scratch is archived under
   `.claude/worktrees/.harvest-evidence/` before redispatch cleanup. Markerless
   interrupted-harvest state uses a `retained-markerless` archive suffix; repeated
   incidents get separate numeric suffixes. The entire original tree moves under
   `scratch/` so untracked and unknown recovery files cannot be lost.
   Archive creation, artifact copy, diagnostic snapshot writes, and the final scratch
   move are mandatory: any failure retains the original scratch for operator recovery.

**Stale-label reconciliation.** After HARVEST, the tick compares authoritative
in-flight labels with local markers. Every markerless in-flight item is
**retained** — the sweep has no mutating branch at all, including for an
`ai:implementing` issue that has an open closing PR, because
`gh search prs "Closes #N"` is a full-text match that hits drafts and PRs under
active revision, and removing the label would leave the issue carrying no
pipeline label. A per-item point-read runs only so `stale_label_retained` is
logged against the item's authoritative current label rather than a stale search
index row; a failed or malformed read leaves the label unchanged either way. In
targeted mode the sweep is restricted to the requested item; an `--only` list
does not restrict it. Global in-flight
labels participate in no admission accounting at all: the cap counts this
machine's dispatch markers. See
[Why custody is not inferred, and not yet proven](control-plane.md#why-custody-is-not-inferred-and-not-yet-proven).

## Sentinel tokens

These are the logical verdicts the harvest acts on. The implementer emits its
token literally in `result.json` because its prompt instructs it to. A new fixer
returns its outcome as the `outcome` field of a report pinned by
`claude -p --json-schema`; harvest reads it from `structured_output` (see
[Report transport](../../skills/tick/README.md#report-transport)). Legacy fixer
dispatches emit the token literally. The reviewer is different: its verdict is
a **typed field in `review.json`**, pinned by `codex exec --output-schema` (see
[reviewer execution](engine-execution.md#reviewer-codex)) — the harvest reads `verdict` directly, not a string in
prose. The `ready_for_human`/`changes_requested` schema values map to the
logical verdicts below. Protocol 2 also supports `needs_human_decision`, which
publishes a report without counting a completed code-review round. The
[reviewer report contract](../reference/reviewer-report-contract.md) owns structure,
compatibility, publication bounds, and stable finding handoff.

| Verdict | Source | Meaning |
|---|---|---|
| `IMPLEMENTATION_COMPLETE` | Implementer (literal in `result.json`) | Code committed and pushed |
| `NO_BLOCKERS_READY_FOR_HUMAN` | Reviewer (`review.json` verdict `ready_for_human`) | Clean review, no findings |
| `BLOCKERS_FOUND` | Reviewer (`review.json` verdict `changes_requested`) | Review found issues |
| `FIXES_PUSHED_RECHECK_NEEDED` | Fixer (report `outcome` in `structured_output`) | Revisions committed and pushed (claim — cross-checked against the live head at harvest) |
| `NO_CHANGES_RECHECK_NEEDED` | Fixer (report `outcome` in `structured_output`) | Every finding explicitly needs no change, with a reason; unchanged pinned head required; re-review requested |
| `NEEDS_HUMAN_DECISION` | Any | Scope/design question for the developer |

When an available result has no valid outcome (no sentinel for a Claude engine;
unparseable or schema-invalid reviewer output):
- Review stage: route unusable output to `ai:needs-human-decision`; protocol 2
  retains the original output and publishes the validation reason without a completed round
- Fix stage: treat as `NEEDS_HUMAN_DECISION` (ambiguous output escalates)
- Implement stage: treat as `NEEDS_HUMAN_DECISION`

Missing reviewer output follows the wrapper and completion recovery described
above; it cannot be harvested as a captured report.
