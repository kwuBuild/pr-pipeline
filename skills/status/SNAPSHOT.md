# Dashboard snapshots, version 1

Use these commands to observe local engine work and retained tick evidence.
They read no GitHub labels and take no tick lock. They do not write pipeline
state or Python import caches. See [event reader health](EVENTS.md#reader-health-version-1)
for continuous monitoring.

## Run

Set `PR_PIPELINE_HOME` to the absolute plugin installation or development
checkout. Run from the target repository or a linked worktree. Use the Git
common directory so that every worktree reads the same state.

```bash
LIB="$PR_PIPELINE_HOME/skills/tick/lib"
PY="$(bash "$PR_PIPELINE_HOME/skills/tick/resolve-python.sh")" || exit 3
COMMON="$(git rev-parse --git-common-dir)" || exit 2
ROOT="$(cd "$(dirname "$COMMON")" && pwd)" || exit 2
WT="$ROOT/.claude/worktrees"
"$PY" "$LIB/tick.py" engine-progress --wt-root "$WT" --json
"$PY" "$LIB/pipeline.py" dispatch-scope --log-dir "$WT/.tick-log" --json
```

Relative paths resolve from the caller's working directory. The installed
launcher also accepts `pr-pipeline tick engine-progress --wt-root "$WT" --json`.
Omit `--json` for the original tab-separated progress rows or scope banner.

Each command prints one JSON object on stdout. Exit 0 means it produced an
observation. Check `schema_version` (integer `1`) and `source_health` before
using it. Treat a nonzero exit, invalid JSON or unknown version as unavailable.
Ignore additional fields within version 1. Times are Unix seconds, including
fractional seconds where available. `observed_at` dates the scan. Concurrent
writers can advance between reads. Null means unknown or inapplicable.
Engine row times and the calculated tick wake time must fall between the
Unix epoch and the end of year 9999 UTC. This range does not apply to durations.

| `source_health.status` | What the reader established |
|---|---|
| `ok` | The reader saw entries and detected no read or format errors. |
| `absent` | The requested root does not exist. |
| `empty` | Enumeration succeeded with no markers or no matching log files. |
| `unreadable` | Enumeration failed. `error` names the exception class. |
| `degraded` | At least one source failed, was malformed or lacked a dispatch binding. Inspect individual sources. |
| `pending` | A tick log is empty or ends in an unfinished line. Errors in the same scan take precedence. |

A dangling link at the requested root or an artifact path is unreadable.
The reader checks the directory entry before treating a missing target as
absence. A failed check cannot establish absence.

## Engine progress

`engines` contains one row per observed `issue-*/dispatch.json` or
`pr-*/dispatch.json`, sorted by directory name. A worktree without a marker
contributes no row. Unreadable or malformed markers keep their name, any
usable modification time and a `?` label. Their classification and recorded
clocks are null. An empty array alone cannot establish absence.

The JSON reader marks a marker `malformed` before probing its PID if it has
duplicate keys, non-finite numbers or an out-of-range `start_time` or
`deadline`. Each recorded stall limit must fit a signed 64-bit
integer so the reader can safely encode the threshold after adding startup
grace. A damaged row does not prevent observation of other engines.

An out-of-range file time sets only `marker_mtime` or `heartbeat` health to
`malformed`. The reader keeps the classification and identity. A bad marker
time makes the launch age unknown. A bad heartbeat time makes progress
unknown and suppresses the stall verdict. Neither invalid time appears in
the row.

| Row field | Meaning |
|---|---|
| `name`, `stage`, `engine` | Directory name, stage (`implement`, `review` or `fix`) and engine name. |
| `pid`, `dispatch_id`, `start_time`, `deadline` | Recorded process ID, dispatch binding, process start and deadline. A pre-spawn lease has no PID or start. |
| `marker_mtime`, `observed_at` | Modification time from the same open file as the marker and the scan time. |
| `classification` | Harvest's `complete`, `failed`, `live`, `stale`, `hung` or `launching` result. Null when harvest cannot reach a verdict. |
| `identity` | The same probe's `matched`, `mismatched`, `unknown` or `dead`. A surviving process group can keep a dispatch live with unknown identity. |
| `stall_seconds`, `stall_startup_grace_seconds` | Recorded limits. Older absent values stay null. The shared progress calculation applies shipped defaults. |
| `progress_source`, `progress_at` | `heartbeat` uses heartbeat mtime. With no heartbeat, `start_time` uses the recorded start. `none` means neither clock exists. A failed clock read gives null. |
| `progress_age_seconds`, `effective_threshold_seconds` | Scan time minus progress time, with a minimum of zero if the heartbeat advances during the scan. The silence threshold includes startup grace only on the start clock. Both are null without a clock. |
| `label` | `STALLED-Nm` requires silence beyond the threshold and a `live` verdict. Otherwise a clock gives `quiet-Nm`. `-` means no clock. `?` signals insufficient evidence for a verdict. |

Row `source_health` records `marker`, `marker_mtime`, `heartbeat`, `completion`
and `result` separately. Values are `ok`, `absent` (optional artifact),
`unreadable`, `malformed`, `not_checked`, `not_applicable` or `unbound`
(marker lacks a dispatch ID). Only reviewers use completion envelopes and
`review.json`. Write stages use `result.json`. A successful stat can observe
a zero-byte file. Only the shared classifier decides what that means.
For a [recorded PR timeout](../../docs/architecture/data-flow.md#reviewer-dispatch-marker-lifecycle),
the classifier skips the result and completion checks. After process death,
`stale` means there is no accepted output. The controller resumes escalation.

Keep an observed classifier result for diagnosis when a nested read fails.
A failed heartbeat read makes the progress clock unavailable. A failed envelope
or result read leaves completion uncertain even when harvest's fallback returned
`live` or `stale`. The reader checks the same envelope contents separately
for duplicate keys and non-finite numbers. Either makes `completion`
`malformed`, even when the ordinary harvest parser returns a value that
classifies as `complete`. If decoding stops harvest before classification
(for example, invalid UTF-8 or a decoder recursion error), `classification`
is null and `completion` is `malformed`. Independent identity, result and
progress observations remain available. These failures suppress the display verdict.
A failed marker time alone leaves independent observations usable. An unbound
marker can supply progress but cannot authorize harvest.

`loop_process` is the independent [loop-status response](LOOP-STATUS.md#shared-read-only-classifier),
including its own `record_present`, `observed_at` and `source_health`. A missing
record does not prove that no loop runs. Tick logs cannot verify a process.

## Dispatch scope and tick evidence

Filename order selects the current tick. Completion time independently selects
the latest completed summary and the latest observed success. A later filename,
then a later line in that file, breaks timestamp ties. For example, an invalid
invocation can finish before a tick that started earlier. The earlier tick
then supplies the latest outcome while the newer log supplies current scope
and scheduling evidence. Source names are basenames in the requested directory.

| Field | Meaning |
|---|---|
| `source_log`, `scope` | Newest log with startup context, a request, resolution or summary, and its recorded selection. A lock refusal or standalone stop does not replace that tick. Missing scope stays null. |
| `scope.mode`, `scope.targets` | `full` with an empty list, `target` with one requested token, or `only` with the ordered list. Tokens are `#N` and `pr:N`. |
| `scope.resolution`, `scope.items` | `resolved`, `requested`, `unreadable` or `malformed`. Only a recorded expansion supplies ordered items. For example, a request for `["#5"]` can expand to `["#5","pr:9"]`. Full queue has no item list. |
| `tick_started_at`, `tick_completed_at` | The newest tick's startup context time (request time if context is missing) and completion time, independently nullable. A resolution can establish recency without supplying the start time. |
| `evidence_state`, `next_wake_at` | Scheduling evidence and advertised wake time for `source_log`. Both are null without tick evidence. An unfinished or ended tick has no next wake. |
| `loop_stop` | Separate stop notice with `source_log`, `at` and `reason`, or null. It does not rewrite the completed summary. |
| `completion_source_log`, `last_completed_tick_at` | Source and time of the most recent summary. Its fields below remain visible when a newer tick starts. |
| `tick_state` | Recorded strings. `status` is `ok`, `FAILED` or `PARTIAL`. `in_flight` and `held` are decimal counts. `queue` and `quiescent` are `"true"` or `"false"`. Any of the four observations can be `"unknown"`. |
| `cadence` | Integer `next_wake_seconds`, boolean `stop` and string `reason` from that summary. |
| `action_counts` | Counts recorded by that summary for `launched`, `harvested`, `skipped`, `escalated` and `reverted`. A tick counts actions from its own file even when another invocation opens a newer log. The last two counts describe logged decisions. They do not confirm remote transitions. |
| `last_successful_tick_completion_at`, `success_source_log` | Time and source of the newest valid retained completion explicitly reporting `status: "ok"`. A cadence or `reconcile_ok` alone proves no success. |

The explicit request belongs to its tick. If the resolution omits its repeated
selection, the snapshot keeps the request and any consistent expansion but
marks the resolution `malformed`. A conflicting selection or impossible
expansion gives null `items`. An issue can add one closing PR immediately
after it. Each item keeps its first position, even if the PR is also listed
later. This check uses the recorded sequence only. It cannot verify a GitHub
relationship.

Missing summary fields stay null. A stop notice or explicit `stop=true` gives
`ended`, even without an interval. A wake requires both `stop=false` and a
valid interval. If the calculated wake falls outside the calendar range,
`next_wake_at` is null. The interval, scheduling classification and completion
evidence remain available. Evidence is `active` through the advertised wake plus 120
seconds or for 1800 seconds after an unfinished tick starts. It is `STALE`
after those limits or for a completion without usable cadence. The legacy
text banner requires an interval to honor a cadence stop and assumes a
continuing cadence if the stop flag is missing. Scheduling says nothing
about success or process liveness.

`source_health.unreadable_logs` maps filenames to error classes.
`malformed_records` maps filenames to counts of invalid complete lines.
`pending_logs` lists files awaiting an append. Only newline-terminated records
count. The [shared record checks](EVENTS.md#reader-health-version-1) also apply
to internal actions. Valid neighboring observations survive a bad read or
line. Valid fields of a damaged summary can remain visible, but that summary
cannot establish a successful recovery.

Both readers validate the recorded tick state, cadence and action counts
when present. Counts must be nonnegative integers. The sum of the five
action counts cannot exceed `total_entries`, which also includes other
actions. If recorded, `reconcile_ok` must be boolean. A failed reconciliation
ends the tick before dispatch, so `false` conflicts with `ok` or `PARTIAL`.
Older records can omit these fields.

Both readers check `quiescent` against the recorded inputs. If either input
is explicitly `"unknown"`, the result must be `"unknown"`. With both inputs
known, only zero `in_flight` and `queue="false"` give `"true"`. An omitted
input leaves the result open unless the other input rules it out. For
example, a positive count rules out `"true"` even if the queue is missing.

The controller retries when either input is unknown, even for a terminal
target. A recorded `stop=true` therefore conflicts with `"unknown"` in
`in_flight`, `queue` or `quiescent`. Unknown quiescence means at least one
input was unknown. Omission alone does not imply this.

A stop requires an empty actionable queue. Zero workers and
`quiescent="false"` prove queued work even if the queue field is absent.
A positive interval on a stop requires quiescence. A terminal target can
stop with unrelated workers in flight at zero seconds. A missing interval
still permits that case. Both readers flag contradictions as malformed.
The snapshot retains the recorded values for diagnosis, but the summary
cannot establish recovery.

`coverage` includes `retained_logs` (file count, null on enumeration failure),
`oldest_retained_at` and `newest_retained_at` across readable records.
`complete` requires readable, finished retained input and a known status for
each observed completion. This covers only the retained window. Pruning,
logging failures and other machines can hide history.

After a crash, a later observed `ok` establishes recovery even if the newest
tick is `PARTIAL`. A second `PARTIAL` cannot establish recovery. Compare the
success time strictly against the fault time. **A null success time does not
prove that no success occurred.** Show recovery as unknown when coverage,
source health or timestamp precision cannot settle the ordering.
