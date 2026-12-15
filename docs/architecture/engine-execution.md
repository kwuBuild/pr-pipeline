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
rather than copying a subprocess command here: wrapper capture, exact push
grants, and environment construction are part of the runtime contract.

The [Git and permission boundary](security.md#git-access) explains which
push each writer can request.

## Reviewer (Codex)

The reviewer engine is **bare `codex exec` — not `codex review` and not the
`codex exec review` subcommand.** The structured review subcommands are the
wrong tool for an unattended loop, verified live against the tested CLI
(`codex-cli 0.142.5`): `--base <BRANCH>` is mutually exclusive with a custom
`[PROMPT]` (`the argument '--base <BRANCH>' cannot be used with '[PROMPT]'`),
and the review subcommand renders prose into every output channel and ignores
`--output-schema`, so its result can never validate against
`review-schema.json` — the harvest gate would reject every review. The
implementer/fixer **commit and push** before review, so the diff is committed —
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
  atomically publishes the validated result as `review.json`.
- `-s read-only` — non-mutating sandbox, the same safety posture
  `codex review` defaulted to and the same mode the preflight probes.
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

The engine runs with its working directory set to the PR worktree (no `-C`
flag; the wrapper is launched with `cwd` at the worktree root):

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
report the complete set of blocker/major findings) — and the read-only sandbox
leaves every repo file readable, so the reviewer decides for itself which
additional standards docs (the target's review checklists and relevant
architecture sections) to consult, with the same independence as a manually invoked
codex review. Verified empirically on
the tested CLI with the exact dispatch flags: the project `AGENTS.md` is loaded
automatically and doc pointers inside it are followed. The accepted trade:
guaranteed context is `AGENTS.md` only; the hook checklist's obligations apply
on runs where the reviewer chooses to read it.

**Verdict schema.** `review-schema.json` defines the response shape the harvest
depends on:

```json
{
  "type": "object",
  "additionalProperties": false,
  "required": ["verdict", "findings"],
  "properties": {
    "verdict": { "enum": ["ready_for_human", "changes_requested"] },
    "findings": {
      "type": "array",
      "items": {
        "type": "object",
        "additionalProperties": false,
        "required": ["severity", "file", "summary"],
        "properties": {
          "severity": { "enum": ["blocker", "major", "minor"] },
          "file": { "type": "string" },
          "summary": { "type": "string" }
        }
      }
    }
  }
}
```

The harvest reads `review.json.verdict` directly — no prose parsing, no exit-code
guessing. `findings` is required, so output missing it never promotes a PR. Promotion
is gated on the verdict **and** the findings, not the verdict string alone: a
`ready_for_human` verdict that still carries a blocker/major finding contradicts the
schema's own definition and is routed to `changes_requested` rather than shipped to a
human as clean. The review comment posted to the PR is rendered from the same typed
`findings` array and embeds the reviewed (diff base, base tip, head, base ref,
optional no-change fixer token) identity as an idempotency key, so a tick that
crashes between posting the comment
and flipping the label can recognize the posted review on replay — while a re-dispatch that changes any
component (a legitimately different diff, base state, or base branch) is recognised
as a fresh round and still posts. The base branch *name* is in the key because a
retarget can land on a branch whose tip is the same commit: every SHA matches, yet
the pre-retarget comment must not suppress the fresh round's post — the posted
comment is what the next fixer dispatch reads as its findings handoff.

