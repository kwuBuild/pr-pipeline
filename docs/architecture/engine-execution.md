# Engine execution

The [controller](control-plane.md) selects a role and a route. A worker
receives a prompt and a worktree. The controller retains responsibility
for [completion checks](data-flow.md) and GitHub workflow changes.
See [security](security.md) for admission, credentials and permissions.

Write-stage routing belongs to `tick._launch_write_engine`. Claude keeps its
existing adapter; Codex uses `codex_write_wrapper.py` to normalize JSONL only
after child exit. Both retain the same process-group custody, worktrees,
report validators, and controller publication. A writable engine's completion
file cannot override a live process group. The reviewer keeps its separate
scrubbed environment and completion-envelope contract.

Installed skills remain one library. Codex writers receive non-destructive
links inside their worktree and prompts bound to the canonical installed path.
See the [operator contract](../../skills/tick/README.md#optional-codex-write-stages)
for the permission policy and required adoption evidence.

## Engine dispatch details

### Implementer (Claude)

Claude supplies a read/write implementation engine while the controller retains
GitHub metadata and workflow ownership. Its target repository supplies coding
and verification instructions; the operator supplies permission grants.

The [operator engine options](../../skills/tick/README.md#engine-selection---impl-engine---fix-engine)
own route selection, credentials, and overrides. The
[internals launch summary](../reference/pr-pipeline-internals.md#1-engine-launch-summary)
and [model resolution](../reference/pr-pipeline-internals.md#2-model-and-reasoning-effort)
own the current launch behavior and source references. Follow those owners
rather than copying a subprocess command here: wrapper capture, tool
grants, and environment construction are part of the runtime contract.

The [Git and permission boundary](security.md#git-access) explains writer access.

## Reviewer (Codex)

The reviewer engine is **bare `codex exec` — not `codex review` and not the
`codex exec review` subcommand.** The structured review subcommands are the
wrong tool for an unattended loop, verified live against the tested CLI
(`codex-cli 0.142.5`): `--base <BRANCH>` is mutually exclusive with a custom
`[PROMPT]` (`the argument '--base <BRANCH>' cannot be used with '[PROMPT]'`),
and the review subcommand renders prose into every output channel and ignores
`--output-schema`, so its result can never validate against
`review-schema.json` — the harvest gate would reject every review. The
controller publishes the writer's commit before review, so the diff is committed —
scoping it forces `--base`, which then forbids the prompt, which leaves the
verdict recoverable only from prose or an undocumented exit code. A promote-to-
human decision cannot rest on prose-scraping.

Bare `codex exec` removes the conflict entirely. It takes a full prompt **and**
honors `--output-schema` for the final message, so the reviewer scopes the diff
itself (`git diff <base-sha>...HEAD`, with the base SHA carried in the prompt)
and returns a typed verdict — no `--base` flag, no sentinel-in-prose recovery.
Verified flags on `codex-cli 0.142.5` (the version floor preflight and dispatch
enforce):

- `--output-schema <FILE>` — a JSON Schema for the model's final response shape.
  This pins the verdict to a typed object the harvest reads directly.
- `-o/--output-last-message <FILE>` — writes the final message to a file, so the
  verdict is captured cleanly without scraping interleaved logs. Dispatch does
  not pass this flag itself; `engine_wrapper.py` injects `-o <temp>` and
  handles the file under the [reviewer lifecycle](data-flow.md#reviewer-dispatch-marker-lifecycle).
- `-s read-only` for the compatibility mode. See [reviewer isolation](security.md#reviewer-isolation) for the other command profiles.
- `--ephemeral` — no session files persisted to disk.
- `--ignore-user-config` — the operator's steerable `~/.codex/config.toml` is
  not loaded; auth still resolves via `CODEX_HOME`. Because this discards the
  operator's model selection, dispatch always passes `--model` and
  `-c model_reasoning_effort=...` explicitly — otherwise codex silently falls
  back to its built-in defaults. The tick resolves those two values on the
  trusted side (`--review-model`/`--review-effort`, else the operator's
  config.toml, else `gpt-5.5`/`high`) and forwards only them; the rest of that
  file — MCP servers, hooks, sandbox and approval keys — stays discarded.
- `--ignore-rules` — project execpolicy `.rules` files from the PR head
  worktree are not loaded (same vulnerability class as the
  [instruction policy gate](security.md#review-policy)).

The wrapper starts in the PR worktree. The example below shows the
read-only mode. In [disposable mode](../../skills/tick/README.md#reviewer-access),
`review_workspace.prepare` supplies `-C <project>`, a named permissions
profile and a temporary directory in the project. It disables web search and
approval requests. The default `--no-subagents` changes to `--subagents` only
for an eligible [first AI review](../../skills/tick/README.md#first-ai-review).
The lead starts fresh child contexts because ephemeral sessions have no
saved conversation to fork. Each child inherits the command sandbox.
The lead checks the entire PR and returns the sole report. The wrapper
keeps the same process group, deadline, validation and report paths.

```bash
# `python` is the tick's own `sys.executable`, inherited rather than
# re-resolved: the wrapper must run on the same >= 3.11 interpreter the
# tick does, and a second resolution could disagree with the first.
python .claude/skills/tick/engine_wrapper.py run \
  --marker-path .claude/worktrees/pr-<N>/dispatch.json \
  --result-path .claude/worktrees/pr-<N>/review.json \
  --envelope-path .claude/worktrees/pr-<N>/completion.json \
  ... \
  -- codex exec \
    --output-schema .claude/skills/tick/review-schema.json \
    -s read-only \
    --ephemeral \
    --ignore-user-config \
    --ignore-rules \
    --model <resolved-model> \
    -c 'model_reasoning_effort="<resolved-effort>"' \
    "Review the code changes between commit <BASE_SHA> and HEAD in the \
     current repository; use git diff and git log to inspect them, and \
     judge only the changed code. Your final message must be ONLY a JSON \
     object conforming to the provided output schema: [verdict + findings \
     semantics spelled out]"
```

The `<BASE_SHA>` is the pinned base recorded at dispatch (see *Base refresh*
below), not a live `<remote>/<base>` ref — so the review can never silently run
against a base that moved underneath it.

**The prompt deliberately does not pin a reading list.** Codex auto-loads the
worktree's `AGENTS.md` as its project doc — that file carries the binding
review obligations (review the full change scope against adjacent contracts;
report the complete set of blocker/major findings) — and the project
contains the submitted files, so the reviewer decides for itself which
additional standards docs (the target's review checklists and relevant
architecture sections) to consult, with the same independence as a manually invoked
codex review. Verified empirically on
the tested CLI with the exact dispatch flags: the project `AGENTS.md` is loaded
automatically and doc pointers inside it are followed. The accepted trade:
guaranteed context is `AGENTS.md` only; the hook checklist's obligations apply
on runs where the reviewer chooses to read it.

**Verdict schema.** New reviewer dispatches pin protocol 2. The
[shipped schema](../../skills/tick/review-schema.json) defines the output fields.
The [reviewer report contract](../reference/reviewer-report-contract.md#report-content)
defines which verdicts and findings can occur together.

A legacy report with only `verdict` and `findings` fails protocol 2. So does a
`ready_for_human` verdict with a blocker or major finding. In both cases,
harvest routes the PR to `ai:needs-human-decision` without counting a review
round or dispatching a fixer. See the [state machine](control-plane.md#state-machine).

For a valid report, the controller renders the review comment from the report
and embeds the reviewed (diff base, base tip, head, base ref,
optional fixer round) identity as an idempotency key, so a tick that
crashes between posting the comment
and flipping the label can recognize the posted review on replay — while a re-dispatch that changes any
component (diff, base state, base branch or fixer round) is recognised
as a fresh round and still posts. The base branch *name* is in the key because a
retarget can land on a branch whose tip is the same commit: every SHA matches, yet
the pre-retarget comment must not suppress the fresh round's post — the posted
comment is what the next fixer dispatch reads as its findings handoff.

The reviewer gets:
- A command sandbox selected by the [reviewer policy](../../skills/tick/README.md#reviewer-access)
- The committed diff, self-scoped against the pinned base SHA
- Fresh PR and governing issue bodies plus complete eligible discussion,
  fetched by the trusted tick. The prompt points to ignored worktree files under
  the [governing-context contract](../../skills/tick/README.md#governing-context-the-fixer-is-handed).
  The reviewer has no GitHub credentials; failed acquisition retains the PR for retry
- The worktree's `AGENTS.md`, auto-loaded by codex as the project doc, plus
  unrestricted read access to the rest of the tree (`CLAUDE.md`, review
  checklists, docs) to consult at its own discretion

See [reviewer isolation](security.md#reviewer-isolation) for the environment
and [review policy](security.md#review-policy) for admission checks.

## Launch and completion ownership

Dispatch starts `engine_wrapper.py` in a new session. The wrapper leads the
process group and records its PID, OS start time, process group ID and
`dispatch_id` before spawning Codex. It calls `os.setpgrp` only if it does
not already lead the group. Its SIGTERM handler terminates the child before
the wrapper exits.

The wrapper records capture and validation separately in protocol 2.
See [reviewer lifecycle steps 3–5](data-flow.md#reviewer-dispatch-marker-lifecycle)
for atomic result placement, the `completion.json` checks and recovery.

Liveness uses three-valued process identity verification (`verify-identity`
returns `matched`/`mismatched`/`unknown`): `matched` proves the same process and is
safe to signal; `mismatched` confirms PID reuse (never signal); `unknown` (OS start
time unreadable) retains custody and counts the slot — it never drives kill,
cleanup, or requeue. Termination signals the entire process group (`terminate-group`
via `os.killpg`) so the wrapper and its engine child are stopped together.
Post-spawn relabel failure uses the same group-aware death proof before archiving
scratch or releasing marker custody; wrapper exit alone is insufficient.

## Base and head refresh

Review and fixer dispatch, review harvest and ready refresh check the PR's
`baseRefName` as a literal Git branch name. A target such as
`release/v1+patch` is valid. The stricter push policy applies to the PR head.

Each target fetch specifies both ends of the refspec,
`+refs/heads/<name>:refs/remotes/<remote>/<name>`. Git updates the exact
remote-tracking ref that the controller reads, even when the checkout
normally tracks only the PR branch. Conflict rechecks use the same fetch
before a setup notice, a label change or a fixer launch.

Reviewer dispatch reads the PR's `baseRefName`, fetches that branch and pins **two**
base SHAs in `dispatch.json`. The fetched tip, `base_tip_sha`, identifies
the original review for audit and replay. The reviewer's diff starts at
`base_sha`, the merge base of that dispatch tip and the pinned head.
Diffing from the tip itself would flag commits that landed on the base
after the branch was cut. The posted comment and its hidden replay token
record the diff base, dispatch tip, head, base ref and optional fixer round.
If the `baseRefName` read fails, the tick retries later. Guessing
`<remote>/main` could select the wrong base for a stacked PR.

Harvest checks mergeability against the current tip. A clean advance on
the same branch preserves the verdict for an unchanged head. A conflict
changes the [handoff](control-plane.md#transitions).

The base branch *name* is re-checked at harvest, not only at dispatch: harvest
point-reads the live `baseRefName` together with `headRefOid` in one snapshot, and
if the PR was retargeted to a different base while the review ran the review is
discarded and re-dispatched. The SHA drift checks alone cannot catch a retarget —
the old ref's tip and the head can both be unchanged while the PR now merges into
a different branch — and the old ref may no longer exist, so the retarget check
runs before (and without) resolving the old base tip.

The head is pinned the same way and for the same reason: a PR can be revised or
force-pushed *while the review runs*, so dispatch resolves and records the exact
`head_sha` (`gh pr view <N> --json headRefOid`), checks the worktree out to it
(detached), and harvest re-reads the **live PR head** (not the worktree's checked-out
HEAD, which is the pinned commit). If the live head differs from the pinned `head_sha`,
the review is discarded and re-dispatched rather than promoting a head the reviewer
never saw.

Even a current review can cover a head that conflicts with its target.
The [merge check](../../skills/tick/README.md#merge-conflicts) gates promotion
and rechecks ready PRs. When a fixer receives an unmerged index, the controller
adds read-only Git commands for inspecting the stages and computing the index
digest. These commands do not count as operator verification grants.

## Reviewer preflight

Run [preflight](../../skills/tick/SKILL.md#run-procedure) on the dispatch
host as described in [reviewer access](../../skills/tick/README.md#reviewer-access).
On Linux, and on macOS in disposable mode, the probe runs a real sandbox
command before authenticated checks. Preflight and launch share the host
list and minimum version in `review_workspace`. CI runs that command on
Ubuntu and macOS independently of the Python test matrix, which uses a
stub Codex CLI. Ubuntu 22.04 and macOS require successful
reads and a denied write. Ubuntu 24.04 also accepts a diagnosed loopback
permission failure when a separate Bubblewrap command confirms the same
host restriction. That outcome prints a warning and verifies detection
only. A successful probe establishes access for the tested command on
that host. It cannot establish complete reviewer isolation.

The disposable probe checks command execution, a project write and a
protocol 2 report with the configured model. When the [first AI review
policy](../../skills/tick/README.md#first-ai-review) applies, it requests
ultra and permits delegation. It does not require the lead to start a child.
Preflight warns when the model or workspace requires a standard review.

The legacy read-only probe validates the review schema and separately
reports an **unverified model-reported signal** about write denial.
With [automatic approval](../../skills/tick/README.md#automatic-approval-for-review-commands),
preflight checks fresh context and diff evidence from successful Codex
command events and the final protocol 2 report. This replaces the two
default model calls. The wrapper and harvest protocol stay the same.

**Executable selection.** `codex_version.anchored_path` interprets relative
and empty PATH entries from the invocation directory. The tick sets this
PATH before entering the main checkout. Both writer stages and the reviewer's
restricted environment inherit it. Setup and preflight apply the same rule
before their probes enter disposable repositories. This keeps the launcher
and its PATH-selected interpreter consistent across directory changes.

**Version check.** Setup prerequisites, [Codex writer probes](../../skills/tick/README.md#optional-codex-write-stages),
tick startup and preflight share
`codex_version.probe`. It runs the selected executable with `--version`
under a [time limit](../../skills/tick/DEBUG.md#startup-failure-diagnostics).
An execution failure stops the tick before HARVEST. The preflight script
and `tick.verify_codex_bin` at reviewer dispatch also
require at least `codex-cli 0.142.5`. A newer version can pass. If the
reviewer version check raises `RuntimeError`, dispatch logs a skip and
returns from the reviewer phase. Passing the version check does not prove
the launcher is the same executable that ran preflight.

See [reviewer isolation](security.md#reviewer-isolation) for credential
limits and [production preflight](https://github.com/kwuBuild/pr-pipeline/issues/35)
for the scope of a full launch probe.

## Fixer (Claude)

Claude and Codex receive the [selected review context](#prompt-assembly)
and the pinned PR changes staged on a detached checkout of the fetched
target base. The [controller](control-plane.md#publication-before-review)
owns branch updates on both routes.

## Prompt assembly

Prompts are assembled by the tick from live data:

The implementer prompt supplies an explicit completion sentinel. New fixer
prompts supply a dedicated outcome field in the complete revision report,
delivered through the [dispatch-selected report transport](../../skills/tick/README.md#report-transport).
The reviewer supplies a typed verdict in `review.json`, pinned by
`--output-schema` (see *Reviewer (Codex)*). Each stage's harvest validates its
control field and the evidence required by that stage before publication.

**Implementation prompt:**
- Issue number and title from the queue or a scoped lookup. The controller
  [reads the body separately](../../skills/tick/README.md#admission-gate-issue-authors)
  with `gh issue view` before it creates the worktree.
- Relevant architecture doc sections (referenced in issue)
- The target repo's governing instructions (inherited by the worktree), which
  also supply its verification commands. This repo's `CLAUDE.md` imports the
  shared `AGENTS.md`; see [instruction inheritance](../reference/pr-pipeline-internals.md#4-claudemd--agentsmd-inheritance)
- On success, return the verified SHA and `IMPLEMENTATION_COMPLETE` in the
  [implementer completion](../../skills/tick/README.md#implementer-completion).
  Return `NEEDS_HUMAN_DECISION` if blocked.

**Review prompt:**
- Complete launch context under the [governing-context contract](../../skills/tick/README.md#governing-context-the-fixer-is-handed),
  separate from the selected fixer report and originating review
- Latest published fixer recheck summary on `ai:revised`, including reasons
  for no-change dispositions, plus the exact originating review identified by
  the fixer's pinned fingerprint. Check every original finding, even when the
  summary omits it. Failed reads, missing originals for new reports or legacy
  no-change rounds, and mismatches with the [local fixer record](../../skills/tick/README.md#complete-fixer-reports)
  retain the PR for retry
- Instruction to self-scope the committed diff via `git diff`/`git log` against
  the pinned base SHA carried in the prompt (from `dispatch.json`, not a live ref)
- Instruction that the final message must be ONLY a JSON object matching the
  output schema, with the verdict and findings semantics spelled out
- No pinned reading list — deliberate. The worktree's `AGENTS.md` auto-loads as
  the codex project doc, and the reviewer consults further standards docs
  (the target's review checklists and architecture sections) as needed (see
  *Reviewer (Codex)*)
- `--output-schema` pointing at `review-schema.json`; verdict read from the typed
  `review.json` the wrapper validates and publishes

**Fix prompt:**
- The complete originating report from [authenticated comment history](../../skills/tick/README.md#comment-trust-and-incomplete-history),
  with pinned finding references and report/comment digests
- Fresh PR and governing issue bodies and complete eligible discussion under the
  [governing-context contract](../../skills/tick/README.md#governing-context-the-fixer-is-handed).
  The controller supplies large prompt values in full through ignored worktree
  files. When it can pin the primary issue, the PR-body provenance block records
  the body's digest, declared closures and `truncated: false`
- The filename, the dispatch-bound stamp line, and the head-stamp prefix for an
  optional replacement PR body (see the PR-body revision contract below)
- The full staged diff, base SHA and original PR head for comparison
- Instructions to assess each finding and prepare the final local commit if needed
- Native namespaced invocation and the installed source of each bound discipline
  skill (`tick.FIXER_SKILLS`), resolved
  against the *install* at dispatch — the guidance ships with the pipeline, so
  no target repository needs a copy and no PR branch supplies the rules its own
  fixer runs under; a doc missing from the install is a packaging defect and
  escalates instead of launching
- A complete versioned JSON revision report with one disposition, assessment,
  evidence and change/reason per qualified finding. Re-check repairs and
  replacements against the final diff; unresolved findings remain explicit.
  Markdown prose is preserved under the [complete report contract](../../skills/tick/README.md#complete-fixer-reports).
- A dedicated outcome field requesting independent re-review or a human decision;
  tokens quoted in prose do not control the outcome. Changed, no-change, and
  unresolved reports retain dispatch/head binding and required verification.

The fixer never runs `gh pr edit` itself — that would place an unretractable
remote mutation mid-run, before the push it describes is verified. It writes a
candidate body instead, and the controller decides, the same engine-writes-file
shape as the implementer's `.pr-body.md`:

- The engine writes `tick._PR_BODY_REVISION_FILE` (`.pr-body-revision.md`) in
  its worktree root **after its final commit**, and only when the body it was
  handed no longer describes the candidate commit or its evidence.
  The [replacement rules](../../skills/tick/README.md#the-pr-body-the-fixer-hands-back)
  also cover stale proof after a rewrite. The file is not committed.
- Its first two lines are an envelope. `pr-body-revision: <dispatch_id>` is the
  literal dispatch substitutes into the prompt: the staged tree includes PR files, so an unstamped file is one the branch carried in — a
  stray `git add -A` on an earlier run — and publishing it could overwrite a body
  a human has since edited. `pr-body-revision-head: <OID>` identifies the commit
  the file describes. Harvest checks it against the fixer's local HEAD before
  controlled publication. It confirms the PR head before editing the body.
- The read is bounded at the `read` call (`_PR_BODY_REVISION_READ_LIMIT`), not
  after it. A size check that consumes the file first can be exhausted by the
  runaway file it exists to reject. `_PR_BODY_MAX_CHARS` (65,536) is then
  enforced against both the character count and the UTF-8 byte length, because
  GitHub does not document which one its own limit counts and the two differ by
  up to 4x on non-ASCII prose.
- Provenance is checked before content. A marker with no `pr_body` block (one
  written before this path existed, or a PR whose body pinned no closure) or an
  unreadable live body withholds the replacement outright, because judging the
  candidate on its sections would publish "malformed body" about a body that is
  fine.
- Harvest withholds a revision when `pr_body.truncated` is true. An older
  dispatch could give the fixer only part of the body, leaving it unable to
  account for the rest in a replacement.
- The closure contract comes from the body, not from `closingIssuesReferences`:
  the replacement must open `## Summary` with the same `Closes #N` and declare
  exactly the same set of closing directives anywhere in the body. Merging acts
  on all of them, so a swap, a drop, or an addition changes what the PR does.
  Reading the body is also what keeps the path alive for a PR based on a
  non-default branch, where GitHub reports no linked issues at all.
- The remainder is validated against `_pr_body_matches_guidelines` for the
  section contract.
- Conflict detection compares the live body against the `pr_body` block's
  `digest` — a SHA-256 of the body dispatch handed the engine, pinned because by
  harvest time the live body may already have changed. A digest rather than the
  body keeps an unbounded document out of a strictly validated marker; GitHub
  keeps the body's own edit history. A live body that already equals the
  candidate is treated as this run's own landed write, not a conflict, so a retry
  after a failed comment post is idempotent.
- The whole `pr_body` block is written and validated as a unit. Its fields are
  produced by one dispatch and mean nothing apart, so a marker carrying a subset
  is corruption rather than a legacy marker; `pipeline.valid_pr_body_provenance`
  is the single definition, called by both `valid_marker` and the harvest's
  `PRBodyProvenance.from_marker`.
- The edit is applied only on the `recheck` outcome, before the fix comment and
  therefore before the `ai:revised` relabel. Escalated and requeued runs may not
  have pushed the head the replacement describes, so their body is left alone.
- Immediately before `gh pr edit`, authority is re-established against GitHub:
  labels, head, and body. A hold added since reconcile outranks the completed
  result, and a moved head or body means the candidate was judged against
  something else — any of the three abandons the whole harvest for this tick
  (no body, no comment, no relabel) with every input retained, and a hold does
  not consume a retry attempt. This narrows the unguarded window to one API call
  rather than closing it: GitHub offers no conditional write for unsafe methods,
  so an edit landing inside that call is still overwritten.
- The fixer comment identifies the cause of a withheld replacement. If a
  required warning or an unconfirmed edit blocks re-review, the
  [body update rules](../../skills/tick/README.md#the-pr-body-the-fixer-hands-back)
  govern retries and the terminal report.

The implementer needs no envelope, and the reviewer needs no path at all. The
implementer also writes `.pr-body.md` after its final commit, so its body describes
the candidate — but the harvest uses that file to *open* a PR that does
not exist yet, so there is no live body to clobber and no undo to be missing. The
reviewer submits only a verdict and pushes nothing.

## Skill structure

The implementation is delivered as Claude Code skills. Each command is its own
discoverable skill directory with a `SKILL.md` entrypoint (the directory name is the
`/command`); the decision logic the tick depends on lives in a small, stdlib-only,
unit-tested Python CLI co-located with the tick skill. The tick orchestrator is
Python (`lib/tick.py`), not shell: `SKILL.md` is an invocation stub, so the
decisions a tick makes are unit-testable rather than re-derived in bash on every
run.

This selection of runtime files is shown at the pipeline repo's own depth (`skills/`). Under
a host repo it sits at `.claude/skills/`, and under a plugin install outside the
repo entirely — which is why nothing here resolves a pipeline path by counting
directories.

`skills/` is the plugin's published command surface, not a convenient place to
keep files: `"skills": "./skills"` in the manifest makes every directory under
it a namespaced command whose description loads into every session's context.
Anything the pipeline needs but does not mean to publish belongs outside it.

```
.claude-plugin/
  plugin.json                   # the plugin: name, metadata, "skills": "./skills"
  marketplace.json              # the repository as its own marketplace, source "./"
skills/
  tick/
    SKILL.md                    # /pr-pipeline:tick — invocation stub (thin)
    README.md                   # operator guide: usage, observability, knobs
    DEBUG.md                    # invariants, diagnostics, recovery
    config.toml                 # the packaged config floor, read-only (layer 1)
    review-schema.json          # Versioned expressive reviewer report schema
    preflight.sh                # one-time live verification gate
    preflight-probe-schema.json # typed schema for the read-only sandbox probe
    engine_wrapper.py           # process-group ownership around the reviewer
    lib/
      tick.py                   # the orchestrator: HARVEST then DISPATCH, one process
      pipeline.py               # pure decision logic + argparse CLI (imported by tick.py)
      process_control.py        # bounded TERM/KILL rollback helper
      claude_stream_wrapper.py  # stream-json reader + progress heartbeat
      codex_version.py          # executable search path and bounded version check
      codex_write_wrapper.py    # native JSONL normalization + progress heartbeat
      reviewer_observability.py # bounded, sanitized reviewer stderr capture
      prompts/                  # implementer / reviewer / fixer templates
      README.md                 # CLI reference + minimum Codex version
      test_*.py                 # unit, dispatch, and executable-contract suites
  status/
    SKILL.md                    # /pr-pipeline:status — read-only dashboard
    status.sh                   # the dashboard implementation
    test_status.py              # dashboard rendering tests
  definition-of-done/
    SKILL.md                    # the bar a change clears before green counts as proof
    references/why.md           # the failure shapes each step was built from
  review-response-hygiene/
    SKILL.md                    # the revision rules the fixer prompt binds by path
```

The skills compose `gh`, `git`, `claude -p`, and `codex exec` directly. The decisions
a tick must make about a finished review (schema validation, verdict→label mapping,
iteration counting, base/head-SHA drift, dispatch-liveness, idempotent replay) are
**not** re-derived in inline code each tick — they live in `lib/pipeline.py` as pure,
tested functions behind a thin CLI, so an unattended loop behaves identically every
run. `lib/` is stdlib-only — it takes no dependency on any target repo's
toolchain, which is what makes it installable against an arbitrary repository.
The config artifacts are the packaged `config.toml` floor and the two JSON Schemas
(`review-schema.json`, `preflight-probe-schema.json`). The operator's own settings
are not in this tree at all — see [Configuration ownership](security.md#configuration-ownership).
