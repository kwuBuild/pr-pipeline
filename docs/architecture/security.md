# Security and trust boundaries

The operator controls configuration. The target supplies the change under
review and its project conventions. The [controller](control-plane.md)
decides whether it can admit the work. Each [worker route](engine-execution.md)
has its own permissions and exposure to target content.

## What belongs to the target repo, and what belongs to the pipeline

The pipeline drives a repository it does not own. Anything that varies per
target is the target's to state; the tick's job is to carry it, not to encode
it.

**The target repo owns its own standards.** Test, lint and typecheck commands,
commit conventions, PR body format, and review checklists all live in the
target's `CLAUDE.md`/`AGENTS.md` and the docs those route to. Engine prompts say
*run the repository's verification commands and follow its workflow* — they do
not name `pytest`, `ruff`, `npm`, or any other stack. A pipeline that hard-coded
one repo's toolchain would be installable in exactly one repo.

The operator declares verification commands as `verify_tools`, per target where
they differ. Those entries are pre-approved tool grants, not instructions: the
prompt still defers to the repo's guides for what to run and in what order.
Under `dontAsk`, calls needing approval beyond the grants are denied; under the
default `auto`, they reach the classifier. Approval is not guaranteed. The
shipped floor is empty. Empty grants still dispatch, with a dispatch-log warning
and an explicit waiver immediately before the authoritative success sentinel
(including no-change fixer completion). The controller puts a visible warning
at the start of the PR body before implementation handoff, including when it
rediscovers an existing PR, and preserves it through later fixer revisions.
Failed warning reads or writes retain custody. Grants and waivers describe
permissions, never proof that repository checks ran.

**The pipeline owns the control plane.** The label vocabulary
(`docs/guides/pr-guidelines.md`), the state machine, custody, and the cadence
are pipeline concerns and are identical for every target.

**Models are operator configuration.** Writers run the selected Claude or
Codex adapter. The Claude route can use another provider through
`ANTHROPIC_BASE_URL` in the dispatch env. The reviewer's model is pinned
explicitly in the dispatch argv, because `--ignore-user-config` discards the
operator's `config.toml` defaults.

## Configuration ownership

**The operator owns configuration outside both the install and the target
repository.** An install-relative file disappears when a plugin upgrade moves
to a new cache directory. A target-owned file lets the PR supply the policy it
is judged under. These are separate reasons for the same placement decision.

Placement is **not process isolation**: an allowed verification command can run
PR-authored scripts with the operator's filesystem access and overwrite external
configuration. Containing that belongs to engine isolation. Configuration layers
must never be read from a target repository or engine worktree.

