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
The [final issue check](../reference/pr-pipeline-internals.md#issue-dispatch)
uses the controller record outside the worktree to distinguish an unstarted
lease from a possible spawn. After a successful handoff, harvest cleans up
the issue scratch directory.
PR dispatch uses a separate path keyed by the PR number.

**PR worktrees (fix stage)** use `.claude/worktrees/pr-<N>/` detached at the
fetched target base. Dispatch stages the complete PR before launch. Controller
[publication records](../../skills/tick/README.md#revision-commits-and-review-scope)
survive scratch cleanup under `.claude/worktrees/.tick-state/publication/`.

**PR worktrees (review stage).** The wrapper runs in
`.claude/worktrees/pr-<N>`, checked out detached at the pinned PR head.
In [disposable mode](../../skills/tick/README.md#reviewer-access), the
Codex client runs commands in a separate project under `pr-<N>-scrub`.
It can read the original discussion. Harvest uses the wrapper's report
and discards experimental edits with scrub cleanup. In the other modes,
commands start in the original worktree with a read-only sandbox.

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
│                      #  fix_round (review only, after a controlled fix or no-change),
│                      #  publication (required for both writers, target, branch and tree),
│                      #  review_sha256 (fix only: originating review fingerprint)}
├── completion.json    # Reviewer-only wrapper exit proof and HARVEST gate
│                      # Protocol 2 records capture and validity separately
├── result.json        # Implementer or fixer output from the writer adapter
├── review.json        # Captured reviewer output, possibly invalid in protocol 2
├── review-observation.json
│                      # sanitized skill, delegation and usage evidence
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

**Reviewer completion authority.** HARVEST checks the dispatch-bound
`completion.json` from `engine_wrapper.py`. Follow
[reviewer lifecycle steps 3–5](#reviewer-dispatch-marker-lifecycle) to
distinguish a captured report, a failed process and a stale dispatch.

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
absolute paths are discarded. `review-observation.json` retains normalized
`SKILL.md` identities referenced by successful command events, parser counters
and [delegation and usage evidence](../../skills/tick/README.md#per-attempt-token-usage).
When reconciliation bypasses ordinary harvest, the archive finalizer checks
the reviewer marker and the matching success or failure envelope before
logging the observation. It logs before moving scratch because the move
removes the dispatch marker from the next tick's search. A retry uses the
same dispatch ID.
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

**Implementer and fixer completion.** The Claude stream adapter
(`claude_stream_wrapper.py`) reads `--output-format stream-json` events.
Codex writers use `codex_write_wrapper.py`. Both adapters reject duplicate
JSON fields. They require a nonempty string event type with no surrounding
whitespace. A malformed final event invalidates an earlier success before
the adapter writes `result.json`.
For both [Codex writer stages](../../skills/tick/README.md#optional-codex-write-stages),
the completion must cover the selected message. A malformed completed item
or an agent message after `turn.completed` without a new `turn.started`
invalidates the stream.
The [writer completion rules](../../skills/tick/README.md#implementer-completion)
specify which adapter exit fields the dispatch requires.
Neither adapter writes the reviewer’s `completion.json`. Once the
recorded process is proven dead, a non-empty `result.json` is ready for harvest in
memory. The tick does not persist a synthetic envelope or claim a verified zero exit
status. A zero-byte result remains stale. Harvest checks the [stage outcome](#sentinel-tokens).
Recognized transient quota or limit errors share a provider-domain cooldown
and consume at most `MAX_DISPATCH_ATTEMPTS`.

**Strict marker validation (fail closed).** Atomic rename prevents torn writes but does
not prove a marker carries the fields recovery acts on. Before any liveness check, kill,
cleanup, revert, or label transition, the marker is validated by *type, enumeration, and
identity* (`valid_marker`): it must carry the full provenance set (`engine`, `stage`,
`pr_number`, `deadline`, `base_ref`, `base_sha`, `head_sha`, `pre_label`, `dispatch_id`) with no unknown
fields, a known stage-appropriate engine (`codex` for review; `claude`, `claude-ds`, or `codex`
for implement/fix), a known `stage` matching the directory's PR/stage, a finite
`deadline`, a `pre_label` that is one of the real pre-dispatch labels
(`ai:available` for implementers, `ai:changes-requested` for fixers,
`ai:implemented` or `ai:revised` for reviewers), and **exactly one**
ownership signal (a usable `pid` XOR a `launching` state). The optional
`base_tip_sha` (review markers only; the two-SHA freshness anchor) is likewise
validated as provenance when present — it must be a canonical 40-hex commit OID,
since a malformed value would silently degrade the drift guard to the merge-base
fallback. The optional review-only `fix_round` holds the lowercase 64-hex
SHA-256 digest of the fixer dispatch ID. Controlled rewrites prefix it with
`changed:`. No-change rounds retain the bare digest to preserve replay keys.
Both writer stages require `publication` with nonempty `repo`, `remote`,
`branch` and `tree` values. Review markers cannot carry it. A fixer also
requires the report version and a review handoff whose comment digest
matches the lowercase 64-hex `review_sha256` fingerprint.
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
tick is about to spend money and cannot prove no engine is already running.
A pending pickup blocks that escalation while the tick resolves ownership.
Dispatch checks the marker only after the candidate clears the label
eligibility gate. An item also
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

The [first AI review](../../skills/tick/README.md#first-ai-review) has a separate
local record. Every reviewer wrapper, including a standard one, reserves
`.claude/worktrees/.review-starts/<owner>+<repo>-pr-<number>` immediately
before starting Codex. The repository name is case-insensitive. Under a
short directory lock, the wrapper creates the file exclusively and flushes
the dispatch ID and directory before spawn. An enhanced wrapper that lost
the race must stop. A confirmed spawn failure removes only its own new
record. Any surviving entry, even an interrupted reservation, prevents
another enhanced start. Scratch cleanup never removes this evidence.
It provides no authority to publish, signal a process or advance a label.

Older wrappers left no start record. Before granting an enhancement,
dispatch checks the PR's reviewer bundles in `.harvest-evidence/`, including
those archived earlier in the same tick. A result or an uncertain reviewer
start rules out the enhancement. A matching wrapper startup failure can
establish that Codex never started. An unversioned review can reach cleanup
without an archive, so harvest records its completed start before releasing
the PR. Neither a fixer dispatch nor another PR's archive counts.

0. Label eligibility, before the marker is even read: dispatch point-reads the
   candidate's complete label set and requires exactly one pickup label across
   all stages — this stage's — with no hold, in-flight label, planning label
   or issue-only stage label, rejecting
   identities already in the tick's shared authoritative in-flight set first.
   The marker scan below answers "did *this* machine already launch?"; only the
   label set can answer "did *any* machine?", and a partial transition elsewhere
   leaves both labels in place for the life of that engine. The shared list is
   the third answer — "did this *tick* already launch, at any stage?" — and it
   is the only one that survives a GitHub read that lags within one DISPATCH
   phase.
0a. Label actor: dispatch reads the PR's label events and requires that the
   operator's login added the pickup label. It repeats this check, with the
   state and labels, after worktree setup and directly before the spawn. A
   refusal removes the worktree and its lease and writes no label
   ([label actor gate](../../skills/tick/README.md#admission-gate-who-added-the-pr-label)).
0b. Replay safety: before launching, dispatch skips any PR whose worktree already has a
   live `dispatch.json` with no result file — an engine is already in-flight. A prior
   tick may have written the marker and launched the engine but failed to flip the
   label before returning, leaving the PR in the pickup set; without this guard the
   next tick would launch a duplicate engine into the same worktree and double-spend.
   An unreadable or unclassifiable marker retains custody. Dispatch normally
   escalates the item to `ai:needs-human-decision`. A pending pickup blocks
   that mutation until the original request is resolved.
1. Tick writes a `launching` lease (`dispatch.json` with `state: "launching"` and
   `dispatch_id` but no PID), spawns the engine, and *then* flips the label to
   `ai:reviewing`. The order is **lease → launch → relabel** in all three stages
   to avoid stranding a busy label on spawn failure. Before spawning, the
   controller reserves pickup outside scratch. The fixer reserves pickup before
   it consumes an approved request or replaces the prior publication record.
   A failed reservation leaves both intact and starts no worker. After launch
   the controller replaces the reservation with a request
   bound to the published process marker. If publication or binding fails,
   the tick stops its local group. After proven group death it counts the
   attempt pinned in the reservation, then archives and releases the guard.
   A failed count keeps the guard and worktree. The third counted start keeps
   them too, so the attempt limit also bounds launches the tick cannot record.
   If both PID writes failed, the controller can finish counting from
   `stopped: true` and the matching launch lease. An exhausted lease with
   this proof and the matching charge no longer occupies a worker slot.
   Until both steps succeed, the reservation blocks ordinary harvest.
   No label request has started at this point.
   After a successful edit the controller checks the marker and pickup
   record again before clearing its own record. An error or interruption requires
   [readback and recovery](../../skills/tick/DEBUG.md#unconfirmed-pickup)
   before ordinary harvest, cleanup or another dispatch. A verified busy
   label can confirm a request when the record proves that the editor
   started. The controller saves that fact after process creation and
   before it waits for the reply. A missing start record leaves both
   adoption and rollback unconfirmed, even at attempt zero.
   Rollback requires a recorded failure to execute `gh` and the original
   operator-owned label on unchanged work. GitHub can still apply an edit
   after a client error. Only proven group death permits archive and retry
   after rejection.
   Two hosts can still both launch before either edit lands. The label carries
   no dispatch ID, so a shared login cannot establish cross-host exclusion.
2. The engine wrapper (`engine_wrapper.py`) leads a dedicated process group
   (`start_new_session=True` at dispatch; `os.setpgrp` only when not already the
   leader), then replaces the lease with a full ownership marker carrying
   `pid` + `start_time` (OS-reported) + `pgid` (= wrapper PID, since it is the group
   leader) + `dispatch_id` before spawning codex. The child inherits the process group.
   If either process cannot read the OS start time, it waits up to five
   seconds for the other process to publish it. Both accept that timestamp
   only if every other marker field matches the same launch. The managed
   wrapper cannot start Codex without a verified timestamp. If the live
   wrapper remains unverified, the controller retains the reservation
   and leaves the marker and labels alone.
3. The wrapper checks the exit status and the pinned report protocol. It
   atomically moves the output file before writing `completion.json`. On exit
   0, protocol 2 preserves even empty or malformed output in `review.json`.
   An empty file sets `result_captured=true` and `result_valid=false`.
   Rejected legacy output and output from a nonzero exit go to
   `review-rejected.json`.
4. After pickup is confirmed, harvest checks the dispatch identity and
   protocol in `completion.json`.
   Legacy completion requires exit 0 and a nonempty, valid report. Protocol 2
   requires exit 0 and captured output. Harvest validates the captured bytes
   again. If the report is invalid, harvest preserves the bytes, publishes the
   reason and routes the PR to `ai:needs-human-decision` without counting a
   round or retrying the review. A missing file differs from an empty file.
   A bare result cannot establish completion. Harvest archives the source,
   rendered report and manifest before publication and cleans up only after
   the required remote transition.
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

The implementer emits a literal token in `result.json`. Successful
[implementer completions](../../skills/tick/README.md#implementer-completion)
also identify the verified local commit. A versioned fixer
report carries an `outcome` field. For Claude structured output, harvest reads
the report from `structured_output`. For Codex, it parses the whole final
message in `result` as JSON. The [report transport table](../../skills/tick/README.md#report-transport)
defines how the dispatch marker selects the source.

The reviewer is different: its verdict is
a **typed field in `review.json`**, pinned by `codex exec --output-schema` (see
[reviewer execution](engine-execution.md#reviewer-codex)) — the harvest reads `verdict` directly, not a string in
prose. The `ready_for_human`/`changes_requested` schema values map to the
logical verdicts below. Protocol 2 also supports `needs_human_decision`, which
publishes a report without counting a completed code-review round. The
[reviewer report contract](../reference/reviewer-report-contract.md) owns structure,
compatibility, publication bounds, and stable finding handoff.

| Verdict | Source | Meaning |
|---|---|---|
| `IMPLEMENTATION_COMPLETE` | Implementer (literal in `result.json`) | Local commit ready for controller publication |
| `NO_BLOCKERS_READY_FOR_HUMAN` | Reviewer (`review.json` verdict `ready_for_human`) | No blocker or major finding |
| `BLOCKERS_FOUND` | Reviewer (`review.json` verdict `changes_requested`) | Review found a blocker or major issue |
| `FIXES_PUSHED_RECHECK_NEEDED` | Fixer (report `outcome`) | Changed local commit ready for controller publication and independent review |
| `NO_CHANGES_RECHECK_NEEDED` | Fixer (report `outcome`) | Every finding explicitly needs no change, with a reason; unchanged pinned head required; re-review requested |
| `NEEDS_HUMAN_DECISION` | Any | Scope/design question for the developer |

If an available result has no valid outcome, harvest applies the stage rule.

- Review stage: follow the [reviewer lifecycle](#reviewer-dispatch-marker-lifecycle)
- Fix stage: treat as `NEEDS_HUMAN_DECISION` (ambiguous output escalates)
- Implement stage: treat as `NEEDS_HUMAN_DECISION`
