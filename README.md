# pr-pipeline

[![CI](https://github.com/kwuBuild/pr-pipeline/actions/workflows/ci.yml/badge.svg)](https://github.com/kwuBuild/pr-pipeline/actions/workflows/ci.yml)
[![License: MIT](https://img.shields.io/badge/license-MIT-blue.svg)](LICENSE)
![Version 0.4.0](https://img.shields.io/badge/version-0.4.0-orange.svg)

**Smart agents, dumb pipes.**

You scope it. Agents ship it. You merge it.

Build your own AI software factory on GitHub. pr-pipeline is a Codex and Claude Code
plugin that turns each issue you hand it into a reviewed pull request. Claude
Code writes the change by default. Codex reviews it. The selected writer answers the review, round
after round, until the pull request is ready for you to merge. Every step happens on GitHub, where you can follow it and step in. A
small Python pipeline carries the work between the agents, so you don't.

Implementation and fixing can also opt into Codex. See the
[Codex write-stage contract](skills/tick/README.md#optional-codex-write-stages)
for permissions, setup probes, and adoption evidence. The reviewer always runs
in a separate read-only session; different model families depend on the routes
and models you select.

<!-- Demo recording goes here: a short terminal capture of /pr-pipeline:tick
     and /pr-pipeline:status, or a screenshot of a PR's label history. -->

## Stop being a meat proxy

You prompt one agent to implement the issue. You ask another agent to review
the diff. You paste the review back into the first one. You prompt again. And
again. The agents do the thinking. You carry their messages.

**Don't be the messenger. Be the manager.** Write the issue. Delegate it.
Review what comes back. pr-pipeline carries every message in between.

**And don't hire a model to be the messenger either.** A Claude Code session
that coordinates subagents works, until it crashes, gets `/clear`ed, or
compacts, and the plan in its context goes with it. Meanwhile, every check-in
on its workers costs a model turn. Carrying messages is a job for a pipe, not
a model.

## Dumb pipes, on purpose

The intelligence lives at the edges, in the agents. The pipe in the middle is
deliberately dumb: a small Python program that reads GitHub labels and starts
the right agent for the next step. It does not improvise, forget, or get talked
out of its rules.

![The ai: label state machine. An issue moves from ai:available to ai:implementing. The pipeline opens a pull request at ai:implemented. Codex reviews it. Approved pull requests go to ai:ready-for-human. Pull requests with findings loop through ai:changes-requested, ai:fixing, and ai:revised back to review.](docs/images/pipeline-state-machine.svg)

- **The agents make the judgment calls.** Each implementer and fixer is a full
  Claude Code or opt-in Codex session with native settings and skills, in its own git
  worktree with a fresh context. The agents decide what to change and how. A
  fixer can even push back on a finding with evidence, and the next review
  decides.
- **No agent grades its own work.** A separate Codex session reviews the
  submitted commit. On supported Linux and macOS hosts it can write and run tests in
  a disposable copy. The controller discards those edits.
- **The pipe never forgets.** Each item's state is a GitHub label plus a small
  record on disk, not a conversation. A crash or `/clear` in your session
  loses no workflow state; the next run picks up where the last one stopped.
- **The rules are code, not a prompt.** A pull request gets at most five
  reviews by default. An agent that runs past its deadline (by default 60
  minutes to write or fix, 20 to review) is stopped, and the item comes to you. An agent that fails
  three times without a result hands the item to you instead of retrying
  forever. When Claude Code hits a usage limit, no new Claude Code work starts
  until the limit resets.
- **You pay for the work, not the relay.** No model decides the next step or
  waits on the agents, so your tokens go to writing and reviewing code. The
  tick log records each run's token use, so you can check.
- **It keeps moving while you're away.** In loop mode, the next step starts
  within seconds of an agent finishing. On macOS, you get a notification when
  an item needs you, or when a Claude Code agent produces no output for 30
  minutes.
- **Better agents, same pipe.** Add a skill or switch models, and the next
  run uses it, with no pipeline change.

## Assign it like a teammate. Review it like a teammate.

pr-pipeline does not invent a new workflow. It runs the one your team already
uses: an issue, a pull request, a code review, a revision. The agents work
inside it.

- **You own the plan.** Scope the issue as you would for a colleague, and the
  agents build what it says. To turn a vague idea into a clear issue first,
  try an interview skill such as
  [grill-me](https://github.com/mattpocock/skills/tree/main/skills/productivity/grill-me).
- **No black box.** Every review, every fix reply, and every label change is on
  GitHub. When an implementing agent stops to ask you something, the issue
  gets its reason. Your team can follow along without access to your terminal,
  and months later, anyone can see why the code looks the way it does.
- **Step in at any time.**
  - *Hold:* add `ai:needs-human-decision`. A running agent finishes and its
    result is posted as a comment, but the item does not move until you remove
    the label. On a pull request, a newer comment from you or an approved
    reviewer also releases the hold and sends the fixer to act on it.
  - *Take over:* label the issue `ai:implementing` yourself. The pipeline has
    no record of starting it, so it leaves it alone.
  - *Redirect:* the pipeline's fixer answers Codex's review, not yours. Leave
    line comments in GitHub's diff view, then have your own Claude Code
    session address them all in one pass.

## A day with pr-pipeline

Stop babysitting your agents. Here is how a day can look. Write five
well-scoped issues in the morning, label them `ai:available`, and start the
loop. Then do something else.

1. The pipeline starts three Claude Code agents at once, its default limit
   for each repository, each in its own git worktree. The other two issues
   queue.
2. The pipeline publishes the agent's verified commit, opens the pull request
   and starts a Codex review.
3. The pipeline posts Codex's findings on the pull request. A new Claude Code
   agent fixes them, and Codex reviews the fix.
4. This continues until each pull request passes review or needs you.

When you come back, three pull requests are at `ai:ready-for-human`, each with
its review history in the comments. One waits for you with the question that
its agent could not answer. One is still in review. You read the finished pull
requests and merge them.

## Is it for you?

**Use it for** a backlog of clear, bounded work: bug fixes, small features,
missing tests, refactors, and documentation updates. It suits developers who
already review AI-written code and want the review loop to run without them.

**Do not use it for** open design questions, exploratory pairing with an agent,
or changes that must deploy without a human review.

**Know before you start:**

- **Native CLI logins.** Codex is required for review. Claude Code authentication
  is also required when a write stage uses a Claude route.
- **Your machine.** It runs from a Codex session, a Claude Code session or a terminal that
  stays open while the loop runs. It is not a hosted service.
- **One operator.** Only issues and pull requests that your GitHub login wrote
  enter the pipeline, so a stranger's issue can never start an agent.
- **No CI wait.** Before an agent reports done, it must run your repository's
  own checks until they pass. The pipeline does not wait for CI or confirm
  those runs itself, and your CI still runs on every pull request.
- **Outside the sandbox.** The pipeline runs outside Claude Code's sandbox,
  because it must manage the agent processes it starts. See
  [Safety and trust](#safety-and-trust).

## Why not one session that coordinates subagents?

Claude Code subagents are capable: they can resume, use their own model, and
work in worktrees. What an ad hoc session lacks is an enforced workflow.

| | One session that coordinates subagents | pr-pipeline |
|---|---|---|
| What decides the next step | The coordinator model, from its context | A Python program that reads GitHub labels |
| Where the plan lives | In the coordinator's conversation, which a crash, `/clear`, or compaction can lose | In GitHub labels and on disk. The next run continues from them. |
| Who reviews the code | Whoever the prompt names, often the same model | A separate Codex session with its own [reviewer policy](skills/tick/README.md#reviewer-access) |
| Isolation | Worktrees, if you set them up | A git worktree and a fresh context for each agent, always |
| Where you watch progress | Terminal output | Labels, pull requests, and review comments on GitHub |
| Record of the work | The session transcript, which only you can read | Pull requests, reviews, fix replies, and label history on GitHub |
| Model turns while agents work | The coordinator's turns, on a context that keeps growing | None while the loop runs |
| When the next step starts | When the coordinator next takes a turn | In loop mode, within seconds of an agent finishing |
| Limits | Whatever you configure for each subagent; nothing caps review rounds | Three agents at once for each repository by default (`max_in_flight` in your config), five reviews for each pull request, and a deadline for each agent |

Hosted coding agents also turn an issue into a pull request. They usually run
in the vendor's cloud with the vendor's model. pr-pipeline runs on your
machine, with your toolchain, your Claude Code setup, and your plugins, and it
puts a second provider's review between the code and you.

## Requirements

- macOS or Linux. CI tests both. Windows is not tested.
- [Claude Code](https://code.claude.com/docs) with `claude` on `PATH` if you use the Claude plugin or a Claude writer.
- [Codex CLI](https://github.com/openai/codex) `codex` on `PATH`.
- [GitHub CLI](https://cli.github.com/) `gh`, logged in to an account with
  write access to the target repository. The tick checks Git read access at
  startup and uses HTTPS with this login by default. To use SSH, set
  [`git_transport`](skills/tick/README.md#git-access-at-startup) once.
- `git`, `jq`, and Python 3.11 or later. The pipeline uses only the Python
  standard library.

Desktop notifications appear only on macOS. On Linux, the tick log still
records each event.

## Quick start

### Install in Codex

Use a Codex CLI with `codex plugin add` support (tested with 0.180.0).
Run these commands once per Codex home.

```bash
codex plugin marketplace add kwuBuild/pr-pipeline
codex plugin add pr-pipeline@pr-pipeline
```

Open a new Codex session in the target checkout. Ask it to “Use
`pr-pipeline:setup` for this repository with Codex for both implementation
and fixes.” Repeat setup for each target. Confirm the login, labels and
verification commands. Setup tests each writer with a paid probe. Codex
writers require [auto permission mode](skills/tick/README.md#optional-codex-write-stages).
The plugin installation grants no additional host permissions.

Ask for `pr-pipeline:status` to inspect the queue. To start work, ask for
`pr-pipeline:tick` with an eligible issue number and specify whether to run
once or loop. The [operator guide](skills/tick/README.md#quick-start-checklist)
explains process access and how to use the launcher from a terminal.

### Install in Claude Code

1. Install the plugin. This repository is its own plugin marketplace.

   ```text
   /plugin install pr-pipeline --marketplace kwuBuild/pr-pipeline
   ```

   Before Claude Code 2.1.275, add the marketplace first:
   `/plugin marketplace add kwuBuild/pr-pipeline`, then
   `/plugin install pr-pipeline`.

2. Run setup once for each repository that the pipeline will work on. Setup
   confirms your GitHub login, creates the `ai:` labels, proposes test commands
   for you to approve, tests the agents' permissions, and installs the
   `pr-pipeline` launcher.

   ```text
   /pr-pipeline:setup
   ```

3. In the target repository, add the `ai:available` label to an issue that you
   wrote. You can also ask Claude Code which of your open issues are clear
   enough, and have it add the label. Check the issues that it labels before
   you continue.

4. Open Claude Code in the target repository, in auto mode. This session only
   starts the pipeline and reads its log, so a fast model such as Sonnet is
   enough. Run one pass for that issue, for example issue 42:

   ```text
   /pr-pipeline:tick #42
   ```

   The first run checks that Codex is ready, starts work on the issue, and
   reports what it started.

5. Ask Claude Code to start the loop for the same item, for example "start the
   pr-pipeline loop for #42". Claude Code runs the loop as a background
   command with the same target and flags, and keeps the session free. Keep
   the session open while the loop runs.

   The loop also starts [Mission Control](skills/status/MONITOR.md), a local
   read-only status page, and Claude Code gives you its link.

When launching from Codex, pair the loop with an
[in-chat milestone watch](skills/tick/README.md#wait-for-a-milestone-in-chat).
The local reader waits through quiet ticks. Keep the turn open so the
assistant can report progress and decisions such as a review limit.

When the pull request reaches `ai:ready-for-human`, read it and merge it.

Always name a target, such as `#42` or `pr:57`. Without one, the pipeline picks
up every issue and pull request that waits for work, which can start more than
you expect. See [Choose what runs](#choose-what-runs).

The loop stops after the queue has been quiet for three 30-minute checks (the
default cadence), or when it hits an error. Claude Code then reads the log and tells you what
finished, what waits for you, and the cause of any failure, with help from the
[diagnostics guide](skills/tick/DEBUG.md). To resume, start the loop again.
Agents keep running when the loop stops, and the next run collects their
results.

**Other ways to run.** For a report after every pass, use `/loop` with the
prompt in [Running under /loop](skills/tick/SKILL.md#running-under-loop); each
pass then costs a model turn. To run without Claude Code, use the launcher from
a terminal:

```bash
~/.claude/pr-pipeline/bin/pr-pipeline preflight
~/.claude/pr-pipeline/bin/pr-pipeline tick --loop '#42'
```

### Run from a Git checkout

Developers who want merged changes before the next release can select one Git
checkout for Claude Code, Codex and the terminal. The choice applies to every
target repository on the machine. Follow the
[developer installation guide](docs/guides/developer-installation.md) to
install, update or return to the plugin. Everyone else should use the plugin.

## Choose what runs

The label is the queue. To work on a chosen set of issues, add `ai:available`
to those issues only. A run can also focus on one item:

| Run | Scope |
|---|---|
| `/pr-pipeline:tick` | Every issue and pull request that waits for work |
| `/pr-pipeline:tick #42` | Issue 42, then its pull request through review and fixes |
| `/pr-pipeline:tick pr:57` | Pull request 57 only |
| `/pr-pipeline:tick --only '#42,pr:57'` | Start new work only for the listed items, in list order; finished work elsewhere is still collected |

For a PR you opened yourself, the owner can [adopt it once](skills/tick/README.md#rewrite-authority-and-recovery)
before the first automated fix. Review alone needs no adoption. A later push
from outside the pipeline requires a new owner decision.

The launcher accepts the same targets, for example
`pr-pipeline tick --loop '#42'`. A targeted loop goes quiet when that item
finishes or waits for you, even if other items still wait. Targeting does not
skip any safety gate. A list loop (`--only`) stops after its listed items have
no work left and no agent is still running. A run accepts one target or one
`--only` list, not both.

Targets and flags apply only to the run that receives them. Each new run starts
with the whole queue and your configured defaults, so pass the same target and
flags again when you start the loop.

Flags select the agents for one run: `--impl-engine` chooses the implementation
engine (`claude`, `claude-ds` for DeepSeek through Claude Code, or opt-in
`codex`), `--impl-model` the implementer model, `--impl-effort` its effort,
`--fix-engine`, `--fix-model` and `--fix-effort` the fixer's route, and
`--review-model` and `--review-effort` the Codex reviewer. Setup previews all
three roles and probes both writers. Use `tick config --json` to see the
choices and sources for a new run. Restart a native loop to adopt changed
model or effort settings. Deadlines, the review limit, agent routes, and loop timing are settings in
your operator config. See the [operator guide](skills/tick/README.md#deadlines-stall-limits-routing-and-cadence).

## How it works

### GitHub labels are the state

Each issue or pull request carries one `ai:` label, as the diagram above shows.
The label tells you and the pipeline where the item is, so you can see and
change the pipeline from GitHub itself. The issue carries the first two
labels. When the pull request opens, the issue loses its label and the pull
request carries the rest.

Two labels stop automation and wait for you:

| Label | Meaning |
|---|---|
| `ai:needs-human-decision` | An agent or the pipeline found a scope or design question, or a conflict over who owns the item, that it must not decide alone. An agent that ran past its deadline or kept failing also lands here. To resume a pull request, comment on it as an approved reviewer: the next tick returns it to `ai:changes-requested` and the fixer acts on your comment. You can also add this label yourself to hold any issue or pull request. |
| `ai:max-iterations` | The pull request reached the configured round limit (five by default) without approval. See the [round budget](skills/tick/README.md#comment-trust-and-incomplete-history), which also counts approved-input fixes and local reservations. |

### Each run harvests, then dispatches

One pass of the pipeline is called a *tick*. It is a short Python run with two
phases:

1. **Harvest.** Read the result of each agent that finished, publish its pull
   request or review, and move the label to the next state.
2. **Dispatch.** Find items that wait for work and start the correct agent for
   each one in its own git worktree.

The agents run between ticks, not during them. A tick never asks a model what
to do. Fixed rules in code choose the next step from the labels, the local
records, and the agents' results.
By default the loop runs ticks often while agents work, checks every 30 minutes
when the queue is idle, and stops after three quiet checks in a row.

Besides the labels, the pipeline keeps a small record on disk for each running
agent. If that local record is damaged or lost, an item can need manual
recovery; the [diagnostics guide](skills/tick/DEBUG.md) explains how.

## Safety and trust

- **You merge.** The pipeline never merges a pull request. It stops at
  `ai:ready-for-human`.
- **Only your work enters the pipeline.** Implementation starts only for
  issues written by the GitHub login that you confirm during setup. Review
  starts only for pull requests by that login from the same repository, so the
  pipeline does not review pull requests from forks.
- **Decide who reviews changes to the reviewer's rules.** Codex reviews inside
  the pull request's own worktree, so a pull request that edits `CLAUDE.md`,
  `AGENTS.md`, or your configured checklists could steer its own review. This
  gate is off by default, because only your own issues and pull requests enter
  the pipeline. Set `allow_touching = false` to send those pull requests to
  `ai:needs-human-decision` instead.
- **Only approved reviewers direct fixes.** The fixer acts on the pipeline's
  own review, or on a newer PR comment or submitted change-request/comment
  review from your login or `approved_reviewers`. Approved input can carry one
  leading review marker; other control markers and unapproved authors cannot
  direct fixes. See [comment trust](skills/tick/README.md#comment-trust-and-incomplete-history).
  A newer approved input also releases an `ai:needs-human-decision` hold on a
  pull request.
- **Review cycles have a limit.** The pipeline stops a pull request at
  `ai:max-iterations` instead of letting the review and fix cycle continue. A
  fix that starts from a distinct approved input counts as a review round.
  The cap also applies before resuming a human hold.
- **Manual work is left alone.** If you, or an agent that you direct, take an
  item, the pipeline does not take it back.
- **Setup does not change your repository's files.** It creates the `ai:`
  labels on GitHub. On your machine, it writes only under `~/.claude/`: the
  operator configuration, the launcher, and the deny rules that you approve.
  The deny rules go into your Claude Code user settings, so they also apply to
  your own sessions.

**Use auto mode.** Auto mode is the default for the Claude Code agents. Use it
for the Claude Code session that runs the loop too. In auto mode, a call
outside the explicit grants goes to Claude Code's permission classifier instead
of a prompt that nobody is present to answer. Add deny rules for operations
that you forbid. Setup offers rules for force-push and remote branch deletion.
If auto mode fails setup's probe for your model or provider, setup offers
`dontAsk` with named commands instead. `dontAsk` denies every call that would
prompt.

**The tick runs outside the Claude Code sandbox.** The tick must run with
`dangerouslyDisableSandbox: true`. Under the default sandbox, it cannot inspect
or stop the agent processes it starts, and the agents lose network access to
their model endpoints. The agents therefore run as your user account. Their
explicit tool grants, their permission mode, and your deny rules limit what
they can do. The Codex reviewer has its own [access policy](skills/tick/README.md#reviewer-access). See
[engine permission modes](skills/tick/README.md#engine-permission-modes) and
[why the sandbox is disabled](skills/tick/DEBUG.md#why-dangerouslydisablesandbox-true).

**Out of scope:** planning, automatic merging, more than one repository in a
single tick, a hosted service, and replacing your CI.

## Commands

| Command | Purpose |
|---|---|
| `/pr-pipeline:setup` | Connect the pipeline to a repository and write your operator configuration. |
| `/pr-pipeline:tick` | Run one pass: harvest finished agents, then dispatch waiting work. |
| `/pr-pipeline:status` | Show a read-only dashboard: each running agent with its stage and the time left to its deadline, and every item grouped by `ai:` label. Status does not move work forward. |

The plugin also includes skills that the pipeline's agents and maintainers
use: `definition-of-done`, `review-response-hygiene`,
`automation-control-plane-review`, `durability-boundary-review`, and
`loop-cadence-contract-review`.

To teach agents how to check a rule specific to your project, link the
relevant test or skill from your repository instructions. See
[Project verification](skills/definition-of-done/references/project-verification.md)
for an example that uses two independent sources of evidence.

## Documentation

Use the [Documentation index](docs/index.md) to find current contracts,
contributor guides, designs and trial records.

| Read this | For |
|---|---|
| [Operator guide](skills/tick/README.md) | Commands, configuration, engine options, and observability |
| [Diagnostics](skills/tick/DEBUG.md) | Failed runs, recovery, and invariants |
| [Architecture](docs/architecture/overview.md) | How the controller, workers and GitHub coordinate a change |
| [Internals](docs/reference/pr-pipeline-internals.md) | Code map for dispatch, harvest, and custody |
| [Changelog](CHANGELOG.md) | Changes in each release and upgrade steps |

## Project status

pr-pipeline is at version 0.4.0. Until version 1.0.0, a minor release can
contain breaking changes. Each [changelog](CHANGELOG.md) entry lists the steps
that an upgrade needs.

## Contributing

Read [AGENTS.md](AGENTS.md) first. It links the
[PR guidelines](docs/guides/pr-guidelines.md),
[commit guidelines](docs/guides/commit-guidelines.md), and test commands. Run
the tests with a Python 3.11 or later interpreter:

```bash
python3.13 -m pytest skills/ -q
```

## License

[MIT](LICENSE)
