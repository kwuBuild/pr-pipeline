---
name: status
description: Show a read-only PR-pipeline dashboard — in-flight review/fix engines (PID, stage, time-to-deadline) plus every open PR/issue grouped by ai: pipeline label, and each unlabeled issue that has handed off to its open closing PR. Use to see pipeline state at a glance without touching it. Safe to run while a tick/loop is running.
---

# PR Pipeline Status

**In Codex**, use the absolute path Codex supplied for this skill. Remove
`/skills/status/SKILL.md` to get the install root. Replace every literal
`${CLAUDE_PLUGIN_ROOT}` below with that root and shell-quote the resulting
script path. If no release channel is selected, set `PR_PIPELINE_HOME` to the
same root for launcher commands. Never infer the install from the target checkout.
Treat `/pr-pipeline:<name>` as the installed `pr-pipeline:<name>` skill.
Use Codex's own permission controls for process, filesystem and network
access. Claude Bash options apply only in Claude Code.

**Match the selected revision first.** Before anything else, run:
```bash
bash ${CLAUDE_PLUGIN_ROOT}/skills/tick/pr-pipeline.sh session status
```
On `session: switch`, stop using this text. Read the printed `skill` file in full and follow it with the printed `root` for `${CLAUDE_PLUGIN_ROOT}`. On failure, report the reason and stop. See [release channels](../tick/README.md#release-channels).

Read-only dashboard for the PR pipeline driven by the `pr-pipeline:tick` skill. It
makes **no writes** — it never edits labels, dispatches engines, or touches markers —
so it is safe to run at any time, including in a `watch` pane while a tick or
`/loop /pr-pipeline:tick` is running.

It reads only the state sources the pipeline externalizes:

1. **GitHub labels** — the pipeline stage (queue / reviewing / fixing / done).
2. **Worktree markers** (`.claude/worktrees/{issue,pr}-*/dispatch.json`) — local engine state
   (PID liveness, deadline, whether a result file has landed) and the sibling
   `heartbeat` file — when the engine last produced output. Markers are
   machine-local: this is every engine *this* machine launched, and no engine any
   other machine launched. An in-flight label with no engine row is therefore not
   custody proof — it reads identically for another machine's healthy dispatch,
   for a manual `ai:implementing` pickup, and for a dead engine. Never relabel
   from that reading; see the `pr-pipeline:tick` README, "Markerless in-flight
   items".
3. **Tick logs** (`.claude/worktrees/.tick-log/tick-*.jsonl`) — the most recent
   tick's durable decision trail. The **DISPATCH SCOPE** banner at the top reads
   them to name the newest tick's scope (full queue, target, or `--only` list
   with its expansion; a list or target that failed before resolving shows as
   requested but not resolved, and a log with no scope record shows
   `scope unknown`) and whether that evidence is `active`, `ended`, or
   `STALE`. See the [scheduling rules](SNAPSHOT.md#dispatch-scope-and-tick-evidence).
   A stale log cannot establish whether a loop process still runs.
4. **Loop record** (`.claude/worktrees/.tick-state/loop.json`) — the native loop's
   local identity. **LOOP PROCESS** uses the shared read-only classifier to show
   `running`, `not_running`, `unknown`, or `unavailable`, with explicit record
   presence and source health. A missing record does not prove no loop exists;
   `not_running` only refutes the recorded identity and says nothing about work
   completion. See the [record and classifier contract](LOOP-STATUS.md).
5. **Release channel** (operator state): the **REVISION** line names the
   effective channel, version and revision. While a loop runs an earlier
   revision, the dashboard uses that revision and also names the one that new
   loops use, or the reason that it cannot run. `pr-pipeline version` shows the
   same choice with its source. A checkout pinned with `PR_PIPELINE_HOME`
   shows `override`, even when the path is a stored revision. For release
   0.4.0, use the printed root so the revision line precedes its dashboard.

## Run

Run with the **target repository** as the working directory: the dashboard reads
pipeline *state* from there, while `${CLAUDE_PLUGIN_ROOT}` — resolved by Claude Code to
the absolute path of this pipeline's install — is where its *code* lives.

```bash
bash ${CLAUDE_PLUGIN_ROOT}/skills/status/status.sh
```

The engine row uses `kill -0 "$pid"`, so — like the tick — run it in the **same trust
domain that launched the engines (sandbox off)**; a sandbox that blocks process
introspection can make an engine row read as dead. The separate loop classifier
keeps unreadable identity as `unknown` unless shared existence evidence proves
absence.

Continuous view in a separate terminal pane. These run in a shell that this
skill's text never reaches, so paste the install path the command above resolved
to rather than either variable — nothing outside skill content substitutes
`${CLAUDE_PLUGIN_ROOT}`, and an unset variable silently makes the path
root-relative:

```bash
# Primary (Linux / watch installed):
watch -n 5 'bash /absolute/path/to/install/skills/status/status.sh'

# Fallback (macOS / no watch):
while true; do clear; bash /absolute/path/to/install/skills/status/status.sh; sleep 5; done
```

The repo comes from the main checkout's Git remote through the same
`skills/tick/resolve-target.sh` helper the tick uses. The dashboard reads no
configuration and resolves the target before looking for Python.

Tools that need configuration can use `tick.py config --json` through the
[read-only configuration export](CONFIG.md). Its snapshot describes that
command's invocation context. It does not establish an existing loop's applied
identity, author eligibility, or per-item cooldown domain.
Linked-worktree invocations share the main checkout's target and marker space.
`PIPELINE_REPO=<owner/repo>` selects exactly one matching local remote; multiple
remotes require this selection. A missing, ambiguous, or unsafe remote, or a
different push destination, exits 2 before any GitHub request. The dashboard
does not enforce `[scan] repos` because it reads no TOML; the tick enforces that
operator scope before doing any work.

The GitHub sections read every page of open issues and PRs, grouped by label.
**PLANNING ITEMS** lists each item that carries a planning label (`ai:goal`,
`ai:proposed`, or `ai:planned`) with all of its `ai:` labels, and the label
rows above it omit the planning labels. The tick never dispatches these items,
so an item that also carries a pickup label, such as an approval that stopped
halfway, shows that conflict here.
**PARKED ITEMS** separately lists items with one or more unknown `ai:` labels
and no known workflow label. No dispatch query selects these items; deciding
whether to change their labels belongs to the repository owner. Items also
carrying a known label stay in the ordinary label sections.

The known vocabulary comes from the installed `pipeline.py` constants through
`labels.py vocabulary`, and the planning labels through `labels.py planning`.
When Python cannot load them, raw label rows remain visible, including the
planning labels, and the planning and parked classifications say unavailable.
A failed GitHub read also says unavailable, rather than reporting an empty
pipeline. The dashboard never provisions, renames, or deletes labels.

### Handed-off issues

When an implementer opens its PR, the issue loses its `ai:` label and the PR's
label carries the task's stage. The issue then has no row in **PIPELINE
STATE**. **HANDED-OFF ISSUES** shows that link, so the issue does not look like
backlog:

```text
HANDED-OFF ISSUES (open issues with no ai: label → open closing PR and its label)
  #116   → PR #183 ai:ready-for-human       Add a read-only JSON status snapshot for dashboards
  #120   → ambiguous: PR #190 ai:reviewing, PR #191 no ai: label Two competing PRs
```

1. The candidates are the open issues in the open-item read that have no `ai:`
   label. Issues with an `ai:` label keep their ordinary rows, and PRs are never
   candidates.
2. The dashboard reads each candidate's `closedByPullRequestsReferences`, the
   linkage that `pr-pipeline:tick` uses to resolve an issue target to its PR.
   It reads up to 100 candidates in one GitHub GraphQL request, not one request
   for each issue.
3. Only open closing PRs count. A candidate with no open closing PR is backlog
   and is not listed.
4. Each open closing PR shows its `ai:` labels. When the open-item read listed
   the PR, the labels come from that read, so the row agrees with the PR's row
   in **PIPELINE STATE**. Otherwise, the dashboard reads the PR's labels by its
   node ID, up to 100 PRs in one GraphQL request. This applies to a PR in
   another repository, and to a PR that opened after the open-item read. When
   every PR was in the open-item read, the dashboard makes no label request.

Each row shows the issue number, each open closing PR, and the issue title. The
PR text has one of these forms:

| PR text | Meaning |
| --- | --- |
| `PR #N ai:<label>` | The PR is in this repository and has this `ai:` label. |
| `PR #N no ai: label` | The PR is in this repository and has no `ai:` label. |
| `PR owner/repo#N ai:<label>` | The PR is in another repository and has this `ai:` label. The tick rejects an issue target that has such a PR. |
| `PR owner/repo#N no ai: label` | The PR is in another repository and has no `ai:` label. |

An issue with two or more open closing PRs reads `ambiguous:` and lists every
open PR. The tick also refuses to scope such an issue target.

The section is complete or unavailable. It reads unavailable, and stderr shows
a warning, in each of these cases:

- A linkage or label request fails, or it cannot start.
- A response is malformed, incomplete, or truncated.
- A response names a repository that does not match GitHub's owner/name
  grammar. Such a name could otherwise break the row layout.
- A label response gives a PR a different number from the linkage response, or
  contains a label name with a control character, such as a tab or newline.

In these cases the section never reads `(none)` and never shows a partial
list. The other sections still print. The batch loop uses no here-string or
other input redirection. A redirection that fails, for example when the shell
cannot create a temporary file, would skip the loop without an error. Like the
rest of the dashboard, this section only reads GitHub: it changes no label and
makes no other write.

## Local web monitor

Run `pr-pipeline monitor` from the target repository for a shared, read-only
browser view of the stages, alarms, local engines and retained events.
`pr-pipeline tick --loop` starts it automatically and reports its link. See
[Mission Control](MONITOR.md) for startup, access and evidence limits.

## Local event feed

For a retained history or a continuously updating terminal feed, run the
standalone launcher from the target repository:

```bash
~/.claude/pr-pipeline/bin/pr-pipeline events --follow
```

This reader makes no GitHub or model calls and changes no pipeline state.
For unattended loops, use the tick skill's
[milestone watch](../tick/README.md#milestone-watch). Mark the cursor
before launch with `events --mark`. Use `events --milestones --cursor <path>`
with `--follow` for a streaming monitor or `--wait <exit-file>` for a
blocking command. Let the reader wait locally and report milestones in chat.
`--mark` writes the cursor in the system temporary directory.
Use `--json` for scripts and `'#N'` or `pr:N` to filter. Drain events on stdout
and [polling health](EVENTS.md#reader-health-version-1) on stderr. For local
engine progress, loop identity and tick outcomes, use the [JSON snapshots](SNAPSHOT.md).

## Progress column

Implementation, fix and review rows share the progress column.

| Value | Meaning |
| --- | --- |
| `quiet-Nm` | N minutes since the engine's last output. Before the first output event N counts from dispatch instead. Not by itself a health verdict: this is also what a stall *exclusion* renders (a reused PID, an already-overdue engine), so a long `quiet-Nm` means "no stall claim", not "working normally". |
| `STALLED-Nm` | Live engine, no output for N minutes, past the stall threshold recorded in its marker at dispatch (the operator's `engine_stall_seconds`, 30 minutes shipped). |
| `-` | Neither heartbeat nor start time supplies a usable clock. |
| `?` | No verdict for this row. Either the report could not be produced at all (the `pr-pipeline:tick` lib is unreachable), or it was produced without a line for this marker — a marker created between the report call and the render, or one Python skipped as malformed while bash's own parse succeeded. Not a claim either way. |

The verdict is not derived here. This script shells out to
`tick.py engine-progress`, the same code the tick and its stall watcher run, so the
column and the tick log cannot disagree: `STALLED` requires both silence past
the threshold **and** the identity-verified liveness check harvest trusts. A
reused PID or an already-overdue engine passes `kill -0` but is not a stall, and
`quiet-Nm` is what those render. That identity check *refutes* liveness rather
than confirming it — where the process table cannot be read the marker still
counts as live, so a `STALLED` row can rest on liveness that was never
disproved. The call takes no pipeline lock and makes no pipeline state
transition, so it stays safe in a `watch` pane against a live tick.

`STALLED` is **advisory**: nothing is killed, relabelled, or requeued because of
it, and the engine keeps its full deadline. It is a prompt to look at the engine's
`stderr` in its worktree, not a state transition. The same condition appears as an
`engine_stalled` entry in the tick log — see the `pr-pipeline:tick` DEBUG.md.
