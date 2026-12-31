# Independence ladder

These scripts check that pr-pipeline works on a repository that is not this
one, installed the way an adopter installs it. Checks run against this
repository cannot find a coupling to it, so every stage below runs somewhere
else: a clean clone, a plugin cache, or a throwaway GitHub repository.

What each stage must prove, and why, is defined in section 10 of the
[distribution design](../docs/designs/2026/09/plugin-distribution.md#10-validating-the-independence-claim).
This file tells you how to run the stages and how to read their results.

## Stages

Run the stages in order, cheapest first. If a stage fails, a later stage
proves nothing.

| Stage | Script | Cost | Proves |
|---|---|---|---|
| L0 static | `l0-static.sh [<ref>]` | Free, several minutes | The suite passes in a clean clone, and L0 records the files it tested as the candidate. The suite includes the checks that no shipped file names a developer home or this repository, and that setup plus a tick open no file in the target tree except pipeline state |
| L1 install smoke | `l1-install-smoke.sh <source>` | One short model call | A GitHub-marketplace install has exactly the candidate's files and the published skills. The dashboard reads and renders an empty queue in an unrelated repository. A fresh session substitutes `${CLAUDE_PLUGIN_ROOT}` with the versioned install path |
| L2 stubbed tick | `l2-stubbed-tick.sh <claude\|codex> <target> <root>` | Free | With canned engines on a real repository, and once for each writer engine, one issue goes through implement, a rejecting review, fix, and re-review. An escalation archives its evidence. Nothing is read from the target tree |
| L3 real engines | `l3-real-engines.sh <a\|b\|c> <target> <root>` | Paid | Real engines complete a reject-then-fix cycle on three differently configured targets. The fixer uses the hygiene skill from the install |
| Second account | `second-account.sh <target> <issue> <root>` | Free: the engines are replaced | The tick reads an available issue that another account filed, and excludes it by its author |
| L4 upgrade | `l4-upgrade.sh <source> [<l3-target>...]` | One short model call | After a version bump of both plugin manifests and `claude plugin update`, the install has exactly the files of the published bump, a fresh session runs them, and the operator config is unchanged |

The arguments:

- `<ref>`: the commit to test. The default is `HEAD`.
- `<source>`: a throwaway GitHub repository, as `owner/name`, whose default
  branch holds the candidate plugin. L4 pushes a version bump to it.
- `<target>`: a throwaway GitHub repository, as `owner/name`. L2 and L3 create
  it, private, if it does not exist.
- `<root>`: the pipeline to run. Pass the install path that L1 prints. L2, L3 and
  the second-account check refuse a checkout, an install that did not pass L1,
  and an install whose files are no longer the candidate's.
- `<claude|codex>`: the engine that implements and fixes in L2. The reviewer is
  always `codex`.
- `<a|b|c>`: the L3 fixture in `fixtures/l3-a`, `l3-b` or `l3-c`:

  | Fixture | Writer | `permission_mode` | Default branch | Verification command |
  |---|---|---|---|---|
  | A | Claude | `auto` | `main` | `python3 -m unittest *` |
  | B | Claude | `dontAsk` | `develop` | `sh ./check.sh` |
  | C | Codex | `auto` | `main` | `python3 checks.py` |

L3-adversarial is not a phase 1 stage. [l3-adversarial.md](l3-adversarial.md)
records its fixtures as known gaps.

## Normal sequence

Every script needs `LADDER_WORK`, an absolute and writable scratch directory. Use
the same one for every stage. Its path must not contain a colon, and its
filesystem must allow programs to run: the canned engines and the observers go
first on `PATH` from there. A script stops before it calls GitHub or starts an
engine if it cannot use that directory. A stage that generates engines also stops
if `claude` or `codex` does not resolve to the generated file. All state and
evidence go there. The operator config for L2 and L3 is isolated there through
`PR_PIPELINE_CONFIG`, so the real `~/.claude/pr-pipeline/config.toml` is not
touched.

1. Build the candidate: the commit you intend to release. Push it to the
   default branch of the `<source>` repository.
2. `validation/l0-static.sh <candidate>`. Set `PYTHON` to an interpreter at
   3.11 or later that has pytest. Run with host process visibility. When L0
   passes, it records the Git tree of the candidate in
   `$LADDER_WORK/candidate-tree`. L1 and L4 refuse a `<source>` that holds other
   files, and compare the installed files with it. The version cannot show that,
   because two commits can share one.
3. `validation/l1-install-smoke.sh <source>`. It installs at local scope in
   `$LADDER_WORK/unrelated`, so only sessions there see the plugin, and it
   prints the install path. When L1 passes, it records that
   path and its clone of the candidate in `$LADDER_WORK/l1-install`. Pass the path
   as `<root>` to the later stages. Each one compares the files again before it
   calls GitHub or starts an engine. Bytecode that Python adds does not count. If the installed files differ,
   uninstall the plugin, delete the cache entry that L1 names, and run L1 again.
4. Run L2 once for each writer. Both runs can use the same target.

   ```bash
   validation/l2-stubbed-tick.sh claude <l2-target> <install-path>
   validation/l2-stubbed-tick.sh codex <l2-target> <install-path>
   ```
5. Run L3 once per fixture, on three different targets. Start C after A or B has
   finished its setup, because C checks that no other target's configuration
   reaches its engines. After that the runs can overlap: setup is serialised,
   and the runs share one operator config.

   ```bash
   validation/l3-real-engines.sh a <target-a> <install-path>
   validation/l3-real-engines.sh b <target-b> <install-path>
   validation/l3-real-engines.sh c <target-c> <install-path>
   ```

   If the first review approves, no fixer ran and the stage fails. Run again
   with another issue from the same fixture, for example
   `LADDER_L3_ISSUE=issue-2.md`. A thorough implementer model often passes
   its first review. `LADDER_ENGINE_MODEL=sonnet` selects a lighter route for
   setup's probe, which saves it for the tick. Pass a Codex model for C.

   Setup's probe must support the target's mode, or the stage stops before it
   creates an issue. A and C need `pass`. B also accepts `auto_failed`: the host
   denied the ungranted command, and `dontAsk` relies on that denial. Any other
   outcome does not show that the host enforces the grants. A light model can
   still fail within `dontAsk` grants: on the first ladder run, `haiku` did.

   If the stage reports an engine that is still in flight, follow
   [Engines that outlive a run](#engines-that-outlive-a-run) before you continue.
   Do not edit a ladder script while a run executes it: bash reads the file
   as it runs.
6. Run the [second-account check](#second-account-check).
7. Stop every tick loop that runs from the install. Then run L4 on the config
   that L3 wrote, and name the three targets it must still configure:

   ```bash
   PR_PIPELINE_CONFIG=$LADDER_WORK/l3-operator/config.toml \
     validation/l4-upgrade.sh <source> <target-a> <target-b> <target-c>
   ```

   L4 publishes nothing if the config is missing or lacks a named target, if the
   two manifests in `<source>` do not both hold the installed version, or if an
   engine from L2 or L3 is still in flight. It also stops if `<source>` or the
   installed copy no longer holds the candidate. After a run, `<source>` holds
   the bump: to run L4 again, push the candidate again and repeat L1. If you run
   L4 without L3, omit `PR_PIPELINE_CONFIG` and the targets. L4 then checks your
   own config.
8. Delete the throwaway repositories. Uninstall with
   `claude plugin uninstall pr-pipeline@pr-pipeline --scope local` and
   `claude plugin marketplace remove pr-pipeline --scope local`, run in
   `$LADDER_WORK/unrelated`.

Record the results on the validation issue. For each L3 target, include
`setup-probe.json` and `setup-write-config.json` from its run directory: they
show the route, the probe outcome and the saved configuration.

## Second-account check

Issue text becomes a prompt for an engine that holds your credentials. So the
pipeline must not start an issue that another account filed. You file the issue,
because that needs a second GitHub account. A script does the rest.

1. Sign in to GitHub as the second account. Open an issue on target A. If the
   repository is private, first invite the account as a collaborator.
2. As the operator, add the `ai:available` label to that issue. No issue of your
   own may have that label on target A, because the tick would start it. For the
   same reason, target A can have no open pull request that waits for a review
   or a fix, and no engine in flight. The script stops before the tick if it does.
3. As the operator, run the check. It runs one tick on the full queue:

   ```bash
   validation/second-account.sh <target-a> <issue> <install-path>
   ```

The check cannot spend money or give the other person's text to an engine. It
runs the tick with doubles in place of `claude` and `codex`. They answer the
version check, and they record and refuse any launch. A pipeline that starts the
issue fails the check with that record. The tick has then changed the issue's
labels, and its dispatch marker remains: run the command printed after
`recover:`, which keeps the doubles on `PATH`, and then remove the issue's `ai:`
labels.

An issue that did not start proves nothing by itself, because a failed queue
read or a blocked tick starts nothing either. So the check passes only when the
tick's own log has an `issue_authors_filtered` event whose count equals the
number of available issues from other accounts. Without that event the check
prints `inconclusive` and exits 2. Correct the cause and run it again.

## Engines that outlive a run

Each engine runs in its own session, so the end of a tick loop does not stop it.
L3 normally ends after the last engine is harvested. A timeout
(`LADDER_L3_MAX_MINUTES`), an interrupt or a human hold can end it earlier. A
paid engine can then still be running, with no loop to enforce its deadline or
harvest its result. L3 reports this as `FAIL  no engine is left without a
controller`, with the engine's worktree, stage, PID and state.

1. Do not run that target again, and do not run L4. Both refuse to start while
   the engine has a dispatch marker.
2. Run the command that L3 printed after `recover:`. It runs one tick for the
   issue. The tick harvests a finished engine and stops one that is past its
   deadline. While the engine is still working, wait and run the command again.
3. Look at `IN-FLIGHT ENGINES` in the output of
   `bash <install-path>/skills/status/status.sh`, run in the target's checkout.
   The engine is released when that section is empty.

After a timeout or an interrupt, the same tick can also start the next stage,
which costs money. To end the issue instead, add `ai:needs-human-decision` to it
before you run the command. If its PR is already open, add the label to the PR.
If a tick does not release the engine, see
[held engines](../skills/tick/DEBUG.md#held-engines). Do not delete the worktree
or its `dispatch.json` yourself: they are the only record of the engine.

## Reading results

Each check prints one `PASS` line or one `FAIL` line with the reason. The last
line is `RESULT`. The exit status is 0 when every check passed, 1 when a check
failed, and 2 when the stage could not run. L2 and L3 print the directory that
holds the evidence for the run: stub or observer logs, setup output, the audit
of opened files, and for L3 the engine streams and their cost.

A check that stops a stage early prints its `FAIL` line and `RESULT` at once: no
later engine run could repair it.

The evidence gates reject missing or invalid records:

- L1 and L4 require a zero CLI exit, a completed successful session, and a
  matching successful Bash result whose dashboard rendered both queues, empty,
  and each section after them. `dashboard.py` states that format. Output that
  is cut short or has an unavailable section fails. A requested command
  or a manifest on disk alone does not prove execution.
- L2 and L3 require a parsed audit log that includes an open of the installed
  `skills/tick/lib/tick.py` from the target checkout. An empty log or a log of
  unrelated file opens does not prove that the controller was audited.
- L3 saves each observer's argument array, working directory, dispatch marker
  and skill links in `*.launch.json`, the engine's stream in `*.jsonl`, its
  exit status in `*.exit`, and a Codex writer's prompt in `*.prompt`.
- For Claude writers (targets A and B), the fixer's own stream must hold a
  successful `Skill` call for `pr-pipeline:review-response-hygiene`. The
  fixer's PR, worktree and dispatch ID must agree with the controller launch
  log. Every writer launch must have exactly the expected arguments, in order:
  the target's permission mode, its grants, its saved `engine_settings`, and
  the tested install as `--plugin-dir`. An unknown option or an additional
  grant fails.
- For Codex writers (target C), the arguments must be exactly
  `codex exec --json --color never --approve-for-me`, an optional model and
  effort, then `-`. The dispatch marker must name C's own repository and branch
  as the publication destination, because the controller publishes the commit.
  Both streams must show C's verification command succeeding, as the whole
  script or the start of an `&&` list. A zero exit after a pipe, `;`, `||` or an
  earlier command does not prove that it passed.
- The check of a Codex prompt separates the controller's own instructions from
  the text that they quote: the issue, the review and the PR body. The
  instructions must name C's branch, `origin` as the only place that the
  controller publishes to, and C's verification command. A quotation of them does
  not count. The instructions must not name another target's verification command.
  A fixer's prompt can quote one from the review. No part of a prompt can name
  another configured target, as `owner/name`, in a GitHub URL or in a Git remote.
- The Codex fixer's stream must show a successful read of the hygiene skill
  through the link in its own worktree,
  `.agents/skills/pr-pipeline-review-response-hygiene/`. A read of the installed
  file by its own path does not show that the link works. The controller's skill
  links must resolve into the install.

`evidence.py` states the expected grants and arguments itself. If a pipeline
change alters them on purpose, update them there in the same PR.

## Offline checks

The suite runs the stage scripts, so a pipeline change that breaks them fails in
CI and not during a release:

```bash
.venv/bin/python -m pytest skills/tick/lib/test_validation_ladder.py \
  skills/tick/lib/test_validation_stages.py -q -n auto
```

| Test module | Real | Replaced |
|---|---|---|
| `test_validation_stages.py` | The complete L2, L3 and second-account scripts, setup, the tick, worktrees, commits and pushes | GitHub (a local double and a bare repository) and the engines |
| `test_validation_ladder.py` | The complete L1 and L4 scripts, L0 on a small repository, the dashboard and local Git | The `claude` CLI and its sessions |

These tests prove the scripts and the evidence checks. They do not show that a
candidate passed the marketplace, GitHub or paid-engine stages.

## Host conditions that change results

| Condition | Effect | What to do |
|---|---|---|
| A sandbox that blocks `ps` | Process start-time tests in `test_status.py` and `test_tick.py` fail | Run L0 with host process visibility |
| jq 1.6 first on `PATH` | Before #62, the dashboard's queue sections failed to compile | Test a candidate that includes #62 |
| A scratch directory on a filesystem mounted `noexec` | `PATH` lookup skips the canned engines and the observers | The stage stops before any effect. Set `LADDER_WORK` to another filesystem |
| A clone of a local path | `test_gh_snapshots.py` cannot resolve a repository, because it runs `gh` in the checkout | L0 resets the clone's `origin` to the source's GitHub URL |
| A directory marketplace (`marketplace add ./path`) | Claude Code runs the plugin from the source directory, so `${CLAUDE_PLUGIN_ROOT}` is not the cache entry and L4 cannot observe an update | Use a GitHub source |
| Claude user settings with `sandbox.autoAllowBashIfSandboxed` | Headless engines inherit the sandbox, Bash is auto-allowed, and setup's probe reports `unmeasurable` | Set `LADDER_ENGINE_SETTINGS='{"sandbox":{"enabled":false}}'` for A and B. The stage saves it as the shipped `engine_settings` option and checks that each launch carries it. C ignores it, because the tick refuses a Codex writer with that option set |
| A terminal shim that resolves `claude` again on `PATH` | Without a guard, the L3 observer and the shim call each other without end | The observer removes its own directory from `PATH` and refuses to re-enter |

## Known failure of target C

Target C cannot pass yet. The tick tells a Codex writer only that verification
commands are configured, and does not name them. The prompt then cannot show that
they are C's, so L3 reports that the instructions do not name
`python3 checks.py`. The tick must name the configured commands first.

## Not covered

- Mission Control. L3 turns it off in its own operator config: the page outlives
  the loop, and it locks the target's `.git` directory, which the audit of
  opened files does not allow.
- Loop, wake, and custody behavior under process faults. That belongs to the
  offline harness in #34, not to L2.