**One resolver owns interpretation.** Callers use `ResolvedConfig` rather than
inventing their own parsing rules. A list override must be able to narrow a
grant, and an explicitly empty grant must remain distinct from malformed input.
A setting with no safe fallback must refuse startup rather than silently change
the operator's intent. The remaining per-tick snapshot work is tracked with the
[current resolver contract](../reference/pr-pipeline-internals.md#7-operator-configuration-resolution).

**Target identity is shared by controller and dashboard.** Resolving one
repository and matching remote prevents reads, mutations and publication
from disagreeing about their target. Worktree-context validation checks the
actual Git destination before launch/fetch; it does not freeze Git settings for
an already running engine.

The [internals configuration section](../reference/pr-pipeline-internals.md#7-operator-configuration-resolution)
owns file selection, precedence, validation, and target-resolution mechanics.
The [operator configuration guide](../../skills/tick/README.md#configuration) owns
copyable examples and corrective actions. The
[distribution design](../designs/2026/09/plugin-distribution.md#3-configuration-location-layers-and-schema)
defines the intended configuration model.

## Git access

The writer allowlist grants local Git operations. The controller alone receives
the [publication contract](control-plane.md#publication-before-review).
The branch name, PR author and a matching commit SHA cannot grant rewrite
authority. Only confirmed creation or [explicit adoption](../../skills/tick/README.md#rewrite-authority-and-recovery)
establishes local ownership. The controller checks it before launching a
fixer and again before pushing. It revalidates the remote in its own Git
context and uses the original head as the lease.

Claude engines default to `auto`, resolved through the packaged floor, operator
`[defaults]`, per-repository settings, and finally the CLI. `dontAsk` remains an
explicit fallback for routes that fail setup's probe. Under `dontAsk`, calls
that would prompt are denied. Under `auto`, calls outside the pre-approved
list can reach the classifier, including `gh`, force-push, remote-branch deletion,
and arbitrary refspec pushes. The allowlist is not a ceiling in that mode;
operator-owned deny rules must forbid operations that must never run. Prompts
assign GitHub metadata writes to the controller, but are not enforcement.

A classifier denial can still fail verification and the run. Tick does not probe
or silently change the selected mode; setup's route probe measures route
behavior, and setup records the operator's chosen fallback per repository. CLI acceptance alone is not evidence of
provider capability. See [engine permission modes](../../skills/tick/README.md#engine-permission-modes),
including why Codex's `--approve-for-me` is not applied to the read-only reviewer.

**Permission mode for headless Claude:** implementers and fixers request `auto`
by default and inherit the operator’s [credentials and settings](../../skills/tick/README.md#background-writer-environment).
Tick does not provision a scoped GitHub token or an OS sandbox for them. The explicit
allowlist pre-approves narrow commands but does not cap classifier approvals.
Use operator-owned deny rules for forbidden actions and scoped credentials to
bound remote access. Worktree isolation keeps edits separate; it does not prevent
an engine with ambient credentials from acting elsewhere. `dontAsk` remains
available when an exact pre-approval workflow is required. Neither mode proves
that a provider/model route supports unattended completion; setup's probe owns
that evidence.

## Reviewer isolation

The reviewer starts with `-s read-only`. With
[operator opt-in](../../skills/tick/README.md#automatic-approval-for-review-commands),
the launcher adds `approval_policy="on-request"` and
`approvals_reviewer="auto_review"`. Approved actions can run outside that
sandbox, including commands that could write files or contact a network.
The policy covers all eligible requests in the session. The guidance to
retry only required local checks after startup failure is a prompt rule.
The controller retains the same candidate gates and environment allowlist.

**Reviewer isolation (trust boundary).** `-s read-only` sandboxes the *filesystem*
only — not the network and not out-of-process tools — and it still permits *reads*, so
the reviewer (running over candidate-controlled code, a prompt-injection surface that
could be induced to read a secret and place it in a finding the tick then posts) is
locked down with an **allowlist, not a blocklist**:

- `env -i` drops the entire inherited environment, then re-adds only `PATH`, a scrub
  `HOME`, `TMPDIR`, `GIT_TERMINAL_PROMPT=0`, and `CODEX_HOME`. A blocklist
  (`env -u GH_TOKEN …`) leaves every unlisted secret (e.g. `DEEPSEEK_API_KEY*`)
  reachable; the allowlist does not. `GH_CONFIG_DIR` is omitted: the reviewer runs
  `codex exec` which authenticates via `CODEX_HOME/auth.json`, not `gh`.
- `CODEX_HOME` points at a fresh tick-owned dir containing **only a symlink to
  `~/.codex/auth.json`** — preserving login while loading none of the operator's
  steerable config (`config.toml`, plugins, rules, hooks, skills — MCP/plugins run as
  out-of-sandbox processes). An *empty* `CODEX_HOME` would leave codex unauthenticated,
  so auth must be carried in explicitly. Verified end-to-end against the tested CLI.
- The isolated `HOME/.agents/skills` contains only deliberately exposed installed
  review guidance from `native_skills.REVIEW_SKILLS`. Selection remains optional
  and scope-dependent; this imports no operator plugins, config, tools, or hooks.
- `HOME` points to a scrub directory. This changes home-relative lookups
  without preventing reads by absolute path. Authentication uses the explicit
  `CODEX_HOME` symlink, which is not under `HOME`.

Scrub state lives at a tick-owned path **outside** the candidate worktree
(`WT_ROOT/pr-{N}-scrub`, not `wt_dir/.scrub`). This removes the vector where a committed
symlink at `.scrub` could theoretically redirect `HOME`/`CODEX_HOME`/`TMPDIR`. The
trusted-author/trusted-repo eligibility gate below remains as the primary control that
prevents untrusted candidates from reaching dispatch. See the [reviewer sandbox posture](../../skills/tick/DEBUG.md#reviewer-sandbox-posture)
for the residual risk of exposing readable content through a posted review.

**Reviewer eligibility boundary (shipped slice).** The credential remains readable to
the Codex process and its tools, so the review slice is not safe for arbitrary candidate
content. Before worktree creation or credential exposure, dispatch reads the PR author,
head repository, and cross-repository flag from GitHub and checks them against the
operator-owned repository contract: the login the operator declared as
`[operator] login` (in their own config), the repository resolved from local Git
remotes, and
`isCrossRepository=false`. Only a proven match may proceed. Anything missing,
malformed, or outside that allowlist routes to `ai:needs-human-decision`; it
never launches Codex. This is an enforced trust boundary, not a prose
assumption — and it is configuration rather than a constant because the
pipeline drives a repository it does not own, so a shipped default would be a
trust decision made on the adopter's behalf. Full untrusted-review isolation
requires additional controls. See [reviewer hardening](https://github.com/kwuBuild/pr-pipeline/issues/36).

### Isolated review check

An operator can let the reviewer of one trusted repository request
[one isolated check](../../skills/tick/README.md#isolated-review-check). The
check runs project code, so its boundary is separate from the Codex sandbox.
Codex starts the runner as its only MCP server and approves one tool. Command
approval and `-s read-only` stay unchanged.

The controller owns these parts. A PR or a reviewer cannot change them:

- **Policy.** The image digest, commands, limits and `watch` patterns come from
  the operator's config. Dispatch writes them outside the PR worktree. The
  reviewer selects a command ID. Its text never becomes an argument.
- **Runner.** Python starts in isolated mode from the installed plugin. It
  imports nothing from the submitted checkout.
- **Container.** The runner creates each container with no network, host mount,
  capability, runtime socket or host environment. The image filesystem is
  read-only and the user is unprivileged. It inspects the created container
  against this policy before project code starts.
- **Source.** Each run receives a new copy of the pinned revision from Git
  objects. No scratch change returns to the checkout. The runner compares the
  checked-out commit and tracked files before and after the check.
- **Evidence.** The exit status comes from the container runtime, and only from
  a run that started and finished. The dispatch marker pins the digest of the
  policy, repository and revisions. Harvest derives the result again from that
  job, the request and the exit statuses. Only these derived facts reach the
  published line. Lost or contradictory evidence is invalid. It is never treated
  as a check that was not used.

One review has one request. The runner removes its containers after success,
failure, timeout or cancellation. Harvest and dispatch repeat that cleanup if
the runner was killed. A failed isolation, cleanup or evidence test stops the
pilot in that checkout on every review exit. If the review has a report, the PR
also needs a human decision. The controller keeps the evidence until the stop is
written and no container remains.

Residual risks:

- A container shares the host kernel. This is not a boundary for hostile code.
  The trusted-author and trusted-repository gate still applies.
- The operator's account needs access to the Docker daemon. The runner uses it.
  Project code does not receive it.
- A PR can print misleading text or weaken its own tests. Output is bounded,
  stripped of control characters and marked as untrusted. The reviewer receives
  the list of changed test files and the number that did not fit.
- An exit status cannot prove why a command failed. The operator's `ready`
  command must load what the tests need. The controller also recognizes some
  messages about missing packages, but project code controls that text.
- The reviewer reads the output excerpt and can quote it in a public report.
  The guidance forbids this. The container has no host secret to print.
- `sha256:` pins the image. The operator remains responsible for its content,
  including any credential built into it.

## Review policy

**Issue-author admission.** Only issues authored by the configured operator can
dispatch. `trusted_issue_candidate` fails closed on missing or mistyped authors
before an issue body is read. Dispatch and cadence filter all queue pages by
author on GitHub and apply the same trust check to scoped issues. The
[issue admission gate](../../skills/tick/README.md#admission-gate-issue-authors)
also requires the operator's own label event. Dispatch checks both conditions
again before launch. The operator identity stays fixed through the tick and
its cadence observation. An unreadable author keeps cadence warm.

**PR label actor.** A reviewer or fixer starts only from a pickup label that the
operator's login added, so triage access or a bot's write token cannot spend the
operator's engine budget. See the
[label actor gate](../../skills/tick/README.md#admission-gate-who-added-the-pr-label).

**Candidate-controlled review policy (trust boundary).** Because the reviewer runs
inside the PR's checked-out tree, auto-loads that tree's `AGENTS.md`, and reads its
`CLAUDE.md` and review checklists at its own discretion, a PR that *edits* any of those
files would steer the very reviewer that decides whether it is promoted — untrusted
input controlling its own validator. An operator who requires unchanged review
policy enables the gate with `allow_touching = false`. Dispatch then checks the diff
(`git diff --name-only <base_sha>...<head_sha>`) for any reviewer-governing file
(`CLAUDE.md` or `AGENTS.md` at any level, plus any path the operator listed under
`checklist_paths`) and routes such a PR to `ai:needs-human-decision`
instead of launching a reviewer. `CLAUDE.md`/`AGENTS.md` are universal and matched
by basename; a target's own checklists are its to name, which is why they are
configuration rather than a shipped path list. The match set is intentionally
narrow — an unrelated file elsewhere under `.claude/` does not steer the reviewer
and is still auto-reviewed.

The pipeline's own gate files (`config.toml`, `lib/pipeline.py`, `lib/tick.py`)
are review policy on the same reasoning and are matched by path *suffix*, per
segment, so the rule holds at every install depth rather than only the one the
skills were incubated at.

So are the instructions the install supplies to a dispatched engine — every
bound skill doc and every prompt template. Those are read from the install, so
a PR cannot govern its own fixer with them; what the gate adds is that a PR
rewriting them for every future run is not auto-reviewed under the rules it is
changing. Their entries are *derived* from the constants the runtime reads
(`pipeline.BOUND_SKILLS`, `pipeline.PROMPTS_DIR`) rather than restated as a
path list, so a binding added by a future stage cannot land outside the gate by
omission — which is the failure the hand-maintained alternative invites.

This gate is operator-configurable: `allow_touching = true` under `[defaults]` or
`[repos."owner/name"]` in the operator's own config lets policy-editing PRs flow to
auto-review anyway (the operator accepts that the review runs under instructions the
PR itself supplies). The packaged floor ships `true` together with operator-only
issue pickup and reviewer admission. Absent operator settings inherit that
floor; a missing floor or mistyped value falls back to `false`, and malformed
operator TOML refuses startup. Widening issue authors must restore the shipped
`false` default in the same change. See the skill README's "Admission gate:
reviewer policy files" section.

Note that the operator's config is not in any repository, so no PR can edit it.
The packaged `config.toml` is, and it is still part of the policy path set for
exactly that reason: it carries the gate's shipped default.

## Unattended operation

A dedicated repository separates pipeline code from the target. It does
not restrict a worker's credentials. An unattended operator must consider
what an engine could change with the credentials it inherits, even when
only one PR is in flight. Use scoped credentials to limit that exposure.
