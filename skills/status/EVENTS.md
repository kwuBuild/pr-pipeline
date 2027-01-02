# Event feed contract

`pr-pipeline events` gives the operator a readable history of local pipeline
progress. The tick writes observations and confirmed handoffs. The reader
formats those records without starting an engine or calling GitHub. A terminal
reader consumes no model tokens. The launcher may run `claude plugin list` to
find installed code; that local discovery does not invoke a model.

Use the [version 1 snapshots](SNAPSHOT.md) for engine progress, loop
identity, the newest tick outcome and evidence of recovery.

## Run

Run the installed launcher from the target repository or a linked worktree.
If an older copied launcher rejects `events`, refresh it using the
[launcher installation instructions](../tick/README.md) first:

```bash
~/.claude/pr-pipeline/bin/pr-pipeline events
~/.claude/pr-pipeline/bin/pr-pipeline events --follow '#27'
~/.claude/pr-pipeline/bin/pr-pipeline events --json pr:81
```

| Option | Behavior |
| --- | --- |
| No target | Show all retained local events. |
| `'#N'` | Show issue N and PR events whose link to N exists in a retained `pr_handoff` record. Quote the `#`. |
| `pr:N` | Show events owned by PR N. |
| `--follow` | Replay retained history, then inspect logs every second until interrupted. |
| `--snapshots` | With `--json --follow`, send a [replacement window](#replacement-windows) when retained logs change. Incompatible with milestones. |
| `--mark` | Record the current end of the retained logs in a new milestone cursor file in the system temporary directory, print the file's path, and exit `0`. It takes no other option. |
| `--milestones --cursor PATH` | Emit new [milestones](../tick/README.md#milestone-watch) and save the position after printing. By default, read once. Add `--follow` to stream or `--wait EXIT_FILE` for one batch. Either cursor option alone exits `2`. |
| `--wait EXIT_FILE` | With `--milestones --cursor PATH`, wait locally for the next selected batch or for the loop to exit. Incompatible with `--follow` and `--mark`. See [Wait for a milestone in chat](../tick/README.md#wait-for-a-milestone-in-chat). |
| `--json` | Emit version 1 events on stdout and [reader health](#reader-health-version-1) on stderr. |

Repository-wide startup failures, crashes, and loop stops remain visible under
both filters. A filter never performs a remote lookup. Missing issue-to-PR
linkage can therefore omit PR history from an issue-filtered view.

All milestone modes read retained logs from the start to recover issue
linkage, reviewer models, escalation reasons and attention episodes.
Unselected records remain eligible if linkage appears later. A missing,
malformed or other-repository cursor exits `2`. If interrupted after printing
and before saving, the reader can repeat events. It stops at the first
`stopped`, `startup_failure` or `crash` and preserves later records.

With `--wait`, the caller supplies a fresh path in an existing directory.
The caller publishes a regular file there after loop exit. The reader checks
only for its presence before each scan. A missing parent, a non-regular
file, a symlink or an alias of the cursor exits `2`. While waiting, the
reader checks local logs every second and keeps both streams quiet. It
returns the first available batch. If it sees the exit file, it performs
one final scan and can return an empty batch. Reader exit `0` says nothing
about the loop's exit status or the outcome of an item.

The reader resolves state through the target's Git common directory, like
`status`. Installed code and consumer state can live in different directories.
The launcher checks remote names and destinations in memory, including on
Bash 3.2. Target resolution needs no temporary file.
The reader takes no tick lock and writes no labels, markers, caches, or logs.
Its only write is the milestone cursor file named by `--mark` or `--cursor`,
outside the repository's pipeline state. It can run while a tick writes events. It does not change notifications,
scheduling, engine prompts, or spending limits.

## History and delivery

1. On startup, the reader prints a retained-history notice to stderr. Logs
   normally retain 50 existing ticks plus the newest tick. Records from another
   host, pruned files, failed logging, or older code without confirmation records
   cannot be recovered here. Missing logs produce an explicit notice.
2. The reader presents retained records oldest first, using timestamp, file
   name, and record position for ordering. Each follow scan orders newly visible
   records the same way; late records can have timestamps older than output
   already delivered. Late retained linkage can expose previously buffered PR
   events to an issue filter.
3. Follow mode reads newly appended complete lines, including lines appended
   after `tick_complete`. It normally displays them within about 10 seconds of
   publication. It does not wait for the next tick. New logs are discovered and
   pruned files are dropped from its in-memory window.
4. Outside snapshot mode, each record is consumed once per reader process. Identical observations for
   the same dispatch are suppressed across harvest retries. Repeated cooldown
   observations are suppressed until the relevant item/stage state changes;
   a changed cooldown deadline or a new attempt is visible. Other items do not
   reset this suppression. Distinct crashes, startup failures, loop stops, and
   terminal-label records remain visible even when their projected details
   match. Other observations without a dispatch identity are separate occurrences.
5. Restarting the reader intentionally replays retained history. Only a
   milestone cursor (`--milestones --cursor`) keeps a delivery position across
   restarts. It provides at-least-once delivery.

The reader follows a rename when the device, inode and bytes already read
still match. If a new log name reuses an expired log's inode and those bytes
no longer match, the reader starts at byte zero with distinct event IDs.
This rotation leaves history complete once the new log is complete.

After scanning all logs, the reader checks each retained name for lost
history. If a replacement or truncation removes the previous contents from
the window, the reader lists that name in `incomplete_logs`. For example,
when log A replaces log B, the reader keeps A's delivery position and warns
about B. If B also moved and its contents survive, both renames are healthy.

Milestone cursors save the log name and incomplete status. Older cursors
without names still work, but the reader warns if their saved bytes no
longer match because it cannot distinguish rotation from truncation.

Incomplete final lines remain pending during follow mode. A one-shot read warns
and omits them. The reader warns and skips records it cannot decode or identify
and records over 1 MiB. An unreadable log or directory reports history unavailable and exits 1
except during JSON follow, which retries. Invalid arguments or target resolution
exit 2; an unavailable supported Python interpreter exits 3. Ctrl-C exits
normally. Diagnostics use stderr; JSON stdout contains only event objects.
Every item event requires a positive issue or PR number. Terminal-label
records also require an explicit entity of `issue` or `pr`. The reader warns
and skips unidentifiable records before it applies a target filter. For
example, an unnumbered stall in the tick log makes history incomplete.
It cannot appear as a repository-wide event under an unrelated target.

## Reader health version 1

With `--json`, drain stdout and stderr concurrently. Only stdout carries
[domain events](#json-lines-version-1) with an `event` and an `id`. Once the
reader starts polling, it writes one JSON line to stderr per poll, including
idle polls and failures. With `--wait`, only the returning scan emits health,
including on a read failure. Select `record_type == "reader_health"` and
`schema_version == 1`. Never append these records to task history or use them
for event deduplication. Launcher, argument and cursor errors can still produce
text diagnostics. Check the exit status too.

| Health field | Meaning |
|---|---|
| `repo`, `observed_at` | Resolved repository and poll observation time in Unix seconds. |
| `last_successful_poll_at` | Last scan without a read error, including an idle scan or absent storage. Null until the first success. A failed scan preserves the prior value. |
| `status` | `ok`, `absent` (no directory), `empty` (no retained logs), `pending` (waiting for an append), `degraded` (incomplete logs) or `unreadable` (poll failed). |
| `history_complete` | True only for `ok`. Refers to the retained local window only. It cannot establish completeness across pruning, failed writes or hosts. |
| `oldest_retained_at` | Earliest readable record time in Unix seconds, including internal records and records outside the filter. Null without usable evidence or on a failed poll. |
| `incomplete_logs`, `pending_logs` | The first list names files that disappeared during the scan, showed evidence of replacement or truncation, or contained invalid records or observations. The second names empty files or files with an incomplete tail. The lists can overlap. |
| `read_failure` | Null after a successful scan. Otherwise an object with `error` (exception class) and `source_log` (basename, null for directory enumeration). |
| `notices` | Human-readable retention notice and new warnings. Use structured fields for decisions. |
| `snapshot_size` | Only in snapshot mode, the number of stdout lines in a replacement window. Absent when the previous window still applies. |

The event and scope readers check the common record fields before filtering
actions. They skip duplicate JSON keys at any depth by rejecting the entire
line. A missing timestamp or action, or a non-object `details` field, also
invalidates the line. Non-finite numbers anywhere in the record degrade
health. An invalid optional event observation can still yield a usable event
with a null field. Missing or explicitly null optional observations in older
events are expected.

Both readers also check [completed summaries](SNAPSHOT.md#dispatch-scope-and-tick-evidence).
Even though a summary produces no event, a damaged summary makes the
retained history incomplete.

A one-shot JSON read emits failure health before exit 1. With `--json --follow`
the reader retries after one second. A failed scan leaves the previous successful
window, file identities and delivery positions intact. It emits no partial batch
and advances no milestone file. A successful retry clears `read_failure`.
A consumer can detect an idle, working reader by its advancing poll timestamp.
Text mode keeps the existing output and error exits for readable history.

If a listed file disappears before the reader opens it, the reader checks
the directory entry. Confirmed removal degrades that scan. A dangling link
or a failed check makes the poll `unreadable`. Before discarding a previous
or restored file identity, the reader checks the names and file identities
again. If a rotation changed them, it rescans once using the original
positions. Continued instability fails the poll. This prevents a renamed
log from replaying a stop that a milestone watch already consumed.

### Replacement windows

Use `pr-pipeline events --json --follow --snapshots` to maintain a view of
retained events. A timestamp alone cannot identify pruned records. Logs can
overlap in time and several events can share a timestamp.

The first successful poll and each change to the retained files supply
`snapshot_size` on stderr. Read that many consecutive event lines from stdout
in poll order. The pipes can deliver data in either order. Replace the previous
window only when the entire batch arrives. Zero clears the window. An idle or
failed poll has no batch. On interruption, discard the unfinished batch and
restart the reader. Each window uses the same ordering, filters and suppression
rules as a fresh read of the retained logs.

## Events and confirmation

| Event | Meaning | `details` fields |
| --- | --- | --- |
| `launch` | Controller launched a stage engine. | `model`, `effort`, and when recorded, `model_source` and `effort_source` |
| `result` | Engine result/usage observation; not confirmation of an external transition. | `reported_cost`, `duration_ms`, `usage_status`, `proposed_action`, `input_tokens`, `cached_input_tokens`, `output_tokens` |
| `pr_handoff` | PR creation or rediscovery, PR label handoff, and issue custody convergence succeeded. | `issue_number`, `pr_number`, `created` |
| `review_handoff` | Review comment publication, if required, and label convergence succeeded. An outcome can also discard a stale review. | `label`, `outcome`, `head_sha`, `rounds`, `max_iterations`, `finding_counts` |
| `revision_handoff` | Revision publication and re-review label convergence succeeded. This includes a validated no-change result. | `label`, `outcome`, `head_sha` |
| `fixer_confirmation_delayed` | Git confirmed the push. The [original PR head is still visible](../tick/README.md#delayed-fixer-confirmation) after a minute. | None |
| `fixer_confirmation_recovered` | GitHub now confirms the pushed head after a stale read. The separate `revision_handoff` confirms handoff. | None |
| `requeued` | The tick observed the in-flight label before the edit. After the edit succeeded, it read back the pickup label without the in-flight label. | `reason`, `from_label`, `to_label` |
| `held_result_published` | The tick published the completed result under a human hold, released any in-flight label and finalized the evidence archive. The hold stays in force. | `outcome` |
| `retry` | Transient failure was requeued and its cooldown recorded. | `domain`, `failure_class`, `cooldown_until` |
| `cooldown` | Dispatch was skipped for an active provider cooldown. | `domain`, `failure_class`, `cooldown_until` |
| `stalled` | The existing stall reporter detected a live engine with no recent output. | `progress_age_seconds`, `seconds_to_deadline` |
| `terminal` | A terminal workflow label landed. For `ai:needs-human-decision`, `reason` is the escalation reason that the same tick log recorded before the label landed, or `null`. An `escalate` or `kill_escalate` decision can be cancelled and is never emitted on its own. For `ai:max-iterations`, the text view includes the round count and limit when both are known. | `label`, `reason`; for `ai:max-iterations`: also `rounds`, `max_iterations` |
| `attention` | An action failed, its outcome is unconfirmed, or custody was retained: engine termination failed (`kill_failed`), an escalation comment is held for retry (`escalation_comment_retry`), a marker cannot prove engine death (`corrupt_marker_escalate`), a published fix cannot be verified (`fixer_confirmation_blocked`), or a terminal label could not be read or edited, or its verification found a mismatched label set (`terminal_label_failed`). A successful edit followed by an unreadable confirmation is `label_convergence_unverified`; only targets `ai:ready-for-human`, `ai:needs-human-decision`, and `ai:max-iterations` are emitted. Its reason includes the target label and its message says "terminal label not confirmed": the remote label may already have changed. See [Attention recovery](#attention-recovery). | `reason`, `source_action` |
| `mission_control` | The native loop started or reused [Mission Control](MONITOR.md), or could not start it. `url` is null when the page did not start. | `url`, `reason` |
| `stopped` | The native loop stopped: full-queue quiescence (`loop_quiescent_stop`), a terminal target (`loop_target_stop`), or a settled or exhausted `--only` list (`loop_only_stop`). | `reason`, `source_action` |
| `startup_failure` | Startup could not proceed with the target, configuration, labels, or required tools. | `reason`, `source_action` |
| `crash` | Tick recorded an unexpected failure. | `reason`, `source_action` |

The tick logs `revert` before it tries the edit. Only `revert_confirmed` produces
`requeued`. If the item already has only the pickup label, a successful revert
edit still increments the attempt counter. It emits no confirmation, so any
open attention episode stays open. A failed edit, an unreadable label set or
a mismatch also leaves the feed silent. The extra read only controls this
log entry.

The tick logs `held_result_published` after the publication and archive sequence
succeeds. The repeated custody observations `human_hold_retained` and
`stale_label_retained` remain diagnostic only.

Both kinds extend version 1. The reader uses the recorded entity when present
and otherwise uses the stage. An unavailable dispatch ID or detail is null.
The milestone watch skips `requeued` and `retry`. A held result can be the last
delivery for an item, so it wakes the watch and the watch keeps following.

Launch fields describe the controller's selections. The reader accepts only
[known sources](CONFIG.md#success). A `provider_default` leaves its value
unknown and can change between launches. Older events may lack sources.

Reviewer launch model/effort are joined from a matching retained
`model_resolved` record when absent on the launch record. Model resolution alone
does not produce a launch event.

For reviews, `launch.details` can include `workspace`, `delegation_allowed`
and `review_reason`. The [first AI review policy](../tick/README.md#first-ai-review)
sets `effort_source` to `first_review` for an enhanced start. A standard
review retains its normal effort source. A launch describes the wrapper's
command. It cannot confirm that Codex accepted the command or used a child.

A review `result` can include `observed_subagents` and `subagent_usage`.
See [per-attempt token usage](../tick/README.md#per-attempt-token-usage)
for the count and coverage limits. Use the dispatch ID to match results
to launches. A completed reviewer can report a result even if the PR is
held, closed, merged or outside reviewer custody. A retry can repeat the
observation under the same ID. It adds no launch. Only `review_handoff`
confirms a review handoff.

Review `rounds` is the accounted count **after the confirmed handoff**, from the
same trusted comment history and approved-input reservations used for admission.
A replayed publication does not add a round. A discarded stale review leaves the
count unchanged. `max_iterations` is the configured cap at that decision. Approval
at the cap promotes only after a [clean merge check](../tick/README.md#merge-conflicts).
Changes requested or a confirmed conflict at the cap stop the fix loop.
Every successful round-limit transition emits a `terminal` event with these
counts, including fixer admission and answered-hold release. A failed transition
does not emit a success event.

`finding_counts` is either `null` or an object with nonnegative integer fields
`blocker`, `major`, and `minor`. Counts come only from a validated review
result; an empty validated findings array produces three zeros. Missing or invalid
findings produce `null`, not an empty-review claim. A discarded review can still
carry validated counts, but they describe the discarded result, not the current
head. Finding text is never included. Missing or malformed retained count fields
project as `null`; the reader does not reconstruct them from comments or assume
zero. These fields extend `schema_version: 1`; older retained records remain
readable with unknown observations.

An `engine_result_summary` with proposed action `create_pr` can precede a failed
GitHub request. Only the later `pr_handoff` record reports confirmation and
issue/PR linkage. `created: false` means the controller rediscovered an existing
PR; it does not claim a new PR was opened. Confirmation logging is best-effort
and never changes transition authority or recovery ordering. Its absence does
not prove that an external operation failed.

Usage and duration come from existing engine reports. Token counters are
nonnegative integers or null; cached input is part of input, not an extra total. Missing or invalid values
are null, never inferred zero. `reported_cost` is either null or
`{"amount": 1.25, "unit": "USD"}`. It is a provider-reported estimate, not an
invoice or subscription-quota measurement. Raw result excerpts, tool payloads,
and startup environment dumps are excluded. Display strings are bounded and
terminal control characters are removed.

### Attention recovery

The reader emits an unchanged failure once per episode. The item, stage,
dispatch ID, source action and reason identify the failure. A new `launch`,
a confirmed handoff, `terminal`, `requeued` or `held_result_published` ends
the item's open episodes. A later failure starts a new episode even if the
reason and dispatch ID match. For example, a held engine can exit after
`kill_failed`. Publication then resolves the alarm without another launch.

The reader rebuilds episodes from retained history before it filters
milestones, including events before the cursor. For each item, stage and
known dispatch ID, only the first confirmation of each recovery kind takes
effect. Replaying it neither delivers the outcome again nor clears a newer
alarm. Without a dispatch ID, separate log records remain distinct.

## JSON-lines version 1

Every object has these fields. Scripts must use the structured fields rather
than parse `message`, which is display text and can change.

| Field | Type and meaning |
| --- | --- |
| `schema_version` | Integer `1`. |
| `id` | Opaque local record identity. Stable while that log incarnation remains in place; not a cross-host or archival identifier. |
| `repo` | Resolved `owner/repository`. |
| `ts` | Nonnegative Unix timestamp in seconds (number). |
| `event` | Event kind from the table above. |
| `entity` | `issue`, `pr`, or `pipeline`. |
| `number` | Positive issue/PR number, or null for pipeline events. |
| `stage` | `implement`, `review`, `fix`, or empty when not stage-specific. |
| `engine` | Reported engine name, or null. |
| `dispatch_id` | Controller dispatch identity when present, or null. |
| `details` | Object with the event-specific fields above. Identity fields are required; optional usage and observations can be null. |
| `message` | Readable description. Not a script parsing contract. |

Readers should ignore additional fields and unknown event kinds within a known
schema version. An incompatible change requires a new version. Internal
tick-log records remain an implementation detail; this projection is the
script interface.
