# Changelog

This file records each pr-pipeline release. The version in
`.claude-plugin/plugin.json` is the release key: installed users receive a
change only when that version changes. The
[release process](docs/guides/release-process.md) explains how to cut a
release.

Each entry lists the changes users notice and any step that users must do
after they update. Versions follow [Semantic Versioning](https://semver.org/).
Before 1.0.0, a minor version can contain breaking changes.

## [Unreleased]

### Added

- Codex reviewers on Linux and macOS with CLI 0.180.0 or later can edit a disposable
  project and replay checks on the unchanged base and head. macOS also needs
  Apple's command line tools or Xcode. Run
  [reviewer preflight](skills/tick/README.md#reviewer-access) again before
  reviewing. Explicit automatic approval keeps its existing behavior.
- `tick --loop` starts Mission Control, the local read-only status page, and
  reports its link on stderr and in the milestone watch. A page that already
  serves the checkout is reused. The page exits one hour after its last view
  or the end of the loop, whichever is later. Set `mission_control = false` in
  the operator config to turn this off.
- [Release channels](skills/tick/README.md#release-channels) for Claude Code and
  Codex. `pr-pipeline channel use edge` runs the newest `main` commit that
  passed its required checks. `channel use stable` runs the latest release. Both
  accept `--repo owner/name`. `pr-pipeline update`, `version` and
  `channel rollback` check, show and undo a change. Existing installs keep the
  host plugin until you select a channel. The new commands need the current
  plugin files and launcher. In Claude Code an update keeps the files of an
  unchanged version, so
  [install the plugin again](skills/tick/README.md#select-a-channel).
- `pr-pipeline monitor --background` reuses or starts Mission Control, prints
  its address and returns.
- Reviewers nominate verified bugs that a PR does not own as follow-ups. The PR
  proceeds without them. On request, an interactive agent
  [turns the ones you select into `ai:proposed` issues](docs/reference/reviewer-report-contract.md#follow-up-triage).

### Removed

- Only the controller can publish implementer and fixer commits. A writer
  marker without `publication` blocks new dispatches in that checkout.
  The tick log names the marker in the `admission_error` reason.
  Complete the [writer publication upgrade](#writer-publication-upgrade)
  **before installing this release**.

### Writer publication upgrade

Version 0.4.0 (tag `v0.4.0`) introduced controller publication in
[#226](https://github.com/kwuBuild/pr-pipeline/pull/226). Use that version
to finish earlier runs before installing the next release.

1. Stop all running loops and restart sessions on 0.4.0. Restart loops on
   that release to finish pending work. An update
   alone leaves running loops and sessions on their original code.
   Stop the loops before checking each checkout.
2. In **every target checkout**, inspect `.claude/worktrees/issue-*/dispatch.json`
   and `.claude/worktrees/pr-*/dispatch.json`. Look for a marker whose
   `stage` is `implement` or `fix` and which lacks the `publication` field.
   Include completed runs that still await harvest. Review markers do not
   require this field.
3. For each such run, wait for the writer to finish. From the target root,
   run a targeted tick with 0.4.0 to harvest it. For example,
   use `~/.claude/pr-pipeline/bin/pr-pipeline tick '#7'` for issue 7 or
   `~/.claude/pr-pipeline/bin/pr-pipeline tick pr:12` for PR 12.
   Check the handoff and repeat the scan. If the marker remains,
   preserve the worktree and records and resolve the hold or harvest failure
   with the owner. Never delete or edit a marker to bypass admission.
4. If you skipped 0.4.0 or installed this version too soon,
   stop the loops. Use a separate checkout of tag `v0.4.0` and
   run `bash /path/to/that-release/skills/tick/tick.sh '#7'` or the
   corresponding `pr:12` command from the target root. Repeat steps 2 and 3
   with that controller. Install or resume this release only after all
   earlier writer runs have cleared. Restart loops and sessions on this release.

## [0.4.0] - 2026-12-24

Mission Control, optional Codex writers, planning labels, and one verified
commit for each pull request. This release needs manual steps: read
**Upgrade steps** below before you update.

### Added

- Mission Control: `pr-pipeline monitor` serves a read-only local page with
  open work, engines, decisions, and alarms. It uses no model tokens. It moves
  to a newer installed version on the same port. See the
  [Mission Control guide](skills/status/MONITOR.md).
- Codex can implement, fix, or do both. Set `impl_engine` or `fix_engine` to
  `"codex"`, or pass `--impl-engine` or `--fix-engine`. Claude stays the
  default. Setup probes both writers. Read the
  [Codex write-stage contract](skills/tick/README.md#optional-codex-write-stages)
  first.
- The label vocabulary includes three planning labels: `ai:goal`,
  `ai:proposed`, and `ai:planned`. Setup provisions them. The status
  dashboard lists items that carry one under **PLANNING ITEMS**, not as parked
  items. The tick never adds a planning label. A planning label is not a hold:
  when the tick harvests work that it already holds, its label convergence
  removes a planning label as it removes any other `ai:` label except the
  stage's target.
- `pr-pipeline adopt pr:N` lets the owner authorize the pipeline to rewrite the
  branch of a pull request that it did not publish.
- Configuration key `git_transport` selects `"https"` (the default) or `"ssh"`
  for the tick's own Git commands.
- Configuration keys `impl_model` and `impl_effort`, and the flags
  `--impl-model` and `--impl-effort`, name the implementer settings. `model`,
  `effort`, `--model`, and `--effort` still work as aliases. One table cannot
  contain both names with different values.
- `pr-pipeline tick config --json` prints the settings that a new run would
  use, and the source of each model and effort.
- The status dashboard has two new sections. **LOOP PROCESS** shows whether the
  recorded loop is running. **HANDED-OFF ISSUES** lists each open issue without
  an `ai:` label that has an open closing pull request, with that pull
  request's label.
- [JSON snapshots](skills/status/SNAPSHOT.md) report engine progress and tick
  evidence for scripts and dashboards.
- `pr-pipeline events` reports review rounds, finding counts, confirmed
  requeues, results published under a hold, and delayed fixer pushes. With
  `--milestones --cursor PATH`, `--wait EXIT_FILE` returns once for each batch
  of milestones, so an assistant such as Codex can report them in the chat that
  started the loop.
- `pr-pipeline preflight --sandbox-only` checks the Linux reviewer sandbox
  without a login or a model call. On a trusted target,
  `PR_PIPELINE_REVIEW_AUTO_APPROVAL=1` lets Codex approve review commands that
  run outside the sandbox. Read the
  [limits](skills/tick/README.md#automatic-approval-for-review-commands) first.

### Changed

- Each pull request keeps one current commit. The writer commits locally. The
  tick verifies the commit and pushes it. Each fix replaces the previous commit
  with an exact `--force-with-lease`. The pull request discussion keeps the
  revision history. The tick starts a fixer only on a branch that it published
  or that the owner adopted. A push from outside the pipeline needs a new
  adoption. Reviews need no adoption. If GitHub still shows the old head after
  a push, the tick keeps the result and checks again.
- A reviewer or fixer starts only when the operator's login added the pickup
  label (`ai:implemented`, `ai:revised`, or `ai:changes-requested`). The tick
  checks this at admission and again before launch.
- The tick uses HTTPS with the GitHub CLI login for its Git commands, also when
  the saved remote uses SSH. It checks Git read access at startup and exits 3
  if the check fails. It does not change your saved remotes.
- A blank model or effort setting no longer cancels a value from `[defaults]`.
  The tick continues to the next layer. A native loop keeps the models and
  efforts that it selected at startup until you restart it. Setup and the tick
  refuse to use a writer's last probed model with a different engine.
- The tick never picks up an issue or a pull request that carries a planning
  label, whatever other labels it carries. An approval that stops halfway,
  with `ai:planned` and `ai:available` on one issue, no longer starts an
  implementer.
- The tick no longer picks up an item with a stage label that its type cannot
  carry: an issue with `ai:available` and a pull request label such as
  `ai:ready-for-human`, or a pull request with `ai:available`. Earlier releases
  dispatched both. Dispatch and the loop's cadence apply the same rule, so such
  an item also does not keep the loop awake.
- Reviewers and fixers now investigate the rule behind a finding. A review
  groups cases that share one cause and one remedy, and a re-review states
  whether a new blocker or major is an earlier omission, a regression or an
  incomplete fix. A fixer proves a repair on related failing cases and valid
  controls. Report formats, iteration limits and approval rules do not change.
- Each review covers the complete current pull request, not only the last fix.
- Reviewers and fixers receive discussion only from the operator and
  `approved_reviewers`. If a comment changes while the tick reads it, the tick
  starts no engine and tries again later.
- Reviewers now publish the same advisory output-recency heartbeat as
  implementers and fixers. Status and stall notifications use the resolved
  stall threshold and startup grace. Heartbeat write failures do not change
  review completion, and no raw event content is stored.
- The shipped `review_timeout_seconds` increases from 1200 to 3600 seconds.
  Explicit operator deadlines remain unchanged.
- When a pull request reaches `ai:max-iterations`, the tick posts a comment with
  the count, the limit, and how to continue.
- `definition-of-done` asks for evidence that links each requirement to
  observed behavior at the reviewed commit.

### Fixed

- Reviews run on Linux. In 0.3.0, every dispatched review failed there before
  Codex started.
- A correct fixer report no longer goes to `ai:needs-human-decision` because
  the agent wrote text before it. Claude fixers return the report as structured
  output.
- On macOS, the tick no longer loses track of a running engine because of a
  rounded process start time.
- A fixer that reaches a provider limit starts the provider cooldown, so queued
  writers wait.
- Background writers no longer send "needs input" alerts to the terminal pane
  that started the loop. Custom hooks can check
  `PR_PIPELINE_BACKGROUND_WRITER=1`.

### Removed

- The `ai:blocked` label is no longer part of the pipeline.
  `ai:needs-human-decision` is the only hold: add it to stop work on an issue
  or pull request. `ai:blocked` is now an unknown label. It holds nothing.
  Setup does not create it, and startup does not require it. An item that
  carries only `ai:blocked` is parked: no dispatch query selects it, and
  `status.sh` lists it under parked items. An `--only` list no longer counts
  it as settled. Beside a pickup label, `ai:blocked` does not stop dispatch.

### Upgrade steps

Do these steps in order. Do steps 4 to 9 before you start the tick again, in
one-shot or loop mode.

1. **Move every `ai:blocked` hold.** Do this before the update, because
   `ai:blocked` holds nothing after it. In each repository, list the items with
   `gh issue list --label ai:blocked --state open` and
   `gh pr list --label ai:blocked --state open`. To release an item, remove
   `ai:blocked`. To keep it held, add `ai:needs-human-decision`, then remove
   `ai:blocked` in a second command. If this stops halfway, the item keeps a
   hold, or it has none and the next tick can start one engine run on it. A
   held pull request with a newer operator or approved-reviewer input
   resumes: `tick` reads the input as the answer and starts a fixer.
2. **Stop the loop.** If you can, let running engines finish and let 0.3.0
   harvest them first. An engine that 0.3.0 started keeps its old publication
   rules after the update.
3. **Update the plugin and restart Claude Code.** A running process keeps the
   0.3.0 code.
4. **Refresh the launcher.** Run `skills/tick/install-launcher.sh` from the new
   install. The 0.3.0 launcher rejects `monitor` and `adopt`. This step does not
   change your configuration.
5. **Check the configuration.** Run `pr-pipeline tick config --json` from each
   target checkout, and compare the result with what you expect.
   - Startup now requires `engine_stall_seconds` to be less than each of
     `implementer_timeout_seconds`, `fixer_timeout_seconds`, and
     `review_timeout_seconds`. Existing configurations with a review deadline
     at or below the stall threshold now fail startup with both keys and values
     in the error. For example, `engine_stall_seconds = 1800` with an explicit
     `review_timeout_seconds = 1200` is incompatible. Raise the configured
     review deadline or lower the stall threshold (which must remain greater
     than 600). Startup does not change either explicit value or disable
     reviewer stalls.
   - If a blank model or effort in a repository section cancelled a
     `[defaults]` value, the default now applies. Move that default into the
     repository sections that need it, or set an explicit value.
   - The tick's Git commands now use the GitHub CLI login. Check it with
     `gh auth status --hostname github.com`. To use SSH instead, set
     `git_transport = "ssh"`. SSH mode stops if `GIT_SSH_COMMAND`, `GIT_SSH`,
     or `core.sshCommand` is set.
   - `gh` must be authenticated as the configured operator. Otherwise the tick
     refuses the labels that it added itself.
6. **Update the labels.** On each target repository, run
   `~/.claude/pr-pipeline/bin/pr-pipeline labels provision` from the target
   checkout, or run `/pr-pipeline:setup` for it. Each tick checks the
   vocabulary at startup. While `ai:goal`, `ai:proposed`, or `ai:planned` is
   missing, every tick exits 3 with `startup_labels_invalid` and names the
   missing labels. Provisioning creates only the missing labels and keeps
   existing ones unchanged. Then delete the old label with
   `gh label delete ai:blocked`. Do this only after step 1, because the
   deletion removes the label from every item at once.
7. **Check items that carry a planning label.** Find the ones that an earlier
   release dispatched before you repair any label. A planning label does not
   hold such an item. Harvest can set the next label, remove the planning label
   and dispatch the next engine in the same tick. The labels do not show which
   items these are, because dispatch writes the dispatch marker before it
   changes the label. So an item under pipeline custody can still carry its
   pickup label, such as `ai:available` or `ai:changes-requested`. For each item
   under **PLANNING ITEMS**, whatever its other labels are, look for
   `.claude/worktrees/issue-<N>/dispatch.json` or
   `.claude/worktrees/pr-<N>/dispatch.json` on each machine and checkout that
   runs the tick for the repository.
   - If a marker exists and the operator did not mean that work to run, add
     `ai:needs-human-decision` and change no other label on the item. The hold
     stops the workflow: the tick does not advance the stage or remove the
     planning label. It does not stop an engine that is already running. That
     engine continues until it exits or until the tick stops it at its
     dispatch deadline. The hold cannot undo an earlier push.
   - If an item has an in-flight label (`ai:implementing`, `ai:reviewing`, or
     `ai:fixing`) and no machine has its marker, confirm with the person who
     picked it up by hand. The tick leaves a markerless in-flight item alone.
   - An issue that carries a planning label and `ai:available` is no longer
     dispatched. After the check above, repair each one that no machine holds
     under a marker, by its planning label, as the
     [PR guidelines](docs/guides/pr-guidelines.md#which-label-wins) describe.
     On a Goal, keep `ai:goal` and remove `ai:available`. Remove `ai:planned`
     only to start an approved issue, and decide on a draft's approval before
     you remove `ai:proposed`.

   The
   [PR guidelines](docs/guides/pr-guidelines.md#check-custody-before-a-planning-label-repair)
   give the full check.
8. **Adopt open pull requests that still need fixes.** 0.3.0 kept no ownership
   record, so the fixer cannot rewrite a pull request that 0.3.0 opened, or one
   that you opened. The tick moves such a pull request to
   `ai:needs-human-decision` and names the command. To prevent this, check
   each branch and run `pr-pipeline adopt pr:N` from the target checkout while
   no tick or loop runs. Also adopt a pull request that comes from an
   implementer that 0.3.0 started. If someone other than the operator added the
   pickup label, remove the label and add it again as the operator.
9. **On Linux, run `pr-pipeline preflight`.** It now detects a host that blocks
   the reviewer sandbox. The tick does not run it for you.
10. **Start the loop.** Optional: rerun `/pr-pipeline:setup` for each repository
    to test and record the route of both writers. Do this before you use a Codex
    writer. Without it, the tick only warns that the route is not tested.

## [0.3.0] - 2026-11-15

Effort control, milestone notifications, and trusted reviewer input. Your
0.2.0 configuration keeps working unchanged.

### Added

- Configuration keys `effort` and `fix_effort`, and the flags `--effort` and
  `--fix-effort`, set `CLAUDE_CODE_EFFORT_LEVEL` for the implementer and the
  fixer: `low`, `medium`, `high`, `xhigh`, or `max`. A blank `fix_effort`
  inherits `effort`. A blank `effort` leaves plain `claude` unchanged and keeps
  `claude-ds` at `max`. The launch log records the effort that the tick set.
- Configuration key `approved_reviewers` lists GitHub logins, beside the
  operator, whose PR comments and submitted change-request or comment reviews
  direct the fixer. New approved input can resume an item from
  `ai:needs-human-decision`, within `max_iterations`. Edited, forged, or
  marker-carrying input is refused.
- `pr-pipeline events --milestones` prints only launch, terminal, attention,
  stall, and stop milestones. `--mark` and `--cursor PATH` let a reader resume
  without losing or skipping milestones. During `/pr-pipeline:tick --loop`,
  the tick skill uses them to send one notification for each milestone.

### Changed

- An `--only` loop stops on the first quiet tick where every listed item, and
  the pull request that closes a listed issue, is settled.
- Fixer rounds from approved input, silent attempts, and published results
  share one count against `max_iterations`.

### Fixed

- A terminal label edit that the tick could not confirm now appears as an
  attention milestone (`terminal label not confirmed`). It does not appear as
  a success or as a failed label.

### Upgrade steps

- Restart Claude Code and any running `tick --loop` after the update. A
  running process keeps the 0.2.0 code.
- None of the new configuration keys are required. To use them, add
  `effort`, `fix_effort`, or `approved_reviewers` to `[defaults]` or to a
  repository section of your operator configuration.

## [0.2.0] - 2026-11-08

Tuning, visibility, and richer agent reports. Your 0.1.0 configuration keeps
working unchanged.

### Added

- `tick --only '#N,pr:M'` starts new work only for the listed items, in list
  order. Harvest still collects finished work everywhere, and a list loop
  stops when its items have no work left. `/pr-pipeline:status` shows the
  active dispatch scope.
- `pr-pipeline events` shows a local feed of pipeline handoffs, with follow
  mode, a target filter, and JSON lines output.
- Operator configuration keys for the admission cap (`max_in_flight`), agent
  deadlines and stall limits, the review limit (`max_iterations`), engine and
  model routes for each stage, and loop cadence. Set them in `[defaults]` or
  for each repository. The defaults keep the 0.1.0 behavior.
- `--fix-engine` and `--fix-model` give the fixer its own route.
  `/pr-pipeline:setup` records the implementation route it tested, and the
  tick warns at startup when a configuration or flag selects a different one.
- Reviewer and fixer runs receive the full, current pull request and linked
  issue discussion.
- Codex reviewers publish detailed reports with reasoning, verification, and
  risks. Fixers publish a complete report for each finding.
- Pipeline stages load installed skills natively. The isolated Codex reviewer
  receives the plugin's review skills as optional guidance.
- Implementers must follow `definition-of-done` and record evidence before
  they report completion. A pull request without that evidence gets a visible
  notice.

### Changed

- The pipeline accepts its own earlier comments only when the operator wrote
  them and nobody edited them. An edited or forged comment cannot guide an
  agent or change the review count.
- The tick log records whole-session token use, turns, and duration for
  Claude Code sessions that resume after a background task.

### Fixed

- `/pr-pipeline:setup` read manifests longer than 45 bytes as invalid,
  because it did not decode GitHub's line-wrapped base64.
- A targeted run now stops when its item reaches a final state, without
  waiting for unrelated work.
- Harvest keeps the report that an agent wrote for its pull request, including
  its layout and any human edits.
- A fixer resolves linked issues in the correct repository.
- An unreadable installed skill document holds dispatch for the affected stage
  for one tick and reports the paths. It no longer moves each eligible item to
  `ai:needs-human-decision`.

### Upgrade steps

- Restart Claude Code and any running `tick --loop` after the update. A
  running process keeps the 0.1.0 code.
- If you use the terminal launcher, rerun `skills/tick/install-launcher.sh`
  from the new install. This adds the `events` command. It does not change
  your configuration.
- Optional: rerun `/pr-pipeline:setup` for each repository that you set up
  with 0.1.0. This records the tested implementation route, so the tick can
  warn when you select a different route.

## [0.1.0] - 2026-10-03

First release as an installable Claude Code plugin.

### Added

- Plugin and marketplace manifests. Install with
  `/plugin marketplace add kwuBuild/pr-pipeline` and
  `/plugin install pr-pipeline`.
- `/pr-pipeline:setup` confirms the operator login, provisions the `ai:` labels,
  proposes verification grants, probes the engine permission route, and writes
  `~/.claude/pr-pipeline/config.toml`.
- `/pr-pipeline:tick` runs HARVEST and DISPATCH: Claude implementers and fixers,
  Codex reviewers, targeted ticks, and an in-process `--loop`.
- `/pr-pipeline:status` shows a read-only dashboard, including parked items.
- A standalone launcher at `~/.claude/pr-pipeline/bin/pr-pipeline`. It finds the
  installed plugin on each call, so it keeps working after an update.
- Operator configuration outside the install. Updates do not change it.
- Optional `engine_settings` passed to Claude engines as `--settings`.
- Issue pickup and review admission restricted to the configured operator.
- Developer skills: `definition-of-done`, `review-response-hygiene`,
  `automation-control-plane-review`, `durability-boundary-review`, and
  `loop-cadence-contract-review`.

### Upgrade steps

- None. This is the first release. Run `/pr-pipeline:setup` once for each
  target repository.
