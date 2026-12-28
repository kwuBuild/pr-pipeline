# PR Pipeline Internals

Canonical reference for current runtime mechanisms and their source owners.
For commands and configuration examples, use the [operator README](../../skills/tick/README.md).
For design decisions, use the [architecture rationale](../architecture/overview.md).
The [distribution design](../designs/2026/09/plugin-distribution.md) defines the intended distribution model.

---

The [reviewer report contract](reviewer-report-contract.md) owns protocol 2
report structure and publication. `review_reports.py` validates and renders
complete reports; dispatch pins the version, the wrapper retains rejected bytes,
and harvest archives the source, render and manifest before remote publication.
Protocol failures and valid human-decision reports use escalation recovery and
do not count as code-review rounds. Fixer snapshots carry exact report digests
and finding references through the existing authenticated comment history.

## 1. Engine launch summary

| Property | Implementer | Fixer | Reviewer |
|---|---|---|---|
| Binary | `claude -p` or opt-in `codex exec` | `claude -p` or opt-in `codex exec` | `codex exec` (via `engine_wrapper.py`) |
| Permission mode | `--permission-mode auto` (config/CLI can select `dontAsk`) | `--permission-mode auto` (config/CLI can select `dontAsk`) | `-s read-only` (sandbox) |
| Pre-approved tools | `--allowedTools` ([`tick._engine_allowed_tools`][tick]); auto may approve more | `--allowedTools` ([`tick._engine_allowed_tools`][tick]); auto may approve more | None pre-approved. See [reviewer](#reviewer) for escalation. |
| Model (default) | whatever `claude` resolves (no `--model` flag) | whatever `claude` resolves / `deepseek-v4-pro[1m]` (claude-ds) | operator's `$CODEX_HOME/config.toml` (else `~/.codex/config.toml`), else `gpt-5.5` |
| Engine and model override | `impl_engine`/`impl_model` config keys; `--impl-engine`/`--impl-model` flags | `fix_engine`/`fix_model` config keys; `--fix-engine`/`--fix-model` flags; blank inherits the implementer route (model only on the same engine) | `review_model` config key; `--review-model` flag |
| Reasoning effort | `impl_effort` config key or `--impl-effort` → `CLAUDE_CODE_EFFORT_LEVEL` (Codex: `model_reasoning_effort`); blank: not set on claude, `max` on claude-ds | `fix_effort` config key or `--fix-effort`; blank inherits `impl_effort` within the Claude family or within Codex | `review_effort` config key or `--review-effort`, else operator's codex config, else `high` |
| Env isolation | Full parent env via `_engine_env()` ([`tick._engine_env`][tick]) | Full parent env via `_engine_env()` ([`tick._engine_env`][tick]) | scrub-dir with `HOME`/`CODEX_HOME` redirect ([`tick._dispatch_one_reviewer`][tick]) |
| Prompt source | `lib/prompts/implementer.txt` | `lib/prompts/fixer.txt` | `lib/prompts/reviewer.txt` |
| Output capture | stdout → `result.json` | stdout → `result.json` | final output → atomic `review.json`; JSONL stdout → bounded sanitizer |
| Progress heartbeat | `heartbeat` mtime, bumped per output event (≤1 write/5s) | `heartbeat` mtime, bumped per output event (≤1 write/5s) | `heartbeat` mtime, bumped by the bounded JSONL reader (≤1 write/5s) |
| Timeout | `implementer_timeout_seconds`, 60 min shipped ([`tick._dispatch_one_implementer`][tick]) | `fixer_timeout_seconds`, 60 min shipped ([`tick._dispatch_one_fixer`][tick]) | `review_timeout_seconds`, 60 min shipped ([`tick._dispatch_one_reviewer`][tick]) |
| Process group | `start_new_session=True` | `start_new_session=True` | `start_new_session=True` on the wrapper; it calls `os.setpgrp()` only when it does not already lead its group ([`engine_wrapper.run_engine`][engine_wrapper]) |

The Claude-specific permission, tool, model, and effort rows describe the default routes.
Model and effort defaults apply when all applicable layers leave the field blank.
Codex writers use `tick._launch_write_engine` → `tick._launch_codex_engine` →
`codex_write_wrapper.py`; their authoritative policy, skill lifecycle, and
transport are documented in [Optional Codex write stages](../../skills/tick/README.md#optional-codex-write-stages).
Both adapters inherit `_engine_env()`. The reviewer remains isolated.

## 2. Model and reasoning effort

`pipeline._resolve_routes` selects compatible settings and records their
source layers. `tick.resolve_role_settings` completes all three roles from
one read of the two allowed Codex preferences when needed. Setup, the
[standalone preview](../../skills/status/CONFIG.md) and dispatch use the
same resolution. `_run_loop_locked` owns one `InvocationSettings` instance.
Each `_run_single_tick_locked` validates the live configuration and applies
the initial choices before HARVEST. A target or engine mismatch refuses
startup. A one-shot tick gets its own instance. See
[invocation lifetime and migration](../../skills/tick/README.md#deadlines-stall-limits-routing-and-cadence).

### Implementer

Default model: whatever the `claude` CLI resolves. With no override,
`_launch_claude_engine` omits `--model` entirely ([`tick._launch_claude_engine`][tick]).
Pinning a model here would silently override the operator's configured default,
which is the one thing the default is meant to honor.

The contract is "the CLI's own resolution", not "the user settings file"
specifically — Claude Code's settings precedence puts a checked-in
`.claude/settings.json` above `~/.claude/settings.json`, and the CLI flag above
both. Neither project settings file in this repo sets `model`, so today the
resolved model is the user default. The fixer's staged PR can supply that
file and override the default. Pass `--impl-model` when
a run must be pinned independent of the branch.

When `--impl-engine claude-ds` is active, the model resolves to
`deepseek-v4-pro[1m]` by default. The `_resolve_engine` function
([`tick._resolve_engine`][tick]) sets `ANTHROPIC_MODEL`, `ANTHROPIC_DEFAULT_OPUS_MODEL`,
`ANTHROPIC_DEFAULT_SONNET_MODEL`, and `CLAUDE_CODE_SUBAGENT_MODEL` to the resolved
model, routing Claude Code's internal model selection through the DeepSeek API
gateway.

The operator config key `impl_model`, or the tick CLI's `--impl-model <model>`
([`tick.main`][tick]), overrides the per-engine default for both the `--model`
flag and `ANTHROPIC_MODEL`. `pipeline.effective_engine_model` owns the claude-ds
default.

The resolved `impl_effort` sets `CLAUDE_CODE_EFFORT_LEVEL` on Claude routes. A blank
value leaves Claude's default intact and selects `max` for claude-ds
([`tick._resolve_engine`][tick]). Codex uses `model_reasoning_effort`; its model,
effort, and inheritance rules are in the
[Codex writer contract](../../skills/tick/README.md#optional-codex-write-stages).

### Fixer

The fixer has its own route: `fix_engine` and `fix_model` (flags `--fix-engine`
and `--fix-model`). A blank `fix_engine` runs the fixer on the implementer's
engine. If no layer supplies `fix_model`, the fixer inherits `impl_model` only while the
fixer runs on the implementer's engine, because a model id names one provider's
model. On another engine the destination supplies the default.
`tick._run_tick_body` passes the invocation's choices to `dispatch_fixers`.
Both write stages use `_launch_write_engine` to select the native adapter
and inherit `_engine_env()`.

### Reviewer

Model and effort resolve in this order, independently per value:

1. `--review-model` / `--review-effort` from the tick CLI
2. `review_model` / `review_effort` in the pipeline operator config
   (`[repos."owner/name"]`, then `[defaults]`) — validated at startup
3. `model` / `model_reasoning_effort` in the operator's codex config —
   `$CODEX_HOME/config.toml` when set, else `~/.codex/config.toml`
   (`_operator_codex_home`, which the scrub-dir `auth.json` symlink shares)
4. the pinned fallbacks `gpt-5.5` and `high`

Profiles are deliberately not consulted. Since codex 0.146 the legacy
`profile = "…"` key is rejected by codex itself (`legacy profile config is no
longer supported; use --profile <name> with <name>.config.toml`), and profiles v2
layer only when `--profile` is passed on the command line — which the pipeline
never does. Top-level config is therefore the operator's effective default.

`resolve_reviewer_model_settings` validates the selected values at dispatch.
It uses the same Codex defaults for direct callers such as preflight.
Dispatch forwards the result as `--model <m>` and `-c 'model_reasoning_effort="<e>"'`.

The reviewer cannot inherit the config the way the claude engines inherit their
environment. It runs under `env -i` isolation with `HOME`/`CODEX_HOME` pointed
at a per-PR scrub dir, *and* `--ignore-user-config` ([`tick._dispatch_one_reviewer`][tick]).
Dropping that flag would not help — `$CODEX_HOME/config.toml` does not exist in
the scrub dir. So the tick, as the trusted parent, reads the file and passes the
values explicitly.

**Only `model` and `model_reasoning_effort` are read.** This is a security
boundary, not a convenience shortcut: the reviewer is the one engine whose
entire input is attacker-controlled PR-head content, and a real operator config
also carries `[mcp_servers]` (a node REPL is arbitrary code execution),
per-project `sandbox_mode`/`network_access`, hooks, and `notify`.

Every value is shape-checked **for the sink it reaches**, flags included — the
resolver is the single point all entry paths funnel through:

- effort → interpolated into `-c model_reasoning_effort="…"`, so it must be a
  bare token; otherwise a hand-edited entry could close the quote and set a
  second, unreviewed key
- model → its own argv element, so `/` and `:` in provider-qualified ids are
  fine, but a leading dash is not: codex would read it as an option

Invalid pipeline settings stop startup. The controller names a rejected
Codex key on stderr without printing its value. Missing, malformed or
wrongly typed Codex settings fall back to the reviewer pins.

Each reviewer dispatch logs the resolved pair (`action=model_resolved`), so a
review's provenance survives a later edit to the operator config.

## 3. Hook applicability

The pipeline does not install or enforce an operator's pre-PR hooks. Hook
behavior belongs to the engine host and the settings it loads:

- **Claude implementer and fixer:** [`tick._launch_claude_engine`][tick] launches
  `claude -p` without `--bare`. Non-interactive mode alone does not disable
  Claude hooks; configured hooks can run. See the host's
  [programmatic-mode documentation](https://code.claude.com/docs/en/headless#start-faster-with-bare-mode).
- **Codex implementer and fixer:** `_launch_codex_engine` inherits native Codex
  configuration. Claude hook configuration does not govern this adapter.
- **Reviewer:** [`tick._dispatch_one_reviewer`][tick] launches Codex, which does
  not use Claude Code's hook configuration. Its own isolation is described in
  [Reviewer](#reviewer-1).
- **Controller:** [`tick.gh`][tick] invokes `gh` directly from Python. A Claude
  `PreToolUse` hook on a `Bash(gh pr create...)` call cannot intercept it.

An interactive pre-PR hook is therefore not proof that the controller's PR
creation passed the same gate. Pipeline completion and review requirements
must hold independently of optional host hooks.

## 4. CLAUDE.md / AGENTS.md inheritance

### Governing-file contracts per engine

Each engine runs with `cwd` set to an isolated git worktree:
- Implementer: worktree at the configured implementation base on the selected remote
  ([`tick._dispatch_one_implementer`][tick])
- Fixer: worktree detached at the fetched base with the pinned PR staged
  ([`tick._dispatch_one_fixer`][tick])
- Reviewer: worktree at the PR's head SHA (detached)
  ([`tick._dispatch_one_reviewer`][tick])

**Implementer and fixer** (Claude Code, `claude -p`): Claude Code loads
`CLAUDE.md` files in the directory hierarchy above `cwd`. This repository's
`CLAUDE.md` contains only `@AGENTS.md`, so its shared rules are included through
the import rather than maintained twice.

Claude Code 2.1.277+ also supports native `AGENTS.md` discovery by default when
no project/local `CLAUDE.md` exists in `cwd` or its ancestors. That fallback is
unavailable on third-party provider routes such as `claude-ds`, with telemetry
disabled, and in some hook/configuration modes. The one-line import preserves
compatibility with those routes and older clients; a qualifying ancestor
`CLAUDE.md` can otherwise suppress the fallback in nested worktrees. See
[Claude's instruction-loading documentation](https://code.claude.com/docs/en/memory#agentsmd).
These are host discovery rules, not extra reads performed by the pipeline.

Claude implementers and fixers invoke the installed `pr-pipeline:definition-of-done`
and `pr-pipeline:review-response-hygiene` skills. The launcher loads the existing
plugin with `--plugin-dir` and preapproves the selected native call. Codex writers
use native `AGENTS.md` discovery and the installed skill links described in the
[Codex writer contract](../../skills/tick/README.md#optional-codex-write-stages). The isolated
Codex reviewer receives optional installed skills through `HOME/.agents/skills`
symlinks. See [stage bindings](../../skills/tick/README.md#prompt-bound-skills-skill_unresolved)
for discovery, permissions, required guidance, and the Phase A/B obligations.
Harvest validates result structure, not compliance with skill instructions.

Both reviewer and fixer dispatch call `discussion_context.acquire` for fresh
PR and governing issue bodies and the full controller history. The helper paginates
closing references, comments, submitted reviews, threads and each thread's
replies independently. Qualified issue validation reuses #33's repository and
nullable-body rules. GitHub's reported issue links select the governing sources;
when the list is empty, the existing `tick._summary_closure` selects the primary
issue for a stacked PR. No rendered HTML or general prose scan is required.
Raw replacement provenance remains separate.

`tick._read_pr_discussion` passes the PR records to `tick._read_comment_history`
for the [dispatch consistency check](../../skills/tick/README.md#comment-trust-and-incomplete-history).
Both readers request the same fields. The check uses connection order and
the original timestamps. `tick._ordered_fixer_inputs` merges a separate list
by publication time for selection and replay.

Only after the records agree does `discussion_context.worker_view` prepare
the discussion for files and prompts. It binds governing sources to their
qualified identities and the operator, checks the latest rename separately
and projects eligible records and metadata. `pipeline.DiscussionPolicy`
uses the resolved operator and reviewer list for both roles, fixer selection
and pinned re-review input. Hold release and round counting still use complete
controller history and stricter marker rules.

`tick._fixer_pr_context` supplies the full PR body and joins the complete
issue contracts under their qualified headings. Before launch,
`tick._write_pr_discussion` writes the eligible discussion to an ignored,
uniquely named directory in the stage worktree. It writes each prompt value
over `FIXER_CONTEXT_BUDGET` UTF-8 bytes to a separate file there. A failed
required read or write retains the pickup label for retry without launching.
Existing scratch cleanup owns these files. Review and report selection
remain separate.
The [governing-context contract](../../skills/tick/README.md#governing-context-the-fixer-is-handed)
owns the source, ordering, pagination, file, authority and retry rules.

When the PR declares a primary issue, dispatch pins its body digest and
closure contract in the marker's `pr_body` block with `truncated: false`.
`tick._fixer_body_revision` still withholds a **replacement PR body** if an
older marker records `truncated: true` for a partial copy.

After its final local commit the fixer can write `.pr-body-revision.md` in its
worktree root under a two-line envelope (`pr-body-revision: <dispatch_id>`, then
`pr-body-revision-head: <candidate OID>`). The controller checks the envelope, the
shared [PR report contract](../../skills/tick/lib/prompts/pr-body-contract.md)
and the live body against the pinned digest. A missing or fenced primary
reference receives a marked controller header using the pinned issue, while
conflicts and changes to the complete closure set are withheld. Harvest then
re-reads labels/head/body one last time and applies it with
`gh pr edit --body-file` before the `ai:revised` relabel. Only a `recheck`
outcome publishes one; every other verdict — `pipeline._BODY_REVISION_NOTES`
carries one per cause, from an unreadable or oversized file through stale-head,
closure-drift, truncated, invalid, and conflicting to an escalated run — leaves
the live body untouched and names its own reason in the fix comment. A hold or drift caught at that
final read defers the entire harvest instead. See the README's "The PR body the
fixer hands back".

**Reviewer** (Codex CLI, `codex exec`): Codex loads applicable `AGENTS.md`
instructions from the directory hierarchy as project guidance. This repository's
shared guide routes directly to task-specific references; Codex does not need to
read the Claude import adapter. Other target repositories can route differently.
Further review checklists and architecture sections are consulted for the task,
not injected as a mandatory reading stack. Guaranteed repository guidance is
`AGENTS.md` ([reviewer design rationale][design-reviewer-ctx]). The reviewer
prompt itself is minimal (`Review PR #...`); it does not pin a reading list
or explicitly apply any checklist ([reviewer prompt][reviewer-prompt]).

### Policy gate: `touches_review_policy`

With `allow_touching = false`, reviewer dispatch checks whether the PR's diff
modifies any file that governs the reviewer's own behaviour
([`tick._dispatch_one_reviewer`][tick]). If so, the PR is escalated to human review.

The gate is operator-configurable: `allow_touching = true` under `[defaults]` or
`[repos."owner/name"]` in `~/.claude/pr-pipeline/config.toml` lets policy-editing
PRs flow to auto-review anyway (the operator accepts that the review runs under
instructions the PR itself supplies). The packaged floor ships `true` together
with operator-only issue pickup; reviewer admission also requires the operator.
An absent operator setting inherits the floor. A missing floor or mistyped
`allow_touching` falls back to `false`; malformed operator TOML refuses startup.
Set `false` to require human review for policy edits. Widening issue authors
must restore the shipped `false` default in the same change; see the skill
README's "Admission gate: reviewer policy files" section.

The gate function `touches_review_policy` ([`pipeline.touches_review_policy`][pipeline])
matches changed paths against:

**Basenames** (matched at any directory level, because both Claude Code and Codex
load governing files from the nearest match up the tree) — `_POLICY_BASENAMES`
([`pipeline._POLICY_BASENAMES`][pipeline]):
- `CLAUDE.md`
- `AGENTS.md`

**Operator-declared paths** — the resolved `checklist_paths`, read from
`resolve_config` ([`pipeline.resolve_config`][pipeline]). Repo-relative, matched exactly, and
empty by default: a target repo's own review checklists are the target's to name,
so the pipeline ships none. Plus the suffix set below:

**Path suffixes** (matched per path segment, so the rule is one rule at every
install depth — `.claude/skills/` in a host repo, `skills/` in the pipeline's
own repository, or a plugin root) — `_POLICY_PATH_SUFFIXES`
([`pipeline._POLICY_PATH_SUFFIXES`][pipeline]):
- `skills/tick/config.toml` — the packaged floor, which is where the
  gate's shipped default lives; while the gate is enabled, a PR flipping its
  `allow_touching` is escalated to a human (a merged flip would otherwise disable
  the gate for every future policy-editing PR). The operator's own config is
  outside every repository, so no PR can edit it
- `skills/tick/lib/pipeline.py` and `lib/tick.py` — the
  gate's own implementation; a PR that rewrites `touches_review_policy` to
  return `False` unconditionally, or removes the gate call from the reviewer
  dispatch, is the same silent-disable vector, so pipeline-code PRs escalate to
  a human while the gate is enabled
- `skills/tick/resolve-target.sh` — selects the repository whose review policy
  startup loads and validates the effective worktree destinations. Changing
  this authority requires the same policy review as changing the controller
- `skills/<name>/SKILL.md` for every `pipeline.BOUND_SKILLS` entry, and every
  file under `skills/tick/lib/prompts/` — the instructions the install *supplies*
  to a dispatched engine. Sourcing them from the install already stops a PR from
  governing its own fixer; the gate covers the other half, that a PR rewriting
  them for every *future* run is not auto-reviewed under the rules it changes.
  Both sets are **derived** from the constants the runtime reads — the skill
  names from `BOUND_SKILLS`, the directory from `pipeline.PROMPTS_DIR` — so a
  skill bound by a future stage, or a prompt template added for one, is gated by
  landing in the runtime rather than by being restated in the path list. The
  prompts entry is matched against the path's *parent* segments
  (`_POLICY_DIR_SUFFIXES`), because a template that does not exist yet cannot be
  enumerated

Rationale: a PR that edits these files supplies instructions the reviewer itself
would follow — "untrusted input controls the validator." The gate prevents the
reviewer from auto-approving a PR that modifies the very rules used to evaluate it
([`pipeline.touches_review_policy`][pipeline]).

## 5. Security posture per engine

### Implementer and fixer

The following grants describe Claude routes. Codex uses the separate
[writer policy](../../skills/tick/README.md#optional-codex-write-stages), with the
same local commit and completion obligations.

Claude permission model: `--permission-mode auto` + `--allowedTools` by default;
operator configuration or the CLI can select `dontAsk`
([`tick._engine_allowed_tools`][tick], [`tick._launch_claude_engine`][tick]).

The `--allowedTools` list supplies narrow pre-approved grants
([`tick._engine_allowed_tools`][tick]):
```
Read Edit Write
Bash(git add *) Bash(git commit *) Bash(git status) Bash(git diff *)
Bash(git status *) Bash(git rev-parse *) Bash(git merge-base *)
Bash(git log *)
<one Bash(...) entry per resolved verify_tools value>
```

The controller uses the [publication gate](../architecture/control-plane.md#publication-before-review)
for all implementations and fixes.

The verification entries are the operator's, not the pipeline's. The packaged
floor is empty. Dispatch validates and resolves the grants, wraps each in
`Bash(...)`, and passes that same tuple to the launcher while pinning
`verification_unconfigured` in the implement/fix marker. A configuration edit
between lease publication and launch cannot change those grants. The broader
per-tick configuration snapshot remains issue #26. Implementer dispatch also
pins `permission_mode` and the unwrapped `verify_tools` list in that lease.
Harvest uses these optional fields for the [escalation report](../../skills/tick/README.md#escalation-publication-coverage),
so the report describes the launch policy even if the operator later edits config.
If a valid marker omits the policy, the report shows it as unknown.

A malformed list (including parentheses/newlines in a permission body) is an
error, never an empty grant. A valid empty list dispatches with a
`verification_unconfigured` log entry and an explicit completion waiver.
Fixer reports carry `VERIFICATION_UNCONFIGURED_WAIVER` in their dedicated
`verification_waiver` field. Implementers put that exact line
immediately before the success sentinel.
Harvest validates the waiver against the dispatch marker and stage's outcome,
never against current config. A waiver does not waive required checks.

The controller prefixes `pipeline.VERIFICATION_WARNING` as a standalone opening
paragraph at PR creation, outside engine-authored Markdown/HTML context, and
preserves it on fixer body replacements even after grants change. Implementation
handoff checks the live body/head/holds on both created and rediscovered PRs;
missing warnings are added through the guarded body-write path before labels
or cleanup, preserving progressed PR workflow state. An empty-grant fixer with
no body replacement uses the same guarded warning path. Missing evidence or
failed writes cannot advance that run without the warning. This is a waiver of
missing grants, not proof of test execution or permission to skip the target's
required checks.

These grants cover local commits. Under `dontAsk`, calls that
would prompt are denied; under `auto`, calls beyond these grants can reach the
classifier. The list therefore does not forbid force-push, remote-branch
deletion, or arbitrary refspec push under auto. Operator-owned deny rules are
the mitigation; the launcher never passes `--dangerously-skip-permissions`.
Classifier denial can fail the run, and flag acceptance is not proof of a
route's capabilities. Setup's route probe measures the route and records the
operator's chosen mode per repository; tick uses the selected value without an
automatic fallback.
See [engine permission modes](../../skills/tick/README.md#engine-permission-modes).

[`tick._engine_env`][tick] prepares the [background writer environment](../../skills/tick/README.md#background-writer-environment)
for dispatch and setup probes. Writers retain the operator's credentials.
The reviewer uses a separate scrubbed environment.

Publication surface: implementer result escalations publish
`pipeline.render_implementation_escalation_comment`; its fields and limits are
owned by the [operator report contract](../../skills/tick/README.md#escalation-publication-coverage).
Harvest passes the re-review decision and body outcome to `fixer_reports.render`.
The renderer links each response to the test list on re-review unless harvest
withholds the replacement. It keeps new evidence inline for withheld edits
and human decisions, including publication refusal. A failed Git check
can reach the attempt cap while the publication receipt is still
[`pending`](../../skills/tick/README.md#delayed-fixer-confirmation).
`_harvest_one_fixer` routes that failure through the same
`_bound_failed_harvest` callback as report and body failures. The
[archive and replay rules](../../skills/tick/README.md#the-pr-body-the-fixer-hands-back)
apply even when the initial archive refresh failed.
A fixer escalation already has an archived response and a durable intent.
If its post fails at the cap, `_complete_escalate_transition` retries that
same response with the original receipt key.
The renderer neutralizes reserved
controller-marker syntax in authored Markdown. Both successful and
human-decision runs archive source and rendered evidence before publication.
Malformed or oversized reports retain the evidence and publish a concise human
notice. The [complete fixer report contract](../../skills/tick/README.md#complete-fixer-reports)
owns validation, size limits and recovery.
Branch-controlled prose remains task evidence; comment consumers require
authenticated first-line markers under the
[comment trust contract](../../skills/tick/README.md#comment-trust-and-incomplete-history).
Generic attempt-cap and legacy transient notices contain only
controller-owned facts about a failed side effect or spent retry budget.

Publication ordering: a transition that reports an engine result, or fires before
one was launched, should explain itself before the label moves. The
[coverage map](../../skills/tick/README.md#escalation-publication-coverage) names
which paths meet that requirement and which remain silent. The comment gate
holds on the implemented paths wherever the retry can be bounded. It is
deliberately released in the two places where it cannot: the attempt cap (whose
remote writes are what keep failing) and the transient path's attempt-counter
write failure (whose retry budget is what failed to persist). Both log
`escalation_comment_failed` when the best-effort post misses. Transient
exhaustion is gated *and* bounded — a failed post burns an attempt, so repeated
failure terminates at the cap rather than looping. The held completion — whose
gated mutation is the release of the pipeline's own in-flight label rather than a
move to a terminal one — burns no attempt; its bound is the hold itself, since
the item is already awaiting the operator whose hold stopped the harvest, and
resolving it is what frees the retained slot.

The held completion is also the one gated post that carries no branch-controlled
text: `pipeline.render_held_completion_comment` accepts only a verdict or sentinel
that stage's own validator already returned, and rejects any other value, so the
published outcome is drawn from a closed set rather than excerpted from the
engine.

The pre-launch dispatch escalations are bounded against that same counter
(`_publish_dispatch_escalation` → `_dispatch_attempts`, resolved from the
dispatching *stage*'s config so it is the file that stage's harvest cap reads —
keying on the entity would have worked only while `review` and `fix` share a
prefix). A failed post there costs nothing but a held label — no engine, no
admission slot, no marker of its own — and the item stays at its ordinary pickup
label. That is exactly why it
needs a bound rather than pure gating: an unpostable comment would otherwise
leave the item looking like available work on every future tick. At the cap the
label lands unexplained, and `_end_dispatch_escalation` retires the receipt once
it does. It clears the counter only when the path did *not* retain the marker:
the ambiguous-marker path leaves one on disk by definition, where a mid-retry
harvest may be counting into the same file, and clearing would reset that budget
and delay its own cap-based cleanup of the scratch just retained.

What publishes is bounded; what stays silent is its complement. Exactly three
functions run `gh <entity> comment`. `_post_review_comment` publishes verdicts
and separate review-limit notices. Reviewer harvest checks the round token
before posting the verdict. Both reviewer harvest and fixer admission check
the exact notice in trusted history before relabeling. The notice identifies
the reviewer dispatch or selected fixer source, plus the observed count and
limit. A retry can recover a missing notice after the review already landed.
The [operator guide](../../skills/tick/README.md#escalation-publication-coverage)
describes both retry bounds. The second publisher is
`_post_harvest_comment` (engine outcomes and escalations under `fix-comment`,
`cap-escalation`, `transient-escalation`, or `dispatch-escalation`).
`_close_goal` posts or corrects the [sub-issue list](#goal-closure) before closing the issue.
**Every other terminal
transition publishes nothing.** The silent set is stated this way round because
enumerating it failed three times (counted as four, then six, then hand-named as
four, each an undercount): it is large, spans reconcile, harvest, and dispatch,
and was maintained by hand in three documents. The publishing sites are
pinned by `test_tick_publishes_only_from_documented_sites`. The escalating side
is a census pinned by
`test_every_needs_human_transition_is_a_recorded_decision`, so a new route to the
hold label fails until someone records whether it explains itself. That census
fails closed — a site passing a computed label counts even when it usually
resolves elsewhere — because recognising only `pipeline.LABEL_NEEDS_HUMAN` would
have missed both reconcile escalations, which pass a bare string and a
guard-proven variable respectively, and those are the shape a new silent path
would copy.

The remaining silent escalation paths and their evidence locations are listed
in the [coverage map](../../skills/tick/README.md#silent-transitions). Tick
maintainers own those follow-on gaps. They include unreadable legacy reviewer verdicts,
wrapper-confirmed reviewer failures, reconciliation without a usable result,
and post-launch label failures where the engine could not be terminated.

Comment-history authority: `tick._comment_history_snapshot` reads the GraphQL
comment connection with `gh api graphql --paginate --slurp` and validates page
boundaries, unique IDs, and total counts. `tick._read_comment_history` requires two
matching complete traversals. `pipeline.trusted_comment_history` validates author,
body, and explicit unedited provenance before granting operator authority.
`trusted_marker_comments` applies the exact first-line LF/CRLF
header check used by round counting, review replay, fixer selection, and no-change
provenance. These paths use the existing per-tick operator identity. Unknown
history returns before launch, publication, label change, or scratch cleanup.
The [operator contract](../../skills/tick/README.md#comment-trust-and-incomplete-history)
owns recovery and historical-round behavior.

Receipt custody: the "comment landed" receipts live under `WT_ROOT/.receipts/`,
deliberately outside the item's scratch. The fixer's worktree includes the
staged PR, so a receipt stored there would be author-controlled and a
tracked file at that path could forge the proof — suppressing the comment while
the label still moved. Receipts are keyed to the run's `dispatch_id` *and* to the
decision they published (target label plus rendered body), and record the posted
comment's URL. The decision half matters because a harvest recomputes its
decision from a fresh head read on every retry: keyed on the dispatch alone, a
first attempt's escalation comment would suppress the repost while a later
attempt lands `ai:revised` under it.

The `dispatch-escalation` kind is the one exception, and inverts that reasoning.
It has no `dispatch_id` to key to — it fires before a marker is published, or
over one whose identity is exactly what could not be read — and a per-run id
would be actively wrong there, because every tick re-attempts the *same* failed
setup and would repost under a fresh id each time. It therefore uses the constant
`_DISPATCH_RECEIPT_ID`, leaving the decision key to do the whole job: the same
failure is suppressed, a different one publishes. Being constant, it is also the
only kind a later dispatch cannot fail to match, so it is retired explicitly —
by `_end_dispatch_escalation` when the label lands, and by
`_discard_comment_receipts` if the item reaches a terminal harvest state with one
still on disk.


Terminal-intent custody: a terminal transition — the attempt cap, transient
exhaustion, or a result-driven stage escalation — records its decision to
`WT_ROOT/.terminal/<entity>-<N>.json` before attempting the relabel and archive
move it already decided — and, on the fixer, before the run comment that names
that terminal label. The record is typed by kind (`cap`, `transient_exhausted`,
`escalate`) and carries the payload needed to reproduce the original comment
exactly; the resume validates it as a whole against that closed schema, so an
unreadable, malformed, or unknown-kind record retains custody for inspection
(`terminal_intent_unresolved`) rather than defaulting into a transition nobody
decided. The one accepted exception is the legacy key set (`dispatch_id`,
`label`, `stage`, plus the `phase` a resume may since have added), which is
read as the cap it could only have been — an upgrade that landed
mid-transition must not pin the item its intent exists to release. First sight
rewrites it in the current schema and pins its failure count from the attempt
counter, which the transition has not yet cleared; without that pin a re-entry
after a failed archive move would derive a different count and publish a
second cap comment reporting a failure that never happened. The write is a
required gate: a branch that cannot durably record its decision does not start
the transition at all.

For fixer escalations and caps, `_terminal_response_archive` requires the
existing prepared archive before any pending write. The saved response
remains in the intent. `_publish_terminal_response` checks
[publication authority](../../skills/tick/README.md#pending-fixer-escalations)
at each post and again before relabeling, including when a receipt already
confirms the post.

Reconciliation resumes a pending intent for its marker's `dispatch_id` before
computing any fresh decision — including the generic hold branch — so a failed
relabel *and* a failed final archive move are retried as the original
transition rather than replaced by the run's own (now superseded) label or
republished as a held completion under the pipeline's own terminal label. The
intent and its comment receipts are retired only after the final archive move
lands. A saved relabel phase or an exact match to the decided target
completes local recovery without an edit. Otherwise the in-flight label
can identify a pending transition. For fixers, `_terminal_relabel_state`
also recognizes pickup and partial handoff through `publication.fixer_custody`.
`_converge_pipeline_labels` uses the last verified PR snapshot to choose
the labels to remove for a pending fixer response. A transfer or empty
label set produces `terminal_relabel_ambiguous` and ends relabeling.

An in-flight label *beside a hold* requires a different action. Convergence
refuses a hold by design, so the resume logs `terminal_relabel_held` and
makes the one mutation the hold permits
— releasing the pipeline's own in-flight label — rather than re-attempting a
converge that can never land and leaving the item looking pipeline-held until
the operator acts. What that release buys is an honest label set, not a freed
slot: admission counts local markers, never labels, so the spend slot is
released by the custody move below that destroys the marker. That release is
gated like any other remote mutation: a failed one
retains the marker, attempts, in-flight label, and intent for the next tick.
Every release in the module names the hold that justifies it and revalidates it
on both sides of the removal; `_release_in_flight_label` takes
`required_hold_label` without a default, so a decision arriving without that
provenance is refused rather than silently released on an inapplicable guard.
Each of the three then reads the hold once more before the local custody move
that destroys the marker, and restores the released in-flight label when it has
gone — the read-back inside the release proves the hold survived the removal,
not the archive move that follows it.

Skill observations use the existing engine result and audit records. Claude's
stream wrapper correlates native calls with successful tool results; Codex retains
sanitized command references. Dispatch records requested names separately. The
[operator contract](../../skills/tick/README.md#skill-observations) defines their
limits and historical meaning. No observation changes completion or custody.

Progress heartbeats reuse that same owned stdout pipe. As each stream event is
consumed the wrapper bumps the mtime of `heartbeat` beside `result.json`
(`review.json` for reviewers) — the
mtime is the whole payload, and writes are throttled to at most one per 5s. The
bump happens before the line is parsed, since an unparseable line is still proof
the engine is emitting. Every write failure is swallowed: the heartbeat is
advisory diagnostics and must never influence whether a result reaches harvest.
The reviewer uses `reviewer_observability.observe_event_stream`, with no second
reader, and preserves sanitized observations and fallback draining. Reviewer
dispatch passes the resolved stall settings to the wrapper so its ownership
marker retains them. Startup requires `engine_stall_seconds` to stay below all
three stage deadlines; each ships at 3600 seconds. An explicit shorter review
deadline is preserved and an incompatible stall threshold rejects startup.
The path is resolved absolute in `_heartbeat_path`, not at the launch sites:
the wrapper runs with `cwd` set to the worktree, so a relative path would
resolve a second time underneath it — and because heartbeat failures are
swallowed by design, that misresolution would be silent and would leave every
healthy engine reading as stalled once the fallback clock expired. `WT_ROOT` is
absolute on both branches of `_resolve_wt_root`, so the resolution is
what keeps absoluteness a property of the path rather than of that anchoring.

That mtime is read to distinguish a wedged engine from a working one, and the
result is `engine_stalled`; detection only, with no custody, label, kill, or
deadline effect. Two callers reach the same scan: every tick runs it at the
start of its body, and `--loop`'s wake watcher additionally polls it every 5s to
shorten the sleep. The tick-side call is what makes the signal exist at all in
the operating mode `SKILL.md` prescribes, where each iteration is its own
process and no watcher runs. Because those callers do not share memory, the
already-evaluated progress timestamp per dispatch identity is persisted to
`.tick-state/stall-episodes.json` — the same reason the per-scope
`quiescent-counters/*.txt` files exist. Each scan drops entries whose dispatch
is gone, so the file is bounded by in-flight work and carries no pruning rules of its own; a lost or malformed
file costs one repeated advisory report. A refuted liveness verdict is
checkpointed immediately; a live-stall timestamp is checkpointed only after
its operator report returns and before the scan advances. Report attempts use
at-least-once retry semantics across process death: an exit before the
post-report write commits can retry the attempt, but it cannot durably suppress
the stall. The macOS notification itself remains best effort. Under `--loop`
those two callers run
concurrently, so the read-modify-write is serialized by `stall-episodes.lock`;
a caller that cannot take it skips the pass rather than waiting, because the
holder is running the identical scan. The scan is wrapped at both call sites
(`_scan_stalled_engines_safely`, logging `stall_scan_failed` once per caller
per exception class), so a marker that makes `_classify_marker` raise cannot
end the tick or take the two older wake sources down with it. A stall is
silence past the threshold **and**
identity-verified liveness, so a reused PID or an already-overdue engine is not
one. That identity check *refutes* liveness rather than confirming it:
`_classify_marker` records `identity: "unknown"` when the process table cannot
be read and still counts the marker live, so a reported stall can rest on
liveness that was merely never disproved — which is why the log entry carries
the `identity` field. `pr-pipeline:status` renders the same verdict by
shelling out to `tick.py engine-progress` rather than re-deriving it in bash —
the dashboard cannot verify process identity and would otherwise raise alarms
the tick log never confirms.

The reviewer has a deliberately weaker observation contract because Codex exposes no
equivalent explicit `Skill` tool event. Reviewer dispatch adds `--json`; the engine
wrapper drains that stream and recognizes successful command-execution events that
reference normalized repository or installed-plugin `SKILL.md` paths. It retains no
raw event, prompt, model message, command, output, or absolute path. The strict bounded
summary (including a sanitized terminal token-usage snapshot in schema version 2)
is logged at HARVEST as `reviewer_skill_observation`. Its
`explicit_invocation_events_supported` field is `false`: `observed_skills` is
successful command-reference evidence, not proof of a read or semantic invocation,
and an empty list does not prove skills were unavailable. Missing or malformed
telemetry becomes `status=unavailable` and never changes result validation, custody,
relabeling, or cleanup.

The wrapper authenticates collection against branch-controlled stdout content;
after publication, telemetry has the same custody as the engine's established
`result.json` completion contract. It is observability, not an adversarial
attestation against an engine that deliberately mutates its own result after
exit. Fixer admission is limited to the trusted repository/author boundary,
and no workflow or security decision consumes these telemetry fields.

### Reviewer

[`tick._dispatch_one_reviewer`][tick] starts with `-s read-only`.
[Automatic approval](../../skills/tick/README.md#automatic-approval-for-review-commands)
adds two fixed Codex configuration values. Approved commands can execute
outside the sandbox. See [reviewer isolation](../architecture/security.md#reviewer-isolation).

Claude's `permission_mode` setting does not apply here. Codex 0.155.1 exposes
`codex exec --approve-for-me` for automatic approval review, but that shortcut
selects `workspace-write` and permits reviewed escalation. It would change the
reviewer's read-only boundary, so dispatch does not use it. The deprecated
`--full-auto` is a different workspace-write compatibility flag. See the
[CLI investigation and limits](../../skills/tick/README.md#engine-permission-modes).

The reviewer runs via `codex exec`, which is non-interactive by design. A review
only reads the worktree and emits structured JSON (the tick posts the review comment
at harvest, not the reviewer itself). Without escalation the sandbox blocks filesystem
writes ([reviewer sandbox rationale][design-sandbox-scope]), so the full bypass
(`--dangerously-bypass-approvals-and-sandbox`) is unnecessary and is not used.

**Residual risk, accepted deliberately:** `-s read-only` sandboxes the filesystem
only — not the network and not out-of-process tools — and it still permits reads.
A prompt-injected PR could induce the reviewer to read a secret and place it in a
finding the tick then posts as a public PR comment. Full isolation would require
running the reviewer in an externally sandboxed environment. Dispatch provides
an author/repository trust gate and an optional policy-file gate:

1. **Trusted-candidate gate** (`pipeline.trusted_review_candidate`,
   [`pipeline.trusted_review_candidate`][pipeline]): the tick only dispatches a review for
   PRs from a trusted author against a trusted repo. This is the primary trust
   boundary — untrusted PRs never reach the reviewer engine.
2. **Policy-file gate** (`pipeline.touches_review_policy`,
   [`tick._dispatch_one_reviewer`][tick]): if the PR's diff modifies files that govern the
   reviewer's own behaviour (`CLAUDE.md`, `AGENTS.md`, review checklists — see
   section 4), the PR is escalated to human review when the operator sets
   `allow_touching = false` in their own config (the packaged floor sets
   `true` with operator-only issue pickup, per section 4). When active, it prevents a trusted author from
   (accidentally or otherwise) auto-approving changes to the review policy
   itself.

Additional flags:
- `--ephemeral` — no persistent state across runs
- `--ignore-user-config` — blocks `~/.codex/config.toml` (see section 6)
- `--ignore-rules` — blocks project-level `.rules` from the PR head worktree
  ([`tick._dispatch_one_reviewer`][tick])
- `--output-schema` — constrains output to the review JSON schema
  ([`tick._dispatch_one_reviewer`][tick])

Env isolation: scrub-dir pattern ([`tick._dispatch_one_reviewer`][tick]). `HOME` and
`CODEX_HOME` are redirected to a tick-owned `pr-{N}-scrub/` directory alongside
the worktree under `WT_ROOT`, not inside it. Only
`auth.json` is symlinked from the real `~/.codex/` directory. The inherited env
vars are `HOME` (scrub dir), `CODEX_HOME`, `PATH`, `GIT_TERMINAL_PROMPT`, and
`TMPDIR`. Provider API keys (`DEEPSEEK_API_KEY`, `OPENAI_API_KEY`,
`ANTHROPIC_API_KEY`) are deliberately excluded — the reviewer authenticates via the
`CODEX_HOME` `auth.json` symlink, not provider keys. Forwarding them to this
prompt-injection surface would enable exfiltration through posted review comments.

The `--ignore-rules` flag closes the project `.rules` vector: without it,
`.rules` files from the PR head would be loaded by Codex, which is the same
vulnerability class as the CLAUDE.md/AGENTS.md policy gate (untrusted PR content
governing the reviewer's behaviour).

#### Isolated review check

The [operator policy](../../skills/tick/README.md#isolated-review-check) and the
[trust boundary](../architecture/security.md#isolated-review-check) have their own
owners. The runtime has these parts:

| Step | Owner |
|---|---|
| Parse the policy from `[repos."owner/name".review_check]` | `review_check.parse_policy`, called by [`pipeline.resolve_config`][pipeline] |
| Offer the check | `tick._offer_review_check` writes `job.json` in `pr-{N}-scrub/review-check/` and pins its digest in the lease as `review_check_sha256`. The wrapper and the published marker keep the pin. It adds the `mcp_servers.review_check.*` flags and puts the guidance before the prompt. With no policy, it adds nothing. |
| Serve one request | `review_check_runner.Server` creates `record.json` and then `claim.json` exclusively before it validates the request. A second call is refused, also after a server restart. |
| Run and compare | `review_check_runner.Runner` runs `ready` on the head and base, then the command on head, base, head and base. It creates, inspects, starts and removes each container. A run counts only if Docker reports a start time, a finish time and the exit status that the attached client returned. |
| Retain, then reply | The runner replaces `record.json` with the result before it sends the reply. |
| Derive facts | `review_check.run_identity` and `review_check.observation` build the result from the job, the request and the exit statuses. The runner and harvest use the same functions. |
| Settle | `tick._settle_review_check` calls `review_check.settle` just before the harvest decision. It builds the result again and refuses any field that differs. `invalid` writes the safety stop and escalates through `validation_reason`. A moved head or base still discards the review first. |
| Abandon | Every other review exit calls `tick._abandon_review_check`: failed and terminated reviewers, closed PRs, redispatch and `cleanup_scratch`. It settles the evidence in the same way, so a finished violation also stops the pilot. |
| Release | `tick._retain_review_check` writes the safety stop, then `review-check.json`, then `settled.json`. Evidence without `settled.json` is judged again after an interruption. `cleanup_scratch` keeps `review-check/` while the stop is not written or a container may remain. |

`codex exec` cancels a tool call that needs approval. The launch sets
`approval_mode="approve"` for this tool and no other. It sets `required=false`,
so a runner that cannot start leaves the normal review. Codex owns the runner
process and closes its input on exit. The runner then cancels the check and
removes its container.

One clock starts when the runner receives the request. Git, `docker create`,
`docker inspect` and the runs share the time limit, and the runner checks it
again just before each start. Cleanup and the final checkout comparison have
their own 45 seconds. Both periods, and 5 seconds for the reply, end before the
120 seconds that are reserved for the report. The largest check therefore takes
590 seconds. This is less than the lowest `engine_stall_seconds` value, so a
silent check does not look like a stalled engine.

### Parent tick vs. engine sandbox

The tick invocation itself (the Claude Code session running `tick.py`) **must use
`dangerouslyDisableSandbox: true`** because its subprocesses are spawned via
`subprocess.Popen`, not the Bash tool — they bypass the Bash tool's command-pattern
allowlist but inherit the OS-level sandbox profile. Under the default macOS sandbox,
`ps` and `os.killpg` are denied, which breaks process identity verification and
timeout enforcement (see [parent sandbox diagnostics][skill-trust] for the full
breakdown). This is a separate concern from the reviewer subprocess's `-s read-only`
sandbox, which is a Codex-level restriction on what the reviewer model can do inside
its own session.

### Compensating controls summary

| Control | Implementer/Fixer | Reviewer |
|---|---|---|
| Pre-approved tools | Narrow `--allowedTools`; auto may approve more, deny rules still apply | None pre-approved |
| Sandbox mode | None imposed by tick (operator settings apply) | Read-only (`-s read-only`) |
| Env scrub | None (trusted local engine inherits the parent env) | scrub-dir (`HOME`/`CODEX_HOME` redirect) |
| User config blocked | No | Yes (`--ignore-user-config`) |
| Project rules blocked | No | Yes (`--ignore-rules`) |
| Policy gate | N/A (implementers don't review) | Enabled by `allow_touching = false` (`touches_review_policy`) |
| Worktree isolation | Yes | Yes |
| Process group isolation | Yes (`start_new_session`) | Yes (`start_new_session` on the wrapper) |
| Trusted-candidate gate | Implementer: operator issue author (`trusted_issue_candidate`) | Yes (`trusted_review_candidate`) |
| Residual read+exfil risk | Accepted within the operator-equivalent local trust boundary | Accepted; trusted-candidate gate is the primary control, with an optional policy gate (see section 4) |

## 6. Reviewer `--ignore-user-config` rationale

The `--ignore-user-config` flag ([`tick._dispatch_one_reviewer`][tick]) prevents Codex from
loading `~/.codex/config.toml`. Without it, user configuration could:

- **Spawn MCP servers or plugins** that open network connections, listen on ports,
  or launch out-of-sandbox processes. In an unattended run, these would hang
  indefinitely (no operator to dismiss prompts or kill stalled servers).
- **Load hooks** that expect interactive input or access resources unavailable in
  the scrubbed environment.
Because `--ignore-user-config` discards the entire `config.toml`, the reviewer
**must** pass model and effort explicitly on the command line; without them
Codex falls back to its built-in defaults (historically `codex-auto-review` /
`medium`), which may be weaker than intended.

Model and effort are the deliberate exception to the blanket discard, and they
are re-admitted by a different route: the tick reads those two keys itself and
forwards them as flags ([`tick.resolve_reviewer_model_settings`][tick]). That keeps the review
tracking the operator's chosen model — the usual reason to touch that file —
without letting anything else in the file cross into the engine. Nothing above
this line is relaxed: MCP servers, plugins, hooks, and sandbox/approval keys
stay discarded, and the two values that do cross are shape-checked first.
The opt-in [review check](#isolated-review-check) adds one controller-owned MCP
server on the command line. It does not load a server from any config file.

---

## 7. Operator configuration resolution

Before configuration is selected, `pipeline.resolve_target` invokes the shared
`skills/tick/resolve-target.sh` helper. It resolves one GitHub repository and
matching local remote without Python inside the helper or any GitHub request.
The common Git directory anchors resolution to the main checkout, so linked
worktree settings cannot make the dashboard and controller disagree.
`PIPELINE_REPO` selects a matching remote and cannot override `[scan] repos`.
Missing or ambiguous matches, unsafe names, and conflicting push destinations
fail startup. `status.sh` invokes this same helper before resolving Python and
reads no TOML. `[target] repo` is no longer read.

The controller binds this identity for the tick: `gh` adds
`--repo github.com/owner/name` (including the host), all fetches
use the resolved remote, and controller publication verifies that remote again. Qualified issue reads may use `gh_json(..., repo="owner/other")`;
the explicit read repository is separate from the target used for mutations.
Repository comparisons in configuration, scan scope, and reviewer admission
ignore case. `--loop` exits on startup rejection or a `tick_crash` (exit 4) before observing
remote cadence.

`pipeline.validate_target_context` invokes the helper's `--check-remote` mode
without changing the supplied working directory. `_launch_claude_engine` and
`_launch_codex_engine` run it with the engine's cwd and environment before opening output files or starting
either an implementer or fixer. A conflicting effective fetch or push URL
returns a launch failure and reports the target error on stderr. The Claude
path leaves the pickup label; a Codex setup failure escalates for a human decision.
`_harvest_one_reviewer` performs the same local check
before its worktree fetch; a rejection logs `target_context_invalid` and retains
the marker and result for retry. This closes routing differences caused by
conditional includes and worktree configuration while preserving startup's
shared main-checkout identity. Configuration must stay stable during an engine
run; the checks do not pin future Git transport.

[`git_transport`](../../skills/tick/README.md#git-access-at-startup)
defaults to HTTPS with the GitHub CLI credential helper. Operators can select
SSH in their defaults or repository section. Before harvest or dispatch,
`_run_single_tick_locked` checks remote HEAD and retains the successful
`_GitTransport` only while `main` holds the mutex. A change of target, remote
name or protocol on the next tick requires a new check.

`_remote_git` applies that route to controller fetches, remote branch reads
and leased pushes. Before each command, `_GitTransport.settings` gets the
effective fetch and push URLs from `pipeline.validate_target_context` in the
command's working directory. It checks the resulting destinations again
after applying the URL rules. A conflicting rewrite stops the operation.

Only these Git processes and the startup check receive the temporary
numbered configuration, `GIT_TERMINAL_PROMPT=0` and an empty `GIT_ASKPASS`.
The credential helper and SSH command check for account inputs that were
present when the controller built the command. That check can detect a
missing input. It cannot verify the account or guarantee push permission.
The controller keeps the existing publication checks and branch lease.
The engine environments and dashboard are unchanged.

[`pipeline.resolve_config`][pipeline] owns parsing and layering; Python callers
consume its `ResolvedConfig` rather than raw tables. `_run_single_tick_locked`
passes the validated startup configuration as a single
`ResolvedConfig` to `_run_tick_body`, which hands each value to its consumer:

| Keys | Consumer |
|---|---|
| `max_in_flight` | all three dispatchers and both cadence paths, from the same startup `ResolvedConfig` |
| `implementer_timeout_seconds`, `fixer_timeout_seconds`, `review_timeout_seconds` | the dispatchers, which record the marker `deadline` that reconciliation enforces |
| `engine_stall_seconds`, `engine_stall_startup_grace_seconds` | all three stage dispatchers, which record them in both lease and published markers as `stall_seconds` and `stall_startup_grace_seconds`; `tick._engine_progress` reads them there for the tick, the `--loop` watcher, and the status dashboard |
| `max_iterations` | `harvest_reviewers` → `pipeline.harvest_review(threshold=…)`; hold release and all fixer dispatch → `tick._fix_within_budget`, using the [shared round budget](../../skills/tick/README.md#comment-trust-and-incomplete-history) |
| `transient_cooldown_seconds`, `transient_cooldown_reset_buffer_seconds` | implementer/fixer harvest → `transient_cooldown_until` |
| `impl_engine`, `impl_model`, `fix_engine`, `fix_model`, `impl_effort`, `fix_effort`, `review_model`, `review_effort` | the implementer, fixer, and reviewer dispatchers |
| `mission_control` | `_run_single_tick_locked` on the first tick of a native loop, after the startup checks. `_start_mission_control` runs `monitor.py --background` and reports the address. A malformed value is a warning that leaves the page off. |
| `review_check` | `dispatch_reviewers` → `_offer_review_check`. Read only from the repository's own table. A malformed value is a warning that leaves the check off. |
| `loop_short_poll_seconds`, `loop_max_poll_seconds`, `loop_heartbeat_seconds`, `loop_quiescent_stop_after` | `pipeline.compute_next_wake` in the tick body, through `ResolvedConfig.cadence()`; `_run_loop_locked` consumes the returned `TickOutcome.cadence` unchanged |

Dispatch still re-reads `verify_tools` and `engine_settings` before each launch
(the #26 scope). That read refuses only on errors outside
`ResolvedConfig.tuning_errors`, so an edit made mid-tick to a key read once at
the gate cannot escalate an item; the next tick refuses it at startup.

A mutex-refused invocation runs no tick; it resolves the configuration once,
best effort, to pace its retry and uses the shipped cadence if that fails. A
marker written before stall limits were recorded is judged by the shipped
limits it was dispatched under.

`probed_route` and `probed_fix_route` come from separate repository-local
engine/model pairs. Setup checks both effective writer routes, including
effort, against the two-stage record before it saves the pairs.
`pipeline.resolve_config` rejects a model from the repository or shared
defaults when the stage's measurement pairs it with a different engine.
The tick logs `startup_route_unprobed` for other route changes or a missing
Codex stage measurement.
The permission compatibility check runs before either writer can dispatch.
See the [route metadata contract](../../skills/tick/README.md#deadlines-stall-limits-routing-and-cadence)
for validation and older configurations.

`pipeline.resolve_config` reads two files through `_read_toml`. The separate
[provider lookup](#2-model-and-reasoning-effort) supplies no policy.

1. the install's `skills/tick/config.toml` — the read-only shipped floor,
   which rejects operator `[operator]`, `[repos.*]`, and `[scan]` tables
2. `~/.claude/pr-pipeline/config.toml` — `$CLAUDE_CONFIG_DIR` relocates it,
   `$PR_PIPELINE_CONFIG` names it outright

Neither path is cwd-dependent, which is the property that matters at runtime: an
engine's working directory is a checkout of the pull request's own head, so a
config read relative to the cwd would be a PR supplying the policy it is judged
under. A test asserts the read set and fails loudly if a third path appears.

That property is enforced, not merely intended: `_operator_config_location`
refuses a relative `$PR_PIPELINE_CONFIG` or `$CLAUDE_CONFIG_DIR` with a startup
error and reads no operator file at all. `main` chdirs to the repository root
*after* this module is imported, so a relative override would otherwise have one
process resolve its identity from one file and its policy from another.

Layers, later overriding earlier: floor → `[defaults]` → `[repos."owner/name"]`
→ environment (`PIPELINE_TRUSTED_AUTHOR`) → CLI overrides. Model and effort
skip empty strings. Other keys use presence, so `verify_tools = []` for one repository beats a non-empty default —
lists replace wholesale rather than merging, because an operator who cannot
*narrow* a grant per target cannot use a permission list properly.

The login for issue pickup, reviewer admission, and issue cadence is the one
each tick resolves and validates. Successful startup binds
`TRUSTED_REVIEW_AUTHOR` for dispatch and the tick's cadence observation, and
also passes the login explicitly to `dispatch_reviewers`. The next tick adopts
a later config edit. No issue author gate rereads config during a tick.

The admission cap follows the same rule. `max_in_flight` must be an integer of
at least 1; a boolean, float, string, zero, or negative value is a startup error
naming the key, never a fallback to the shipped default of 3. After every startup
gate passes, `_run_single_tick_locked` reads `ResolvedConfig.max_in_flight` once
and passes it to `_run_tick_body`, which hands it to all three dispatchers'
`can_dispatch_now` calls and to the cadence `at_capacity` input. Under `--loop`
the loop consumes the cadence decision returned by `_run_single_tick_locked`;
it does not observe state or resolve the cap again after the tick. Startup and
crash outcomes contain no cadence and terminate the loop. Recoverable tick
failures return their emitted warm retry decision.

`trusted_issue_candidate` requires an exact operator login and refuses missing
or mistyped authors. Global dispatch and cadence read only that author's
issues through the [paginated issue queue](#issue-dispatch). Targeted reads
include `author` and apply the same predicate. Dispatch skips other authors
and unreadable authors. Only unreadable authors keep cadence warm. Neither
case grants custody or changes an issue label. A separate bounded number-only
query reports excluded issues in the dispatch log without affecting cadence.

`[operator] login` sits outside that layering deliberately: it is an identity,
not a per-target setting, and a per-repository override would mean reviewing PRs
as somebody else on one repo. Beneath it is the packaged file's deprecated
`[target] trusted_author`, read only so an install configured before the move to
the operator's home survives the change.

Malformation splits two ways:

- **Has a safe direction** (`allow_touching`) — resolves to the conservative
  reading and appends to `ResolvedConfig.warnings`. The tick logs
  `startup_config_warning` and runs.
- **Has none** (`base_ref`, `permission_mode`, `engine_settings`,
  `max_in_flight`, `[operator] login`, `approved_reviewers`, `verify_tools`, `checklist_paths`, `[scan] repos`, the
  engine routes, and every integer tuning key) — appends to
  `ResolvedConfig.errors`. The tick logs `startup_config_invalid` and exits 3,
  naming the key. So does a container declared as something other than a table:
  `[[defaults]]` read as absent would replace every setting under it with the
  shipped floor, and `[[scan]]` read as absent would turn a declared scope into
  an unrestricted one.

`checklist_paths` sits in the second group for the opposite reason to the rest.
These are paths to *block*, so `()` is the permissive reading, not the
conservative one; on malformation the resolver keeps every usable string any
layer declared (`_every_usable_entry`) so that a bad per-repository override
cannot erase a valid `[defaults]` list, and still errors so the tick stops.

`ResolvedConfig.repo_configured` reports whether the target matched a
`[repos."owner/name"]` table, empty or not, case-insensitively. After the
configuration and login checks, a tick whose target has no such table logs
`startup_repo_unconfigured` and exits `UNCONFIGURED_TARGET_EXIT_CODE` (6)
before the label check. Under `--loop` the reason says the repository was
skipped, and the loop returns without observing cadence. Neither path reads
input.

The setup skill (`skills/setup/lib/setup_flow.py`) is the only writer of the
operator file. It merges one repository's section into the parsed document and
serialises the result. It validates the result by resolving a staged copy
through `resolve_config` with `$PR_PIPELINE_CONFIG` pointed at it, so it
cannot leave a file the tick refuses. Only then does it replace the file.

A malformed `verify_tools` is therefore not an empty one. Read as empty it would
compose with the dispatch-anyway rule into an engine that verifies nothing and a
PR promoted to `ai:ready-for-human` regardless — a hole neither rule has alone.
"Malformed" covers the entries as well as the container: a value that cannot be
a `Bash(...)` permission body is reported here rather than filtered at dispatch,
because filtering turns one typo into a silently narrower grant and an
all-invalid list into exactly the empty state this paragraph exists to prevent.
`[scan] repos` splits the same way: absent or `[]` is unrestricted because both
are things the operator wrote, while a malformed value resolves to the empty
*restrictive* set, so even a caller that ignores errors cannot read a typo as
"every repository is eligible".

The config resolver never raises. `tick.py` resolves at import to seed
`TRUSTED_REVIEW_AUTHOR`, and an exception there would turn a
config typo into a traceback from whichever CLI helper imported the module first.
The startup gate is the single enforcement point.

For issue dispatch, a non-blank resolved `base_ref` wins. A blank value queries
`gh repo view github.com/<canonical-target> --json defaultBranchRef`; neither
the checkout's current branch nor a cached remote HEAD supplies the default.
Failed or unusable discovery takes the existing setup-escalation path with an
error naming the target, before any fetch, worktree creation, or engine launch.
Dispatch fetches the selected branch from the resolved remote and pins its name
and SHA in `dispatch.json`. PR creation uses the pinned name even if the
operator's config or the repository's default changes while the engine runs.
Reconciliation still rejects invalid markers before harvest. As a further guard,
if the base becomes missing or blank between reconciliation and PR creation, the
harvest helper enters its existing bounded failure path instead of guessing.
This guard does not impede handoff to an already-created PR. Review and fixer
dispatch continue to use the actual PR base, including stacked PRs.

---

## 8. Label vocabulary and setup

`pipeline.WORKFLOW_LABELS` derives from the `LABEL_*` constants. It has three
groups. `HOLD_LABELS` are the holds. `PLANNING_LABELS` are `ai:goal`,
`ai:proposed`, and `ai:planned`. `STAGE_LABELS` are all the others, and
`ENTITY_STAGE_LABELS` splits them by item type: an issue carries only
`ai:available` and `ai:implementing`, and every other stage label is a PR
label. The installed
`skills/tick/lib/labels.py provision` command resolves the canonical local Git
target, reads all repository label pages with an explicit GitHub host, and
creates only missing vocabulary labels. Existing metadata is preserved; no
delete, rename, or force-update operation exists. A failed create is accepted
only when a fresh read proves that another setup has already created the label.
The final read reports all unknown `ai:` labels and their no-dispatch consequence.
The interactive setup flow is outside this primitive; the operator runs it in
each repository being added (see the tick README for interpreter resolution).

`_run_single_tick_locked` calls `labels.verify` after target, configuration,
identity, and binary validation and before `_run_tick_body`. This precedes
HARVEST as well as DISPATCH, since both can transition labels. Missing labels
or unreadable vocabulary emit `startup_labels_invalid`, failed tick state, and
exit 3; no workflow transition occurs. The error names missing labels and the
installed provisioning command. Each loop tick repeats the check; unknown
labels are tolerated. This is a startup check, not a lock against an operator
deleting a label during a tick. So a repository provisioned before a release
that adds a label, such as the planning labels, refuses every tick until the
operator runs `labels.py provision` again.

`pipeline.resolve_pickup_eligibility` is the one pickup rule. Dispatch
(`tick._resolve_dispatchable_pickup_label`) and every cadence probe
(`tick._any_dispatchable_item`, `tick._observe_target_state`, and
`tick._observe_only_state`) call it. It refuses, in this order: a hold label,
an in-flight label, a planning label, and a stage label that the item's type
cannot carry (`ENTITY_STAGE_LABELS`). Then it requires exactly one pickup
label for the entity. The first refusal names the `reason` and the
`blocking` labels that the dispatch `skip` log records. The rule ignores
labels outside the vocabulary. Harvest does not use this rule:
`tick._converge_pipeline_labels` sets the target label on marker-owned work
and removes every other `ai:` label, planning labels included. Publication
can stop earlier if the fixer no longer owns the PR. See
[planning labels and custody](../guides/pr-guidelines.md#planning-labels).

`pipeline.resolve_pickup_label_actor` is the label-actor policy of planning
design D18. It is pure: given an item's label events (GraphQL `timelineItems`
nodes), the current pickup label, and the operator login, it allows the label
only when the newest `LabeledEvent` for that label has a `User` actor whose
login equals the operator login. Another login, a bot, the `ghost` account of
a deleted user, an actor that is not a user, a missing actor, a missing event,
and an unreadable list or event each refuse. The policy skips a node only when
its `__typename` is a GraphQL type name other than `LabeledEvent`. A node with
a missing or malformed `__typename`, and a `LabeledEvent` with an empty label
name or an unsupported `createdAt`, refuse the whole decision, because such a
node can be a newer add by someone else. `pipeline._parse_event_time` accepts
only GitHub's form: `YYYY-MM-DDTHH:MM:SS`, up to six fraction digits, and `Z`
or a `+HH:MM` or `-HH:MM` offset with an hour up to 23 and a minute up to 59.
It does not use `datetime.fromisoformat`, which accepts other ISO 8601 forms
and reads `+00:99` as `+01:39`. Seven or more fraction digits refuse, because a
`datetime` keeps only microseconds and truncation can make a newer add tie
with an older one. Supported times compare as instants. The verdict carries
the actor for the refusal log. It sets `unreadable` when it refuses because an
event could not be read; only the other refusals prove that an item is not work.

`tick._pr_pickup` applies both rules to one PR. Reviewer and fixer admission,
the final check before launch, and every cadence probe call it, so they agree on
which PR is work. It makes one paginated GraphQL read (`tick._read_pr_pickup`)
of the PR's state, labels, and `LABELED_EVENT` timeline items. The read proves
completeness from `filteredCount`, which counts the label events after the
cursor. GitHub's `totalCount` ignores the event-type filter. If `gh` cannot
start, `_read_pr_pickup` converts the OS error to `ValueError`. Incomplete,
changed or malformed responses and an `unreadable` actor verdict also raise
`ValueError`. Dispatch refuses the PR and cadence stays warm.

`tick._hold_release_refusal` runs the same read and actor policy before
releasing an answered hold. An `unreadable` verdict always blocks release.
When `ai:changes-requested` is absent, the edit will create a new label event,
so the operator need never have added that label before. See the tick README's
[label actor gate](../../skills/tick/README.md#admission-gate-who-added-the-pr-label).

`tick._pr_launch_allowed` is the final check. In a reviewer launch it runs after
the lease marker is written and directly before the spawn. In a fixer launch it
runs before every durable write: the approved-input receipt, then the
publication record and the lease marker follow it, and then the spawn. This
order matters because a stage has one publication record per PR. A refused fixer
that had already pinned its own record would replace the record of the previous
fix, which `publication.matches_fixer_handoff` needs for a later re-review.

`status.sh` reads all open items from the paginated REST issues endpoint, which
includes PRs, and uses `labels.py vocabulary` to obtain the installed known set.
Its parked rows contain items with at least one unknown `ai:` label and no
known workflow label. Its planning rows, from `labels.py planning`, list each
item that carries a planning label with all of its `ai:` labels; the
pipeline-state rows then omit the planning labels. The raw label sections remain
usable without Python, and then keep the planning labels; classification or
GitHub read failures render as unavailable, never as no parked or planning
items. Status remains read-only.

### Issue dispatch

`dispatch_implementers` and `_queue_page_has_dispatchable` use
`_available_issues`. It requests all pages of open `ai:available` issues
with GraphQL `createdBy` set to the operator login, newest first. It collects
the queue before dispatch can change the page boundaries. A failed page,
duplicate number or inconsistent total invalidates the scan. Dispatch skips
the queue and an incomplete cadence scan cannot prove quiescence.

`_issue_pickup` owns the issue decision for dispatch, full-queue cadence,
`_observe_target_state` and `_observe_only_state`. Its live GraphQL read
(`_read_issue_pickup`) combines issue identity, state, author, labels,
sub-issue count and open closing PRs with the blockers and label events.
The latter two connections advance independently. A completed connection
must stay unchanged while the other finishes. The label-actor rule above uses
the complete event list. The [operator guide](../../skills/tick/README.md#admission-gate-issue-authors)
describes the exclusions.

`pipeline.dependency_verdict` applies the
[dependency table](../designs/2026/11/planning-and-dependencies.md#52-dependency-check).
After the final page it compares distinct repository and issue-number pairs
with both `blockedBy.totalCount` and `issueDependenciesSummary.totalBlockedBy`.
The summary can reveal a hidden blocker even when every visible node is
closed. An unknown verdict or unreadable pickup evidence raises `ValueError`
at the decision boundary. Dispatch logs a refusal and cadence stays warm.

Before writing the `launching` lease, `_dispatch_one_implementer` records the
dispatch in `.claude/worktrees/.tick-state/publication/implement-N.json`.
The controller holds the tick lock across these steps.

1. The record starts at `checking`. Neither writer can start yet. The controller
   repeats the live pickup check after it writes the lease.
2. On acceptance, the controller verifies both files and atomically replaces
   `checking` with `pending` before calling `_launch_write_engine`. If that write
   fails, no writer starts. Only a successful launch and relabel add an
   in-flight reference.
3. On refusal, `_remove_unstarted_issue` checks the lease and removes the
   worktree. A cleanup error logs `launch_cleanup_failed`. The external record
   survives even if the filesystem stops accepting writes during the check.
   The next dispatch for that issue replaces it.

Before normal reconciliation, `_recover_unstarted_issue` retries removal for
a valid implementer lease that exactly matches the `checking` record, including
the dispatch ID. This also covers an interrupted final read. An I/O error
reading the record defers recovery. A missing, malformed, mismatched or
`pending` record cannot prove the engine never started. Normal custody rules
then apply, including escalation for an ambiguous lease at `ai:available`.
Neither the pickup verdict nor cleanup changes a label or charges an attempt.

`_recover_unstarted_issue` and `_nearest_actionable_engine_deadline` share
`_unstarted_issue_lease`. A surviving lease still occupies a slot. The deadline
scan excludes its deadline only when the same lease in `issue-N` passes that
check. If the record is unreadable or the lease changes during the scan, the
scan keeps the observed deadline and continues checking other engines.

### Goal closure

`tick._run_tick_body` calls `_close_completed_goals` at the start of full-queue
DISPATCH, before engine selection. It has no role in admission or cadence.
The [operator guide](../../skills/tick/README.md#goal-closure) describes the
decision and scope.

1. `_goal_queue` reads open issues by the configured login in GraphQL pages of
   100. It checks the total and unique issue numbers before any write can
   move the page boundaries. Each issue includes up to 100 labels and 100
   sub-issues. `_closed_goal_children` checks the author, state, holds and
   both connections. The unique repository-qualified sub-issues must match
   both `totalCount` and `subIssuesSummary.total`. A partial list cannot
   establish completion. Only `state` determines whether a child is closed.
2. `_close_goal` builds a sorted list of repository-qualified references.
   It reads all comment pages through `discussion_context.pages`.
   `_goal_receipt` looks for the first line `<!-- pr-pipeline:goal-close -->`
   on a comment by the authenticated account. With no such comment, the tick
   posts the list with `gh issue comment`. Multiple matches, a missing list
   or text outside the generated format stop the attempt.
3. On retry the tick compares the marked body with the current list. If the
   list differs, it rereads the original comment by node ID and checks that
   its author and body still match the history. It uses `updateIssueComment`
   to correct that ID and verifies the returned ID, author and body.
4. Before each write the tick rereads the Goal and checks its identity,
   eligibility, child set and expected comment count. The read before
   `gh issue close --reason completed` also verifies the authenticated list
   in the newest comment for a fresh post or at the original ID for a retry.
   No write changes a label.

A failed check or write logs `goal_close_failed`. The next full tick reads
the open Goal again and can reuse a post or edit that landed before the
process stopped. This requires the same GitHub account and a visible marker.
A change between the last read and a write can still race that write.

## Offline loop test boundary

The [loop smoke tests](../../skills/tick/lib/test_smoke_loop.py) start the
production controller in a separate Git repository. The tick resolves the main
checkout before it reads markers, so a temporary subdirectory of an existing
checkout would share that checkout's state. The fixture supplies its own home,
operator configuration and local refs. Executables first on `PATH` intercept
GitHub requests, remote fetches, engine calls and notifications. Git still
creates real worktrees. Only the fixture records label edits and comments.
The [guard](../../skills/tick/lib/smoke/guard.py) checks issue and PR list
and view arguments. The GitHub shim returns only the requested fields, so
an omitted field cannot supply evidence for a stop decision. The guard also
checks the GraphQL query, flags and target for history, discussion, issue
queues and label pickup. In `example/loop`, the guard expects PR 7 for PR
history and pickup. For issue pickup it expects issue 7 unless the fixture
selects a specific issue in `target-items.json`. This lets a loop follow issue 8
to PR 9 while an unrelated engine holds PR 7. The issue pickup response
contains only open closing PRs and only their requested fields.
The two issue queues expose different fields. The available
queue returns number, title and author. The Goal scan also needs labels and
child membership. Each PR history response contains only the requested
`comments` or `reviews` connection. A wrong target fails the test even if
the controller handles the failed read and continues.

The guarded writer fixtures check the command before they emit any engine
events. The guard checks the required options, optional model and paired
arguments independently of the command builders. Claude gets the fixture's
tool grants and, when loaded, the installed plugin and its stage skills. Only
the Claude fixer gets the report schema. Settings can be an inline JSON
object or a file in the fixture. The Codex writer uses its approval preset,
a final stdin argument and an optional effort setting. An extra sandbox
option, duplicate flag or unknown argument fails the call.

The tick owns the mutex, watcher, process groups, cadence and harvest.
Only the timer fallback case wraps the finished-engine scan in the child
process. The wrapper raises an exception after the first tick when the test
creates a flag file. The child uses the controller's argument parser and
`main` function. All other cases invoke the normal entry point.
The [reviewer shim](../../skills/tick/lib/smoke/reviewer.py) writes to the
temporary output path. [`engine_wrapper.run_engine`][engine_wrapper] validates
the report and publishes the result and dispatch-bound completion atomically
in sequence. Writer fixtures emit stream events and require process death for
harvest. See the [run command and diagnostics](../../skills/tick/DEBUG.md#offline-loop-smoke-tests).

[Issue #19](https://github.com/kwuBuild/pr-pipeline/issues/19) tracks release
validation separately. Its L2 cycle uses stub engines against a scratch GitHub
repository. The offline tests establish controller behavior only. Plugin
installation, live GitHub behavior, operating system isolation and real engine
permissions or skill reads require separate evidence, including L3 real-engine
runs.

## Source references

Cite the owning file and searchable symbol, not a source line number. These
links deliberately survive unrelated insertions; verify the symbol when its
behavior changes. The documentation contract test checks Python symbol targets.

[tick]: ../../skills/tick/lib/tick.py
[pipeline]: ../../skills/tick/lib/pipeline.py
[engine_wrapper]: ../../skills/tick/engine_wrapper.py
[skill-trust]: ../../skills/tick/DEBUG.md#why-dangerouslydisablesandbox-true
[design-reviewer-ctx]: ../architecture/engine-execution.md#reviewer-codex
[design-sandbox-scope]: ../architecture/security.md#reviewer-isolation
[reviewer-prompt]: ../../skills/tick/lib/prompts/reviewer.txt