The reviewer gets:
- Read-only sandbox (`-s read-only`) — blocks filesystem writes
- The committed diff, self-scoped against the pinned base SHA
- Fresh PR and governing issue bodies plus complete attributed discussion,
  fetched by the trusted tick. The prompt points to ignored worktree files under
  the [governing-context contract](../../skills/tick/README.md#governing-context-the-fixer-is-handed).
  The reviewer has no GitHub credentials; failed acquisition retains the PR for retry
- The worktree's `AGENTS.md`, auto-loaded by codex as the project doc, plus
  unrestricted read access to the rest of the tree (`CLAUDE.md`, review
  checklists, docs) to consult at its own discretion

See [reviewer isolation](security.md#reviewer-isolation) for the environment
and [review policy](security.md#review-policy) for admission checks.

## Launch and completion ownership

The dispatch flow runs
the reviewer engine through `engine_wrapper.py`, which provides four guarantees:
(1) ownership before spawn — the wrapper leads a dedicated process group
(dispatch starts it with `start_new_session=True`; it calls `os.setpgrp` only
when it does not already lead its group, because Linux rejects that call from a
session leader), then writes its PID + `start_time` + PGID + `dispatch_id` to the
marker before the engine starts, where `start_time` is the OS-reported process
start time (same source the verifier reads) and PGID equals the wrapper's PID
(group leader); (2) signal forwarding — a SIGTERM handler terminates the engine
child before the wrapper exits; (3) atomic result placement — the engine writes to
a temp file and the wrapper validates exit status + schema before atomically
renaming it into the published path; (4) completion envelope — `completion.json`
is a dispatch-id-bound proof of either confirmed success or strict wrapper failure.
A success envelope records exit 0 and `result_valid=True`. A failure envelope records
a non-zero exit, `result_valid=False`, and non-empty `error_class`; its exact
`dispatch_id` must match the marker. HARVEST requires a valid success envelope for
completion (`classify_dispatch(envelope_valid=True)`), while a valid failure envelope
on a dead reviewer classifies as `failed`. A bare result file or malformed/unbound
envelope is treated as stale, not complete or terminally failed.
Liveness uses three-valued process identity verification (`verify-identity`
returns `matched`/`mismatched`/`unknown`): `matched` proves the same process and is
safe to signal; `mismatched` confirms PID reuse (never signal); `unknown` (OS start
time unreadable) retains custody and counts the slot — it never drives kill,
cleanup, or requeue. Termination signals the entire process group (`terminate-group`
via `os.killpg`) so the wrapper and its engine child are stopped together.
Post-spawn relabel failure uses the same group-aware death proof before archiving
scratch or releasing marker custody; wrapper exit alone is insufficient.

## Base and head refresh

Reviewing
against a stale base is worse in an unattended loop than manually: a PR can be
reviewed against yesterday's base, declared clean, and promoted to
`ai:ready-for-human` while the real base has moved. So dispatch must, for each PR:
read the PR's actual `baseRefName` (`gh pr view <N> --json baseRefName`), `git fetch
<remote> <baseRefName>`, and pin **two** base SHAs in `dispatch.json` — they serve
different invariants. `base_tip_sha` is the fetched base tip (the freshness
snapshot): harvest re-reads the current base tip, and if it advanced past the
pinned tip the review is discarded and the PR re-dispatched rather than promoted.
`base_sha` is the merge-base of that tip and the pinned head (the diff anchor):
it is what the reviewer's diff actually runs from — diffing from the tip itself
would flag commits that landed on the base after the branch was cut. The posted
review comment and its hidden idempotency token record the full
(diff base, base tip, head, base ref, optional no-change fixer token) identity
so the audit trail states honestly
which range was reviewed and against which base. If the `baseRefName` read fails, the
PR is retained for the next tick — the base is never guessed as `<remote>/main`,
because a stacked PR's base is another branch.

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

## Reviewer preflight

Run [preflight](../../skills/tick/SKILL.md#run-procedure) before the first
reviewer dispatch and after a version change. It checks whether Codex can
run and whether the output file validates against `review-schema.json`.

A fully tool-execution-sourced sandbox proof was *not* available on
`codex-cli 0.141.0`, where this was originally verified: its `codex exec --json`
stream emitted no structured command-execution or denial event (only
`thread.started` / `turn.started` / `item.completed`(agent_message) /
`turn.completed`), and the sandbox denial surfaced only inside the model-authored
agent message. The read-only probe may still collect the typed
`write_attempted`/`write_blocked` self-report and corroborate that no file exists,
but it must print that result as an **unverified model-reported signal**, never as a
proved sandbox property. `PREFLIGHT OK` is scoped to binary execution and structured
output only. The minimum version is `codex-cli 0.142.5` — the build the shipped
reviewer argv (bare `codex exec` with `--ignore-rules`, `-s read-only`, and
`--output-schema` honored for the final message) was verified on. `0.142.5` has been
observed emitting `command_execution` items in the JSONL stream, so a typed
exec-event probe may now be possible — a future improvement, not yet implemented.

**Version check.** The preflight script and `tick.verify_codex_bin` both
require at least `codex-cli 0.142.5`. A newer version can pass. If the
reviewer version check raises `RuntimeError`, dispatch logs a skip and
returns from the reviewer phase. Passing the version check does not prove
the launcher is the same executable that ran preflight.

See [reviewer isolation](security.md#reviewer-isolation) for credential
limits and [production preflight](https://github.com/kwuBuild/pr-pipeline/issues/35)
for the scope of a full launch probe.

## Fixer (Claude)

The fixer receives the [selected review context](#prompt-assembly) and a
detached checkout of the PR branch's remote tip. An implementer worktree
holding the branch cannot block dispatch. The fixer has the push grant `git push <remote> HEAD:refs/heads/<head-ref>`
instead of the implementer's bare `git push <remote> HEAD`.

## Prompt assembly

Prompts are assembled by the tick from live data:

The implementer prompt supplies an explicit completion sentinel. New fixer
prompts supply a dedicated outcome field in the complete revision report,
returned through `claude -p --json-schema` structured output.
The reviewer supplies a typed verdict in `review.json`, pinned by
`--output-schema` (see *Reviewer (Codex)*). Each stage's harvest validates its
control field and the evidence required by that stage before publication.

**Implementation prompt:**
- Issue body and title (via `gh issue view`)
- Relevant architecture doc sections (referenced in issue)
- The target repo's governing instructions (inherited by the worktree), which
  also supply its verification commands. This repo's `CLAUDE.md` imports the
  shared `AGENTS.md`; see [instruction inheritance](../reference/pr-pipeline-internals.md#4-claudemd--agentsmd-inheritance)
- **Sentinel instruction:** end with `IMPLEMENTATION_COMPLETE` once code is
  committed and pushed, or `NEEDS_HUMAN_DECISION` if blocked on scope/design

**Review prompt:**
- Complete launch context under the [governing-context contract](../../skills/tick/README.md#governing-context-the-fixer-is-handed),
  separate from the selected fixer report and originating review
- Latest published fixer recheck summary on `ai:revised`, including reasons
  for no-change dispositions, plus the exact originating review identified by
  the fixer's pinned fingerprint. Check every original finding, even when the
  summary omits it. Failed reads or missing/edited originals for new reports and legacy no-change rounds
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
- Fresh PR and governing issue bodies and complete discussion under the
  [governing-context contract](../../skills/tick/README.md#governing-context-the-fixer-is-handed).
  Full text lives in ignored worktree files; inline excerpts retain the existing
  budget. The PR-body provenance block still pins the raw body's digest, declared
  closures and whether its inline excerpt was truncated
- The filename, the dispatch-bound stamp line, and the head-stamp prefix for an
  optional replacement PR body (see the PR-body revision contract below)
- The current diff (the worktree is the PR head; `git diff`/`git log` are allowed)
- Instructions to address each finding, commit, and push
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
  tokens quoted in prose do not control the outcome. Pushed, no-change, and
  unresolved reports retain dispatch/head binding and required verification.

The fixer never runs `gh pr edit` itself — that would place an unretractable
remote mutation mid-run, before the push it describes is verified. It writes a
candidate body instead, and the controller decides, the same engine-writes-file
shape as the implementer's `.pr-body.md`:

- The engine writes `tick._PR_BODY_REVISION_FILE` (`.pr-body-revision.md`) in
  its worktree root **after its final push**, and only when the body it was
  handed no longer describes the head it pushed. Absent is the normal case. The
  file is not committed.
- Its first two lines are an envelope. `pr-body-revision: <dispatch_id>` is the
  literal dispatch substitutes into the prompt: the fixer worktree is a detached
  checkout of the PR head, so an unstamped file is one the branch carried in — a
  stray `git add -A` on an earlier run — and publishing it could overwrite a body
  a human has since edited. `pr-body-revision-head: <OID>` is the commit the
  engine pushed, and the harvest requires it to equal the PR's live head; a
  dispatch id alone cannot distinguish a file written for the final commit from
  one written for an intermediate one, which is why the prompt orders the write
  after the push.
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
- A revision is withheld when the PR-body excerpt was truncated. This remains
  a conservative publication guard even though the full source is now available
  in the discussion file; this change does not relax replacement authority.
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
- Every refusal — absent aside — is named in the published fix comment
  (`- PR body: …`), and each cause carries its own reason rather than sharing
  one: an unreadable file, an oversized one, and a body that fails the section
  contract are three different things for the next reviewer to look at. A body
  silently left alone is indistinguishable from a pipeline that never looked.
- A failed `gh pr edit` takes the same bound as a failed comment post: no
  comment, no relabel, scratch and in-flight label retained for the next tick
  through `_bound_failed_harvest`.

The implementer needs no envelope, and the reviewer needs no path at all. The
implementer also writes `.pr-body.md` after its final push, so its body describes
the commits it published — but the harvest uses that file to *open* a PR that does
not exist yet, so there is no live body to clobber and no undo to be missing. The
reviewer runs read-only and pushes nothing.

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
