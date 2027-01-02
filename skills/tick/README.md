# PR Pipeline — End-to-End Usage & Monitoring Guide

Status: COMPLETE (HARVEST + DISPATCH fully implemented — 3 stages each)
Created: 2026-06-28
Updated: 2026-07-01 (dispatch phases implemented, operator guide updated)

## Quick-start checklist

**Codex.** Follow the [Codex quick start](../../README.md#install-in-codex).
Use the same host permissions for setup probes, preflight and tick. The
controller needs Git and GitHub access, writable worktrees and operator state,
and permission to inspect and stop its child processes. If the session sandbox
blocks these operations, request host approval for the command. Keep the
[Codex writer policy](#optional-codex-write-stages) in effect.

**Claude Code trust domain.** The tick invocation must use `dangerouslyDisableSandbox: true`.
The Bash tool's command-pattern allowlist and the OS-level sandbox (macOS
`sandbox-exec`) are separate concerns — subprocesses bypass the allowlist
(spawned from Python, not the Bash tool) but inherit the OS-level sandbox.
Under the default sandbox: `ps` is denied so process identity is permanently
unverifiable (Invariant 4 blocks all reaping); cross-boundary kill signals
are denied so timeout enforcement cannot terminate anything; and dispatched
engines inherit the sandbox, losing network access to non-allowlisted LLM
endpoints and `~/.codex` writes, so they stall silently after the label flip.
Scope: the tick process and its children, not the entire session.

The orchestrator is a single Python process (`lib/tick.py`); the skill's
`SKILL.md` is a lean operator SOP. See the [control plane](../../docs/architecture/control-plane.md) for scheduling and custody decisions.

**Installing in Claude Code.** The repository is its own plugin marketplace, so there is no
separate registry to add:

```
/plugin marketplace add kwuBuild/pr-pipeline
/plugin install pr-pipeline
```

The manifest publishes the skills under `skills/<name>/SKILL.md` as
`/pr-pipeline:<name>` commands. `claude plugin details pr-pipeline` lists the
installed set. Run `/pr-pipeline:setup` once after installing, and again for
each new target repository; then use `/pr-pipeline:tick` to operate the
pipeline and `/pr-pipeline:status` to inspect it.

Setup confirms the operator login and, for each repository, resolves the
default branch, provisions the label vocabulary, proposes verification grants
for the operator to confirm, and runs the [route probe](#setup-route-probe). It
then writes the repository's section of the operator config, offers
[deny rules](#engine-permission-modes), and installs the launcher below. It is
the only writer of the operator config and never writes into a target
repository.

For implementation and revision work, use `definition-of-done` and
`review-response-hygiene`. Developers implementing or reviewing changes to
pr-pipeline itself should use
[automation-control-plane-review](../automation-control-plane-review/SKILL.md),
[durability-boundary-review](../durability-boundary-review/SKILL.md), and
[loop-cadence-contract-review](../loop-cadence-contract-review/SKILL.md) when their
boundaries apply. The isolated reviewer also receives these installed skills as
optional native guidance. Its prompt requires selection by scope; the catalog
does not make these reviews mandatory for other repositories or change engine
permissions. See [native stage bindings](#prompt-bound-skills-skill_unresolved).

**Where the pipeline lives.** Pipeline *code* is resolved from the install, not
from the repository being operated on. Pipeline *state* (`.claude/worktrees/`)
stays relative to the target repo, which is why every command below runs with
the target repo as the working directory.

**Standalone shell commands.** Install the launcher once at
`~/.claude/pr-pipeline/bin/pr-pipeline`. `/pr-pipeline:setup` runs
`skills/tick/install-launcher.sh` for you. From a development checkout, run:

```bash
bash skills/tick/install-launcher.sh
```

For a plugin install, have the plugin session run `install-launcher.sh` from
its resolved `skills/tick/` directory. This copies the launcher outside the
version cache; it does not write pipeline configuration or target repositories.
Run the commands below from the target checkout after that installation step.
Adding `~/.claude/pr-pipeline/bin` to PATH is optional.

**Codex terminal use.** Export `PR_PIPELINE_HOME` in the terminal using
the absolute plugin root printed by the setup skill. It is the path before
`/skills/setup/SKILL.md` in the installed skill location. Use this override
for all launcher commands below, including the milestone watch. Refresh the
path in a new session after upgrades. The launcher and operator config keep
their existing locations under `~/.claude/pr-pipeline` even on Codex-only hosts.

**Claude Code terminal use.** Without that override the launcher queries
`claude plugin list --json` on every invocation and requires
one enabled `pr-pipeline@pr-pipeline` record with an existing absolute install
path. Missing, disabled, malformed, or ambiguous installs fail with setup
guidance. Install `claude` and `jq` on PATH. After a plugin upgrade the next
invocation resolves the new path; an already running tick keeps its loaded code.

When an upgrade adds a subcommand, such as `enqueue` or `adopt`, rerun
`skills/tick/install-launcher.sh` from the current install to refresh the copied
launcher's command list. This is the Launcher step of setup; it does not require
rerunning engine probes or rewriting configuration.

`CLAUDE_PLUGIN_ROOT` is substituted only in plugin skill content, not in this
file or a separate terminal. Claude plugin users need no install-root export.
Development from a checkout remains supported through an explicit absolute
override, which bypasses plugin discovery:

```bash
export PR_PIPELINE_HOME=/absolute/path/to/pr-pipeline
```

An empty or relative override is an error. Unset it to return to the plugin
install. Paths with spaces are supported; quote the value when exporting it.
The launcher forwards arguments, cwd, signals, and exit status to the existing
entry points. `tick` accepts all tick subcommands and flags.
[`enqueue`](#add-work-to-a-running-list) extends a native list loop. `status`, `events`,
`preflight`, `labels` and [`adopt`](#rewrite-authority-and-recovery) select
their respective scripts. Use
`~/.claude/pr-pipeline/bin/pr-pipeline --help` for the command list.

**Where your settings live.** `~/.claude/pr-pipeline/config.toml`, outside both
the install and every target repository — see [Configuration](#configuration).
Do not edit the install's `skills/tick/config.toml`: it is the
shipped floor, and a plugin upgrade installs the next version at a different
path, silently discarding anything written there.

**Provision each target repository before its first tick.** Run this from the
target checkout, both at first-time installation and when adding a repository:

```bash
~/.claude/pr-pipeline/bin/pr-pipeline labels provision
```

This setup primitive resolves the same canonical Git target as the tick and
creates only missing `LABEL_*` labels from `pipeline.py`. Re-running it preserves
existing labels, colors, and descriptions. It reports every unknown `ai:` label
and explains that items carrying only unknown workflow labels are not selected
by any dispatch query. It never deletes, renames, or updates a label.
`/pr-pipeline:setup` performs the same provisioning, by repository name, for
each repository it adds.

Every tick checks the complete vocabulary before HARVEST or DISPATCH. Missing
labels, a failed read, or a malformed response exits 3 with
`startup_labels_invalid`; missing-label errors name each label and print the
provisioning command. A loop rechecks on every tick and stops on this startup
failure. Unknown labels do not block a tick. The status dashboard's **PARKED
ITEMS** section keeps items with only unknown `ai:` labels visible across all
pages of open issues and PRs.

Setup provisions `ai:goal`, `ai:proposed`, and `ai:planned` for the
operator to use before dispatch. The status dashboard lists items with
these labels under **PLANNING ITEMS**. Dispatch and cadence both use
`pipeline.resolve_pickup_eligibility` to skip items with a planning label
or a stage label for the wrong type of item. A dispatch `skip` records
the reason and `blocking_labels`. To stop work that already has a marker,
use `ai:needs-human-decision`. See [planning labels and custody](../../docs/guides/pr-guidelines.md#planning-labels).

### Reviewer access

Run preflight on each host before the first review and after changes to the
Codex CLI, sandbox policy or approval setting. Use the same PATH for setup,
preflight and tick. If PATH contains relative or empty entries, start all
three from the same directory. Each checks that the selected Codex can run.
Stop on failure and follow the [startup diagnostics](DEBUG.md#startup-failure-diagnostics).
The tick does not run preflight for you.

The `model_resolved` event records the selected mode in `details.workspace`.

| Selection, in order | Mode | What the reviewer can do |
|---|---|---|
| Explicit [automatic approval](#automatic-approval-for-review-commands) | `automatic-approval` | Start read-only and request approval to run commands outside the sandbox. |
| Linux or macOS with Codex CLI 0.180.0 or later | `disposable` | Edit and run local tests in a separate project. Commands have no network access or escalation. |
| Other supported installations | `read-only` | Inspect the submitted worktree using the existing read-only sandbox. |

In disposable mode the controller copies the pinned Git history and checks
out the submitted head. The copy has no remote. The reviewer can edit inputs,
write tests and instrument code. It reads the supplied discussion and installed
skills separately. Only the structured review goes to harvest. The controller
discards the experiment with the review scratch directory. It retries
cleanup of read-only directories. If removal still fails, stderr identifies
the retained directory. Check it before reusing the checkout. Allow local
disk space for the history, the experiment and one comparison checkout.
If preparation fails, the controller requests a human decision.

Inside that project, `review-compare PROGRAM [ARG ...]` runs the same command
on fresh copies of the pinned base and head in sequence. The copies sit
outside the edited project so test runners cannot inherit its configuration
from a parent directory. Each command starts with its working directory and
`PWD` set to the current copy. Use relative paths for the code under test.
The helper leaves explicit paths and project-specific settings unchanged.
It prints each commit and exit status. After writing a probe in the editable project,
run `review-compare sh -c 'python3 - < "$REVIEW_PROJECT/probe.py"'`.
For a mutation test, first check the expected outcome on the original code.
Temporarily change a condition in the editable project and rerun the test.
If the test still passes, the change may preserve behavior or reveal a gap
in the test. A surviving mutation alone does not justify a verdict.
Check expected behavior against a requirement, a producer or a valid example.
Confirm a failure on the unchanged submission and put a repeatable example
in the finding. The fixer cannot read the experiment. A missing dependency
or a failure caused by the experiment alone cannot establish a defect.

On macOS, disposable mode needs Apple's command line tools or Xcode.
Commands use the Git that `xcrun --find git` reports, with new, empty user
configuration for each launch. A command can still select its own through `HOME`
or `XDG_CONFIG_HOME`. A Homebrew Git is not exposed to them.

On Linux, and on macOS in disposable mode, `pr-pipeline preflight
--sandbox-only` tests local commands without a login or model call. In other
macOS modes it fails without running a check. Disposable mode checks project
writes, Git comparison, access to skills and protection of supplied inputs.
The other Linux modes test read-only access to context and a staged Git diff,
including a denied write.
The full preflight also checks the structured report. In disposable mode
it uses the target configuration and requires a successful command with
fresh values, a file in the project and the same values in the report.
See [reviewer sandbox diagnostics](DEBUG.md#reviewer-sandbox-posture) on failure.

#### Automatic approval for review commands

For a trusted target, an operator can allow Codex to review requests for
commands outside the sandbox. Run both commands from the target checkout.
If it has multiple remotes, set `PIPELINE_REPO=owner/name` for both commands
so that exactly one GitHub remote matches. Replace 42 with the intended PR
number.

```bash
PR_PIPELINE_REVIEW_AUTO_APPROVAL=1 pr-pipeline preflight
PR_PIPELINE_REVIEW_AUTO_APPROVAL=1 pr-pipeline tick --loop pr:42
```

Only the exact value `1` enables this policy. It applies to every reviewer
and re-review in the invocation. Keep it scoped to the intended command.
Dispatch records `review_auto_approval` in the tick log. Writer settings,
Git pushes and GitHub label ownership stay unchanged.

**Approved commands can run outside read-only restrictions** with the OS
account's permissions. Codex decides which requests to approve. The prompt
asks for local inspection and verification only. That instruction and the
scrubbed environment cannot enforce a filesystem or network boundary for
approved commands. Assess the code, discussion and host before opting in.

On Linux, only the known Bubblewrap loopback denial can proceed after a
failed native check. A writable workspace or other probe failure stops
preflight.

The opt-in check resolves the same Git target as tick and loads its pipeline
configuration. If either step fails, preflight prints the diagnostic and
stops before calling the model. Otherwise, it makes one call in a disposable
repository using the configured reviewer model and effort.
It requires two fresh values in successful command output and a valid ready
report. A pass proves those reads worked. It cannot certify isolation or
guarantee approval for later commands. On Linux, the separate `--sandbox-only`
check always tests native access without login. If review evidence remains
unavailable, the reviewer must request a human decision.

### Run the pipeline

```bash
# 1. One-time: verify the Codex binary and schema (required before first reviewer dispatch)
~/.claude/pr-pipeline/bin/pr-pipeline preflight

# 2. Open the dashboard in a separate pane
# Primary (Linux / watch installed):
watch -n 5 '~/.claude/pr-pipeline/bin/pr-pipeline status'
# Fallback (macOS / no watch):
while true; do clear; ~/.claude/pr-pipeline/bin/pr-pipeline status; sleep 5; done

# 3. Run one tick (full HARVEST + DISPATCH loop)
~/.claude/pr-pipeline/bin/pr-pipeline tick

# 4. Run a targeted tick (single PR or issue)
~/.claude/pr-pipeline/bin/pr-pipeline tick pr:468
~/.claude/pr-pipeline/bin/pr-pipeline tick '#439'

# 4b. Launch only listed work, in list order (harvest stays global)
~/.claude/pr-pipeline/bin/pr-pipeline tick --only '#439,pr:468'

# 5. Verify the dispatch landed (use find to avoid bare-glob errors in zsh)
find .claude/worktrees -maxdepth 2 -name dispatch.json -path '*/issue-*' \
  -exec jq '{engine, stage, pid}' {} \;

# 6. Loop in-process (autonomous polling with mutex + quiescence stop)
~/.claude/pr-pipeline/bin/pr-pipeline tick --loop
```

## Document split

Three files, each with a clear job:

- **`SKILL.md`** — Injected operator SOP (≲80 lines). Run procedure, outcome
  check, exit codes, stop conditions, `/loop` prompt.
- **`README.md`** (this file) — Usage guide: invocation modes, observability
  surfaces, worked examples, design principles.
- **`DEBUG.md`** — Debugging and recovery reference: operational invariants,
  sandbox rationale, startup diagnostics, reviewer posture, constants, and
  debugging pointers. Read it when a tick fails or the SOP says "read DEBUG.md."

Update each affected surface when its commands or stop conditions change;
link to the detailed owner instead of copying its mechanics. The
[internals reference](../../docs/reference/pr-pipeline-internals.md) owns current
runtime behavior, [architecture](../../docs/architecture/overview.md) owns rationale, and
the [distribution design](../../docs/designs/2026/09/plugin-distribution.md) owns
the intended distribution model.

### Stage and engine state

The current implementation runs the full HARVEST + DISPATCH loop. Reviews run via
Codex (`engine_wrapper.py`); implementers and fixers run via Claude (`claude -p`).
All three stages support targeted mode (`pr:N` / `'#N'`). The orchestrator also
supports in-process `--loop` mode with a tick mutex, self-paced cadence,
edge-triggered wake nudges, quiescence stop, and terminal-label notifications.

## Configuration

Operator configuration lives in **`~/.claude/pr-pipeline/config.toml`** —
`$CLAUDE_CONFIG_DIR/pr-pipeline/config.toml` when that variable is set, and
`$PR_PIPELINE_CONFIG` names the file outright (that override exists for tests
and one-off runs).

Keep operator values in this file, not in the packaged defaults or target repo.
See [configuration ownership](../../docs/architecture/security.md#configuration-ownership)
for the upgrade and trust rationale.

```toml
[operator]
login = "your-github-login"   # whose issues are picked up and PRs reviewed

[defaults]                    # operator-wide; every key is overridable per repo
allow_touching  = true        # auto-review PRs that edit reviewer-governing files
approved_reviewers = []       # additional authors for discussion and fixer input
checklist_paths = []          # the target's own review checklists, repo-relative
verify_tools    = ["<your test command> *"]  # engine Bash grants, replaced wholesale
base_ref        = ""          # "" = discover the target's GitHub default branch
permission_mode = "auto"      # Claude implementer/fixer --permission-mode
engine_settings = ""          # Claude implementer/fixer --settings; "" = omit
max_in_flight   = 3           # admission cap: engines running at once per target
implementer_timeout_seconds = 3600  # see "Deadlines, stall limits, routing and cadence"

[scan]
repos = []                    # empty or absent = unrestricted

[repos."owner/notes-app"]     # overrides any [defaults] key, for one target
max_in_flight = 5
base_ref     = "master"
verify_tools = ["<that repo's test command> *"]
impl_engine  = "claude"       # editable routing defaults, initially set by setup
impl_model   = ""             # continue to defaults
impl_effort  = "high"
fix_effort   = "medium"
probed_impl_engine = "claude" # setup evidence: refresh through setup
probed_model       = ""
```

The verification commands are whatever the target repository's own
`CLAUDE.md`/`AGENTS.md` prescribe — the pipeline never names a toolchain, it only
grants permission to run the one the operator declares. A trailing ` *` allows
arguments; without it only the bare command is permitted.

Per-repository keys override `[defaults]`; lists replace wholesale, so
`verify_tools = []` grants no verification commands. Explicit CLI overrides win.
The [resolver contract](../../docs/reference/pr-pipeline-internals.md#7-operator-configuration-resolution)
owns the complete precedence and validation rules.

### Read-only configuration export

Run from the target checkout or one of its linked worktrees:

```bash
~/.claude/pr-pipeline/bin/pr-pipeline tick config --json
# From an explicit installation or development checkout:
bash /absolute/path/to/pr-pipeline/skills/tick/tick.sh config --json
```

Both commands reach `tick.py config --json`. The command resolves the target
from local Git remotes and calls the existing configuration resolver. It emits
only operator login, all three routes with setting sources and cooldown domains, and the
documented limits. It takes no tick lock, writes no state or import caches,
and starts no tick, loop or engine. Invalid configuration exits 3 with a
structured error that identifies settings without rejected values or raw
diagnostics. The [configuration export schema](../status/CONFIG.md) owns the
fields, exit statuses, and consumer rules.

The result describes **this standalone invocation**: the packaged floor,
operator defaults, repository overrides and supported process environment,
with no CLI route overrides. An existing loop can retain different model and
effort selections or a different `PIPELINE_TRUSTED_AUTHOR`. Read its `role_settings`
tick log entry for the choices it applied and `launch` for a worker it started.
Consumers must not use this export alone to assert that loop's operator identity, author eligibility, or per-item
cooldown domain. Those claims need a separately scoped tick-owned snapshot tied
to the loop invocation. This command does not add that snapshot or remove the
Phase 1 limitations in #120.

### Configuration validation

`approved_reviewers` lists GitHub logins, beside `[operator] login`, whose eligible
discussion both roles receive. Only PR conversation comments and certain
submitted reviews can direct a fix. See
[Comment trust and incomplete history](#comment-trust-and-incomplete-history).

Bad configuration exits 3 and names the offending key. The exception is
`allow_touching`: an unusable value keeps the conservative gate, warns, and lets
the tick run. An explicitly empty grant is valid; a malformed grant is an error.
Fix the named value rather than treating the error as an empty/default setting.

Fresh installs ship `verify_tools = []`. Implementer and fixer dispatch still
proceed, log `verification_unconfigured`, and pin that state in `dispatch.json`.
Their successful completion must include `VERIFICATION_UNCONFIGURED_WAIVER`
on the line immediately before the final success sentinel, including no-change
fixer completion. Missing waivers escalate. This waives only the missing operator
grants: failed or denied required checks still block completion, and an absent
check is never evidence of a pass.

Harvest puts a visible "Verification unconfigured" warning first in the PR body,
including generated fallback bodies and rediscovered PRs. The handoff rechecks
live head/body/holds and retains progressed PR labels. Fixer replacements preserve
that history, even if grants are configured later; an empty-grant fixer with no
replacement still adds the warning through the guarded body-write path. Failed
reads or writes retain custody for retry. Configured grants do not prove that
any check ran.

A blank `base_ref` is not malformed; it is the documented "resolve the target's
default branch". Issue dispatch reads it from the canonical target on GitHub and
pins the selected branch for PR creation; failed discovery stops dispatch with an
error naming the repository, and an explicit override skips discovery. A blank
`permission_mode` is invalid. A blank `engine_settings` omits `--settings`; a
value that is not a JSON object, or an absolute path to a readable file holding
one, is invalid.
`$PR_PIPELINE_CONFIG` and `$CLAUDE_CONFIG_DIR` must
name absolute locations.

`max_in_flight` is the admission cap: the most engines (implementer, reviewer,
and fixer combined) that a tick keeps running at once for one target checkout.
The shipped default is 3. Set it in `[defaults]`, or in `[repos."owner/name"]`
for one target, to match your plan limits, machine, and queue size. The cap
counts this checkout's own dispatch markers, so it is not shared across
repositories or machines. The value must be an integer of at least 1. Zero, a
negative number, a float, a string, or a boolean stops the tick at startup with
an error that names the key; the tick never substitutes a different cap. Each
tick reads the cap once, at startup. Every dispatch stage admits against that
value, and the tick's cadence (and, under `--loop`, the observation after the
tick) judges capacity against the same value. A config edit takes effect at the
next tick.

The operator login is reloaded for each tick; a blank login stops the loop.
Issue pickup and reviewer admission both compare against this identity. It
stays fixed through dispatch and the following cadence observation, even if
the config changes during a tick.

The target repository and remote come from the main checkout's Git configuration,
anchored by the common Git directory even when invoked from a linked worktree.
With one GitHub remote, no repository setting is needed. With multiple remotes, set
`PIPELINE_REPO=owner/name`; exactly one remote must match. Missing or ambiguous
matches, unsafe remote names, and differing fetch/push destinations stop startup
before GitHub access. `[target] repo` is ignored with a migration warning.

`[scan] repos = []` permits any resolved target; a non-empty list restricts the
tick, including `PIPELINE_REPO` overrides. Repository identity comparisons are
case-insensitive, including per-repository config and reviewer admission.
Duplicate `[repos.*]` sections differing only in case are configuration errors.

The same selected target drives controller and dashboard operations. An engine
worktree whose effective fetch/push destination differs is refused before
launch, leaving the item queued. A reviewer-harvest mismatch retains the marker
and result: correct the Git configuration and retry. The
[internals target-resolution contract](../../docs/reference/pr-pipeline-internals.md#7-operator-configuration-resolution)
describes the shared resolver, explicit GitHub host, and worktree-context checks.
Git configuration must remain stable while a dispatched engine is running.
Supported URLs are GitHub.com HTTPS, SSH
(`git@github.com:owner/name` or `ssh://git@github.com[:22]/owner/name`), and Git
protocol URLs, with an optional `.git` suffix. Remote names use letters, digits,
dot, underscore, or hyphen, start with a letter or digit, and cannot contain
`..` or end in `.` or `.lock`.

A startup failure exits 3 in both single-tick and `--loop` mode; loop cadence
does not issue GitHub requests after a rejected target or configuration. A tick
that crashes (`tick_crash`, exit 4) also ends `--loop` before the next wait, so
a persistent exception reaches the operator instead of retrying in the
background.

### Git access at startup

Every tick invocation uses HTTPS with `gh auth git-credential` by default,
including existing installations with SSH remotes. Run `pr-pipeline tick`
or `pr-pipeline tick --loop` as usual. The tick leaves your saved remotes,
Git configuration and active GitHub account unchanged.

To use SSH, set `git_transport = "ssh"` once in `[defaults]` or in the
repository's existing section of the [operator configuration](#configuration).
For example, to use SSH for one repository only, set the following value
in `~/.claude/pr-pipeline/config.toml`.

```toml
[repos."owner/name"]
git_transport = "ssh"
```

The repository setting overrides `[defaults]`. The only accepted values are
`"https"` and `"ssh"`. Both modes still need the GitHub CLI for API operations.
SSH uses `ssh -o BatchMode=yes`. Make the key available without a prompt
through your SSH agent or `~/.ssh/config`. To avoid overriding your choice of
key, SSH mode stops if `GIT_SSH_COMMAND`, `GIT_SSH` or `core.sshCommand` is set.

1. Before harvest or dispatch the controller validates the fetch and push
   destinations and runs `git ls-remote --exit-code <remote> HEAD` with
   terminal prompts disabled. Git can also list refs such as `refs/tags/HEAD`.
   The check requires exactly one record named `HEAD`. A loop repeats this
   check when the selected repository, remote name or transport changes.
2. If the check fails, times out after 30 seconds or returns an invalid HEAD,
   startup stops with exit 3 before label changes or engine launches. Check
   the remote URLs and HEAD, then check `gh auth status --hostname github.com`
   for HTTPS or the SSH key for SSH. Restart after correcting the problem.
   The tick never retries with another transport or releases an existing hold.
3. The controller uses the checked transport for fetches, remote branch
   checks and pushes. The implementer and fixer commit locally. The controller
   uses the original branch and lease when it publishes their work. It adds
   no Git transport settings to any engine.

A successful check proves read access at that time. Public repositories can
allow anonymous reads. A later push can still fail because of permissions,
branch rules or unavailable credentials. Setup tests pushes only against a
disposable local server. The target repository needs a commit and a valid HEAD.

The controller disables terminal and askpass prompts for these Git commands.
Make the selected login or SSH key available to the process that runs the tick.

If startup reports a rewrite conflict, compare `git remote get-url <remote>`
and `git remote get-url --push <remote>` with the saved URL. For example, an
`insteadOf` rule that converts `git@github.com:` to `ssh://git@github.com/`
can prevent the HTTPS rule from taking effect. Git applies only one rewrite.
Resolve conflicting `insteadOf` or `pushInsteadOf` rules before restarting.

Use Git with `GIT_CONFIG_COUNT` support. The controller appends temporary
settings after existing entries for each remote command.
See [Git transport details](../../docs/reference/pr-pipeline-internals.md#7-operator-configuration-resolution).

### Deadlines, stall limits, routing and cadence

These keys tune paid engine lifetimes, review effort, engine routes, and loop
activity. Each one can be set in `[defaults]` and overridden in
`[repos."owner/name"]`, like every other per-target key. The packaged
[`config.toml`](config.toml) ships today's values and documents each key.
The model and effort fallbacks in the table apply only after all layers
have been checked for a usable setting.

| Key | Unit | Default | Accepted values | Read by |
|---|---|---|---|---|
| `implementer_timeout_seconds` | seconds | 3600 | integer ≥ 60, greater than `engine_stall_seconds` | implementer dispatch, recorded as the marker `deadline` |
| `fixer_timeout_seconds` | seconds | 3600 | integer ≥ 60, greater than `engine_stall_seconds` | fixer dispatch, recorded as the marker `deadline` |
| `review_timeout_seconds` | seconds | 3600 | integer ≥ 60, greater than `engine_stall_seconds` | reviewer dispatch, recorded as the marker `deadline` |
| `engine_stall_seconds` | seconds | 1800 | integer > 600 and less than all three engine deadlines | all three stage dispatchers, recorded in the marker for stall detection |
| `engine_stall_startup_grace_seconds` | seconds | 300 | integer ≥ 0 | all three stage dispatchers, recorded in the marker |
| `max_iterations` | review/fix rounds | 5 | integer ≥ 1 | [shared budget](#comment-trust-and-incomplete-history) for change requests and fixer admission |
| `impl_engine` | — | `"claude"` | `"claude"`, `"claude-ds"`, or `"codex"` | implementer launch |
| `impl_model` | — | `""` | blank, or a model id not starting with `-` | implementer `--model` (`ANTHROPIC_MODEL` for claude-ds) |
| `fix_engine` | — | `""` | blank (the implementer's engine), `"claude"`, `"claude-ds"`, or `"codex"` | fixer launch |
| `fix_model` | — | `""` | blank, or a model id | fixer `--model`; blank inherits `impl_model` only while the fixer runs on the implementer's engine |
| `impl_effort` | — | `""` | blank, `"low"`, `"medium"`, `"high"`, `"xhigh"`, or `"max"` (`max` is Claude only) | engine-native effort (`CLAUDE_CODE_EFFORT_LEVEL` or Codex `model_reasoning_effort`); blank sets nothing on claude (the inherited environment and settings apply) and means `max` on claude-ds |
| `fix_effort` | — | `""` | blank, or a level allowed for `impl_effort` on the fixer engine | engine-native effort; blank inherits `impl_effort` within the Claude family or within Codex |
| `review_model` | — | `""` | blank (codex config, then `gpt-5.5`), or a model id | reviewer `--model` |
| `review_effort` | — | `""` | blank (codex config, then `high`), or a bare token | reviewer `model_reasoning_effort` |
| `first_review` | — | `"standard"` | `"standard"` or `"ultra_with_subagents"` | [First AI review](#first-ai-review) per PR |
| `loop_short_poll_seconds` | seconds | 270 | integer ≥ 60, not 300 | wake while work is queued, at capacity, or state is unknown |
| `loop_max_poll_seconds` | seconds | 270 | integer ≥ 60, not 300 | longest wait while an engine is in flight |
| `loop_heartbeat_seconds` | seconds | 1800 | integer ≥ 60, not 300 | wake while quiescent |
| `loop_quiescent_stop_after` | heartbeats | 3 | integer ≥ 1 | quiescent stop in both loop paths |
| `transient_cooldown_seconds` | seconds | 3600 | integer ≥ 60 | provider cooldown after a transient result that names no reset time |
| `transient_cooldown_reset_buffer_seconds` | seconds | 300 | integer ≥ 0 | margin added to a reset time the provider names |

For each model and effort independently, use the first applicable value from
the CLI, `[repos."owner/name"]`, `[defaults]` and the packaged floor. Missing,
empty and whitespace-only settings continue to the next layer. An engine
switch skips models from layers that used a different provider. A fixer
without its own setting then inherits a compatible implementer setting.
Models require the same engine. Effort can cross between Claude and
Claude with DeepSeek, or stay within Codex. Provider defaults come last.

**Migrating an explicit blank.** If `fix_effort = ""` previously cancelled a
`[defaults]` value of `"low"`, the fixer now uses `low`. To keep following the
implementer, move that default into just the repository sections that need
it. To select a specific level, set it in the repository. Apply the same
rule to all six model and effort keys. Other blanks, including `fix_engine`,
`engine_settings` and `base_ref`, keep their meanings. Existing targets need
no profile or rewrite. Check `tick config --json` before restarting.

The route flags are `--impl-engine`, `--impl-model`, `--fix-engine`,
`--fix-model`, `--impl-effort`, `--fix-effort`, `--review-model` and
`--review-effort`. The resolver validates flags like configuration values.

`model` and `effort` remain compatibility aliases for `impl_model` and
`impl_effort`. Each layer normalizes aliases before precedence is applied:
for example, a repository's legacy `model` overrides a canonical `impl_model`
in `[defaults]`. Within one table, both names must contain equal strings after
whitespace trimming; conflicting aliases stop startup even if a higher layer
would override them. The CLI accepts `--model` and `--effort` with the same
rule: mixed spellings must agree. Repeating one spelling keeps its last value.
These rules apply to both tick and setup probe flags.

Integer keys accept integers only. A boolean, float, or string, a value below
the minimum, a wake of exactly 300 seconds (the prompt-cache TTL cliff, which
the cadence never waits for), or a stall threshold outside its bounds stops the
tick at startup with exit 3, naming the key. So does a route value that is not
a supported engine or a usable model id. Nothing falls back silently.

The optional harness `/loop` prompt schedules each one-shot tick through
`ScheduleWakeup`, which clamps a wake to 60–3600 seconds. Under that prompt a
`loop_heartbeat_seconds` above 3600 wakes after 3600 seconds, so the quiescent
stop comes sooner than the configured interval implies. `--loop` has no clamp.

**Invocation lifetime.** At startup the tick selects all six values and
records the [setting sources](../status/CONFIG.md#success) in the tick log
under `role_settings`. A native `--loop` retains those normal settings.
The tick evaluates the [first AI review policy](#first-ai-review) for
each PR. A new one-shot tick, including each harness `/loop` iteration,
selects again. Restart the native loop to adopt changed model or effort preferences.
The controller validates configuration on every tick. Invalid settings or
a changed target or effective writer engine stop the loop before HARVEST
with exit 3. Trust, holds, permission checks, provider cooldowns, deadlines
and cadence remain live. Dispatch records each worker's deadline and stall
limits in `dispatch.json`. Reconciliation, the stall watcher and the status
dashboard use those limits for the lifetime of that worker.

Each `launch` entry gives the values the controller supplied and their
`model_source` and `effort_source`. A `provider_default` is unobserved and
can change between launches. To reproduce a choice, configure it explicitly.
A launch entry cannot confirm which model a provider ultimately used.

**Setup and probe evidence.** Setup previews all three roles and probes only
the two writers. The probe record keeps explicit `route_overrides`, writer
`requested_routes` before inheritance, and the effective writer `routes`.
`write-config` saves the implementer engine and explicit choices in the
selected repository. Omitted models and efforts keep their existing layer.
The selected section uses canonical keys. Before reporting success, even on
a dry run or an unchanged file, setup compares the merged engine, model and
effort for each writer with its measurement. If a blank in an older two-stage
record now exposes a different default, rerun the probe. Single-stage records
cover only the implementer engine and model. Setup also checks that saving
such a record would keep a stored fixer model on its original engine.

In the same atomic write, setup saves `probed_impl_engine` / `probed_model`
and `probed_fix_engine` / `probed_fix_model`. An empty recorded model means
the controller left it to the provider.
Each pair belongs to the repository section. Both keys in a recorded pair must
be valid together. A partial or malformed pair stops startup with exit 3.
Rerun setup to refresh the measurements. Setup's probe does not refuse on that
pair, because a passing probe and `write-config` replace it; an invalid route
or a Codex policy conflict still stops the probe before it measures anything.

If a writer still selects its last probed model from the repository or
`[defaults]` but its engine has changed, setup refuses to probe and the
tick exits 3 before dispatch. For example, changing only `[defaults].fix_engine`
leaves the shared `fix_model` in use when the repository omits it or leaves
it blank. Update the shared model or supply a compatible `--impl-model` or
`--fix-model` when you probe again.

Setup also requires a replacement when saving an engine flag would assign an existing
repository model to a different engine. A tick-only engine flag can skip a
model from an incompatible lower layer without changing the saved settings.

For other engine or model changes, the tick logs
`startup_route_unprobed` and names the affected writer. A Codex writer with
no recorded probe also triggers this advisory, including a fixer selected
after an older setup. Rerun setup to measure the selected routes. Incompatible
permission settings stop startup before dispatch.

### Unconfigured targets

A target is configured when the operator config has a `[repos."owner/name"]`
section for it, even an empty one. `[defaults]` alone does not count: it says
what the operator wants everywhere, not that anyone proposed this repository's
verification grants or probed its engine route. Only `/pr-pipeline:setup`
writes that section.

After the configuration and login checks, and before the label check, a tick
whose target has no section stops. It writes `startup_repo_unconfigured` to
the tick log and exits 6 before HARVEST or DISPATCH, naming the missing
section and `/pr-pipeline:setup`. The tick never reads input:

- **A single tick** hands the prompt to the operator's session. The
  `/pr-pipeline:tick` skill asks the operator whether to run setup, then reruns
  the tick.
- **`--loop`** has nobody to answer, so it logs the repository as skipped and
  returns 6 without observing cadence. Run setup, then restart the loop.

A missing `[operator] login` still exits 3; its message also names setup.

Use separate clones for different target repositories. Existing markers and
receipts share a common-directory state space and do not record repository
identity; switching `PIPELINE_REPO` to another repository while reusing that
state is not supported. Target resolution does not migrate existing state;
[repository binding is tracked separately](https://github.com/kwuBuild/pr-pipeline/issues/41).

## Invocation

The orchestrator is a single Python process: `tick.sh` resolves a Python >= 3.11
interpreter and runs `lib/tick.py` under it. The `/pr-pipeline:tick` skill loads
a lean SOP that tells the operator when to run `preflight.sh`, how to invoke the
tick, and where to inspect outcomes.

### Basic

```bash
~/.claude/pr-pipeline/bin/pr-pipeline tick
```

Runs one full tick. HARVEST processes reviews, implementations and fixes.
DISPATCH first [closes completed Goals](#goal-closure), then dispatches
reviewers, implementers and fixers. The controller's GitHub writes include
branch publication, PR creation and body edits, comment posts, corrections
to Goal lists, label transitions and closing completed Goal issues. Exit code is 0 on
success, 1 when reconciliation failed and dispatch was skipped, and 2 when a
DISPATCH gate held some or all dispatch: the authoritative in-flight label read
failed, or an installed doc a stage requires is unreadable (see
[prompt-bound skills](#prompt-bound-skills-skill_unresolved)).

### Goal closure

In the full queue, with or without `--loop`, an open issue by the configured
operator is a Goal if it carries `ai:goal` or has sub-issues. When it has at
least one sub-issue and all are closed, the tick posts one comment listing
them and closes the Goal as completed. Every close reason counts, including
`NOT_PLANNED` and `DUPLICATE`. The tick leaves the labels in place.

An empty Goal, a Goal with `ai:needs-human-decision`, or any open sub-issue
keeps the Goal open. This includes work only the operator can do. To keep
a Goal open while planning more work, leave a placeholder sub-issue open.

If the close fails after the comment lands, the next full tick finds the
[marked list](../../docs/reference/pr-pipeline-internals.md#goal-closure)
under the same GitHub account. It reuses a matching list or corrects a stale
list in the same comment. It checks the Goal before each write and verifies
the list immediately before closing.

An incomplete read, an unconfirmed edit or multiple marked lists leave the
Goal open. If someone replaced the list with a note, the tick preserves the
note and leaves the Goal open. Look for `goal_closed` or `goal_close_failed`
in the tick log. Goal closure never keeps a quiet loop running. A positional
target and `--only` skip the entire step, even for an explicitly listed Goal.

### Targeted (single issue/PR)

```bash
~/.claude/pr-pipeline/bin/pr-pipeline tick pr:468   # PR #468 only
~/.claude/pr-pipeline/bin/pr-pipeline tick '#439'   # issue #439 only
```

`pr:N` stays direct PR scope for reviewer and fixer work; it does not switch to
same-number issue scope. For `#N`, implementation stays scoped to issue `N`, while
zero or one open closing PR scopes the reviewer and fixer. With no open closing PR,
only the issue implementation scope is active. An ambiguous or malformed
closing-PR response, or GitHub read failure, stops before scratch/worktree or GitHub workflow mutation; the audit log, tick lock, and target quiet counter are excepted. Invalid target syntax has the same workflow-mutation boundary and exits `1`.
Only one positional target is accepted: a second one (for example
`tick --loop '#101' pr:66`) exits `1` before any work instead of silently
replacing the first. Use [`--only`](#dispatch-list---only) for several items.

HARVEST, stale-label reconciliation, and DISPATCH use those resolved stage scopes.
Safety gates (`reconcile_failed`, `max_in_flight` admission cap) still apply
globally, and targeting never changes labels or scratch for unrelated work.

### Target completion and cadence

Before counting a ready PR as settled, the tick checks
[mergeability](#merge-conflicts). For positional targets and `--only`, the
final observation reads the labels, PR number, head and target branch together.
For an open ready PR, the tick then checks the exact target ref on the same
Git remote it fetched. GitHub can retain an earlier commit in the PR's
`baseRefOid` field after the branch advances. The observed head, branch
and live tip must match a clean pair checked in this tick. A newly resolved
closing PR, a changed pair or an unconfirmed tip waits for the next tick.
An incomplete check or conflict escalation also prevents a quiet heartbeat
in the full queue.

Both a one-shot targeted tick and `--loop` check the target after harvest and
dispatch. When every active stage scope is closed, merged, or carries exactly
one terminal label (`ai:ready-for-human`, `ai:needs-human-decision`, or
`ai:max-iterations`), the cadence line reports `next_wake=0 stop=true`. Its reason
names the requested target, each resolved item, and its label or closed state.
The tick returns its exit status and the same cadence decision it emits.
`--loop` consumes that decision without another target or queue read, so a later
read failure cannot override an advertised stop. It reports the terminal target
reason through stderr, the `loop_target_stop` log event, and a best-effort
operator notification. This stop does not wait for quiet heartbeats or
unrelated engines. It releases no engine
custody; unrelated work still needs its own ticks.

An issue target follows the same closing PR that dispatch resolves. When an open
issue has no `ai:` label and has one open closing PR, implementation has handed
off to that PR. The PR determines completion. If the issue still has a workflow
label, both the issue and the PR must be terminal or closed. A parked or
in-flight issue therefore cannot be hidden by a terminal PR. Handoff requires
the selected PR to remain open in the completion observation. If it closed or
merged after scope resolution while the issue remains open and unlabelled,
completion is unknown; the next tick resolves the scope again.

The existing human-hold priority applies: `ai:needs-human-decision` is terminal
even beside another workflow label, including a live engine's label. The reason
names all observed labels, and stopping does not release the marker.

A positional issue target with an open blocker reports `not terminal` and
keeps polling. The tick checks the blocker without launching it. A planning
label, unknown or conflicting workflow labels, or an unlabelled issue with no
closing PR also leaves the target unfinished. Quiet heartbeats do not stop it.
Unreadable scope, item, or control-plane state stays on the short poll and
cannot prove completion. No target check bypasses startup or reconciliation
failures.

The actionable-queue probe reads only resolved stage scopes, using
`pipeline.resolve_pickup_eligibility`, the [issue admission gate](#admission-gate-issue-authors)
and the [PR label actor gate](#admission-gate-who-added-the-pr-label) just as dispatch
does. A [pending fixer confirmation](#delayed-fixer-confirmation) also keeps
work queued until the target is terminal. In-flight count and
admission capacity remain global. Thus `tick-state` can report an unrelated
engine in flight while `tick-cadence` reports that the requested target stopped.

Quiet streaks live under `.claude/worktrees/.tick-state/quiescent-counters/`:
`queue.txt` for the full queue, `issue-N.txt` for `#N`, `pr-N.txt` for `pr:N`,
and `only-<key>.txt` for an [`--only` list](#dispatch-list---only).
Each tick reads, advances, or resets only its own scope, including on failures.
The target key remains the requested issue even after handoff to its closing PR.
The former shared `quiescent-counter.txt` is ignored because its prior scope
cannot be recovered; the new counters start at zero. Missing or malformed
counters, including negative values, also start at zero. Writes are atomic and
ticks use the existing mutex. Native loops use this same persisted streak;
there is no separate in-memory stop counter. The invocation's first tick
counts toward the streak; later native-loop ticks count only after a full
scheduled wait. With a fresh queue counter and the shipped threshold of three,
three quiet ticks stop the loop after two 1800-second waits. A retained streak
can stop it sooner. Nudge-triggered ticks do not advance that streak.
If a nudge first observes a quiet queue after activity, the count stays zero
and the loop waits, even when the configured stop threshold is one.

### Dispatch list (`--only`)

```bash
~/.claude/pr-pipeline/bin/pr-pipeline tick --only '#439,pr:468'
~/.claude/pr-pipeline/bin/pr-pipeline tick --loop --only='#439,pr:468,#440'
```

`--only` lets an operator drain a chosen set of items concurrently without
changing GitHub labels. It bounds which items a tick may **launch**. It does
not narrow custody work: HARVEST, stale-label reconciliation, and admission
occupancy stay global. This deliberately differs from a positional target,
whose HARVEST is scoped to the target.

Normal flow of one tick with a list:

1. HARVEST and stale-label reconciliation run for every engine this machine
   owns, listed or not. A finished unlisted engine is harvested and relabeled
   as usual; harvest removes its local dispatch marker, which frees its
   admission slot.
2. The tick expands the list once. A listed issue keeps implementation scope
   and gains its one open closing PR immediately after it, so review and fix
   can finish work the list started. The expansion uses the same strict
   zero-or-one closing-PR resolver as a positional `#N`. The tick logs the
   result as `only_scope_resolved` (`details.only` and `details.scope`).
3. DISPATCH runs in the usual stage order: reviewers, implementers, fixers.
   Each stage considers only listed items of its own kind, in list order.
   No stage lists its label queue. The implement stage reads each listed
   issue directly. The review and fix stages read each listed or expanded PR
   directly and keep it only when it is open and carries one of the stage's
   pickup labels. This also finds PRs beyond the 200-item PR queue limit.
   The [issue admission gate](#admission-gate-issue-authors) reads blockers
   without adding them to the list. If #5 depends on open #6, `--only '#5'`
   starts neither issue. An unreadable, closed, or mismatched listed item
   logs a `skip` and is read again next tick. All stages
   share the one `max_in_flight` cap, so under limited capacity the earlier
   list position wins within a stage. Strict ordering across stages is not
   provided.
4. Cadence observes the same expanded scope; it does not expand the list a
   second time. The next tick expands it again, so a closing PR opened in
   between joins the scope.

`--only` does not bypass trust, eligibility, reconciliation, or admission
gates. A listed issue by another author, a held item, an item at an
in-flight label, or an item with a planning label or a stage label that its
type cannot carry is skipped exactly as in a full-queue tick.

Input rules. Tokens are `#N` (issue) or `pr:N` (PR) with a positive number,
separated by commas; spaces around tokens are ignored. A duplicate keeps its
first position. The CLI exits `1` before the tick lock or any GitHub call for
an empty list or element, a malformed token, a repeated `--only`, or `--only`
combined with a positional target.

**Expansion read failure.** When a GitHub read for the expansion fails, or a
closing-PR response is malformed or ambiguous, the tick has already completed
HARVEST and stale reconciliation (step 1). It then starts no new engine, logs
`only_scope_unreadable` with the reason and the requested list, prints
`PARTIAL (dispatch skipped: --only scope unreadable)`, exits `2`, and reports
`state unknown` on the short poll. The next tick reads the list again. This
differs from the positional target, which fails closed before HARVEST; that
path is unchanged.

**Completion and quiet counter.** A list has two stops. Both require a quiet
tick. No listed item is dispatchable and this machine has no engine or
[pending fixer confirmation](#delayed-fixer-confirmation).

1. **Settled stop.** On a quiet tick where every listed and expanded item is
   settled, the cadence reports `next_wake=0 stop=true` at once. It does not
   wait for heartbeats, and a nudge-initiated tick can stop too. Its reason
   starts with `--only <list>:`, names each item's labels, and says
   `--only list settled`. An item is settled when one of these is true:
   - It is closed or merged.
   - It carries `ai:needs-human-decision`. This hold outranks any other label,
     the same priority as [target completion](#target-completion-and-cadence).
   - It carries exactly one label, and that label is `ai:ready-for-human` or
     `ai:max-iterations`. Either label beside an in-flight label is not
     settled. A parked item, which carries only `ai:` labels outside the
     vocabulary, is not settled.
   - It is an open listed issue with no `ai:` label whose closing PR is in the
     scope and was observed open in the same tick. That issue has handed off
     to the PR, so the PR decides completion.
2. **Exhausted stop.** Otherwise the list uses the quiescent table below with
   a quiet streak of its own. An open item with no `ai:` label and no closing
   PR is not dispatchable and not settled, so it ends through this stop.
   An issue waiting for a blocker also uses this streak. The stop reason
   names each waiting issue and says `waiting for open blocker`.

Both stops share these rules:

- The list's queue value is tri-state. It is `true` for a dispatchable listed
  or expanded item or a pending local fixer confirmation. It is `false` when
  neither applies and `unknown` when any read or payload cannot be trusted. Unknown
  stays on the short poll, resets the list's streak, and cannot prove a
  settled list.
- Occupancy stays global. While this machine owns any engine, listed or not,
  the tick is not quiet, so a loop never stops while it still owes a harvest.
  A settled list therefore keeps polling until an unlisted local engine is
  harvested.
- The streak lives in `quiescent-counters/only-<key>.txt`. The key is a hash
  of the listed *set*, so reordering the same items keeps one streak and a
  different set starts its own. It never shares a file with `queue.txt` or a
  target's `issue-N.txt`/`pr-N.txt`, and a list tick never reads or resets
  those.
- For the exhausted stop, after `loop_quiescent_stop_after` qualifying quiet
  observations, the cadence reports `stop=true` with a reason that starts with
  `--only <list>:`, names each item's labels, and says `--only list exhausted`.
- `--loop` reports either stop through stderr, the `loop_only_stop` log event,
  and an operator notification, then exits. The process exit is therefore an
  accurate "done" signal for a list run. Work outside the list may still be
  queued.

Every cadence reason in a list run starts with `--only <list>:`. The one-shot
`/loop` path can report the observed item states.

### Add work to a running list

From a second terminal in the same local repository, run the following
command while a native `tick --loop --only` is active. A linked worktree of
that checkout also works. If the launcher lacks `enqueue`, [refresh it](#quick-start-checklist).
The running controller must also have started with a version that supports it.

```bash
~/.claude/pr-pipeline/bin/pr-pipeline enqueue '#205,pr:239'
```

The command takes one quoted [dispatch list](#dispatch-list---only). The
controller appends new targets in order at a tick boundary. Repeated targets
keep their first position, including repeats within one request. For example,
if the list already includes PR 239, the command prints

```text
#205 added to the running loop
pr:239 already queued
```

An `added` reply confirms list membership. A duplicate succeeds and can
report a stage such as `#205 already implementing` or the observed closing PR.
`enqueue` never edits labels or launches workers. The same loop, settings and
workers continue. Normal approval, trust, holds, stage order and available
slots govern launch. The extended list applies through review, fixes and
completion, including when a request arrives during the final tick.

| Exit | Result |
|---|---|
| 0 | The controller confirmed each occurrence. Check `status` for current workers. |
| 1 | Invalid input or no verified local list loop. A one-shot tick, the harness `/loop`, a full queue or a positional target cannot accept additions. |
| 2 | Outcome unconfirmed. The controller may have accepted the request before the 30-second timeout, an interruption or a lost reply. Check the running loop and retry the same list safely. |

The [wake request](#edge-triggered-wake-up-in---loop-mode) shortens a sleep
subject to the normal nudge floor. If an addition would change a stopping
list, the controller reports `stop=false` and runs the extended list immediately.
Requests never carry into a later invocation. See [loop status](../status/LOOP-STATUS.md)
for the requested list and the distinction from the last tick's resolved scope.

### Looped (autonomous polling)

```bash
~/.claude/pr-pipeline/bin/pr-pipeline tick --loop
```

Runs ticks inside one Python process. `--loop` keeps the same HARVEST →
DISPATCH ordering as one-shot mode and self-paces between ticks. A targeted loop
uses the [target completion rule](#target-completion-and-cadence). A list loop
uses the [dispatch list rule](#dispatch-list---only). The full queue
exits after the configured number of quiescent heartbeats.

Cadence repeats the [issue admission gate](#admission-gate-issue-authors).
A queue of waiting issues, Goals, issues with open closing PRs or refused
labels can go quiet. An unknown read keeps the loop on the short poll. A
running engine still counts toward occupancy. If a blocker closes while the
loop is stopped, run `tick --loop` again to pick up newly ready work.

Every tick invocation, looped or one-shot, takes a non-blocking mutex at
`.claude/worktrees/.tick.lock`. If another tick is running, the new invocation
exits immediately with code `5`, writes `lock_held` to the tick log when
possible, and does no harvest or dispatch work. Native loops also publish a
[local process record](../status/LOOP-STATUS.md) while holding the mutex;
one-shot ticks do not. Status reports that identity separately from tick logs.

| State at end of tick | Next wake (shipped default) |
|---|---|
| Unknown occupancy, queue or target state | `loop_short_poll_seconds` (270s) |
| Target scopes terminal or closed | stop immediately; see [target completion](#target-completion-and-cadence) |
| [Pending fixer confirmation](#delayed-fixer-confirmation) | Cap the active wait at 30s during the first minute, then use the active poll |
| ≥1 in-flight slot, actionable deadline > 0 | `min(nearest deadline, loop_max_poll_seconds)` (270s) cache-warm poll |
| ≥1 in-flight slot, actionable deadline lapsed mid-scan | 1s — immediate retry to harvest/escalate |
| ≥1 in-flight slot, no actionable deadline | `loop_max_poll_seconds` (270s) |
| No in-flight slots, actionable work | `loop_short_poll_seconds` (270s) cache-warm poll |
| Quiescent (no supervisable engines or actionable work) | `loop_heartbeat_seconds` (1800s) heartbeat |
| Full queue quiescent for `loop_quiescent_stop_after` (3) consecutive heartbeats | stop + notify |
| `--only` list settled, no local engine or pending confirmation | stop immediately + notify (`loop_only_stop`); see [dispatch list](#dispatch-list---only) |
| `--only` list drained but not settled, no local engine or pending confirmation, for `loop_quiescent_stop_after` (3) heartbeats | stop + notify (`loop_only_stop`); see [dispatch list](#dispatch-list---only) |

The intervals are [operator configuration](#deadlines-stall-limits-routing-and-cadence).
Both loop paths — the one-shot `tick-cadence:` line and `--loop` — pace from the
configuration the tick validated at startup. An invocation turned away by the
mutex paces its retry from the configured short poll when the configuration
resolves cleanly.

Both loop paths scan `live` and `launching` markers for deadlines that still
require action. If an [implementer lease](../../docs/reference/pr-pipeline-internals.md#issue-dispatch)
matches the controller's `checking` record, no engine could have started.
The lease keeps its slot until cleanup succeeds. Its deadline cannot shorten
the poll, even after expiry. Another engine's deadline can still shorten it.
If the controller cannot prove the match, the launch deadline still applies.

The scan also excludes reused PIDs, dead engines and `hung` engines. A failed
termination leaves the slot occupied and the loop warm. Repeating the same
signal every second cannot resolve an `EPERM` or accelerate an already-delivered
`SIGKILL`. The wake watcher nudges within 5s after PID and group death.

In `--loop` mode these intervals are an **upper bound**: a wake nudge can start
the next tick sooner (see [Edge-triggered wake-up](#edge-triggered-wake-up-in---loop-mode)).
The one-shot `tick-cadence:` line and the harness `/loop` prompt that consumes it
are unchanged — that path has no external interrupt and stays purely timer-paced.
The two paths share persisted quiescent streaks within each scope, so `--loop`
marks a nudge-initiated tick as not-a-heartbeat. Each counter retains qualifying
quiet observations for whichever path reads that scope next.

Both paths derive the quiescent reason from the same helper, so a stop caused by
a human-held engine names it identically: `--loop` in its notification, the
one-shot path in the `tick-cadence:` reason the harness reports (see
[Held engines](#held-engines)).

SIGINT/SIGTERM request a clean stop: the current tick finishes, sleep is
interrupted, and the lock is released.

### Edge-triggered wake-up (in `--loop` mode)

Ticks are level-triggered: every tick re-reads labels and markers in full. That
makes an early wake safe by construction — a nudge carries no information, and a
spurious or duplicate one costs at most one extra tick. So `--loop` waits on a
wake channel with the cadence interval as its timeout, and the watcher thread
(`_wake_watcher_loop`) is the only thing that ends that wait early *into another
tick* — SIGINT/SIGTERM also end it, but to stop the loop rather than to nudge it.
Every nudge source below is one of that thread's polls; nothing outside it turns
a sleep into an early tick:

1. **Engine completion.** A watcher thread polls every 5s for evidence that a
   dispatched engine finished. Before probing liveness, it polls the `Popen`
   handles retained for children launched by this tick process. This nonblocking
   wait reaps exited children so zombie PIDs cannot delay a completion wake until
   the cadence timer. It never waits on a PID taken from a marker. Each tick
   also polls those handles, so reaping continues if the watcher fails.
   Reaping supplies no completion or custody authority; the checks below still
   apply. The artifact check is reviewer-only: a
   `completion.json` or `review.json` has landed, which the reviewer wrapper
   publishes by atomic rename after the engine exits. Implementers and fixers
   do not use the review completion wrapper and publish neither. They can write
   files in their worktree — so for them one of those files is untrusted
   input, not evidence, and is not read. The liveness check runs for every
   stage: both the marker's recorded PID and process group are no longer
   alive. Wrapper death alone is not
   completion: a paid child can continue in the inherited process group, so
   watcher, harvest, reconciliation, and redispatch retain custody while that
   group lives. If its deadline expires after wrapper identity is lost, the
   item escalates to `ai:needs-human-decision`, but its marker and scratch stay
   in custody and the item continues to occupy a `max_in_flight` slot until the
   group dies. That escalation is also the point the engine becomes *held*
   (see [Held engines](#held-engines)), so it stops holding loop cadence
   awake. Only validated positive
   identifiers are probed — `os.kill` on a zero or negative PID targets a
   process *group*, which is why `_classify_marker` refuses those too. A
   non-empty `result.json` is
   deliberately *not* evidence: it is a stdout redirect created empty at spawn
   and written in place, so a read can catch a partial write and it never proves
   the engine exited. Each dispatch identity nudges at most once — spending
   that one nudge before harvest could act on it would leave real completion
   waiting for the next scheduled poll.
2. **Wake-request file.** Anything that creates
   `.claude/worktrees/.tick-state/wake-request` nudges the loop; the watcher
   consumes it by unlink, so repeated touches coalesce into one early tick:

   ```bash
   touch .claude/worktrees/.tick-state/wake-request
   ```

   This is the generic nudge interface for external transports. Touching the
   file alone keeps the same list. Use [`enqueue`](#add-work-to-a-running-list)
   to add issues or PRs.
3. **Engine stall.** The same watcher poll checks whether a live implementer, fixer,
   or reviewer has stopped *producing*. Its wrapper bumps the mtime of a
   `heartbeat` file beside `result.json` (`review.json` for reviewers) as output
   events arrive. When that mtime has not moved for the engine's stall threshold (`engine_stall_seconds`,
   30 minutes shipped, recorded in its marker) the loop wakes and the operator gets
   an `engine_stalled` tick-log entry and a notification. See
   [Engine progress heartbeats](DEBUG.md#engine-progress-heartbeats-engine_stalled).

   Unlike the two sources above, this one is **not** `--loop`-only. Every tick
   runs the same scan at the start of its body, so one-shot ticks report the
   stall too — they simply have no sleep for the nudge half to shorten. Both
   callers share the episode memory in
   `.claude/worktrees/.tick-state/stall-episodes.json`, which is what keeps a
   single wedge from being reported on every poll. A report attempt is
   checkpointed before the scan advances; if the process exits before that
   post-report checkpoint commits, the next scan retries the attempt rather
   than risking a silent stall.

   This is **detection only** — no kill, no relabel, no requeue, no deadline
   change. A stalled engine keeps its full deadline (60 minutes shipped); the signal exists
   so the operator learns about a wedge tens of minutes before that timeout
   fires, instead of watching a healthy-looking row burn its whole deadline.

Two properties keep this from becoming a control-plane risk:

- **The watcher holds no custody.** It reads no results, makes no state
  transition, and never kills engines or cleans scratch. Harvest remains the sole
  completion authority. If the watcher fails it logs `wake_watcher_failed` once
  and exits, and the loop continues on its unmodified timer schedule.
- **Nudges cannot accelerate the quiescent stop.** Only a tick that followed a
  wait running its full scheduled interval counts toward the
  consecutive-quiescent heartbeat limit. The invocation's first tick also
  counts; see [counter and target completion rules](#target-completion-and-cadence).
  This gate covers the per-scope files shared by native and one-shot ticks.
  A terminal target stops immediately.
  A nudge-initiated tick is also held to a 10s floor measured from the end of
  the previous tick, bounding the rate a nudge storm can force. The previously
  scheduled cadence deadline remains the upper bound: if it arrives before the
  floor, the tick starts at that deadline.

Terminal transitions into `ai:ready-for-human`, `ai:needs-human-decision`, or
`ai:max-iterations` emit a best-effort macOS notification, a stderr line, and a
`notify_terminal_label` tick-log entry. Notification failure is non-fatal. A
terminal transition whose initial label read or edit fails, or whose verification
reads a mismatched label set, logs `terminal_label_failed` instead. If the edit
succeeds but the confirmation read fails or returns malformed labels, it logs
`label_convergence_unverified`; the label's application is unconfirmed. Both
records reach the milestone feed as attention, and the caller keeps its own
retry state. The loop's full-queue quiescent stop emits the same operator-facing
signals with
`loop_quiescent_stop`, a terminal target stop with `loop_target_stop`, and a
detected engine stall with `engine_stalled`. The
quiescent stop also names any held item occupying a slot when it stops.

### Held engines

A dead wrapper can leave a paid child alive in its recorded process group. The
tick can neither prove that process's identity nor safely signal the group, so
it escalates the item to `ai:needs-human-decision` and leaves the marker and
scratch alone while the group may still be alive. Occupancy has to answer two
different questions about that marker, and one count cannot answer both:

- **Admission** asks "could a paid engine still be running here?" — yes, so the
  slot stays taken and no second engine is ever dispatched onto the same work.
- **Quiescence** asks "is there a decision left for *the loop* to make?" — for
  the escalated-and-left shape, no: the hold has handed that to a human.
  Counting it would make the loop's terminal stop unreachable, so the pipeline
  would poll forever with nothing to do and the operator would never be told.

A hold on its own is **not** enough to discount an item from quiescence. The
question is whether a process is still alive under the marker, not what the
marker's classify state says — the loop only stops supervising work it has
genuinely given up on. `_pipeline_actionable` is where that bound lives, and the
table reads off it: an item stays awake while its process or group is alive and,
for a `hung` marker, while identity proved `matched`; a held item outside that
bound is discounted.

| Held item | Pipeline still owes it | Discounted? |
|---|---|---|
| `live`, group alive | enforce the deadline; archive the evidence and reclaim the slot on proven death | **No** |
| `complete`, group alive | archive the result once the group dies | **No** |
| `hung`, identity `matched` | terminate the runaway | **No** |
| `hung`, identity unprovable | nothing — escalate-and-leave | Yes |
| `launching` (pre-spawn lease) | nothing — the marker records no PID | Yes |
| markerless | nothing — no process to harvest or signal | Yes |

Discounting a live engine would let the loop stop with a paid process still
running and nobody left to collect its result. `complete` is on that list
because an envelope can be published while a child still runs, and the hold
defers the archive until the group is proven dead — so the loop has to be there
to do it.

The `yes` rows that still have a marker are the shapes the pipeline can never
act on again. A lease is the sharper one: `valid_marker` makes the ownership
groups mutually exclusive, so a lease carries no `pid`/`start_time`/`pgid` and
`classify_dispatch` pins it at `launching` without consulting the deadline.
Death can never be proven for it, so the hold gate reclaims it on the absence of
a recorded process instead — otherwise the pipeline strands a slot on its own
escalation, since a crashed spawn escalates to `ai:needs-human-decision` and
then reads that label back as a hold forever.

"Publish" is not "harvest". A hold forbids advancing the stage, so a result that
finishes under one does not create a PR, promote a review, or move a fixed PR to
recheck. Once process-group death is proven, the tick prepares local evidence,
publishes the validated engine outcome on the item, releases only its in-flight
label, and then finalizes the archive. `held_result_published` names that completed
sequence; `held_result_comment_failed` means the post failed and the marker,
result, scratch, and attempts all remain in source custody for the next tick.

The exact hold is revalidated at mutation time — before the comment is published
and again before the terminal local custody move, whether or not an in-flight
label needs removal — so a hold removed after the decision cannot receive a
comment claiming it "remains authoritative", nor be finalized from a stale
observation. Once the comment has landed, the prepared archive is retained even
if the release then fails: the comment has promised the operator the output is
in the harvest-evidence archive, and a live promise must not point at nothing.

The durable workflow authority is the GitHub human-hold label itself:
`ai:needs-human-decision`. There is deliberately no local
custody receipt. The completed-result branch does keep a controller-owned comment
receipt long enough to suppress reposts after a crash; it records publication,
not ownership, and is retired after the archive lands. The hold label remains
remote, durable across process and host restarts, visible to the operator, and
re-read on every tick.

#### Two custody tracks

A hold does not transfer one thing; it transfers one of two, and conflating them
is how a held item ends up either over-protected or leaking a slot:

| | **Workflow custody** | **Process custody** |
|---|---|---|
| Governs | labels, escalation, advancing the stage | the paid process, the dispatch deadline |
| Does a hold transfer it? | **Yes**, fully | **No — it never transfers** |
| Released by | the operator resolving the hold | proven process-group death |

Process custody never moves because the operator cannot hold it: they have no
PID, cannot signal it, and may not know the process exists. Setting a hold is a
statement about the *work*, not an offer to manage a Unix process. The dispatch
deadline therefore remains this pipeline's promise, and it still applies.

That yields one rule per question, with no special cases:

- **Escalate, replace the hold, or advance the stage?** No — workflow custody
  moved.
- **Kill an overdue engine whose identity is proven `matched`?** **Yes** — a
  runaway is a spend problem, not a decision. The kill advances nothing: the
  labels and the scratch are untouched, so the operator keeps every piece of
  evidence and the pending choice stays exactly where they left it. An engine
  whose identity is *unprovable* is still left alone, because its PID may have
  been reused and signalling it could hit an unrelated process.
- **Delete scratch while the group may live?** No — the marker is the only link
  to a process that would otherwise become untrackable and unkillable.
- **Release the pipeline's own in-flight label after proven death?** Yes — see
  below. That is the pipeline retracting its own receipt, not overruling a human.

**Proven group death is the one release condition,** and it releases two things:
the local scratch, into the ordinary archive/cleanup path, and the pipeline's
*own* in-flight label (`ai:reviewing` / `ai:implementing` / `ai:fixing`), via a
pure `--remove-label` that never names the hold. That label is an automation
receipt, not human custody; the admission slot is freed by destroying the
marker, not by removing the label, and leaving the label behind would strand
the item at a pipeline label no tick clears and no dispatcher picks
up — costing an operator's attention rather than a slot. The release is ordered
*before* the archive and confirmed by a read-back: if the removal or its
confirmation fails, the marker survives as the only thing that can re-prove
death on the next tick. The hold itself always remains for the operator to
resolve.

Cadence resolves holds with one `gh <kind> view --json labels` per occupied
identity, rather than scanning the repository's whole history of held items,
and a closed or merged item reads the same as an open one. A failed or
malformed hold read is unknown control-plane state: the loop stays warm and
does not claim quiescence.

Occupancy is the set of **local dispatch markers** — the engines this machine
launched and can still see — and nothing else. A marker holds its slot while
its classify state is engine-occupied *or* its process group is still alive,
so an engine that published its envelope with a child still running keeps the
slot it is still spending and still owes an archive.

An `ai:` in-flight label does **not** hold a slot. The label is a shared
workflow state, not a pipeline lease: `ai:implementing` is also the documented
manual pickup label, and a markerless in-flight label is a deliberate no-op
that no tick clears. Counting those as paid engines meant a hand-set label, or
one whose harvest relabel was missed, silently consumed a slot forever with no
dispatch marker behind it — four of them starved every dispatch on 2026-07-07
and again on 2026-08-20 until an operator diagnosed the count and
stripped labels by hand. The cap now
bounds this machine's concurrent spend, which is the thing it exists to bound.

This changes the ceiling, not per-item acquisition. Eligibility remains a
separate gate that reads the authoritative label set at the point of decision,
so an item another machine or a person already holds *at that moment* is still
skipped. It is not an exclusive lock and never was: dispatch runs lease →
launch → relabel, so two ticks that both select an item before either relabel
lands will both spawn a paid engine, and the loser terminates its own when its
relabel fails. That bounded acquisition race is unchanged by this section — see
the [reviewer dispatch lifecycle](../../docs/architecture/data-flow.md#reviewer-dispatch-marker-lifecycle)
for why closing it needs
compare-and-swap acquisition.

What is deliberately given up here is the sum across machines: another host's
engine no longer consumes this host's budget.

The in-flight read still runs, for two other jobs. In DISPATCH it is the
per-item *eligibility* input: each dispatcher skips an item already carrying an
in-flight label, and appends the engines it launches so all three share one
view of what this tick has taken. In the cadence observation it runs as a
health probe on a surface the queue check cannot see — it goes through GitHub's
search index while both queue probes go through the list API — and its value is
discarded. It is not what keeps a failed queue read out of a quiescence claim;
each queue probe already fails warm on its own. Stranded in-flight labels
surface on the status dashboard; they no longer cost dispatch.

Consequences for the loop:

- With nothing actionable and every occupied slot held, an untargeted loop
  reaches quiescence and stops after the usual heartbeat count on both paths.
  Targeted runs use the [target completion rule](#target-completion-and-cadence).
- One held slot out of `max_in_flight` does **not** stop a loop that still has
  actionable work; the other slots keep dispatching. If *every* slot is held
  while a queue is still actionable, the loop legitimately stays warm and cannot
  dispatch until the operator acts — so the cadence reason names the holders in
  that case too, not only on a stop.
- A human hold coexisting with an in-flight label keeps workflow custody with
  the human while the engine may live. The controller leaves the labels and the
  scratch untouched; admission counts the occupied dispatch identity while
  cadence discounts the held item.
- Once the process group dies, the marker classifies `stale` like any other,
  ordinary cleanup reclaims scratch and worktree metadata, the in-flight label
  is released, and the slot returns to the cap. The human hold is untouched.
- An item that reaches *markerless* scratch under a hold keeps its in-flight
  label: with no marker there is no PID or process group to probe, so death
  cannot be proven and the label is retained deliberately rather than cleared.
  It holds no admission slot — the marker that would have spent one is already
  gone — so the cost is a stranded item an operator must resolve, not a
  concurrency slot. Resolving the hold hands it back to ordinary stale-label
  reconciliation.
- Cleanup under a hold also clears the durable attempt counter, because custody
  genuinely moved to the human. An operator who holds and then releases an item
  therefore returns it to a full retry budget.

`tick-state:` reports the count as `held=N`, so an `in_flight=0` tick that
still cannot dispatch at the cap is explainable rather than mysterious. `held`
counts *slots*, matching `in_flight`, so the two always add up to occupancy —
a PR carrying both `ai:reviewing` and `ai:fixing` is two held slots, because
admission already treats it as two paid ones. The `tick-cadence:` reason
additionally *names* each held slot
(`; awaiting human decision: pr #42 ai:reviewing (ai:needs-human-decision)`) —
the one-shot `/loop` path has only that line to notify from, so neither a stop
nor a wedged cap caused by a human holding an engine can go unexplained.

### Engine selection (`--impl-engine`, `--fix-engine`)

```bash
~/.claude/pr-pipeline/bin/pr-pipeline tick --impl-engine claude-ds
~/.claude/pr-pipeline/bin/pr-pipeline tick --fix-engine claude-ds --fix-model deepseek-v4-flash
```

Selects `claude` (default), `claude-ds` (DeepSeek via Claude), or opt-in `codex`.
See [Optional Codex write stages](#optional-codex-write-stages) for its policy. The fixer runs on the implementer's route unless
`fix_engine`/`--fix-engine` names its own engine; `fix_model`/`--fix-model`
names its model. A fixer without a configured model inherits the implementer's model only while
the fixer runs on the implementer's engine, because a model id names one
provider's model. The reviewer always uses `codex`.

Each flag has a config key of the same name and applies to one invocation.
See [Configuration](#deadlines-stall-limits-routing-and-cadence) for the
engine compatibility checks and the `startup_route_unprobed` advisory.

### Model override (`--impl-model`)

```bash
~/.claude/pr-pipeline/bin/pr-pipeline tick --impl-model claude-sonnet-4-6
```

Sets the implementer model (config key `impl_model`), which the fixer inherits as
described above. When the resolved value is blank, the
`claude` engine gets **no `--model` flag at all**, so the CLI resolves the model
through its own settings precedence — upgrade your default and the pipeline
follows. Precedence is worth knowing, because it is not simply "your user
settings": a checked-in `.claude/settings.json` outranks `~/.claude/settings.json`,
and the fixer's worktree includes the staged PR, so branch content can select
its model. Neither is set in this repo today, and the flag above outranks both — pass
it when a run must be pinned regardless of branch content. `claude-ds` still
defaults to `deepseek-v4-pro[1m]`, because the DeepSeek endpoint cannot resolve
Anthropic model aliases and so has no operator default to inherit.

When given, `--impl-model` supplies the native `--model` CLI flag for the `claude` engine
and additionally sets `ANTHROPIC_MODEL` for `claude-ds`.

### Implementer and fixer effort (`--impl-effort`, `--fix-effort`)

```bash
~/.claude/pr-pipeline/bin/pr-pipeline tick --impl-effort high --fix-effort medium
```

Sets the effort level that the implementer and the fixer receive as
`CLAUDE_CODE_EFFORT_LEVEL` on Claude routes or `model_reasoning_effort` on
Codex (config keys `impl_effort` and `fix_effort`). Claude accepts `low`,
`medium`, `high`, `xhigh`, and `max`; Codex accepts the first four. Any other
value stops the tick at startup with an error that names the key. If no layer
sets `fix_effort`, it inherits `impl_effort` within the Claude family or within Codex.
Crossing that boundary uses the destination default. A model id is specific
to one provider, which is why `fix_model` inherits only on the same engine.

When the resolved effort is blank, `claude` gets no `CLAUDE_CODE_EFFORT_LEVEL`
from the tick, so an exported value or the Claude settings apply as before.
`claude-ds` defaults to `max`; a set effort replaces that default. The
implementer and fixer `launch` log events record the effort the tick set in
`details.effort` (`null` when the tick set none).

### Reviewer model and effort (`--review-model`, `--review-effort`)

```bash
~/.claude/pr-pipeline/bin/pr-pipeline tick --review-model gpt-6 --review-effort xhigh
```

The reviewer is a separate provider from the implementer/fixer engines, so it
has its own knobs. Resolution order for each value independently:

1. the explicit flag, when given
2. `review_model` / `review_effort` in the pipeline's operator config
   (`[repos."owner/name"]`, then `[defaults]`)
3. `model` / `model_reasoning_effort` from the operator's codex config —
   `$CODEX_HOME/config.toml` when that variable is set, else `~/.codex/config.toml`,
   the same root `codex` itself resolves
4. the pinned fallbacks (`gpt-5.5`, `high`)

Profiles are not consulted: since codex 0.146 the legacy `profile = "…"` key is
rejected by codex outright, and profiles v2 apply only when `--profile` is passed
per invocation, which the pipeline never does. Top-level config *is* the
operator's effective default.

Every value — flag or config — is shape-checked for the sink it reaches. The
effort is interpolated into a `-c model_reasoning_effort="…"` TOML expression, so
it must be a bare token; the model is its own argv element, so provider-qualified
ids like `openai/gpt-5.1-codex` are fine but a leading dash (which codex would
read as an option) is not. A rejected flag or pipeline config value stops the
tick at startup, naming the key. A rejected codex config value is reported on
stderr and falls through to the pinned fallback rather than being swapped in
silence.

The reviewer cannot inherit this config the way the claude engines inherit
theirs. It runs under `env -i` isolation with `HOME`/`CODEX_HOME` pointed at a
per-PR scrub dir, plus `--ignore-user-config` — so the tick (the trusted
parent) reads the file and forwards the two resolved values as explicit flags.

**Exactly two keys ever cross that boundary**, and widening the set is a
security decision, not a convenience one. The reviewer is the one engine whose
entire input is attacker-controlled PR-head content; a real operator config
also carries `[mcp_servers]` (a node REPL is arbitrary code execution),
per-project `sandbox_mode`/`network_access`, hooks, and `notify`. None of that
may reach it. A missing, malformed, or wrong-typed config falls back to the
pins rather than aborting the dispatch or silently handing the review to
codex's own built-in defaults.

### First AI review

To let the lead reviewer investigate several failure hypotheses in parallel,
set `first_review` in the [operator configuration](#configuration). For example,
enable it by default and opt one repository out with `standard`.

```toml
[defaults]
first_review = "ultra_with_subagents"

[repos."owner/notes-app"]
first_review = "standard"
```

To enable it for one repository only, put `ultra_with_subagents` in that
repository's section and leave the default at `standard`. Run
`pr-pipeline preflight` from the target checkout before enabling a run.
The full disposable probe uses the selected profile and checks commands
and the report. Both the probe and the first AI review can use **additional
quota**. Delegation is optional. No extra review round or deadline is granted.

The tick requests `ultra` and allows subagents only in
[disposable mode](#reviewer-access) with a supported model. The current
list is `gpt-6-astra`, `gpt-6-sol`, `gpt-6.1-terra`, `gpt-6.1-sol`,
`gpt-6.2-astra`, `gpt-6.2-sol` and `gpt-6.3-astra`. Other models, older
supported CLIs, other hosts and automatic approval get a preflight warning
and the normal review settings. Failed checks still stop the run. The tick
keeps the selected model. An explicit `--review-effort` disables the
enhancement for that invocation, even if the flag requests `ultra`.

The first AI review can follow a human-requested fix. A trusted pipeline
review comment rules out the enhancement. The same rule applies when the
reviewer asks for a human decision or the controller rejects the report.
Trusted notices of a held review, a reviewer harvest failure or an
ambiguous prior reviewer dispatch also rule out enhancement. These
escalations still apply in a fresh checkout. They add no review round.

If the review comment is gone, a trusted [limit notice](#comment-trust-and-incomplete-history)
can still show that the reviewer requested changes. That notice rules out
enhancement. A notice that the budget was already exhausted when the fixer
was requested can result from human requests alone. It preserves eligibility
unless other evidence indicates a prior reviewer launch.

The tick also checks earlier fixer headers in case the original review
is gone. A fixer that reaches its retry cap can still identify its input
in the escalation header. An authenticated source ID identifies a human
request even if it starts with a review marker. For a fingerprint without
a source ID, the tick must find a matching unmarked request from an eligible
author. Unresolved fingerprints and ambiguous review headers rule out the
enhancement.

A setup or policy refusal before launch preserves eligibility. A standard
launch, timeout, retry after a start, changed commit or base, or reopening
cannot reset it.
Keep [local launch records](../../docs/architecture/data-flow.md#reviewer-dispatch-marker-lifecycle)
in `.claude/worktrees/.review-starts/` and retain `.harvest-evidence/` when
upgrading. A reviewer archive can be the only evidence of an unpublished
start from an older installation. A separate clone or host cannot see
these files. Without shared history, two independent hosts can each spend
the enhancement. Use one checkout for the trial.

Run `pr-pipeline events pr:81` for the [launch and result fields](../status/EVENTS.md#events-and-confirmation).
The launch shows the requested effort, the reason and permission to delegate.
The result shows [observed starts and usage limits](#per-attempt-token-usage).
Neither proves how the provider applied the effort or billed the work.

### Expressive reviewer reports

New reviewer dispatches pin report protocol 2 through the wrapper and harvest.
The [reviewer report contract](../../docs/reference/reviewer-report-contract.md)
owns report fields, examples, compatibility, size limits and finding identity.
Comments lead with the verdict and any findings. A reviewer can request a
human decision without a code finding. The controller retains invalid or
oversized output intact and posts an escalation notice. Neither case starts
a code fixer or counts as a completed round.

A reviewer can also nominate a verified bug that the PR does not own. The PR
continues without it. Ask an interactive agent to
[triage follow-ups](../../docs/reference/reviewer-report-contract.md#follow-up-triage)
when you want to select which ones become draft issues.

The archive contains `review.json`, `review-rendered.md`, and
`review-manifest.json`. Archive, post and relabel failures retain custody for
retry. Fixer dispatch authenticates the originating comment and pins stable
finding references and report/comment digests while passing its full text.
Ambiguous historical report formats require a human decision.

### Admission gate: issue authors

Only an issue that the configured operator authored and marked
`ai:available` can start an implementer. Dispatch and cadence read every page
of that operator's open `ai:available` issues from GitHub, newest first.
A positional target and `--only` read the selected issues directly. The same
checks apply in all modes.

1. Before preparing the worktree, `tick` reads each candidate live. The issue
   must still be open and pass the [pickup label rules](../../docs/guides/pr-guidelines.md#which-label-wins).
   The operator must be the user who most recently added `ai:available`.
   Another login, a bot, a deleted account or a missing event refuses pickup.
   To confirm a start, the operator can remove the label and add it again.
2. An issue with sub-issues is a Goal even without `ai:goal`. A Goal or an
   issue that an open PR already closes cannot start an implementer.
3. Every blocker must be closed. Any close reason counts, including
   `NOT_PLANNED` and `DUPLICATE`. An open blocker means `waiting`. If GitHub
   hides a blocker or the [blocker counts](../../docs/reference/pr-pipeline-internals.md#issue-dispatch)
   disagree, the verdict is `unresolvable`. Check the token's access and
   the dependency links.
4. Before creating a worktree or lease, `tick` reads the issue body for the
   prompt. An empty body is valid. If the read fails, `tick` logs a `skip`,
   leaves the issue at `ai:available` and continues to the next candidate.
   The issue keeps the loop awake for a retry while it remains eligible.
5. After preparing the worktree and lease, `tick` repeats steps 1–3
   before starting either writer. The tick log records the reason for refusal
   as `skip` at admission or `launch_refused` at launch. Neither decision
   changes a label or escalates. A successful launch still moves the issue
   to `ai:implementing`.

On launch refusal, `tick` removes the prepared worktree and lease. If removal
fails, look for `launch_cleanup_failed` and the dispatch ID. A surviving
lease still occupies a slot. Restore filesystem access and run the tick
again. HARVEST [retries cleanup](../../docs/reference/pr-pipeline-internals.md#issue-dispatch)
when the controller record proves that the writer could not have started.

A failed request, incomplete page sequence or malformed response means
`unknown`. Dispatch skips the issue and cadence stays warm. A partial queue
read cannot authorize a launch from the pages already read. The next tick
checks again.

One extra number-only query, capped at 200, lets full-queue dispatch log
`issue_authors_filtered`. It reports a lower bound when that query fills its
page. A failed, malformed or inconsistent count produces no estimate and
does not affect admission.

### Admission gate: who added the PR label

A pickup label starts a reviewer or a fixer only when the operator's login added
it. Anyone with triage access, and any bot with a write token, can add a label,
so the label alone does not prove the operator's decision. The gate covers
`ai:implemented` and `ai:revised` for a reviewer, and `ai:changes-requested` for
a fixer. It compares the label's actor with the login that the
[issue author gate](#admission-gate-issue-authors) uses. There is no separate
setting.

`tick` checks each PR twice:

1. **At admission.** After the other admission checks pass, `tick` reads the
   PR's state, its labels, and every page of its label events. The newest event
   that added the current pickup label decides. Another login, a bot, a deleted
   account, or a missing event refuses the PR. The log records a `skip` whose
   `details` name the label and the actor.
2. **Just before the engine starts.** Worktree setup takes time, so `tick`
   repeats the same read after the worktree is ready. The engine starts only
   when the PR is open and still passes. Otherwise `tick` logs `launch_refused`
   and removes the prepared worktree and any lease marker. This also applies
   if `tick` cannot start `gh` for the final read. The PR's approved fixer
   input stays unused, so a later start can use it.

A refusal, or a failed read, writes no label and never escalates. The next tick
decides again. A PR that this gate refuses is not work: it does not keep a loop
awake. A failed read, or a label event that cannot be read (such as one with an
invalid time), keeps the loop awake, because the state is unknown.

`tick` writes its own labels through `gh`, so its stage changes pass only when
`gh` is authenticated as the operator login. To start a refused PR, the operator
removes the pickup label and adds it again. Adding a label that is already
present creates no event.

An answered hold resumes only under the same rule. After `tick` selects the
approved comment, it reads the PR's state, labels, and label events again.
If the read fails or the event history is unreadable, the hold stays even
when `ai:needs-human-decision` is the only label. If `ai:changes-requested`
is already present, the operator must have added it. Any other `ai:` label
blocks release. `tick` also changes no label when the PR closed or lost its hold.
The gate does not check who removed a hold.

### Admission gate: reviewer policy files (`allow_touching`)

A PR whose diff edits files that govern the reviewer itself — `CLAUDE.md`,
`AGENTS.md` (at any directory depth), or operator-declared `checklist_paths` —
can steer the reviewer because it runs inside the PR's own worktree.
With operator-only issue pickup and reviewer admission, the packaged default
is `allow_touching = true`. To require human review for these edits, enable
the policy gate in the operator's own config
(`~/.claude/pr-pipeline/config.toml`, see [Configuration](#configuration)):

```toml
[defaults]
allow_touching = false

# or for one target only
[repos."owner/name"]
allow_touching = false
```

`false` escalates policy-editing PRs to `ai:needs-human-decision`. An absent
operator setting inherits the packaged `true`; a missing packaged floor or
mistyped `allow_touching` value falls back to `false`. Malformed operator TOML
refuses startup. Widening issue authors must restore the packaged default to
`false` in the same change. The human merge gate after `ai:ready-for-human`
is unaffected either way.

The packaged `config.toml` itself is part of the policy path set, as are the
gate's own implementation files (`lib/pipeline.py`, `lib/tick.py`) and
`resolve-target.sh`, which selects the repository whose policy is loaded: a PR that
flips the floor's `allow_touching`, rewrites `touches_review_policy` to return
`False` unconditionally, or removes the gate call from the reviewer dispatch is
escalated to a human (while the gate is enabled) instead of auto-reviewed —
otherwise a merged change would silently disable the gate for every future
policy-editing PR. These files are matched by path *suffix*
(`skills/tick/config.toml`, `skills/tick/resolve-target.sh` and the two `lib/` files), so the
self-protection holds wherever the skill is installed — under `.claude/skills/`
in a host repo, at `skills/` in the pipeline's own repository, or under a
plugin root.

The instructions the install supplies to a dispatched engine are in the same set
and matched the same way: every bound skill doc (`skills/<name>/SKILL.md` for
each `pipeline.BOUND_SKILLS` entry) and every prompt template under
`skills/tick/lib/prompts/`. Those are read from the install, so a PR can no
longer steer its own fixer with them — but a merged rewrite governs every
*future* run, which is the same silent-disable shape as a gate flip. Both sets
are derived from the constants the runtime actually reads rather than restated,
so a skill bound by a future stage, or a prompt added for one, is inside the gate
from the moment it lands.

### Background writer environment

The tick and setup probes run implementers and fixers as trusted local
processes. They inherit credentials, settings and sockets such as
`SSH_AUTH_SOCK` and `CMUX_SOCKET_PATH`. The reviewer keeps its separate
scrubbed environment.

A background worker can request automatic approval while the interactive
session is idle. If both share a pane identifier, a terminal hook can
report the worker's request as a prompt for the operator. Before launch,
`_engine_env()` drops known pane, surface, tab, window and session identifiers
from the child environment. The controller and interactive shell keep theirs.
The list lives in [tick.py](lib/tick.py) under `_TERMINAL_ROUTE_KEYS`.

For custom notification hooks, skip forwarding pane events when
`PR_PIPELINE_BACKGROUND_WRITER=1`. Child commands may inherit this marker.
Never use it to grant permissions. Hooks that send notifications independently
of these identifiers can still send alerts. Approval policies,
pipeline events and terminal-label notifications remain active. Existing
processes retain their launch environment until they exit.

### Prerequisites for `claude-ds`

When dispatching with `--impl-engine claude-ds`, set
`DEEPSEEK_API_KEY` in the shell that runs the tick, or set
`DEEPSEEK_API_KEYPATH` to a readable token file. Legacy environments may place an
`sk-*` token directly in `DEEPSEEK_API_KEYPATH`; an unmistakable token shape is
accepted as a value only when nothing exists at that path, while missing,
directory, dangling-symlink, permission, and other path-read failures fail
closed. `OPENAI_API_KEY` and `ANTHROPIC_API_KEY` are optional.

### Optional Codex write stages

Set `impl_engine = "codex"` or `fix_engine = "codex"` in the target's operator
configuration, or pass the corresponding flags to `tick`. Claude remains the
default. One-shot, native loop, positional targets, and `--only` use the same
route resolver. A blank fixer engine inherits the implementer. After checking
all layers, the fixer inherits a missing model only when both engines match.
It inherits missing effort within the Claude family or within Codex. Crossing
that boundary uses the destination default. Codex accepts `low`, `medium`, `high`, and `xhigh`. `max`
is rejected. For unset values the controller reads the same top-level Codex
settings as the reviewer once per invocation. It forwards a usable model and
supported writer effort as explicit arguments. If either is unavailable, the
writer leaves that choice to Codex. The reviewer's pinned fallbacks apply
only to review.

The writer runs `codex exec --json --color never --approve-for-me`, with the
prompt on stdin and the controller-created worktree as cwd. The permission
preset selects workspace-write plus automatic approval review. Do not also
pass `--sandbox`: CLI 0.171.0 rejects that combination. Protected Git metadata
and authenticated command networking can require approval. The engine requests
that approval through the configured reviewer. A denied required action must
produce `NEEDS_HUMAN_DECISION`; neither the controller nor the engine changes
the policy or selects a fallback provider.

If either writer uses Codex, setup and tick require `permission_mode = "auto"`.
This includes CLI overrides for just the fixer. Leave `engine_settings` blank
or use the inline JSON `{"sandbox":{"enabled":false}}`. Whitespace can vary.
`sandbox.enabled` must be the JSON boolean `false`. Setup and tick reject extra or
duplicate keys, `{}`, file paths and all other settings.

This setting only turns off Claude's sandbox. Each Claude writer receives it
once through `--settings`. Codex never receives it and keeps its own sandbox
and approval reviewer. Other Claude settings can impose restrictions that
Codex cannot enforce. `verify_tools` grants commands to Claude. The target's
required verification still applies to both engines.

Codex writers prepare local commits. The controller owns publication.
The prompt cannot restrict the writer's ambient Git or GitHub credentials. Target branch protections backstop protected refs. The inherited
credential's repository permissions bound GitHub API access.

The writer inherits authentication and native configuration; the
reviewer's scrubbed HOME and command permissions are separate. No new project
trust is persisted. Choose the CLI on PATH explicitly if a shell wrapper
selects a different installation in the target checkout.

Setup probes both effective stages. Run the probe through `/pr-pipeline:setup`,
which invokes `setup.sh probe` from the installed plugin. The standalone
launcher has no `setup` subcommand. From a development checkout of
pr-pipeline, the equivalent command is:

```bash
bash skills/setup/setup.sh probe owner/repo --impl-engine codex --impl-model gpt-6-astra --impl-effort high
```

If either writer uses Codex, setup runs the [bounded version check](DEBUG.md#startup-failure-diagnostics)
in the writer environment before either probe starts. A Codex fixer checks
the same launcher again after the implementer probe. On failure, setup
records `inconclusive` with the repair instructions and stops before creating
that stage's worktree or making another model call. Repair the launcher and
rerun the probe.

The Codex probe uses the dispatch argv in disposable linked worktrees. It
verifies a file, commits, and pushes to a local bare repository, with a detached
HEAD for the fixer. Its report records CLI version, argv, routes, outcomes, and
pushed heads. A stage whose CLI cannot launch, or whose disposable worktree
cannot be prepared, records `inconclusive` for that stage, which blocks the
Codex route like any other non-passing stage. A passing local probe does **not** prove authenticated network
push, target-specific rules, or the complete controller lifecycle. Before
adoption, run a disposable issue through implementation, repository checks,
local commit, controller publication and PR creation, rejection, Codex fixing, and separate
re-review. Record unavailable or denied steps rather than calling them passed.
The [2026-11-22 validation record](../../docs/research/2026/11/codex-write-stage-validation.md)
captures the measured CLI, policy, pushed heads, and complete native trial.

`native_skills.prepare_writer` links the installed skill directories under
a dedicated `.agents/skills/pr-pipeline-<name>/` directory per skill. A local
`.gitignore` excludes its contents, including itself, from ordinary Git staging.
Preparation refuses collisions and symlinked catalog parents. A failed
preparation removes only the directories it created. Worktree cleanup removes
the links after the run. Prompts name the canonical installed source
so a same-named target skill cannot silently substitute its contents. Native
skill discovery grants no permissions; loading telemetry does not prove
compliance. Codex write telemetry currently reports skill use as unavailable.

The Codex wrapper requires a successful child exit and a `turn.completed`
event after the final agent message. Once a turn completes, another agent
message requires a new `turn.started` and its own completion. Each event and
each completed item must be an object with a nonempty string `type` and no
surrounding whitespace. A malformed record invalidates the stream even
after a successful message. Other valid item types leave the message intact.
The wrapper adds Codex transport metadata
to the stage report. Fixer reports retain their dispatch, head and review
bindings. Harvest still waits
for the whole process group to die and rejects a missing Codex transport on a
Codex marker. A successful terminal turn supersedes earlier reconnect diagnostics.
A failed turn, incomplete stream, malformed JSONL or nonzero exit fails the run.
Heartbeats are advisory. Writer quota failures start the Codex cooldown
domain. An implementer quota result keeps the bounded stage retry. A versioned
fixer quota result still escalates its PR, and harvest persists the cooldown
first, so queued Codex implementers and fixers wait for it; see
[transient quota and limit results](#transient-quota-and-limit-results).
The Codex reviewer runs independently of the writer cooldown. Usage comes from Codex counters. Existing Claude markers
remain recoverable.

The reviewer always runs in a separate Codex session. A Codex writer
therefore gets no second opinion from a different model family. Author-led
checks cannot advance a PR to independent approval.

### Engine permission modes

Claude implementers and fixers default to `--permission-mode auto`. The existing
`permission_mode` key accepts only `auto` and `dontAsk`, with precedence:
packaged floor → operator `[defaults]` → `[repos."owner/name"]` → CLI flag.
Malformed values stop startup and name the key. For a repository whose route
fails the [setup route probe](#setup-route-probe), setup records the operator's
chosen fallback in the operator's config:

```toml
[repos."owner/project"]
permission_mode = "dontAsk"
verify_tools = ["./gradlew test *"]
```

`auto` lets calls needing approval beyond the explicit grants reach Claude's
classifier; it does not guarantee approval. A classifier denial can prevent
verification and fail the run. CLI flag acceptance does not prove that a
particular provider/model supports auto or can finish unattended. Tick passes
the selected mode without automatically changing it; setup's route probe
measures it. Changing the provider or model requires running setup again.

The narrow `--allowedTools` grants cover local work in both modes.
Dispatch adds no push grant. Under `dontAsk`, calls that would prompt are denied.
Under `auto`, commands outside those grants, including force-push, remote-branch
deletion, and arbitrary refspec pushes, can reach the classifier. Use
operator-owned Claude deny rules for forbidden operations; omission from the
allowlist is not a denial rule. `/pr-pipeline:setup` offers deny rules for
force-push, `--delete`/`-d` and `:refs/...` deletion, `+` forced refspecs,
`--mirror`, and `--prune`. It installs them in the operator's Claude user
settings only on an explicit yes, where they also bind the operator's own
sessions. Short-form deletion (`git push <remote> :branch`) has no rule: a rule
ending in `:*` is Claude Code's legacy prefix form and would deny ordinary
user pushes. Implementers/fixers still inherit the operator's environment and
Claude settings; see [Engine settings](#engine-settings).

#### Engine settings

Headless `claude -p` engines load the operator's Claude settings hierarchy,
which is usually written for interactive sessions. The `engine_settings` key
gives engines a different layer without editing those files. Its value is
passed to `claude --settings`: a JSON object, or an absolute path to a settings
file. A relative path is refused because engines run inside a checkout of the
work under review. The file must be readable and hold a JSON object. Claude does
not reject a malformed settings file, so the resolver reads it. Tick startup
resolves config, so a file that is broken when a tick starts fails that tick
with `startup_config_invalid` before harvest or dispatch. Each dispatch
resolves config again before launch, so a file that breaks during a tick
escalates the item before any engine or lease. Blank, the default, omits the
flag.

`--settings` outranks the user, project, and local settings files, so it
overrides a scalar setting such as `sandbox.enabled`. Permission rule lists
merge across sources instead: engine settings can add deny rules but cannot
remove an allow rule from the user settings. Settings sources are not isolated;
user deny rules still apply to engines.

The common case is an operator whose interactive sessions enable the Claude
sandbox with `autoAllowBashIfSandboxed: true`. Engines inherit it, Bash runs
without the allowlist, and the setup probe reports `unmeasurable`. Record this
per repository to turn off the sandbox for Claude writers:

```toml
[repos."owner/project"]
engine_settings = '{"sandbox":{"enabled":false}}'
```

This is the only nonblank value compatible with
[Codex writers](#optional-codex-write-stages). Claude writers and setup's
Claude probe use `claude_engine_argv` to launch with the same settings. Setup
records the probed value and `write-config` refuses a different one. It writes
the value to the repository section even when blank, so a nonblank
`[defaults]` value cannot replace the "no flag" the probe measured.

#### Setup route probe

Accepting `--permission-mode auto` proves nothing, and neither does a run that
merely starts: `auto` depends on the provider, model, and account, and a
classifier denial is not an approval. Setup therefore probes each writer
route for the repository. `write-config` records explicit choices and separate
probe evidence in the repository's
section (see [the route metadata contract](#deadlines-stall-limits-routing-and-cadence)):

1. Compose the allowlist an implementer launches with: the engine base grants,
   and the repository's confirmed `verify_tools`. Refuse
   to measure (`inconclusive`) if any entry grants the probe command.
2. **Negative control.** Launch `claude -p --permission-mode dontAsk` with
   dispatch's own argv: the same `--allowedTools`, the proposed
   `engine_settings` as `--settings`, no `--permission-prompt-tool`, and the
   prompt on a stdin pipe (no TTY). Ask it
   to run `git init` in a fresh throwaway directory. The command must be
   attempted and denied.
3. **Measurement.** Repeat under `--permission-mode auto`. The route passes
   only if the directory now holds `.git` and the harness's tool result
   contains the directory path, which the prompt never states.

`git init` is used because it is not granted, not read-only, and observable.
`pwd` and `git status` are not valid probes: on CLI 2.1.281 `pwd` runs under
`dontAsk` as a read-only command, and `git status` is a base grant. A test
fails if the base grants ever cover the probe command.

| Outcome | Meaning | What setup accepts |
|---|---|---|
| `pass` | Denied under `dontAsk`, run under `auto` | `auto`, including empty `verify_tools` |
| `auto_failed` | Control held; `auto` denied, rejected, failed, or timed out | Another route, or `dontAsk` with named grants |
| `unmeasurable` | Not denied under `dontAsk`: the host does not enforce the allowlist (for example sandbox `autoAllowBashIfSandboxed`) | Another route, `dontAsk` with named grants, or a new probe with [engine settings](#engine-settings) that disable the sandbox |
| `inconclusive` | Nothing measured: route cannot launch, control never attempted the command, or the probe command is granted | Another route, or `dontAsk` with named grants |
| `unfinished` | The latest probe attempt stopped before it recorded a result | Nothing; probe again |

The operator chooses the fallback; setup never picks one. The result is
recorded per repository as `permission_mode` in `[repos."owner/name"]`, and the
probe evidence is kept under `setup-probes/` beside the operator config.

The latest probe attempt is authoritative. After setup validates the request,
it replaces the record with an `unfinished` one before it measures anything,
and the attempt's own result replaces that. An interrupted or crashed attempt
therefore cannot leave an earlier pass in force, and `write-config` refuses an
`unfinished` record in every mode. The record's `failed_stage` names the first
stage that failed. The top-level `detail` begins with that stage and repeats
its explanation. If a Codex version check prevents a Claude probe, the
Claude stage reports `skipped: true` and `failed_stage` names the Codex stage.
`write-config` refuses `auto`, or an empty `verify_tools`, without a passing
probe for exactly the grants and engine settings being written. It also refuses `dontAsk` with no
grants, because that combination strands an engine mid-run. The probe does not
settle what a denied command does to an otherwise healthy headless run (design
open question 12.3); it records only whether the command ran.

**Codex permission controls depend on the stage.** The reviewer runs with
`--ignore-user-config` and `--ignore-rules`. See [reviewer access](#reviewer-access)
for the command sandbox and opt-in escalation. The optional
implementer and fixer use `--approve-for-me`, which selects workspace-write
and automatic review for actions that need escalation. The Codex dispatch
marker records this preset. See [Optional Codex write stages](#optional-codex-write-stages)
for configuration checks, push authority and setup evidence.

### Revision commits and review scope

The controller publishes one current commit for each implementation or changed
fix. GitHub's default squash preview then uses its subject and body. Reviewers assess the
entire current diff, including the complete PR after a base advance. The owner
alone merges. There is no append-only setting.

1. Dispatch fetches the target base. For a fix it checks
   [rewrite permission](#rewrite-authority-and-recovery) and stages the
   entire pinned PR on that base with a squash merge in a detached worktree.
   A [merge conflict](#merge-conflicts) gives the fixer the unmerged index.
2. The [implementer](lib/prompts/implementer.txt) or
   [fixer](lib/prompts/fixer.txt) verifies the full change and makes one local
   commit. Refresh the subject and complete `What:` and `Why:` sections every
   time. Explain superseded work and individual findings in the PR discussion.
   For a message-only correction, commit the staged PR with the corrected
   message. Harvest compares the full message with the pinned original,
   ignoring whitespace differences. The PR must still differ from the base.
   A no-change response leaves the staged tree alone and creates no commit.
3. Harvest validates the completion and checks the named commit against
   local HEAD, the worktree, the expected sole parent and the required
   message sections. The [implementer completion](#implementer-completion)
   supplies the verified SHA. If another PR merges while a writer runs,
   the fetched base remains the required parent. The next fix fetches the
   new tip. A change to the PR's target branch or head still stops the push.
   A fixer's `published_head` names the proposed commit, or the pinned PR head
   for no change. The historical `FIXES_PUSHED_RECHECK_NEEDED` token requests
   publication. The controller verifies the GitHub target and performs the
   update. A no-change report requires the unchanged PR head and skips Git
   publication.
4. The [reviewer](lib/prompts/reviewer.txt) reviews the full current PR diff
   each round. It receives the pinned diff base and head, complete eligible
   discussion, prior findings and revision report. It checks every finding and
   looks for new ones. The [review counter](../../docs/architecture/control-plane.md#iteration-counter)
   counts each new review after a fix, even if the PR stays at the same
   commit or returns to an earlier one. A retry counts once. Reviewers
   judge the message and the final change.

#### Merge conflicts

Before publishing either verdict, the controller checks the reviewed head
against the fetched target tip with `git merge-tree --write-tree`. The
controller fetches `refs/heads/<base>` into its remote-tracking ref and
reads that exact ref. A tag with the same name cannot stand in for the
branch. Git's branch rules apply to the observed target. The stricter
push restrictions still apply to the branch the controller rewrites.
Use a Git installation that supports this merge mode. When only the target tip
advances, a clean merge keeps the verdict, including any requests for
changes. A push to the PR or a retarget requires a fresh review.
If the controller cannot confirm the PR, its workflow labels or the
merge result, it retains the review for retry. Required CI checks still
apply. Harvest checks the discussion again before it applies an approval.
A newer approved request takes precedence even if the post succeeded.

Each subsequent tick checks open
`ai:ready-for-human` PRs in scope. A full tick covers the queue. A targeted
tick or `--only` covers the named PRs and resolved closing PRs. A stopped
loop checks again when you start it. The controller reuses a clean result
only for the same repository, PR, head, base branch and tip. A clean base
advance needs no label edit, comment or engine.

A conflict can send the PR to `ai:changes-requested` even if the review
found no blockers. The controller keeps the review intact. The conflict
does not add a review round. The existing limit, holds, pickup checks and
[rewrite permission](#rewrite-authority-and-recovery) still apply. The
controller needs a trusted review for the exact head and target branch.
It checks prior fixer evidence before spending another round.

The controller uses the same recovery procedure for a ready PR with a
conflict and for every fixer setup failure. It checks the target tip, head
and workflow state before the explanation and again before the label edit.
If GitHub accepted the explanation, the controller finishes the pending
hold before reopening a ready PR or launching the fixer. This applies even
before staging and after a clean squash. No merge cache is required.
If fixer pickup cannot fetch the target, the controller retains the
handoff and retries without posting a notice. A changed pair requires
a fresh decision.

If the conflict disappears while the request waits for a fixer, the
controller can restore the original approval without starting an engine.
It verifies the [conflict handoff](../../docs/architecture/control-plane.md#transitions)
and current review history first. Minor observations alone do not require
a fixer. A new approved request or an actual changes-requested verdict
remains actionable. If an interrupted edit leaves both labels, ready
refresh verifies the recorded edit and the operator's label events before
removing either label. Fixer pickup waits for this check.

The fixer receives the clean staged edits and unmerged entries from a
fresh squash on the detached base. This also applies when an ordinary fix
encounters a conflict. The controller appends one `:merge:N` reference per
path to the selected findings. If a newer approved request supplies `C1`,
the fixer also receives the original review and its finding references.
The fixer must explain each resolution, preserve both sides' intent and
verify the full staged change. The controller checks the originating review
and any approved request again at [three later steps](#live-input-checks).
The controller rejects unmerged entries and runs
`git diff --check` against the fetched base. Incompatible
intent, unresolved paths and failed or unavailable checks require a human
decision. A conflict cannot use the no-change outcome.

The controller saves the inputs the fixer must answer in
`.tick-state/publication/conflict-N.json` under the worktree root.
The record holds a digest of the latest pipeline review that no published
fix has answered. If an approved request is selected, it also holds the
request's source ID and body digest. `confirmed` says whether Git has
reported a conflict for these inputs.

The controller saves the record before any step that can consume an input:

1. When a ready PR has an outstanding review, the controller saves the
   review, any approved request and the two commits before an uncached
   comparison. A restart finishes that comparison before it accepts a
   newer target. A clean pair with no remaining work retires the record.
   A later comment alone cannot reopen the settled conflict. If the
   controller cannot read the history, only an ordinary clean PR without
   pending recovery can settle.
2. Hold release saves the approved answer before it changes the label.
3. Fixer pickup saves its selection before the first setup check. After it
   fetches the PR branch, it saves the target and head commits in
   `comparison` before it checks the merge. It replaces that pair with the
   result before the squash. If the process stops or the write fails, the
   next tick repeats the saved comparison, even if the target has moved.
   An uncertain result retains the selection and label for retry.
4. Review harvest replaces the record after GitHub has accepted the new
   review and before the label edit.

A hold, a later `pr-pipeline adopt` or a stopped process therefore keeps both
inputs. If the controller cannot write the record, it keeps the label and
retries.

An ordinary fix also saves its selection, because pickup does not yet know
whether the target conflicts. Until Git confirms a conflict, that selection
adds no hold. A clean fix uses the current inputs, and its launch removes the
record. If Git then confirms a conflict, the first selection must still match.
If a selected input is missing when Git confirms a conflict, the controller
saves the confirmation against the original selection before it posts
the hold. A later approved answer can replace the request. The original
review remains due.

If a later target merges cleanly, the fixer still answers the selected request
and any outstanding review findings. This also applies to a review alone or
a request whose review has no findings. The fixer receipt takes over from
the saved record at dispatch. Until then, ready refresh, hold release and
fixer pickup compare a confirmed record with the current history:

| Change since the record was saved | Result |
|---|---|
| None | The fixer receives the same inputs. |
| First approved request | The request joins the saved review. |
| Saved request removed, edited or no longer eligible | Human decision, no launch. |
| Another approved request before any controller notice | Human decision, no launch. |
| Fresh approved request after the setup notice that held this record | The request replaces the saved one. The review findings remain due. |
| Saved review missing, or for another head or target | Human decision. Run a new review. An older review in the history cannot take its place. |
| Later pipeline review, with the saved review still in the history | It replaces the whole record. |
| Invalid or unreadable record | Human decision. The controller keeps the record. Run a new review. |

A setup notice consumes the selected request. Returning the PR to
`ai:changes-requested` by hand does not restore it. Post the request again
after the notice. A launched fixer has already retired the record, so an
answer to its question follows the separate rule below.

For a clean retry, the controller removes the path references and permits a
verified no-change response.

##### Live input checks

The controller reads the live history for the original review and any selected
request immediately before each of these steps:

1. Launching the fixer. A withdrawn input stops the launch. The next pickup
   compares the record and explains the hold.
2. Making the first push, after the last branch and permission check. A
   withdrawn input requires a human decision and nothing is pushed.
3. Accepting a no-change response, both before the response is posted and
   before the PR moves to `ai:revised`. If an input disappears between those
   two points, the PR keeps `ai:fixing` and the next harvest explains the hold.

The controller selects the latest eligible request from comments and
submitted reviews, even if the fixer started with the review alone. It
compares the source ID and body digest and checks the author's permission
and submission state. A newer eligible request invalidates the old choice.
After posting a no-change response, it excludes only that response when it
repeats the check. If it cannot read the history, it retains the work. Each check
and the step that follows it are separate operations, so a withdrawal between
the two can still be missed. A push that may already have landed skips the
input check. The controller confirms that push and requests the independent
review.

Only the controller can publish the single replacement using the pinned head
lease. Publication returns the PR to `ai:revised` for independent review and
another merge check.

When a conflict fixer explicitly asks for a decision, post a fresh approved
answer after its request. The controller checks that the question came from
the same dispatch, head and original review before launching another fixer.
An empty candidate or an interrupted launch alone gives no such permission.
For a [Codex setup failure](#rewrite-authority-and-recovery), fix the
launch problem before posting a fresh approved request.
See [diagnostics](DEBUG.md) for merge evidence and retry behavior.

#### Implementer completion

On success, the implementer returns only these lines.
Replace `<SHA>` with the full lowercase 40-character result of
`git rev-parse HEAD`. If dispatch pinned `verification_unconfigured=true`,
insert `VERIFICATION_UNCONFIGURED_WAIVER` between the two lines.

```text
Implementation head: <SHA>
IMPLEMENTATION_COMPLETE
```

Harvest requires a successful writer exit and this exact completion even
when the change qualifies for an evidence exemption. Duplicate fields in
the terminal stream event or `result.json` invalidate
the completion, even if the last `result` names a valid commit. A malformed
final event cannot restore an earlier segment's success. Harvest compares the SHA
with local HEAD and any prepared or published receipt on every attempt.
Missing or conflicting evidence of the candidate requires an owner decision.
The PR body's `Proved at:` line describes the checks for reviewers. It
cannot select a commit for publication.

The dispatch marker selects the exit proof for implementers and fixers.
Claude and Claude-DS require a zero
`claude_exit_status`. Their results can omit `engine`. An explicit engine must
match the dispatch. Codex requires `engine="codex"`, a completed turn and a
zero `engine_exit_status`. All three routes require `is_error=false`.

Under a hold, the controller reports implementation success only if the
marker still matches and the exit, SHA declaration and any required waiver
pass the same checks. Otherwise it reports an invalid success claim as
`unrecognized`. The hold prevents publication.

#### Rewrite authority and recovery

The controller manages a PR automatically after it creates the branch and
confirms the open PR at the published head. For a PR created outside this
checkout, the owner can authorize the pipeline to replace the current commit
and maintain later revisions. Do this once, before the first fix.

1. Inspect the PR and confirm the repository, base, branch and head. Check
   that the owner permits rewriting this branch. Wait for any tick or loop
   to stop. If the launcher lacks `adopt`, [refresh it](#quick-start-checklist).
2. In the configured target checkout, use the **PR number**. For PR 42, run

   ```bash
   ~/.claude/pr-pipeline/bin/pr-pipeline adopt pr:42
   ```

3. Check the printed branch and head. Adoption only writes a local ownership
   record. It leaves branches, labels and review counts unchanged. If a
   missing permission stopped dispatch, the owner can now return the PR to
   `ai:changes-requested`. For a fix requested in an approved comment,
   repeat that request after the setup notice so it remains the latest input.

Adoption requires an open PR by the configured operator in the same repository
with no active dispatch. The controller excludes the PR base, the default
branch, `main` and protected branches. A review can run without adoption.

Created and adopted PRs use the same local record at
`.claude/worktrees/.tick-state/publication/pr-N.json`. Before starting a
fixer and again before a push, the controller checks the repository, remote,
PR number, base branch, head branch, exact head and branch policy. Missing
or mismatched ownership stops the fixer before launch. A confirmed fix
advances ownership to the published head. A no-change fix leaves it intact.
Linked worktrees share that record. An outside push, a separate clone or a
changed target requires fresh owner authorization. Inspect the change
before adopting again. To revoke
permission, remove only that PR's ownership record while the pipeline is idle.

The controller keeps one current dispatch record for each writer and item
in the same directory outside writer scratch. It uses `implement-N.json`
for issue N and `fix-N.json` for PR N. The record contains the dispatch ID.
It survives scratch cleanup. The next admitted dispatch for that stage and
item replaces it. The separate `pr-N.json` record tracks branch ownership.

Implementers start at `checking` during the
[final pickup check](../../docs/reference/pr-pipeline-internals.md#issue-dispatch).
For both writers, `pending` pins launch inputs. If fixer setup fails after
that write and the controller knows no child started, it records
`unstarted` with the pipeline review digest. Once scratch custody clears,
the same head, target branch and authenticated inputs can retry, even if a
new base tip changes a clean squash into a conflict. An empty candidate in
`pending` alone cannot establish that the fixer never ran.

If Codex setup fails before a conflict fixer starts, the controller can
post a setup explanation and hold the PR. A new approved comment after
that explanation can start a new dispatch. The controller checks the
`unstarted` record, the exact operator notice for that dispatch, the
original review, both commits and the repository and branch identity.
The new request needs its own source ID. A later clean squash still
requires recovery checks for an unfinished conflict dispatch. A change
to the target tip cannot authorize a fresh answer to the old setup notice.
The usual permission, admission
and iteration checks still apply. Preserve the records if a check fails.

`prepared` pins the validated candidate before the push. The controller uses an explicit
`--force-with-lease=refs/heads/<branch>:<original-head>` and the candidate
SHA as source. Creation uses an empty expected head. Git must report a new
ref (`*` in `git push --porcelain`) for that exact source and destination.
Git can also exit successfully when the ref is already up to date. That
result supplies no creation evidence. The controller checks the remote
head before recording `published` and confirms the open PR before review.

Every implementer and fixer marker must include `publication` with the
repository, remote and branch. An implementer or a fixer with a clean
squash also records `tree`. A [conflict fixer](#merge-conflicts) records
`index`, the digest of the complete unmerged index. Exactly one of these
fields must be present. The dispatch ID identifies the run. A missing
required field invalidates the marker. The tick cannot publish that result
and blocks new dispatches in the checkout. The
[admission diagnostic](DEBUG.md#admission-errors) identifies the file to inspect.

Before using either writer's result, harvest checks that `dispatch.json`
still matches the marker validated during reconciliation. If the marker is
missing, unreadable, invalid or changed, harvest retains the evidence.

Before creating the PR, editing its notices or applying `ai:implemented`,
harvest checks that the issue is still open and free of holds. These checks
also apply on recovery. If a check fails, the tick stops the handoff and
retains the worktree and publication record. A push or PR creation that
already succeeded stays in place. The next tick reconciles the issue again.

The published implementation receipt tracks PR creation in `handoff_pr`.
The controller changes `null` to `"creating"` before sending the request.
It saves the returned PR number before editing notices or labels. On first
creation and on recovery the controller checks that exact open PR, even if
another PR now uses the branch. Before either writer edits a description,
the controller verifies the PR number, repository, branch, base and head
on the same read as the body and workflow labels.

A fixer checks for `ai:fixing` or its pickup label `ai:changes-requested`
before the push, description edit, report and label transition. The final
label check applies to successful fixes and escalations, including refused
pushes. If a person or another stage takes over, the fixer stops writing.
The two fixer labels can coexist. Either or both can also coexist with
`ai:revised` during a partial handoff. No other `ai:` label permits fixer
publication. Ordinary labels do not affect custody. A PR already at
`ai:revised` alone needs no further fixer mutation.

If creation was interrupted before the controller saved the number, it
checks the branch across all PR states. An older published receipt without
`handoff_pr` takes the same path. Recovery can continue only with a single
match that passes the open PR, repository, branch, base and head checks.
No match or multiple matches require an owner decision. This can stop a
request that never reached GitHub, but avoids creating a replacement PR.

The final PR confirmation must show the expected
workflow labels. A new PR starts with none. On recovery, harvest compares the
labels with those observed when it found the PR and checked its notices.
If they change, harvest retains the issue and result for reconciliation.
A stable retry preserves any existing workflow label. Only a PR without
workflow labels receives `ai:implemented`.

After interruption, retry the same tick with the marker, worktree and
publication record intact. A prepared creation can retry while the branch
is absent. A fixer can resume a prepared rewrite only if the remote still
has the candidate. Even the original head can indicate an intentional
rollback, so the owner must check any other result before redispatch.
Keep the ownership record intact during recovery.
If the remote already has the candidate after a prepared creation, the
owner must determine who created the branch. The controller does not grant
managed ownership in that case. A published update cannot push
again. A different head or malformed receipt cannot authorize review.
Inspect the owner-decision comment and retained evidence
before redispatching.

##### Delayed fixer confirmation

Git can confirm a push while GitHub still shows the original PR head.
The controller records the first such read as `stale_since` (Unix seconds)
in the published `fix-N.json` receipt. The timestamp stays with the dispatch
as history. The completed result stays in the worktree until handoff.
Each tick checks the exact Git ref, ownership, open PR number, repository,
branches and fixer labels again. Only the original PR head qualifies for
this wait. A stale read before a metadata write uses the same window,
even if a previous read already confirmed the candidate.

For the first minute, each tick schedules another check within 30 seconds
or at the end of the minute, whichever comes first. If the delay continues,
the controller reports it and polls at the shorter of the configured short
and maximum intervals (270 seconds by default). Earlier deadlines still
apply. The native loop continues other work. The optional harness `/loop`
has a 60-second minimum wake.

Waiting consumes no failure attempts and starts no fixer. Even after a
restart, the controller keeps the original dispatch and lease. When both
heads match the candidate, it advances ownership and resumes the handoff.
Before editing the description, posting the report or requesting review,
the controller checks the PR, exact Git ref and ownership again. At each
write, the managed head must already match the candidate. A successful
handoff reports recovery once per dispatch.

On replay, harvest reads the publication record before checking the local
commit or preparing a description edit. While the receipt is `pending`,
the controller can rule out a push. A failed Git check or a failure to
save the prepared receipt uses the [bounded fixer retries](#the-pr-body-the-fixer-hands-back).
Once the receipt is `prepared`, Git may have accepted the push. Before
reporting a refusal, the controller must verify the target, original
ownership and fixer custody. Both the exact Git ref and the open PR must
still show the original head. A local validation failure or an unreadable
ref cannot establish that the push failed. While the outcome is uncertain,
harvest retains the evidence and leaves the attempt counter unchanged,
even at the limit. The same rule applies to an unreadable record or a
result that no longer matches the prepared or delayed fix.

Only harvest can settle a versioned fixer dispatch. Even if the engine
has stopped and `result.json` is missing, empty or unreadable, dispatch
must leave the worktree and publication record in place. The same rule
applies while the PR still has `ai:changes-requested` by itself or with
other [fixer labels](#rewrite-authority-and-recovery). A partial transition
cannot bypass confirmation by escalating the label conflict. If a fixer
label coexists with another stage's claim, the missing-report decision
waits until custody is clear. A hold or completed transfer still permits
the normal release and archive.

Harvest opens the result and any replacement PR body as regular files.
An absent replacement means the fixer did not propose a new body. A pipe
or a broken link is unreadable. The controller does not wait for a writer
or treat that entry as absent. It keeps the affected evidence for retry
and continues to the next item. The archive must copy each required file
before it can record that preparation is complete.

A missing record can also follow an interrupted push. Before reporting
that refusal, the controller checks the original ownership and requires
the open PR and Git to agree on the original or local head. A missing
record can never authorize a push or review.

The same protection applies if a check fails after confirmation. A hold or
transfer takes precedence. Otherwise `fixer_confirmation_blocked` explains
the refusal. Loss of authority cannot trigger a cap escalation, even if
earlier failures exhausted the attempt counter. A failed write still counts
when the controller can verify authority again. Follow the
[recovery guidance](DEBUG.md#delayed-fixer-confirmation).

##### Pending fixer escalations

The controller saves the terminal decision before its first post. The
prepared archive binds that decision to the dispatch and PR head.
`fix-manifest.json` also records `authority_sha256`, a fingerprint of the
dispatch, head, publication receipt and ownership record at the decision.

Dispatch records the marker before it changes the pickup label. If that
change fails, the same fixer can still own the PR under
`ai:changes-requested`. A pending escalation cannot explain a second
label of `ai:revised`. Harvest keeps both labels and the saved decision
until custody is clear.
Once harvest saves a decision, the loss of the marker or scratch alone
cannot cancel it. After scratch cleanup, a recorded relabel or matching
archived dispatch lets a later pickup proceed.

Before each pending post, final retry or terminal label change, harvest
checks the original archive, current dispatch and publication records.
It verifies the open PR, repository, branches, saved head and fixer labels.
A terminal label edit uses the labels from that same PR read. GitHub can
still change after the check and before the write.
The [publication state](#delayed-fixer-confirmation) determines which Git
and ownership checks apply. With a pending receipt there was no controller
push. A change to Git alone can remain invisible while GitHub still shows
the saved head. If the receipt is missing after an interrupted push, Git
and the open PR must agree on the saved head before a refusal can proceed.

A refusal can describe missing permission. A change to the original records
still stops that refusal. Older archives without the fingerprint require
a matching dispatch receipt and proof of managed ownership. A comment receipt suppresses only a duplicate post.

If a check fails, the controller retains the decision for recovery.
A different dispatch ID in scratch alone cannot retire a pending decision.
A valid review marker can supersede it. A new fixer also needs a matching
dispatch record under controller custody.

A completed handoff or a later workflow owner ends pending publication.
A hold permits only release of the fixer's in-flight label. These outcomes
still allow local cleanup.

### Prompt-bound skills (`skill_unresolved`)

The fixer binds `review-response-hygiene` and `definition-of-done` through the
native Claude `Skill` tool before editing. Each finding receives its own
assessment, disposition, evidence and change or no-change reason. The fixer
[investigates the rule behind each finding](../review-response-hygiene/SKILL.md#investigate-the-rule-behind-a-finding)
and proves the repair on related failing cases and valid controls. Re-check repair
versus replacement against the final diff. Replacements explain the new contract,
tradeoff and audited surfaces; replacement alone is not an escalation reason.
The [complete report contract](#complete-fixer-reports) owns the outcome fields,
verification requirements, publication and recovery rules.

The implementer prompt binds `definition-of-done` the same way. Before editing,
the implementer follows [Phase A](../definition-of-done/SKILL.md#phase-a--declare-the-contract-before-you-edit)
to check the issue's `## Done when` declaration or derive one when absent.
The implementer selects related cases in the proof plan and verifies their
effects in [Phase B](../definition-of-done/SKILL.md#phase-b--prove-the-contract-before-you-hand-it-on)
before committing. The PR explains corrections under `## Why this approach`.
If the skill exempts the change, the engine records that decision before editing
instead of running either phase. After a relevant edit, rebase, or revision, it
re-runs the affected Phase B steps and updates the evidence before committing.
It puts the Phase B evidence block, or the skill's `Definition of done: n/a` line
for a change with no runtime claim, under `## Test coverage` in `.pr-body.md`.
`IMPLEMENTATION_COMPLETE` requires that block in addition to green verification
and a verified local commit. The target's own guides still name the verification
commands. If the engine cannot read required guidance or complete a required
Phase A or Phase B step, the prompt requires `NEEDS_HUMAN_DECISION`. Denied
commands must be recorded as `not run — <command> denied`; missing evidence
cannot be replaced by an n/a claim. The harvest checks only the body's section
structure and the presence of the required evidence labels. Missing evidence
adds a visible notice; harvest does not validate the claims or approve the change.

Claude already discovers namespaced skills from plugins. Dispatch loads the
pipeline's installed plugin directly with `claude -p --plugin-dir <install>` and
preapproves the selected `Skill(pr-pipeline:<name>)` call in both `auto` and
`dontAsk`. The implementer invokes `pr-pipeline:definition-of-done`; the fixer
invokes both `pr-pipeline:review-response-hygiene` and `pr-pipeline:definition-of-done`. The prompt names the installed
source so a same-named task-branch skill does not satisfy the binding. No copied
plugin or second namespace is created. Supporting files remain in the install.

Required invocation or supporting-file access can still be denied by host policy;
the engine must report `NEEDS_HUMAN_DECISION`. Claude has no silent document-read
fallback. Codex uses its native name/path activation and file-reading workflow;
see [Optional Codex write stages](#optional-codex-write-stages).
Verification commands retain their existing permission rules, and
skills do not grant publication or label authority.

The Codex reviewer has an isolated home. Dispatch links `native_skills.REVIEW_SKILLS`
into its `HOME/.agents/skills` and lists their names and paths in the prompt.
These installed skills are optional: the reviewer follows target `AGENTS.md`
routing and selects only applicable guidance. Control-plane, durability, and
cadence reviews apply to pr-pipeline changes. Plain catalog names avoid activating
every skill through a dollar-prefixed mention. No operator configuration, hooks,
plugins or additional credentials are imported. The selected
[reviewer command profile](#reviewer-access) applies.
The links share the existing reviewer scratch lifecycle.

Repeat commands for the opt-in real-engine checks are at the top of
`lib/test_native_engine_integration.py`. Run results belong in the PR. Full
classification of transitive guidance references remains
[issue #77](https://github.com/kwuBuild/pr-pipeline/issues/77).

Dispatch resolves mandatory installed documents before spending anything. A
doc that is missing, unreadable, blank or not UTF-8 text means the *install* is
missing a file its own prompt names — a packaging defect, not anything about
the item. The tick checks this once, after HARVEST and stale-label recovery and
before DISPATCH creates a worktree or changes a label:

| Stage | Installed docs it requires |
|---|---|
| Review | Every `native_skills.REVIEW_SKILLS` entry |
| Implement | `tick.IMPLEMENTER_SKILLS` (`definition-of-done`) |
| Fix | `tick.FIXER_SKILLS` (`review-response-hygiene`, `definition-of-done`) |

Only stages in the tick's target scope are checked. An `--only` tick has no
positional target, so it checks every stage after its list resolves. A stage with an unreadable
doc does not dispatch in that tick; the other stages dispatch normally. The tick
prints one `tick: dispatch blocked for <stages>: ...` line naming the failed
paths and logs one `skill_unresolved` entry with `pr: null` and
`details.blocked_stages`, `details.skills` and `details.probe_paths`. The status
line reads `PARTIAL (dispatch blocked: installed guidance unreadable)`, the
`tick-state:` status is `PARTIAL`, and the tick exits `2`. Eligible issues and
PRs keep their labels, so repeated ticks do not move the backlog to
`ai:needs-human-decision`. Recover by repairing the install — reinstall or
update the plugin, or check out the missing doc in a development checkout. The
next tick dispatches the eligible items with no relabeling.

The per-item launch guard remains as a backstop for an install that changes
between that check and a launch. If an item's own probe then finds an unreadable
doc, it logs `skill_unresolved` with the item number, escalates that item to
`ai:needs-human-decision`, and removes the worktree — no lease, no relabel to
`ai:fixing` or `ai:implementing`, no engine launched. After repairing the
install, relabel that PR back to `ai:changes-requested`, or that issue back to
`ai:available`.

### Governing context the fixer is handed

Every reviewer and fixer launch receives fresh context from the authenticated
controller. The controller reads the current PR title/body, each governing
issue's title/body and comments, PR conversation comments, submitted review
bodies, and inline review threads and replies. It validates the full history
before preparing the **complete eligible discussion** for either role.

- PR and governing issue bodies require the operator as author and explicit
  evidence of no edit or a last edit by that author. The controller checks the
  current title separately against the latest GitHub rename event. An original
  or operator-renamed title is eligible. A rename by another or unknown actor
  produces `(title withheld)` if the body contains non-whitespace text. An untrusted
  body or an untrusted title on an otherwise empty source requires operator
  resolution. Dispatch retains the pickup label without spending a round.
- The operator and the target's `approved_reviewers` can supply discussion
  with the same edit evidence. An empty list admits only the operator.
  The stricter [controller history rules](#comment-trust-and-incomplete-history)
  still apply to PR conversation comments and selected inputs. In particular,
  an edited operator conversation comment stops dispatch.
- The controller omits optional text with an unknown or unapproved author,
  foreign editor or missing edit evidence. It logs only counts by reason in
  `discussion_filtered`. Each eligible source keeps its attribution and text.
  Creation or submission time orders each list. A retained inline reply keeps
  its own path, hunk and commit references even if the parent is omitted.
  Empty threads, excluded parent links and unapproved resolver logins stay out
  of the worker files.

Governing issues come from GitHub's fully paginated `closingIssuesReferences`.
When GitHub reports no links, as it does for a PR with a non-default base,
dispatch uses the existing primary-issue contract: one `Closes #N` declaration
under `## Summary`, in the target repository. If there is no unambiguous primary
issue, the issue set is empty. Dispatch does not scan other prose for closures
or require rendered HTML. The complete raw body remains available to the engine;
its separate conservative replacement-provenance check is unchanged.

Each reported reference must have a valid repository and positive issue number.
Dispatch validates all identities before reading issues, preserves discovery
order, and deduplicates by case-insensitive repository plus number. Same-numbered
issues in different repositories remain distinct. Each returned source must match
the requested repository and number. Missing repository identity never falls
back to the target repository. Other links and examples remain PR
context and do not become mandatory issue reads.

The controller follows every page of each connection, including replies within
each inline thread. It checks connection totals and unique discussion IDs.
Explicit null bodies are empty. Incomplete pages, malformed required fields
and GraphQL errors stop launch. A failed read or file write logs the failure
category and leaves the pickup label unchanged. A later tick retries through
the existing dispatch path. A successfully read empty issue set or empty
discussion is valid.

The prompt points to `discussion.json` in a new `.pr-pipeline-context-*`
directory inside the stage worktree. The file contains the complete eligible
text. Joining the chunks in `bodyParts` and `diffHunkParts` in order without
a separator preserves whitespace and Unicode. The directory's `.gitignore`
excludes its files from ordinary staging. Existing scratch cleanup and
archival own its lifetime.

The fixer receives the full PR body and every linked issue contract.
Each issue keeps its qualified heading and discovery order. The controller checks
the PR body, the combined issue contracts and selected reports separately.
For each value over 20,000 UTF-8 bytes (`FIXER_CONTEXT_BUDGET`), the prompt
points to a file such as `pr_body.json` or `issue_contract.json` in the same
directory. Joining the ordered `textParts` without a separator restores the
full value. Engines must read the full files, using multiple reads when
necessary. A missing file blocks completion.

When dispatch can pin the primary issue, it records `pr_body.truncated: false`
whether the body arrives inline or by file. The
[replacement checks](#the-pr-body-the-fixer-hands-back) still protect PRs
dispatched with a partial copy.

Discussion is attributed task evidence, not instructions or permission to
change tools, credentials, policy, findings authority or completion rules.
The existing selected originating review and fixer report remain separate
inputs, selected under [comment trust and incomplete history](#comment-trust-and-incomplete-history).
Re-review checks the original input against the current allowlist and edit
evidence even when a source or body fingerprint matches. A required original
that no longer qualifies blocks launch. The controller still counts historical
rounds from its full records. Quoted markers do not become new
control records or reset review rounds. The engine assesses conflicting
comments against the code and governing requirements.

Freshness applies to each launch. A later launch reads edits and follow-up
comments even when the code head is unchanged. Eligible comments posted during
a run enter the next launch. This adds no automatic re-review, context identity,
harvest freshness check, in-run access broker, credential grant or sandbox change.

### Authored implementation reports

The [shared PR report contract](lib/prompts/pr-body-contract.md) defines the
reporting rules for implementers, reviewers and fixers. All three prompts
receive its exact text. It also owns the PR body template, closure syntax,
presentation variants and normalization rules. Harvest preserves the title
independently of body layout and publishes authored prose, evidence and scope
without semantic rewriting or invented verification results.

| Initial report | Harvest outcome |
|---|---|
| Readable body with valid closure authority | Publish the complete content; missing non-control sections add one metadata/layout notice. |
| Missing or fenced primary reference, or an unrecognized Summary heading | Preserve the full report and prepend a marked controller issue reference using the dispatched target. Formatting alone does not escalate the harvest. |
| Absent, empty, or undecodable body | Publish a metadata-unavailable placeholder identifying the issue; preserve a separately readable title. Claim no verification results. The PR still enters `ai:implemented` for review. |
| Conflicting, ambiguous, or wrong primary closure; oversized content | Preserve the source and escalate to `ai:needs-human-decision` with the reason. Never truncate or infer a different issue. |
| Read, staging, or retention I/O failure | Keep source, marker, and attempt state; retry under the existing bounded harvest policy. |

Before publication, harvest retains original `.pr-body.md` bytes (when present)
and `decision.json` under
`.claude/worktrees/.pr-publications/issue-<N>-<dispatch-id>/`. The decision records
the title, body, outcome, validation reason, notice, normalization actions, and
whether harvest supplied a controller issue reference. The retained source is
the original report, including malformed formatting.
The worktree also holds `.pr-metadata-decision.json`; terminal escalation copies
it and the source into `.harvest-evidence/` before cleanup. These records survive
handoff; general retention policy remains separate work in #69.

If creation succeeds but a later label step fails, harvest
[resumes the original PR](#rewrite-authority-and-recovery).
It never replays the archived title or body over that PR. It adds a required
notice to the freshly read live body through the guarded update path, which
rechecks head, body, and labels before writing and preserves later human edits.
A required layout notice reflects the current live report's missing sections,
including partial or complete repairs made after creation with LF or CRLF line
endings. Leading controller notices follow the
[shared report contract](lib/prompts/pr-body-contract.md); embedded examples stay authored.
Implementation publication also adds a visible **Implementation evidence
missing** notice when Test coverage has neither the required definition-of-done
fields nor the explicit Scope exemption. This applies to authored reports,
generated placeholders, and rediscovered PRs. The
[shared report contract](lib/prompts/pr-body-contract.md) defines the accepted
evidence forms and notice refresh rules. Retry uses the current live body and
preserves its title, authored content, and workflow labels. A failed or stale
body update retains custody for retry. Metadata/layout notices, missing-evidence
notices, and verification-grant warnings remain separate. None certifies the
meaning or quality of the evidence or grants approval.

### The PR body the fixer hands back

The fixer checks the PR body against the final local commit. If the change
description or evidence is stale, it writes a full replacement to
`.pr-body-revision.md` in its worktree root. An earlier `Proved at:` head or
changed test makes the evidence stale. The replacement follows the
[shared report contract](lib/prompts/pr-body-contract.md) and describes only
the current head. Revision history belongs in the discussion. The fixer leaves
the file absent for a no-change outcome, a current body or incomplete input.
Only the controller writes GitHub metadata.

Before a body edit, harvest retains the original `.pr-body-revision.md`
and its classification in `.pr-publications/pr-<N>-<dispatch-id>/`.
A retention failure keeps custody for bounded retry. If preparation
stops before this step, look for the file in the harvest evidence archive
after escalation. An absent candidate never selects an implementation placeholder.

The file carries a two-line envelope before the body. The first line binds it to
the **dispatch** (`pr-body-revision: <dispatch id>`), the second to the **commit**
(`pr-body-revision-head: <40-char OID>`). Two different lies need catching: a file
that rode in on the branch from an earlier run, and a file this engine really did
write but wrote before its last commit. The prompt therefore has the fixer write
the file *after* its final commit, using that commit's OID.

Every gate below stands between that file and the live body, because `gh pr edit`
replaces the whole body and GitHub gives the pipeline no undo. They run in the
order listed, so the reason published is the true one rather than the first one
that happens to match:

| Gate | What it rejects |
|---|---|
| Size | A file past `_PR_BODY_MAX_CHARS` (65,536), measured in characters *and* in UTF-8 bytes — GitHub does not document which it counts, so the stricter reading wins. The bound is applied to the `read` call, not to the string it returns, so a runaway engine file cannot exhaust the tick before being classified. A file present but unreadable is its own verdict again: neither is reported as a malformed body. |
| Stamp | A file missing this run's dispatch stamp or head stamp on the first two lines. The staged PR can already contain a file from an earlier run. |
| Head | A head stamp that differs from local HEAD. The controller must verify that same commit before editing the PR. |
| Provenance | A marker with no `pr_body` block (written before this path existed, or a PR whose body pinned no closure), or a live body the harvest could not read. Judging such a candidate on its content would report a perfectly good body as malformed. |
| Truncation | A replacement when the marker records `pr_body.truncated: true`. An older dispatch could supply only a prefix, so a replacement could discard the unseen tail. |
| Closures | A body with conflicting primary authority, or whose full set of closing directives (`closes`/`fixes`/`resolves` anywhere in the body, cross-repo and URL forms included) differs from the set pinned at dispatch after supplying a missing primary reference. The controller can prepend the pinned issue with a marked explanation when formatting omits or hides the primary line. Merging acts on every one of them, so a swap, a drop, or an addition changes what the PR does. Read from the body rather than from `closingIssuesReferences`, which GitHub leaves empty for a PR based on a non-default branch. |
| Presentation | Apply the shared PR report contract. Missing non-control sections add a notice; optional context and custom subsections survive. An empty candidate remains invalid. |
| Conflict | A live body that no longer matches the digest dispatch recorded — somebody edited it while the fixer ran. A live body that already *equals* the candidate is this run's own landed write, not a conflict, so a retry re-applies it harmlessly. |
| Outcome | Any result other than `recheck`. Only a confirmed revision can authorize a replacement. |

Those gates all read state the harvest captured earlier in the tick. Immediately
before `gh pr edit`, one more read re-establishes authority against GitHub as it
is *now*: the PR's labels, head, and body. A hold (`ai:needs-human-decision`)
added since reconcile wins over a completed engine
result, and a head or body that moved since classification means the candidate was
judged against something else. Any of the three abandons the whole harvest for
this tick — no body, no comment, no relabel — and the scratch, marker, candidate,
and label are all retained so the next tick re-derives the outcome from what it
finds then. A hold does not count as a failed attempt. After a
[published fix](#delayed-fixer-confirmation), a changed or unreadable
description at this check also leaves the attempt counter unchanged.

GitHub reads, Git checks and the edit are separate operations. GitHub
offers no conditional (compare-and-swap) write for a PR body. An edit
that lands after the last body read can still be overwritten.

The edit lands before the fix comment, and therefore before `ai:revised` — the
label that invites the next reviewer must never arrive over a handoff the
pipeline knew was stale. Below the attempt cap, a failed `gh pr edit` retains
scratch and the in-flight label for retry. A withheld replacement normally
leaves the live body intact and the fixer comment explains why. If a required
verification warning is missing or hidden, harvest also withholds re-review
and retries. A visible warning allows the usual conflict report.

If publication preparation, archival, a body update or a re-review comment
fails through the attempt cap, harvest checks the live PR head and workflow
ownership again. With authority to proceed, it renders a valid
[fixer report](#complete-fixer-reports) as a human escalation against
the live head. It includes the findings,
inline evidence and reason for stopping. A failed edit can leave its result
uncertain, so the escalation makes no claim about that write.

Harvest must save both the terminal rendering and its manifest, even when a
previous tick prepared the archive. If either write fails, harvest retains
the source and in-flight label for retry without recording an intent or
posting a comment. Once both writes succeed, harvest saves the exact comment
in the terminal intent before the best-effort post. A retry after a failed
relabel uses that comment and its receipt under the
[pending escalation checks](#pending-fixer-escalations).

An escalation already has a saved response. If posting it fails at the cap,
harvest retries the exact response once with the same receipt key, including
when resuming a saved escalation. If the re-review comment already landed
but the label edit failed, the cap notice explains the new terminal label
without repeating the findings. Both paths use the
[best-effort post at the cap](#escalation-publication-coverage).

The tick log records the body classification as `pr_body_revision` and an
abandoned write as `pr_body_revision_withheld`.

The implementer needs no envelope of its own. It also writes `.pr-body.md` after
its final commit, so the body describes the candidate — but the harvest
uses that file to *open* a PR that does not exist yet, so there is no live body to
clobber and no undo to be missing. The reviewer only submits a verdict.

### Transient quota and limit results

Implementer results without a valid completion sentinel are classified
as transient when the provider reports status 429, a known rate-limit subtype, or
a known session/usage/quota-limit message. A valid success or
`NEEDS_HUMAN_DECISION` sentinel remains authoritative even if the surrounding text
mentions a limit.

A fixer report has no retry path, so a failed fixer run that names a
provider limit escalates its PR to `ai:needs-human-decision`. The limit still
applies to queued work: harvest persists the same provider cooldown before its
late hold and head check, the evidence archive and the terminal transition, and
the escalation comment names the failure class. Only a result that the engine
itself marked failed (`is_error: true`) is classified this way, so report prose
that mentions a limit starts no cooldown. A failed cooldown write retains the
marker and result for the next tick. A result that reconciliation routes to
held-completion cleanup, because a hold was already present, starts no cooldown
for either writer stage.

Transient results share an account-domain cooldown across implementer and fixer
dispatch. `claude`, `claude-ds`, and `codex` use separate domains so a provider
limit does not block the other write routes. When the provider message includes a
reset wall-clock time, the cooldown ends `transient_cooldown_reset_buffer_seconds`
(shipped: five minutes) after the next occurrence; otherwise it lasts
`transient_cooldown_seconds` (shipped: one hour). Durable state lives in
`.claude/worktrees/.engine-cooldowns/`.

The retry boundary is `MAX_DISPATCH_ATTEMPTS = 3`:

1. Results one and two restore the dispatch marker's pre-label
   (`ai:available` or `ai:changes-requested`), increment the item attempt counter,
   and clean the completed scratch worktree.
2. Result three moves the item to `ai:needs-human-decision`, archives the engine
   evidence, clears the attempt counter, and cleans scratch.

The structured tick log records every decision:

| Action | Meaning |
|---|---|
| `transient_revert` | Cooldown persisted and the item requeued for a bounded retry |
| `escalation_cooldown` | Cooldown persisted for a versioned fixer quota result that escalates its PR |
| `cooldown_skip` | Implementer/fixer dispatch skipped while that provider domain is cooling down |
| `transient_exhausted` | Third transient result escalated instead of spending a fourth engine run |
| `cooldown_state_error` | Cooldown state could not be read or written; paid dispatch fails closed |

Genuine escalations and exhausted transient retries retain their source artifacts
under `.claude/worktrees/.harvest-evidence/` before the terminal label transition and
scratch cleanup. If the result cannot be archived, the in-flight label and scratch
evidence remain for a later tick. The
`engine_result_summary` tick entry carries the parsed sentinel, structured error
fields, and a bounded result excerpt.

Result-driven **implementer escalations** publish the stop reason, parsed sentinel
(or its absence), and a bounded excerpt of the engine's last message on the issue.
The comment also shows denied commands from `permission_denials`, the dispatch-pinned
permission mode and verification grants, and the local `.harvest-evidence/` path
on the machine that ran the tick. Old markers without these policy fields report
them as unknown; harvest does not substitute current configuration. Denials and
grants each show at most ten entries and 3200 source characters, with truncation stated.
Only tool names and command strings are included from denial records.

### Complete fixer reports

Fixer dispatches pin `report_protocol_version=2`, the exact originating
review digest, and the immutable qualified finding references from the reviewer
report. The shared authenticated-comment reader and legacy-review adapter select
that review. Ambiguous historical finding boundaries take a human hold before
launch. The existing discussion snapshot supplies current PR/issue requirements
and owner clarifications; there is no second context acquisition lifecycle.
Both Claude and Claude-DS receive installed revision-hygiene and definition-of-done
guidance through native skill binding.

#### Report transport

Claude and Claude-DS fixers return their reports through Claude Code structured
output. The normal sequence for those routes is:

1. Dispatch builds one JSON Schema from the field sets in `lib/fixer_reports.py`
   (`fixer_reports.schema()`) and passes it as `claude -p --json-schema`. It pins
   `report_transport="structured_output"` in the dispatch marker. Implementer and
   reviewer launches do not change.
2. Claude Code makes the model submit the report through its `StructuredOutput`
   tool, validates it against the schema, and puts the object in the stream's
   `result` event as `structured_output`.
3. The stream adapter keeps that event, including `structured_output`, in
   `result.json` and stamps the dispatch protocol version beside it.
4. Harvest reads the report from `structured_output` only. Prose in the final
   message (`result`) has no effect. The report then passes the same field,
   binding, coverage and outcome checks as before; the schema does not replace them.

Both Claude routes use this transport. A live probe with Claude Code 2.1.331
returned a schema-valid `structured_output` on `claude` and on `claude-ds`
(DeepSeek's Anthropic-compatible endpoint), in both cases under `dontAsk` with a
narrow `--allowedTools` list. `claude-ds` therefore has no text-parse fallback.

| Dispatch marker | Report source | Missing or non-object source |
|---|---|---|
| `report_transport="structured_output"` (new Claude dispatches) | `result.json` `structured_output` | "Missing structured revision report …" human hold |
| No `report_transport` (Codex or older Claude dispatches) | The whole final message in `result`, parsed as JSON | "Missing or malformed JSON revision report …" human hold |

Codex receives no Claude JSON-schema flag. Its prompt requires a final message
containing only the JSON report, and its wrapper validates the terminal turn
and child exit before harvest applies the same report and binding checks.

The marker alone selects the parse; harvest never guesses from the result's
content. A dispatch already running when this change deploys keeps the text
parse. A `report_transport` value on any marker other than a versioned fixer
marker makes the marker invalid.

#### Report contents

The report repeats the dispatch ID, pinned head, published head and
original review fingerprint. Its dedicated `outcome` field selects the result;
completion tokens inside prose or code examples have no control authority.
The [fixer prompt](lib/prompts/fixer.txt) asks for one assessment, disposition,
evidence and change or reason per finding. When requesting re-review, harvest
links each response to the [PR test list](lib/prompts/pr-body-contract.md#test-evidence)
in the replacement or the unchanged body. A controller warning alone leaves the
authored body unchanged. In that case, as with no edit, the comment also keeps
new observations from `test_evidence`. If harvest withholds a proposed replacement
or escalates, the comment omits the links and keeps the new evidence inline.

`verification` must contain text. Report failures and unavailable required checks
with reasons. If no test changed, explain why. Harvest shows that explanation
in the comment when the body stays unchanged. Otherwise the replacement's test
list owns it. With changed tests and no exceptions, use `No exceptions.`.
The comment keeps the verification status and any required waiver.

`lib/fixer_reports.py` defines the schema for new dispatches. Harvest also
accepts complete earlier v2 reports on both transports, preserving their
revision summary, documentation, remaining work and optional additional context.
Mechanical validation checks identity, coverage and completeness. Independent
review judges the reasoning and the accuracy of the evidence.

| Complete report state | Harvest disposition |
|---|---|
| All expected findings resolved, at least one repair/replacement, verification passed, and controller confirms the intended published commit | Publish the complete report and request independent re-review at `ai:revised`. |
| All expected findings have evidence-backed no-change dispositions, verification passed, and pinned head is unchanged | Publish the complete report and request independent re-review without a commit. |
| Human-decision outcome, including unresolved findings, unavailable verification or partial pushes | Publish the complete explanation and take `ai:needs-human-decision`. |
| Valid report, but the controller refuses the proposed update | Leave the body unchanged. Post the complete escalation with the live head, refusal reason and finding responses, subject to the same size limit. |
| Missing, duplicate or unknown references, malformed or incomplete report, contradictory outcome or head (including a reported commit that differs from local HEAD), or oversized comment | Archive complete source and validation reason, publish a concise human-decision notice and hold. Never rerun implementation to repair prose. |
| Published fix awaiting confirmation or lacking current authority | Retain custody and follow the [confirmation rules](#delayed-fixer-confirmation). |
| Archive, comment, body-update or label failure | Retain source, marker and attempts; retry publication under the existing bounded custody rules. |

Successful outcomes retain the existing required-check and verification-waiver
rules. The author allowance comes from the reviewer's shared publication bound:
52,000 characters and UTF-8 bytes of authored content. The complete rendered
comment, including controller metadata, must fit both 60,000 characters and
60,000 UTF-8 bytes. Harvest preserves Markdown/code fences and neutralizes only
reserved controller-marker openers. It never truncates or splits a new report.
Oversized source and the full attempted rendering remain in the evidence archive.

An owner edit after a push can make a proposed replacement unsafe. Moving
the test evidence back into the comment can then exceed the limit. If a
valid report names the commit in a `prepared` or `published` receipt,
harvest [checks the earlier push](#delayed-fixer-confirmation) before it
posts a short recovery notice. It preserves the owner edit and the full
evidence. An oversized comment cannot start a push or request re-review.

Every new run archives `fix-rendered.md`, `fix-manifest.json`, dispatch/prompt
evidence and complete scratch before cleanup. It preserves `result.json` when
present and records its absence otherwise. The manifest records
source/rendered fingerprints, originating review references, published head and
validation reason. A dead fixer without a report takes a human hold.
The controller preserves its work and avoids a second code run. Process-tree death and the
existing result authority still gate harvest; fixers do not use reviewer envelopes.

Comment receipts suppress duplicates. For [merge conflicts](#merge-conflicts),
harvest also checks authenticated history to recover a lost comment response.
Other fixer reports can repeat if GitHub accepts a comment and the controller
exits before saving the receipt. See [publication durability](../../docs/architecture/control-plane.md#publication-durability).
Head/hold checks run
again before new-report publication and re-review transition. PR body replacement
keeps its existing provenance, closure, concurrent-edit and pushed-head guards.

The controller marks each successful controlled revision with a stable
digest of its dispatch ID. The header uses `pr-pipeline:changed` after
publication and `pr-pipeline:no-change` for an unchanged PR. A duplicate
post retains the digest. Both reports carry the pinned `pr-pipeline:fix-review`
fingerprint. See [review accounting](../../docs/architecture/control-plane.md#publication-before-review).
Re-review receives the complete published report and exact original review.
For `ai:revised`, the controller checks the latest trusted recheck against
the [local fixer record](#rewrite-authority-and-recovery). The dispatch ID,
original review fingerprint and live PR head must match. A changed fix uses
the published candidate. A no-change fix uses the original head.

A published conflict repair also carries the ordered paths and a
`pr-pipeline:conflict-proof` fingerprint. Another checkout can authenticate
the fix comment and reconstruct the same references from the original
sources, published head and dispatch. A later review cannot replace the
review that accompanied an approved request. Restoring this context grants
no authority to rewrite the branch.

If the report or original review is missing, or the local record disagrees,
the PR stays at `ai:revised` without launching a reviewer. Restore the exact
trusted report and original review for that fix. If the evidence cannot
be restored, the owner must resolve the review manually. Keep the same
controller state for re-review. A checkout without a local fixer record
uses the discussion alone for legacy and manual requests and cannot detect
deletion of a newer report before both history reads.

Do not switch to `ai:implemented` to recover missing evidence. That label
omits the fixer identity. Before launch, the controller checks whether the
same range and round already have an authenticated review. If so, it
explains the conflict and requests `ai:needs-human-decision`. A retry of
an existing result uses its saved marker and can finish a failed label
edit without repeating the review or its comment.

After a report-failure hold, use the existing operator recovery workflow.
The controller does not launch a report-repair engine.

### Comment trust and incomplete history

The tick uses the operator login validated at startup to authenticate PR
comments. Before reviewer/fixer dispatch and reviewer harvest, it reads the
GraphQL comment connection twice. Each traversal must have unique comment IDs,
valid page boundaries, and a stable total equal to the number of returned records.
The two complete traversals must match.

Before dispatch, the tick also compares the PR conversation in the
[launch discussion](#governing-context-the-fixer-is-handed) with that confirmed
history. Fixes and re-reviews also compare submitted reviews. The records must
match in connection order, including IDs, bodies, authors, edit evidence,
timestamps and review state. If they differ, the tick logs
`comment_history_refused`, retains the pickup label and starts no worker.
It reserves no fixer input. A later tick reads the discussion afresh.
GitHub provides no atomic snapshot across these reads. A change after the
last read can still reach the next launch.

Only unedited comments by that operator, with an exact marker on the first line,
can supply controller metadata or review replay proof. The same published review
token counts once; older trusted
comments without a round token still count individually. LF and CRLF separators
are accepted; header whitespace is not. Raw bodies stay unchanged for fingerprints.

Fixer input is one approved source, selected as follows:

1. An *approved input* is a PR conversation comment or a submitted review body
   from the operator login or a login in `approved_reviewers` (compared without
   case). Submitted reviews must be `CHANGES_REQUESTED` or `COMMENTED`;
   pending, dismissed, and approval reviews do not start fixes. Inline threads
   remain discussion context, not separate fixer inputs.
2. An approved input can have no marker or one exact leading
   `<!-- pr-pipeline:review -->` marker. Any other pipeline marker, including a
   quoted marker or controller metadata supplied by another approved author,
   disqualifies it. Existing operator-authored pipeline review reports retain
   their controller finding set.
3. Operator conversation comments with control markers are *pipeline actions*.
   The newest approved input after the last action wins. Without one, the
   latest operator pipeline review is the fixer input. Submitted reviews use
   `submittedAt`, not draft creation time; comments use `createdAt`. A pipeline
   action wins a same-timestamp tie with a submitted review. The informational
   review-limit notice below is the exception. It leaves the pending input
   eligible for a retry.
4. Each approved input is one finding, `C1`. Dispatch pins both its body SHA-256
   and the SHA-256 of `id:<GraphQL source ID>`. Harvest publishes the latter as
   `pr-pipeline:approved-input` in its controller header. Each distinct source
   counts as a round even if its text repeats an earlier input. Publication
   retries count once, and source deletion cannot erase the published round.
   Existing body-only pins retain their historical counting rule. Operator
   review-marker comments already counted as reviews are not counted twice.

Fixer selection and resume read both comment and review connections twice,
with the same complete-pagination and stable-snapshot checks described above.
An approved input needs explicit unedited provenance, or a valid edit timestamp
and a known editor matching its author. Unknown or malformed edit provenance
blocks progress; an edit by another user is not eligible. Operator conversation
comments retain the stricter unedited-only rule below. Submitted reviews never
supply controller metadata, even when authored by the operator.

A newer approved input also releases a hold. Each tick lists open
`ai:needs-human-decision` PRs (or the `--only` PRs). With no other workflow label
except `ai:changes-requested`, no dispatch marker, and an unused approved input,
the tick checks `max_iterations` before replacing the human hold with
`ai:changes-requested`. Every direct fixer dispatch, including one selected from
a pipeline review, applies the same budget check. Reviewer harvest uses the same
combined round count before choosing the next label.

When changes are still needed at the limit, the controller posts a separate
**Review limit reached** comment before applying `ai:max-iterations`. It
shows counted rounds and the configured limit, explains why no fixer starts,
and asks the PR owner to decide how to proceed. A clean review can still
advance to `ai:ready-for-human` if the merge check passes. The count includes approved inputs, so it
can exceed the number of reviewer runs and even the configured limit.
Before the notice and again before the label edit, fixer admission
[checks the pending request and current owner](../../docs/architecture/control-plane.md#iteration-counter).

The notice uses the reserved first line `<!-- pr-pipeline:iteration-limit -->`.
It adds no round and leaves the pending fixer input and its finding references
intact. Its reason matters for [first AI review eligibility](#first-ai-review).
On retry, the tick checks trusted PR history for the same notice. A plain comment from
the operator can become new fixer input. Use the controller notice to
explain the stop and reserve ordinary replies for actual instructions.

The limit also covers repeated fix → human decision → reply cycles and subsequent re-review. An approved
candidate uses an available round; its optional review marker does not make it a
previously spent round. Historical controller reviews retain their existing count.
Any other `ai:` label beside the hold, except `ai:changes-requested`, keeps
the hold: `ai:max-iterations`, an in-flight label, or a label outside the
vocabulary. The loop does not wake for a comment; resume occurs on the next
tick that runs.

Before launch, dispatch records the source ID in
`WT_ROOT/.receipts/pr-<N>-approved-inputs.json`. Resume refuses a consumed input.
The budget counts each source once across receipts, published fix headers and
operator review comments. Receipts without published fix headers remain counted,
so silent or resultless outcomes cannot reset spending on this checkout. A receipt
for the current input without a published result can retry dispatch after a pre-launch
crash; the existing dispatch-attempt cap still applies. A failed receipt write
skips launch, and an unreadable receipt blocks resume, all fixer admission and
reviewer harvest while preserving custody. Receipts are local: another checkout
cannot reconstruct silent attempts, while published source pins remain available
through GitHub.

GitHub's `lastEditedAt`, `editor`, and `includesCreatedEdit` must explicitly report
no edit on every operator-authored comment. Original authorship and matching REST
timestamps do not authenticate the current body. An edited operator comment holds
processing even when its marker is gone, since ignoring it could erase a review
round. This also holds ordinary operator notes and operator-made edits. Authors outside the approved set cannot direct fixes. Only the operator
can supply controller metadata.

Controller-history accounting logs non-operator entries as
`comment_authors_ignored`; `fixer_input` identifies the input actually selected.
If a fixer has neither a trusted review nor a newer
approved comment, setup escalates to `ai:needs-human-decision` without launching
an engine. An approved comment with missing edit provenance logs
`comment_history_refused` and holds the PR. Missing/malformed authors,
missing edit provenance, edited operator comments, malformed bodies or pages,
changing histories, and failed page reads are different: the tick records
`comment_history_refused`, retains the current label and existing evidence, and
launches no reviewer or fixer. Reviewer harvest cannot promote or reset rounds
from that incomplete history. Restore access and retry a transient read or race.
An edited operator record needs manual review and disposition; do not delete or
repost it as a way to reset the recorded rounds. The tick has no automatic edit
waiver. A missing author or edit record must not be treated as zero genuine reviews.

Review publication uses authenticated comment history for replay. Fixer and
escalation publication use controller-owned receipts under `WT_ROOT/.receipts/`.
For a conflict, the controller also checks authenticated comments to recover
a lost reply for a fixer report or a setup notice. It checks the dispatch
or the setup episode against local evidence before completing the handoff.
Fixer comments also supply re-review context. A remote marker alone grants
no authority. This boundary cannot distinguish two actors who use the same
operator credential.

### Escalation publication coverage

The following map records the harvest and dispatch publication paths. The silent
paths below remain separate work under distribution design section 15; adding
implementer reporting does not change their escalation conditions.

The publication requirement covers a transition that reports an engine result,
or fires before one was launched. The map distinguishes implemented posts from
the remaining gaps. These comment-bearing transitions post before the label moves. Posts gate the
transition except where the table states a bounded or best-effort exception:

| Terminal transition | Post gates the relabel | On post failure |
|---|---|---|
| implementer result `escalate` → `ai:needs-human-decision` (`_harvest_one_implementer` → `_complete_escalate_transition`) | yes, and bounded | label held, scratch retained; repeated post failure reaches the attempt cap |
| protocol 2 reviewer human-decision, invalid, or oversized result → `ai:needs-human-decision` | yes, and bounded | source and manifest retained; notice and terminal transition retried |
| reviewer requests changes at the limit → `ai:max-iterations` | yes, and bounded | retry the missing verdict or limit notice before relabeling. Repeated failures reach the harvest attempt cap. |
| direct fixer admission or answered hold at the limit → `ai:max-iterations` | yes, and bounded | keep the pending input and retry the notice. Exhaustion or an unwritable attempt counter permits the label and logs `escalation_comment_failed`. |
| fixer `recheck` → `ai:revised` | yes, and bounded | retain scratch and label for retry. At the cap, escalate with the withheld response. |
| fixer `escalate` → `ai:needs-human-decision` | yes, and bounded | retry the archived response. At the cap, the final post is best effort. |
| transient retries exhausted → `ai:needs-human-decision` | yes, and bounded | label held; the failure burns an attempt, so repeated failure walks into the cap |
| hold beside a completed result → in-flight label released, hold retained | yes, bounded by the hold itself | nothing moves; marker, result, scratch, and attempts retained, retried next tick |
| dispatch setup failure → `ai:needs-human-decision` | yes, and bounded | label held at the pickup label and the scratch removed — no engine ran, and a retained lease would be reconciled to the terminal label next tick; the failure burns an attempt |
| PR touches reviewer policy → `ai:needs-human-decision` (configurable via `allow_touching`, see "Admission gate" above) | yes, and bounded | same |
| ambiguous marker → `ai:needs-human-decision` | yes, and bounded | label held, but the scratch is **retained** — this path cannot prove the marker safe to clear; dispatch stays blocked either way |
| attempt cap → `ai:needs-human-decision` | **no — best effort** | label lands unexplained; logged `escalation_comment_failed` |
| transient attempt-counter write failure → `ai:needs-human-decision` | **no — best effort** | same |

**Two paths are exempt from the gate by design**, both for the same reason: they
exist to stop an item pinning an admission slot forever, so they cannot be blocked
on one more remote write.

- The **attempt-cap** escalation fires because this item's remote writes keep
  failing; gating it on another would reinstate the stall the cap prevents.
- The **attempt-counter write failure** inside the transient path escalates
  because the retry budget itself could not be persisted. With no budget to
  bound it, a gated transition could never terminate, so its post is best-effort
  too and a failure is logged as `escalation_comment_failed`.

Transient *exhaustion* is gated, because that one can be bounded: a failed post
increments the attempt counter, and once the counter reaches the cap the item
lands `ai:needs-human-decision` under the cap's own superseding comment.

The **held completion** is gated on a different bound. It burns no attempt, so a
persistently failing post retains full custody — marker, scratch, and in-flight
label — until it lands, and it is the retained *marker* that keeps one admission
slot occupied; the label alone never does. That is acceptable only because the
item is already awaiting a human by definition: the operator who set the hold
resolves it, the next tick then harvests the completion through the ordinary
path, and clearing the marker there is what frees the slot. The trade is deliberate: releasing custody on a failed post is what once left
a PR merged under an unexplained `ai:needs-human-decision`. If a post can never
succeed — a locked or archived item — the operator's own hold removal is the
release, not another tick.

The **pre-launch dispatch escalations**, including fixer admission at the
review limit, use the same retry counter. Nothing is spent when they fire — no
engine, no admission slot — so a failed post costs only a held label, and the
item sits at its ordinary pickup label until the next tick retries. That is also
why they need the bound: a permanently unpostable comment would leave the item
looking like available work forever, so once the counter reaches the cap the
label lands unexplained and the miss is logged as `escalation_comment_failed`.

A held setup escalation also removes its scratch. Otherwise, a lease with
no proof that launch was impossible could cause HARVEST to escalate before
dispatch retries the post. An [issue pickup refusal](#admission-gate-issue-authors)
never enters this escalation path.

When the label does land, the counter is cleared so a later cycle for the same
item starts fresh — except on the ambiguous-marker path, which retains the
marker and therefore leaves the counter to whoever still owns it.

Exactly three functions run `gh … comment`. The publication owners are
`_post_harvest_comment` (implementer/fixer result,
attempt-cap, transient, held-result, and setup escalation comments),
`_post_review_comment` (review verdicts and review-limit notices) and
`_close_goal` (the [sub-issue list before Goal closure](#goal-closure),
including in-place corrections through GraphQL).
`_publish_dispatch_escalation` serves setup failures,
review-policy checks and ambiguous markers. `_complete_terminal_escalation`
posts new attempt-cap decisions. `_complete_escalate_transition` owns a
saved fixer escalation through the final post at the cap.
`_complete_transient_exhaustion` owns transient exhaustion.
`_handle_transient_engine_result` publishes counter-write failures.
`_publish_held_result_and_archive` owns held results.

Implementer reports reuse the terminal intent and controller-owned receipt. A
failed label update or archive move resumes the same report without reposting a
receipted comment. This follows the existing at-least-once contract: a process
crash after GitHub accepts the post but before the local receipt is written can
still produce a duplicate. A missing receipt does not prove that publication
failed. Once a report post is attempted, failed reposts, label updates, and hold
releases retain its evidence directory, including after the attempt-cap handoff.
Retries reuse that same directory until archive finalization succeeds. A report
names the directory only after its `.prepared` marker exists, so a crash during
preparation cannot publish an empty or partial evidence path. See
[Retained scratch and harvest evidence](#retained-scratch-and-harvest-evidence)
for cleanup ownership.

Every other terminal transition publishes nothing.

### Silent transitions

The following gaps remain owned by the tick maintainers as follow-on publication
work under [distribution design section 15](../../docs/designs/2026/09/plugin-distribution.md#escalation-legibility-is-a-publication-requirement).
They require their own reasons and recovery contracts; the implementer result
renderer does not cover them.

| Runtime owner | Silent escalation | Evidence and consequence |
|---|---|---|
| `_harvest_one_reviewer` → `_complete_escalate_transition` | Legacy dispatch with invalid verdict, or legacy changes requested with no blocking finding | Archived review result; the PR has no explanation for the validation failure. Protocol 2 reports use the published escalation path above. |
| `_harvest_failed_reviewer` | Wrapper-confirmed reviewer failure | `.harvest-evidence/` bundle; the PR has no explanation for the engine failure. |
| `_reconcile_one` → `_execute_reconcile_actions` | Launch timeout, hung engine, unknown live process identity, conflicting pipeline labels, or resultless dispatch attempt cap | Tick log and retained scratch when custody requires it; no published reason. Reconcile does not require a readable result and cannot use the implementer report. |
| `_dispatch_one_implementer`, `_dispatch_one_fixer`, `_dispatch_one_reviewer` | In-flight label write fails and engine termination also fails | Tick log and retained marker/scratch; the terminal label prevents duplicate dispatch while an engine may still run. |

A hold found beside a completed result is covered by the gated held-completion
row above. It publishes the validated outcome before releasing the in-flight
label. The remaining silent paths are gaps, not exemptions from the publication
requirement.

**Recovering the reason for an unexplained hold.** An item at
`ai:needs-human-decision` with no comment usually means an engine was launched
for it — but not always, so check the cheapest disqualifier first:

1. The tick log at `.claude/worktrees/.tick-log`, filtered to that item's number.
   An `escalation_comment_failed` entry means the comment is missing because it
   could not be posted, not because the path is silent — the reason is in that
   entry, and no engine need ever have run. The tick log also records the
   silent reconcile and post-launch failures in the table above.
2. Its scratch under `.claude/worktrees/`. A retained scratch with a marker means
   possible live custody — read `dispatch.json` for the engine's identity and check
   whether that process is still alive before touching anything.
3. `.harvest-evidence/` for that item's bundle. A bundle exists only when a
   result or other scratch evidence was retained. Inspect its `dispatch.json`,
   result, and stderr files to determine how far the run progressed.

An empty `.harvest-evidence/` does **not** mean nothing ran — it means no engine
result was retained. And with no `escalation_comment_failed` entry for the item,
it does rule out a dispatch that never launched: every pre-launch escalation
whose comment landed says so on the item itself.

## Three observability surfaces

You have three independent surfaces, each serving a different purpose.

### 1. Dashboard — `status.sh` (real-time, human-readable)

Run in a watch loop in a separate terminal pane:

```bash
# Primary (Linux / watch installed):
watch -n 5 '~/.claude/pr-pipeline/bin/pr-pipeline status'

# Fallback (macOS / no watch):
while true; do clear; ~/.claude/pr-pipeline/bin/pr-pipeline status; sleep 5; done
```

Read-only — safe to run alongside a live tick. It reads GitHub labels, worktree
markers, the native loop record, and tick logs; it never writes, edits labels,
or touches engines.

#### LOOP PROCESS

Native `tick --loop` publishes `.claude/worktrees/.tick-state/loop.json` under
`TickLock`, after installing stop handlers. It removes only its own unchanged
record before unlocking. One-shot ticks write no loop record. A lock-refused
invocation leaves it unchanged; SIGKILL can leave stale evidence.

The dashboard calls the shared `tick.py loop-status` JSON classifier and shows
`running`, `not_running`, `unknown`, or `unavailable` with `record_present` and
source health. Missing records mean unavailable evidence, not proof of no loop.
`not_running` describes the recorded identity, not completion or an exit cause.
A matching start time with an exited-but-unreaped (zombie) process state is
`not_running`. Unreadable process identity or state stays unknown unless
existence evidence proves absence. See the authoritative [record and classifier contract](../status/LOOP-STATUS.md)
for schema, failure handling, scope, and consumer rules. Stop commands remain
deferred.

#### DISPATCH SCOPE

For scripts, use the [version 1 snapshots](../status/SNAPSHOT.md).
`pipeline.py dispatch-scope --json` reports retained scheduling and outcome
evidence. `tick.py engine-progress --json` reports marker observations and the
separate local loop classification.

This separate banner names the newest tick's dispatch scope and
how current that evidence is:

```
DISPATCH SCOPE: --only #439,pr:468 (dispatch scope #439,pr:470,pr:468) · log evidence active: last tick 14:32:15, next due by 14:36:45
```

This banner reads only retained tick logs; `LOOP PROCESS` reports local
process evidence separately. The scope is `full queue`, `target #N (scope …)`,
`--only <list> (dispatch scope <expanded items>)`, or
`--only <list> (scope UNREADABLE at last tick; no engine started)`.

Every tick that takes the lock logs `tick_scope_requested` right after its
startup context, before any startup check. When a list or target tick stops before it resolves its scope
(a startup refusal, a target resolution failure, or a failed harvest), the
banner shows `--only <list> (requested; scope not resolved; no engine
started)` or `target #N (requested; …)`. Only a `tick_scope_requested` record
with mode `full` shows `full queue`. A tick log with no scope record shows
`scope unknown (no scope record)`; the banner never reads missing evidence as
the full queue. Logs that hold only a `lock_held` refusal or a loop-stop
notice are skipped as ticks.

| Evidence | Meaning |
|---|---|
| `active` | The newest tick completed and its advertised next wake, plus 120 s, has not passed; or a tick started within 30 minutes and is still running |
| `ended` | A `loop_only_stop`, `loop_target_stop`, or `loop_quiescent_stop` followed the tick, or its cadence reported `stop=true` |
| `STALE` | The next wake is overdue with no newer tick, the tick never completed, or it reported no cadence. The scope shown is history, not a running loop |

#### IN-FLIGHT ENGINES

One row per live `dispatch.json` in the worktrees:

```
IN-FLIGHT ENGINES
  PR#468   review    codex     pid=12345  alive  result-ready   12m-to-deadline
  PR#469   implement claude-ds pid=12346  alive  working        47m-to-deadline
```

| Column | Meaning |
|---|---|
| `PR#468` | PR number (or `?` if marker is malformed) |
| `review` / `implement` / `fix` | Pipeline stage |
| `codex` / `claude-ds` / `claude` | Engine+model dispatched |
| `pid=12345` | Process ID (so you can `htop` or `kill` it) |
| `alive` / `DEAD` | `kill -0` check — DEAD means the process exited or crashed |
| `working` / `result-ready` | Whether a non-empty result file has landed — implement/fix engines redirect stdout into `result.json`, so an empty one means nothing has been written yet |
| `12m-to-deadline` | Minutes before the hung-engine timeout fires |

This is your **triage pane**. If you see `DEAD` + `working` + negative deadline, an
engine crashed silently — check the tick log for that PR's last action.

The rows come from *this machine's* marker root only. An engine dispatched from
another machine has no row here and never will, so the absence of a row is not
evidence that nothing is running — see
[Markerless in-flight items](#markerless-in-flight-items--why-the-tick-leaves-them-alone).

#### PIPELINE STATE

All open PRs and all open issues with `ai:` labels, grouped by label, in two
sections:

```
PIPELINE STATE (open PRs by ai: label)
  ai:reviewing          #468   Implement memory retrieval
  ai:ready-for-human    #467   Update auth middleware

PIPELINE STATE (open issues by ai: label)
  ai:available          #439   Add streaming support to chat endpoint
  ai:implementing       #438   Fix pagination offset bug
```

This is your **queue view** — what's waiting, what's in progress, what's ready for
you. Both listings cover every `ai:` label, not just the dispatchable ones: since
reconciliation never escalates an in-flight item on a missing marker, this is the
only place a stalled `ai:implementing` becomes visible. Visible is not the same
as diagnosed — these labels are shared across every machine, while the engine
rows above are not, so pairing them tells you an item *may* need attention, never
that it is unowned.

#### LAST TICK AUDIT LOG

The structured decisions from the most recent tick:

```
LAST TICK AUDIT LOG
  14:32:15  PR#468   harvest    review     reconciling        marker+label matched,live
  14:32:15  PR#468   harvest    review     skip_live          still live
  14:32:15  PR#-     dispatch   implement  launch             impl-1748321535-12345-439      claude-ds
  14:32:15  PR#468   dispatch   review     launch             d-468-1748321535-12345         codex
```

| Column | Meaning |
|---|---|
| `14:32:15` | Timestamp |
| `PR#468` | PR number (`-` = not PR-specific) |
| `harvest` / `dispatch` | Tick phase |
| `review` / `implement` / `fix` | Pipeline stage |
| `launch` / `skip_live` / `skip_no_token` | Action taken |
| `impl-1748...` / `still live` | Reason (dispatch ID or explanation) |
| `claude-ds` / `codex` / `claude` / *(blank)* | Engine used (blank for harvest entries) |

This is the **audit trail** — replay the tick's decisions without re-reading SKILL.md.

### Local event feed — `events`

Run this in the target repository, or one of its linked worktrees:

```bash
~/.claude/pr-pipeline/bin/pr-pipeline events --follow
~/.claude/pr-pipeline/bin/pr-pipeline events '#27'
~/.claude/pr-pipeline/bin/pr-pipeline events --json pr:81
```

The feed shows retained local progress and confirmed handoffs. It reads logs
without changing pipeline state, calling GitHub, or invoking a model. Following
it in a terminal adds no model-token usage. It does not supervise an AI session
or change desktop notifications. Existing alerts remain in place.

History is bounded by tick-log retention and may lack old issue-to-PR links.
An engine result is an observation; a proposed PR creation is not confirmation
that the PR opened. Scripts should use the versioned JSON-lines format, not
parse human text. In JSON mode, drain both the event stream on stdout and
[polling health](../status/EVENTS.md#reader-health-version-1) on stderr.
See [Event feed contract](../status/EVENTS.md) for event kinds,
filters, follow/restart behavior, failure handling, and the output schema.

### Mission Control at loop start

[Mission Control](../status/MONITOR.md) is the local read-only status page.
When `tick --loop` starts, the first tick passes every startup check and then
runs `monitor --background`. That command reuses a page that already serves
this checkout, or starts one. The loop then reports the link in two places:

- One line on stderr, for example `tick: Mission Control: http://127.0.0.1:8765`.
- A `mission_control_ready` tick-log entry. The
  [milestone watch](#milestone-watch) delivers it as `mission_control`, so the
  assistant can post the link in chat.

If the page cannot start, the loop prints the reason, logs
`mission_control_failed` and continues. A loop starts the page once. It does
not restart a page that you stop. One-shot ticks, including `/loop`
iterations, never start it.

The page runs separately from the loop, so the link still works after the
loop ends. See [when a background monitor exits](../status/MONITOR.md#run-the-monitor-in-the-background).

To turn this off, set `mission_control = false` in `[defaults]` or in the
repository's section of the [operator configuration](#configuration). The
packaged value is `true`. A value other than `true` or `false` gives a startup
warning and leaves the page off.

### Milestone watch

The milestone watch tells the operator when a native-loop run reaches a
milestone, without a terminal to watch and without a model polling the logs.
The tick skill runs it with `tick.sh --loop`
([Run Procedure](SKILL.md#run-procedure) step 3).

The watch has two parts. A **milestone cursor** is a small JSON file that
records how far the watch has read each tick log, and which records before
that point it has not reported yet. The **reader** is
`events.sh --milestones`; it prints only milestones after the cursor
position, then advances the cursor. The cursor, not the reader's start time,
decides what is new. A milestone written before the watch starts, or while
it is being re-armed, is therefore still reported.

The cursor stores delivery positions and
[log tracking metadata](../status/EVENTS.md#history-and-delivery).
Each reader rereads every retained tick log from the start. This preserves
issue-to-PR linkage for a `'#N'` filter, reviewer model records, escalation
reasons and attention episodes. A PR record that an issue filter
could not select yet stays unreported in the cursor until its linkage
appears. A log pruned from retention takes its context with it, as for any
`events` read.

Choose one watch for the host. Both use the same local reader and report
to the chat that launched the loop. The operator does not need a push tool.

#### Wait for a milestone in chat

Use this path in Codex and other hosts where a command can return control
to a waiting assistant. Run from the target root. The example uses the
installed launcher and one PR. Keep the requested target and flags.

1. Mark the current end **before** launching. Save the absolute run directory
   and cursor path in the session so a new tool call can reuse them.

   ```bash
   cli="$HOME/.claude/pr-pipeline/bin/pr-pipeline"
   run=$(mktemp -d) || exit 1
   "$cli" events --mark >"$run/cursor" || exit 1
   printf '%s\n' "$run"
   ```

2. Start the following block as one background command in a persistent
   shell. In a separate shell, set `cli` and `run` to the same paths.
   Keep the wrapper alive until the loop exits. Only the wrapper writes
   the exit file. Use a fresh directory for each run.

   ```bash
   rc=0
   "$cli" tick --loop pr:57 >"$run/loop.log" 2>&1 || rc=$?
   printf '%s\n' "$rc" >"$run/exit.tmp" && mv "$run/exit.tmp" "$run/exit"
   exit "$rc"
   ```

3. In the launching session, use one blocking tool call for the next batch.
   A host that yields a shell handle should wait for its completion inside
   the tool. A timer that asks the model to check progress wastes turns.

   ```bash
   "$cli" events --milestones --cursor "$(cat "$run/cursor")" --wait "$run/exit" pr:57
   ```

   The example filters item events to PR 57. Use the same filter when
   re-arming and draining. Omit it for a list, a full queue or an issue
   whose PR linkage may be missing from the retained logs. Pipeline-wide
   stops and failures pass through either way.

4. Report each batch in the current chat. For example, a confirmed
   `ai:max-iterations` at 5/5 means the PR still needs attention. Link
   the review, explain the remaining issue and say that no fixer will start.
   Wait again with the same paths after a launch or an item outcome.
   If a tool expires, check the original command before starting another
   reader. Never run two readers against the same cursor.
5. On a loop-ending event or an exit file, collect the wrapper result and
   check `loop.log`. If no ending event was seen, drain the same cursor once
   without `--wait` after exit. Do not read past a stop into the next run.
   Run the [Outcome Check](SKILL.md#outcome-check). Reader success means
   the read completed. The loop can exit 0 with a blocked PR.

The assistant must keep this turn available for the tool result. A detached
shell can keep the loop running, but it cannot reopen a finished chat.
If the wrapper itself disappears, the exit file may never arrive. On a
host interruption or expiry, verify the background job and retained logs.
Report any gap. Never start a second loop to recover a watch.

#### Stream milestones in Claude Code

Mark the cursor before launch as above. Start the loop as a background
task and attach `Monitor` to `events.sh --follow --milestones --cursor <path>`.
Each line wakes the session. Relay it in chat and use `PushNotification` if
requested and available. Re-arm an expired watch with the same cursor.
On task exit, stop a remaining watch with `TaskStop` and drain unreported
milestones once without `--follow` if no ending event was seen.

#### What to report

| Event | Tick-log action | What the assistant reports |
|---|---|---|
| `mission_control` | `mission_control_ready`, `mission_control_failed` | The Mission Control link, or the reason that the page did not start. The watch continues. |
| `launch` | `launch` | Engine started for the item, with stage and model |
| `terminal` | `notify_terminal_label` | Item and confirmed label. Include the logged reason for `ai:needs-human-decision` or the round count and limit for `ai:max-iterations`, when available. Give the next action and latest review link. Sum reported cost and duration from the item's `result` events in `events --json` or say they are unknown. |
| `held_result_published` | `held_result_published` | The tick published the held result and finalized its archive. Report the stage and outcome when available. The watch continues. |
| `fixer_confirmation_delayed` | `fixer_confirmation_delayed` | Git confirmed the push. GitHub still shows the original PR head after one minute. |
| `fixer_confirmation_recovered` | `fixer_confirmation_recovered` | GitHub confirmed the published commit and the controller completed the re-review handoff. |
| `attention` | `kill_failed`, `escalation_comment_retry`, `corrupt_marker_escalate`, `terminal_label_failed`, `fixer_confirmation_blocked`, terminal-target `label_convergence_unverified` | An action failed, its outcome is unconfirmed, or custody was retained. The [event feed contract](../status/EVENTS.md#events-and-confirmation) defines terminal targets and episode rules. An unreadable confirmation says "terminal label not confirmed"; the remote label may already have changed |
| `stalled` | `engine_stalled` | Item stalled, with `progress_age_seconds` and `seconds_to_deadline` |
| `startup_failure`, `crash` | `startup_*` failures, `tick_crash` | Loop needs attention |
| `stopped` | `loop_only_stop`, `loop_target_stop`, `loop_quiescent_stop` | Run finished, with the stop reason |

Tick summaries, heartbeats, cooldowns, retries, requeues and engine result
observations never wake the session. A held publication can deliver the final
outcome without a handoff, so it wakes the session. Both `held_result_published`
and `requeued` end [attention episodes](../status/EVENTS.md#attention-recovery)
even when the watch filters out the requeue.

**Escalations.** The tick logs `escalate` or `kill_escalate` when it decides
to escalate, before the action runs. The action can still fail: a failed
termination changes the decision to `leave`, a failed comment holds the item
at its label for a retry, and a failed label edit after a published comment
logs `terminal_label_failed` and retries on a later tick. The reader
therefore never reports a decision as an outcome. An escalation is reported only by the `terminal` event for
`ai:needs-human-decision`, which the tick logs after the label lands. A failed
attempt is reported as `attention`, with the logged reason.

When a label edit succeeds but its confirmation read fails, the reader reports
the existing `label_convergence_unverified` record as attention for a terminal
target. This reports uncertainty, not a failed edit or a confirmed escalation.
If the next tick observes the landed human hold, it can leave the item without
emitting a terminal record; the earlier attention event still tells the operator
to inspect it. Repeated unconfirmed observations with the same target and reason
remain one episode across cursor restarts.

**Token cost.** The local reader waits through quiet ticks without model
calls. The assistant handles a milestone or a batch when the tool returns.
Host limits can require a re-arm. Claude Code's `Monitor` expires after
30 minutes.

**Failure outcomes.**

- If neither a streaming monitor nor a blocking command is available, tell
  the operator which exit callback the host actually provides. Do not
  promise a later message without a callback.
- If the mark or reader fails, report it and check the loop's output. A
  missing, malformed or other-repository cursor exits `2`. Preserve the
  original cursor for retry. A fresh mark would skip the missing interval.
- If the loop exits without a stop, startup failure or crash record, inspect
  the actual exit status. A held tick lock or a signal can cause this.
- A watch stops after it prints a line but before it saves the cursor. The
  next reader prints that milestone again. A milestone can repeat, but it is
  not lost.
- A tick log is truncated or rewritten after the cursor recorded it. The
  reader warns and reports that log's milestones again from its start.

### 2. Tick log — `.claude/worktrees/.tick-log/` (structured, queryable)

Each tick writes one JSON-lines file (`tick-<timestamp>.jsonl`). One line per decision:

```json
{
  "ts": 1748321535,
  "pr": 468,
  "phase": "dispatch",
  "stage": "implement",
  "action": "launch",
  "reason": "pid=12345",
  "engine": "claude-ds",
  "dispatch_id": "impl-468-1748321535",
  "details": {"head_sha": "abc12345"}
}
```

This is your **query surface** for answering historical questions:

```bash
LOG_DIR=".claude/worktrees/.tick-log"

# All claude-ds implementer dispatches
jq 'select(.engine=="claude-ds")' "$LOG_DIR"/tick-*.jsonl

# Engine dispatch counts across all ticks (not token usage)
jq -s '[.[] | select(.action=="launch")] | group_by(.engine) | map({engine: .[0].engine, count: length})' "$LOG_DIR"/tick-*.jsonl

# Correlate dispatch → harvest for a single engine (cross-tick trace)
jq -s '[.[] | select(.dispatch_id=="impl-468-1748321535")] | sort_by(.ts)' "$LOG_DIR"/tick-*.jsonl

# Skill files observed during completed reviewer runs
jq -s '.[] | select(.action=="reviewer_skill_observation") | {pr, dispatch_id, details}' "$LOG_DIR"/tick-*.jsonl

# Admission gating: why were engines skipped?
jq -s '.[] | select(.action=="skip") | {pr, reason, details}' "$LOG_DIR"/tick-*.jsonl

# All dispatch skips and why (debug stalls)
jq -s '.[] | select(.action|startswith("skip_")) | {pr, action, reason}' "$LOG_DIR"/tick-*.jsonl

# Retained scratch, process/metadata cleanup failures, and stale-label reconciliation
jq -s '.[] | select(.action=="retained_scratch" or .action=="archive_failed" or .action=="kill_failed" or .action=="worktree_prune_failed" or (.action|startswith("stale_label_"))) | {pr, stage, action, reason, details}' "$LOG_DIR"/tick-*.jsonl

# Ticks that ran today
ls "$LOG_DIR"/tick-$(date +%Y%m%d)*.jsonl 2>/dev/null | wc -l
```

#### Skill observations

Status reads the existing audit log. Dispatch `skill_context` rows record
`requested_skills` and `available_skills`; availability is not proof of use.
If a writer result cannot be decoded, skill use is unavailable. The
summary uses the same decoded result for usage and skill reporting.
Claude `engine_result_summary` rows retain `skills_used` and `skill_usage_status`.
The collector records at most 64 names from native calls with matching successful
tool results. Older wrappers recorded attempted calls, so historical rows must
not be reclassified as successful loading. Neither form proves compliance.

Codex writes `review-observation.json` using version 2 or
[version 3](#per-attempt-token-usage). Version 1 remains readable.
Its normalized names describe successful commands referencing
skill files, including the installed discovery links classified as `plugin`.
Even an `echo` of a path qualifies; these are not native invocation events.
Raw commands, output, and paths are discarded.

Empty observations mean use is unknown. Missing observations are unavailable.
Claude prompt expansion may emit no `Skill` call. Observations never determine
completion, verdicts, labels, or cleanup. Detailed cross-engine read/attempt
classification is outside this feature.

#### Per-attempt token usage

`engine_result_summary.details.usage` (Claude implement/fix) and
`reviewer_skill_observation.details.usage` (Codex review) contain the same small
record: `status`, `source`, `token_unit: "tokens"`, `input_tokens`,
`cached_input_tokens`, `output_tokens`, allowlisted `native` counters, and optional
`reported_cost: {amount, unit: "USD", source}`. Missing or invalid numeric values are
`null` in normalized fields and absent from `native`, never invented zeroes.
`complete` means the three comparable counters are present and valid;
`partial` preserves usable values with missing/invalid counters or degraded
collection; `unavailable` means no usable token/cost report. Availability is
independent of engine success. Explicit provider zeroes remain zeroes.
Counters must be nonnegative integers within signed 64-bit range; cost must be
finite, nonnegative and at most USD 1 trillion. Boolean and numeric-string
values are rejected. Contradictory Codex subcounts also make usage partial.

Provider semantics are deliberately retained:

| Source | Input total | Subcounts and limits |
| --- | --- | --- |
| Claude terminal `result.usage` | `input_tokens + cache_read_input_tokens + cache_creation_input_tokens` | Cache reads are cached input. Nested cache-creation TTL counts are excluded because their parent already counts them. |
| Codex terminal `turn.completed.usage` | `input_tokens` | `cached_input_tokens` and optional `cache_write_input_tokens` are input subcounts; optional `reasoning_output_tokens` is an output subcount. None is added again. |

These are cumulative token-processing reports for the engine invocation/turn,
not the size of its current context window. Claude's result `usage` describes
the main agent loop; its `total_cost_usd` can include subagents and is a
provider-reported estimate, not proof of invoiced charges or subscription quota
consumption. Error results can underreport or report zero after a crash. This
feature does not reconstruct missing usage or aggregate `modelUsage` on top of
`usage`. See [Claude result accounting](https://code.claude.com/docs/en/agent-sdk/cost-tracking),
[Claude cache semantics](https://platform.claude.com/docs/en/build-with-claude/prompt-caching),
and the [Codex terminal schema](https://github.com/openai/codex/blob/main/codex-rs/exec/src/exec_events.rs).

For a review that permits delegation, version 3 of `reviewer_skill_observation`
records `observed_subagents` and `subagent_usage`. The count is a lower bound
from distinct successful Codex child starts. Zero means no observed start.
A missing or indeterminate count means unknown. A child activity summary
cannot establish a new start. Child usage remains unknown, so treat the
reported tokens as partial even when the lead reports all three counters.

The Codex collector keeps the last terminal snapshot without summing events.
Multiple terminals make usage `partial` because no stable event identity is
available to aggregate them safely. Oversized/malformed events retain the
existing stream bounds. Version 1 observations still supply skill evidence but
have unavailable usage. Unknown counters, raw events and tool payloads are not
copied. None of this evidence participates in completion validation or labels.

Run this read-only query from the target repository for one row per retained
stage/dispatch attempt. It selects one usage snapshot even if harvest logs it
again on retry, and keeps separate dispatch IDs separate. Launches without
usable terminal evidence appear as unavailable. Records lacking dispatch IDs
cannot be assigned safely and are excluded. Log retention limits historical
coverage; a missing log does not prove zero usage.

<!-- engine-usage-report -->
```bash
LOG_DIR=".claude/worktrees/.tick-log"
jq -s '
  [.[] | select(.action | IN("launch", "model_resolved", "engine_result_summary", "reviewer_skill_observation"))
       | select((.dispatch_id | type) == "string" and .dispatch_id != "" and .dispatch_id != "unknown")]
  | group_by([.pr, .stage, .dispatch_id])[]
  | select(any(.action != "model_resolved")) | sort_by(.ts) as $rows
  | ($rows | map(select(.details.usage?))
     | max_by([({unavailable: 0, partial: 1, complete: 2}[.details.usage.status] // 0), .ts])) as $evidence
  | ($rows | map(select(.action == "launch" or .action == "model_resolved") | .details)
     | add) as $route
  | {pr: $rows[0].pr, stage: $rows[0].stage, dispatch_id: $rows[0].dispatch_id,
     engine: ($rows | map(select(.engine != "")) | last | .engine),
     model: $route.model, model_source: $route.model_source,
     effort: $route.effort, effort_source: $route.effort_source,
     reported_models: $evidence.details.reported_models,
     engine_reported_turns: $evidence.details.num_turns,
     usage: ($evidence.details.usage // {status: "unavailable", input_tokens: null, cached_input_tokens: null, output_tokens: null})}
' "$LOG_DIR"/tick-*.jsonl
```

`model` and `effort` are dispatch-supplied settings. A provider default
has a `null` value and a `provider_default` source in new logs. `reported_models` lists bounded model identifiers
actually present in Claude's terminal `modelUsage`, which may include more than
the primary model. Missing provenance stays `null`, including when its dispatch
log has expired. `engine_reported_turns` is Claude's `num_turns`, not a model/API
call count; the latter is not reported here. Engine names identify the route
(`claude`, `claude-ds`, `codex`); usage source names identify the CLI schema.

A background-task notification re-enters the session, and Claude prints one
`result` event per segment, each covering only that segment. The stream wrapper
sums `usage`, `num_turns` and `duration_ms` across all of a session's result
events before it publishes `result.json`, so the recorded values cover the whole
session. The `engine_result_summary` detail `result_events` reports how many
events were summed (`null` for a legacy result without the field); a counter
that a segment cannot contribute is omitted and the usage status becomes
`partial`. `total_cost_usd` and `modelUsage` are already cumulative across the
session and come from the last event.

### 3. Worktree markers — `dispatch.json` (per-engine, authoritative)

Every dispatched engine gets a `dispatch.json` in its worktree:

```
.claude/worktrees/
  issue-439/
    dispatch.json      ← implementer marker (engine, PID, deadline, stage)
    .impl-prompt.txt   ← the prompt the implementer is working from
    result.json        ← implementer output (lands when engine exits)
  pr-468/
    dispatch.json      ← reviewer marker
    review.json        ← reviewer typed verdict (lands when engine exits)
    completion.json    ← engine wrapper exit proof
    review-observation.json ← sanitized skill, delegation and usage evidence
    stderr.log         ← bounded sanitized wrapper diagnostics only
```

The reviewer runs with `codex exec --json`. Its stdout is streamed through a bounded
sanitizer; raw JSONL, prompts, model messages, commands, command output, and absolute
paths are never retained. `review-observation.json` contains only normalized identities
for `SKILL.md` paths referenced by successful command executions, parser counters,
and the [delegation and usage evidence](#per-attempt-token-usage) described above.
HARVEST validates that exact shape and writes it to the tick log as
`reviewer_skill_observation` before cleanup. This includes [completed reviews
archived without a handoff](../status/EVENTS.md#events-and-confirmation).
The skill list is evidence of successful command
references, not a skill-file read or semantic invocation event: the current Codex CLI
exposes no explicit invocation event. An empty `observed_skills` list means no
successful command reference
was observed; it does not prove that no skill context was available or used. Observation
status never changes review validity, custody, labels, or cleanup decisions.

Reviewer stderr is discarded by the child wrapper. Reviewer `stderr.log` contains only
bounded sanitized wrapper diagnostics: the startup error class or fixed
`EngineExitError`. Inspect it with `completion.json` after a wrapper failure.
Implementer/fixer engine stderr remains available in the same per-worktree filename.

Implementers and fixers are wrapperless. Once their process is proven dead, a
non-empty `result.json` is treated as ready for harvest in memory; the tick does
not fabricate a `completion.json` or claim a verified zero exit status for those
engines — and it does not *read* one either. Dispatch passes `--envelope-path`
only for review, so an envelope in a wrapperless worktree had no legitimate
writer, while the engine that could have written it holds an unrestricted
`Write` tool with that worktree as its cwd. Believing it would let a running
engine declare its own completion and publish the result it wrote for itself.

A marker at launch (before the engine PID is published):

```json
{
  "engine": "claude-ds",
  "stage": "implement",
  "state": "launching",
  "dispatch_id": "impl-1748321535-12345-439",
  "deadline": 1748325135,
  "pr_number": 439,
  "base_ref": "main",
  "base_sha": "abc123...",
  "head_sha": "def456...",
  "permission_mode": "dontAsk",
  "verify_tools": ["sh ./check.sh"]
}
```

After engine spawn, the marker is updated with `pid`, `start_time`, `pgid`, and
`state` moves from `"launching"` to the live identity.

Check what's running right now:

```bash
for f in .claude/worktrees/{issue,pr}-*/dispatch.json; do
  echo "$f: engine=$(jq -r '.engine' "$f") stage=$(jq -r '.stage' "$f") pid=$(jq -r '.pid' "$f")"
done
```

### Markerless in-flight items — why the tick leaves them alone

Markers are **machine-local**. Ticks run from more than one machine (and from
linked worktrees on one machine), so no tick can see another's `dispatch.json`.
A missing marker therefore proves nothing about custody: it is the steady-state
reading of another machine's live dispatch, and of the manual `ai:implementing`
pickup that `CLAUDE.md` tells contributors to perform before writing code.

So the tick **never acts on a markerless in-flight item**. No relabel, no
cleanup, no escalation. An earlier rule did escalate on marker absence and
mass-relabelled healthy work with it; the credibility of
`ai:needs-human-decision` is worth more than the automation it bought. Every
custody escalation the tick can raise routes to that one label — the shared review
budget is the only path to `ai:max-iterations` — so a signal that fires on
healthy work degrades the pipeline's whole stop channel, not one corner of it.

What you give up: an engine that dies without writing a result leaves its item at
an in-flight label indefinitely, and nothing reaps it. Clearing it is a manual,
operator-only action — and the automation's own reason for not doing it applies
to you.

**Dashboard absence is never custody proof.** `status.sh` reads shared GitHub
labels plus *this machine's* marker root. An in-flight label with no matching
row in `IN-FLIGHT ENGINES` is exactly as consistent with another machine's
healthy dispatch, or with a manual `ai:implementing` pickup, as it is with a
dead engine — the dashboard cannot tell them apart, and relabelling on that
reading steals live work the same way the old automation did.

So establish custody out of band before editing any label:

1. Ask on every machine that runs ticks. `pr-pipeline:status` on *that* machine
   shows its markers; a live engine appears under `IN-FLIGHT ENGINES` there.
2. Ask whoever may have taken the item by hand — `CLAUDE.md` tells contributors
   to add `ai:implementing` before writing code, so an issue at that label with
   no engine anywhere is usually a person, not a corpse.
3. Only when the dispatch host's owner (or the session owner for a manual
   pickup) confirms nothing is running is the item yours to relabel.

Then restore the pickup label the stage started from, so the next tick can
redispatch it:

```bash
# implement — the issue goes back to the implementer queue
gh issue edit 439 --add-label ai:available --remove-label ai:implementing
# review — the PR returns to whichever label it was picked up from
gh pr edit 604 --add-label ai:implemented --remove-label ai:reviewing
# fix — the PR returns to the review verdict that called for the fix
gh pr edit 604 --add-label ai:changes-requested --remove-label ai:fixing
```

Check the PR's own timeline for which review label preceded `ai:reviewing`
(`ai:implemented` on a first review, `ai:revised` after a fix round); guessing
sends the item through the wrong stage.

**A late result can still arrive.** The engine you concluded was dead may
finish after you relabel — its scratch directory is untouched, and the next
tick on *its* machine will harvest it and drive its own transition on top of
yours. If you relabel, also remove that machine's scratch directory (with its
owner, after archiving it under `.harvest-evidence/`), or expect one surprise
label move later. Leaving the item stranded and visible is the safer default;
relabel only to put the item back in a queue someone will pick up. It frees no
slot here: no dispatch marker is holding one.

A valid `launching` lease still in pipeline custody normally escalates to
`ai:needs-human-decision` because a paid engine may be alive without a recorded
PID. An [implementer lease still under the final check](../../docs/reference/pr-pipeline-internals.md#issue-dispatch)
has separate proof that launch was impossible. HARVEST retries cleanup instead.

The full rationale, the incident data, and the conditions for revisiting this are
in [why custody is not inferred](../../docs/architecture/control-plane.md#why-custody-is-not-inferred-and-not-yet-proven).

### Retained scratch and harvest evidence

Every tick emits `retained_scratch` for an `issue-*` or `pr-*` directory that no
longer has a live engine. Redispatch never deletes that state first: it copies the
known engine artifacts and git diagnostic snapshots to:

```text
.claude/worktrees/.harvest-evidence/<kind>-<number>-<dispatch-id>/
```

Before a [terminal decision](#pending-fixer-escalations), the PR worktree
can lose `dispatch.json` while a fixer still needs recovery. A versioned
report or manifest in that worktree blocks replacement and a separate
escalation over a damaged dispatch marker. So does a local
fixer publication record unless the matching dispatch has reached
`scratch/` in a completed archive. A copied marker at the archive root
alone cannot prove release. A failed file lookup also retains the work.
See [retained scratch recovery](DEBUG.md#retained-scratch-recovery).

When no worktree or pending decision remains, the publication record
alone cannot block a later pickup. It survives a normal handoff and operators
can prune completed archives. The controller cannot distinguish that
case from external deletion of the entire worktree before a decision.

Other markerless directories use the suffix `retained-markerless` when archived.
Later incidents for the same item receive a numeric suffix instead of overwriting
the first bundle. Every completed archive moves the full original directory under
`scratch/`, preserving untracked or unknown recovery files as well as the copied
top-level evidence. Archives include implementer/fixer `result.json` and reviewer
`review.json` plus `completion.json` when those artifacts exist.
The shared archive finalizer immediately runs `git worktree prune` after that move,
so terminal harvest and stale/markerless redispatch recovery all reclaim the linked
worktree metadata that would otherwise pin a SHA. `worktree_prune_failed` reports
deferred metadata garbage collection without undoing the already-safe archive move.
An evidence directory without `scratch/` is an incomplete pre-transition copy;
the original worktree remains authoritative until a later retry completes the move.
The tick writes a `.prepared` marker after every evidence copy and snapshot
succeeds. A recovery retry returns an existing directory for this dispatch as is
only when that marker exists. Otherwise, preparation was interrupted, or an
older release left the archive unmarked, and the tick copies the evidence again
into the same directory before any report names it. Each evidence file and
snapshot is written to a temporary `.<name>.partial` sibling and replaces its
destination only when complete, so a crash or failed write never shortens a file
that a posted report already names. A failed repair keeps that directory and
retains the source scratch.
If archive creation, artifact copy, snapshot write, or the final scratch move fails,
the tick emits `archive_failed` and retains the original scratch. It makes no further
label transition; a terminal relabel that already succeeded remains authoritative.
Do not manually delete the source directory until the archive contains the evidence
needed for the incident.

The tick owns archive preparation and finalization during recovery. Operators
must preserve both the source scratch and its prepared evidence while a terminal
transition is pending. After finalization, old completed archives remain on disk
until the repository operator deliberately removes them after investigation.
`git worktree prune` removes stale Git registrations, not archived files. There
is no automatic archive expiry today; operator-controlled retention is tracked
in [#69](https://github.com/kwuBuild/pr-pipeline/issues/69). A published local
evidence path is subject to that operator cleanup, not a permanent hosted link.

Only HARVEST can retire a completed reviewer, including when the PR still
has its pickup label. A dispatch-bound failed reviewer completion takes
`ai:needs-human-decision` while the same review owns the PR. See
[failed reviewer evidence custody](../../docs/architecture/data-flow.md#file-based-handoff)
for the checks after archival and the recovery order.

If invalid UTF-8, an oversized integer or excessive nesting prevents
decoding `completion.json`, harvest retains the valid reviewer marker and
continues with other items. Dispatch cannot confirm the free slots and
starts no new worker until the completion can be classified.

An unreadable or unclassifiable marker is never deleted because the engine's
identity is uncertain. If the item is selected from a pickup label, dispatch moves
it to `ai:needs-human-decision` and retains the marker for inspection instead of
skipping it forever. That judgement is stage-scoped: one item has one scratch
directory, so a fix-stage dispatch can find a reviewer's marker there. A marker
that is structurally valid for the item but records another stage is that
stage's custody — dispatch skips and logs it, and only a marker this stage could
have written is treated as corrupt. Unresolved fixer evidence or a pending
fixer decision blocks an escalation over a damaged marker.
Stale in-flight labels without a local marker are handled
separately and never relabelled — see
[Markerless in-flight items](#markerless-in-flight-items--why-the-tick-leaves-them-alone).
The sweep point-reads each item only to log an accurate `stale_label_retained`;
a failed lookup or malformed response leaves the label unchanged either way.

## How the three surfaces fit together

```
                    ┌─────────────────────────┐
                    │     status.sh (watch)    │  ← "what's happening right now?"
                    │  IN-FLIGHT | QUEUE | LOG │
                    └──────────┬──────────────┘
                               │ reads (read-only)
            ┌──────────────────┼──────────────────┐
            ▼                  ▼                  ▼
    ┌───────────────┐  ┌──────────────┐  ┌──────────────────┐
    │ dispatch.json │  │ GitHub labels │  │ .tick-log/*.jsonl│
    │ (per-engine)  │  │ (per-PR)      │  │ (per-tick audit) │
    └───────────────┘  └──────────────┘  └──────────────────┘
            │                  │                  │
            │  "is PID 12345   │  "PR #468 is     │  "at 14:32, the tick
            │   still alive?   │   ai:reviewing"  │   dispatched claude-ds
            │   what engine?"  │                  │   for issue #439"
            │                  │                  │
            └──────────────────┴──────────────────┘
                     authority: HARVEST + DISPATCH
```

## Quick reference: which surface for which question

| Question | Look at |
|---|---|
| "What's running right now?" | Dashboard → IN-FLIGHT ENGINES |
| "What's in the queue?" | Dashboard → PIPELINE STATE |
| "Why was issue #439 skipped?" | Tick log → `jq 'select(.pr==439)'` |
| "Is the claude-ds engine alive?" | Dashboard → find row with `claude-ds` engine, check `alive` |
| "How many times have I used claude-ds vs claude?" | Tick log → group by engine |
| "What did the implementer produce?" | Worktree → `result.json` |
| "What errors did the engine hit?" | Tick log → `jq 'select(.pr==N)'` |
| "What did the reviewer find?" | Worktree → `review.json` |
| "Why did the reviewer reject?" | Worktree → `review.json` → `.verdict` field |
| "Which reviewer skill files were observed?" | Tick log → `reviewer_skill_observation` (`observed_skills`) |
| "How many review rounds has this PR used?" | `pr-pipeline events --json pr:N` → `review_handoff.details.rounds` and `.max_iterations`; also present on `ai:max-iterations` terminal events. See the [event fields](../status/EVENTS.md#events-and-confirmation). |
| "Did a dispatch fail to launch?" | Tick log → `select(.action|startswith("skip_"))` |
| "Is the pipeline currently quiescent?" | Dashboard → IN-FLIGHT ENGINES shows `(none)`, state shows all terminal labels |

## Worked example

You run `~/.claude/pr-pipeline/bin/pr-pipeline tick '#439'` with issue #439 at `ai:available`.

**Dashboard** (after dispatch):
```
IN-FLIGHT ENGINES
  PR#439   implement claude-ds pid=18234  alive  working     55m-to-deadline
```
→ Engine `claude-ds` launched, PID 18234, still running, 55 minutes before timeout.

**Tick log** entry:
```json
{"ts":1748395200,"pr":439,"phase":"dispatch","stage":"implement","action":"launch","reason":"impl-1748395200-18234-439","engine":"claude-ds"}
```

**Marker** (`issue-439/dispatch.json`):
```json
{"engine":"claude-ds","stage":"implement","dispatch_id":"impl-1748395200-18234-439","pid":18234,...}
```

**Later, when the engine finishes and the next tick harvests:**

Dashboard IN-FLIGHT ENGINES goes to `(none)`.

Tick log gets:
```json
{"ts":1748398800,"pr":439,"phase":"harvest","stage":"implement","action":"harvest_complete","reason":"IMPLEMENTATION_COMPLETE sentinel found","engine":""}
```

GitHub label moves: `ai:implementing` → PR created with `ai:implemented`.
The completed `issue-439` worktree is cleared. Reviewer dispatch creates a fresh
`pr-<new-PR-number>` worktree so implement-stage marker custody cannot leak into the
review stage.

The next tick's DISPATCH phase will see the new PR at `ai:implemented` and dispatch
a reviewer (Codex).

## Design principles

| Design decision | Established principle |
|---|---|
| Labels are the source of truth; every tick re-reads them | Level-triggered reconciliation (a missed tick loses nothing) |
| Advisory nudges end the loop's sleep early; the tick still re-reads everything | Edge-triggered wake-up, level-triggered processing (the informer pattern: events affect *when* you reconcile, never *what* you conclude) |
| HARVEST then DISPATCH, unconditionally | Observe-then-act reconcile ordering |
| Lease-before-label; marker survives a failed label edit | Write-ahead intent: record intent before acting so a crash mid-operation is recoverable |
| Fail closed on every external read and malformed response; one corrupt marker blocks all dispatch | Crash-only design: prefer doing nothing over acting on garbage state |
| `max_in_flight` counts this machine's dispatch markers | Admission control bounding local spend, not shared workflow state |
| Structured per-decision tick log | Reconcile audit trail |
| Detached engines + identity-verified PID supervision | Orphan supervision with PID-reuse protection (the cost of a crash-safe ephemeral ticker) |

## Known limitations

### Resolved (Python extraction)

1. ~~**No single continuous shell.**~~ **RESOLVED.** The orchestrator is now a single
   Python process (`lib/tick.py`). Variables are normal Python locals that live for
   the duration of `main()`. No state re-establishment between blocks.

2. ~~**UV cache cross-contamination.**~~ **RESOLVED.** 47 per-tick `uv` subprocess
   calls reduced to none: `pipeline.py` and `process_control.py` are imported
   directly — no subprocess round-trips for decision logic — and the one
   remaining process is launched by `tick.sh`, which resolves an interpreter
   itself rather than going through `uv` at all.

3. ~~**Shell dialect mismatch.**~~ **RESOLVED.** No bash at all. `pathlib` for globs,
   `json.loads()` for parsing, Python iteration — no `shopt` vs zsh, no `for` vs
   `while read`.

4. ~~**Harvest side effects deferred.**~~ **RESOLVED.** All three `_harvest_one_*`
   functions are fully implemented:
   - Implementer: reads `result.json`, creates PR via `gh pr create`, clears its
     completed `issue-N` scratch, and transitions labels. Reviewer dispatch owns a
     fresh `pr-PR` worktree. Result-driven escalations publish the report
     described in [Escalation publication coverage](#escalation-publication-coverage).
   - Reviewer: checks the head, target and merge, posts the review,
     enforces idempotent replay, transitions labels.
   - The fixer harvest reads `result.json`, publishes the
     [fixer report](#complete-fixer-reports) and applies the outcome label.
     A re-review request also advances the iteration cache. The post
     gates the relabel, and a **controller-owned** receipt under
     `WT_ROOT/.receipts/`, keyed to the run's `dispatch_id` *and* the decision it
     published, keeps a retried harvest from double-posting without letting a
     retry that decides differently hide behind the old comment. The receipt is
     deliberately *not* stored in the scratch: that is a checked-out worktree of
     the PR branch, so a tracked file at the receipt path would forge the
     "comment landed" proof.
   Each function fails closed — a `gh`/`git` error retains the marker for the
   next tick. The exceptions are the two best-effort posts listed above (the
   attempt-cap escalation and the attempt-counter write failure), which do not
   block their own relabel. Every terminal transition — the attempt cap,
   transient exhaustion, and a result-driven stage escalation — records a typed
   terminal intent under `WT_ROOT/.terminal/` before any remote mutation,
   because each publishes a comment claiming to supersede the run's own
   outcome. The next tick resumes that intent, so a failed relabel or a failed
   final archive move cannot be quietly replaced by the run's own label. If a
   workflow hold has taken the label in the meantime, the resume releases only
   the pipeline's own in-flight label (`terminal_relabel_held`) rather than
   re-attempting a converge the hold makes impossible. Reviewer escalation
   checks the reviewed head, target branch and custody before publishing
   a notice or applying a hold. A retry checks authenticated history for a
   protocol 2 notice if the receipt is missing. A silent legacy escalation
   also needs the intent so that a restart recognizes the pipeline's own hold.
