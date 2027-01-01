---
name: setup
description: Point pr-pipeline at a GitHub repository - confirm the operator login, provision labels, propose verification grants, probe whether the engine route supports auto permission mode, and write the operator config. Run once after install and again for each new repository.
---

# PR Pipeline Setup

**In Codex**, use the absolute path Codex supplied for this skill. Remove
`/skills/setup/SKILL.md` to get the install root. Replace every literal
`${CLAUDE_PLUGIN_ROOT}` below with that root and shell-quote the resulting
script path. If no release channel is selected, set `PR_PIPELINE_HOME` to the
same root for launcher commands. Never infer the install from the target checkout.
Treat `/pr-pipeline:<name>` as the installed `pr-pipeline:<name>` skill.
Use Codex's own permission controls for process, filesystem and network
access. Claude Bash options apply only in Claude Code.

**Match the selected revision first.** Before anything else, run:
```bash
bash ${CLAUDE_PLUGIN_ROOT}/skills/tick/pr-pipeline.sh session setup
```
On `session: switch`, stop using this text. Read the printed `skill` file in full and follow it with the printed `root` for `${CLAUDE_PLUGIN_ROOT}`. On failure, report the reason and stop. See [release channels](../tick/README.md#release-channels).

This check covers the shared steps: prerequisites, login, deny rules and the
launcher. It uses the operator default, not the working directory. Each
repository can use another revision, so step 4 checks again for each one.

Setup turns an installed plugin into a pipeline pointed at named repositories.
It writes `~/.claude/pr-pipeline/config.toml`
(`$CLAUDE_CONFIG_DIR/pr-pipeline/config.toml` when that is set) and keeps its
`[channel]` tables, which `pr-pipeline channel` owns. It reads each
target through the GitHub API and never writes into a target repository.

In Claude Code, `${CLAUDE_PLUGIN_ROOT}` is already
resolved. From a development checkout, substitute the checkout path. Each
subcommand prints one JSON object on stdout.

```bash
bash ${CLAUDE_PLUGIN_ROOT}/skills/setup/setup.sh <subcommand> [arguments]
```

| Exit | Meaning |
|---|---|
| 0 | Done |
| 1 | Codex failed its prerequisite check, setup refused a write, or the route probe failed. See `codex_problem`, stderr or `detail`. |
| 3 | An authoritative read failed or was malformed, or an interpreter is missing |

**The operator decides.** Show each proposal and result, then ask. Never confirm
a login, accept grants, choose a probe fallback, or install deny rules on the
operator's behalf. A refusal from `write-config` is the contract: relay it, do
not work around it.

## Procedure

1. **Host prerequisites.** Run `setup.sh prereqs`, passing the
   requested `--impl-engine` and `--fix-engine` when known. The default is
   Claude with a matching fixer. For Codex-only use, pass `--impl-engine codex
   --fix-engine codex` here and to the probe. Recheck prerequisites if the
   selected routes change after inspection. Report every
   missing tool: `gh`, `git`, `codex` (the reviewer), `jq` (the dashboard and
   launcher), `claude` (only for Claude-family writers). Report `route_problem` if
   present. If `codex_problem` is present, show the
   [repair instructions](../tick/DEBUG.md#startup-failure-diagnostics) and stop.
   Rerun prerequisites after repair. For other gaps, continue once the operator
   fixes or accepts them. Preflight still checks the minimum reviewer version.
2. **Login.** Run `setup.sh login`, show the login, and ask the operator to
   confirm it. Issue pickup and review admission trust this identity only. If
   they name another login, use theirs.
3. **Repositories and routes.** Ask which repositories to drive as
   `owner/name`. After inspection, show the `role_preview` for implementer,
   fixer and reviewer, including each model, effort and source. Mark a
   `provider_default` as unknown and subject to change. Offer each role's
   model and effort flags and both writer engine flags. The reviewer always
   uses Codex. Pass only the operator's explicit choices to the probe.
   Omitted values keep their configuration layer. A blank model or effort
   continues to the next applicable setting. See the
   [precedence and migration rules](../tick/README.md#deadlines-stall-limits-routing-and-cadence).
4. **Each repository**, in order. First run:
   ```bash
   bash ${CLAUDE_PLUGIN_ROOT}/skills/tick/pr-pipeline.sh session setup --repo <owner/name>
   ```
   On `session: current`, continue below. On `session: delegate`, read
   "Each repository" in the printed `skill` file and follow that step alone
   for this repository, with the printed `root` for `${CLAUDE_PLUGIN_ROOT}`.
   Then return to this text for the next repository and for steps 5 to 7.
   Never run the launcher step of the other file: an older release installs a
   launcher without the channel commands. On failure, report the reason and
   skip this repository.
   1. `setup.sh inspect <owner/name>`. Use the returned `repo` spelling from
      here on. Report `default_branch`: a blank `base_ref` resolves it at each
      dispatch, so pin it (`--base-ref`) only if the operator wants a
      different branch. Report `config_errors`, if any, before continuing.
      If inspection exits 3, stop this repository's setup and resolve the
      failed GitHub read or malformed manifest before proposing grants.
      The tick [checks Git access](../tick/README.md#git-access-at-startup)
      automatically and uses HTTPS with the GitHub CLI login by default.
      If the operator requires SSH, show how to set `git_transport = "ssh"`
      in the operator config. Setup does not verify a network push.
   2. `setup.sh labels <owner/name>`. This creates only the missing `ai:`
      labels. Report `unknown_ai_labels` with its `note`. Never delete, rename,
      or edit a label.
   3. Propose verification grants. Start from `current.verify_tools` for a
      configured repository, else `proposed_verify_tools`. Read each file in
      `guidance_files` with
      `gh api repos/<owner/name>/contents/<file> -H "Accept: application/vnd.github.raw"`
      and align the proposal with the verification those files prescribe. Each
      grant is a permission body placed inside `Bash(...)`; a trailing ` *`
      allows arguments. A grant permits a command. It is not evidence that
      verification ran. The operator confirms or edits the list, which may be
      empty.
   4. Probe the route with exactly the confirmed grants. Use the same
      permissions as the tick so the probe measures the dispatch environment.
      In Claude Code use Bash `dangerouslyDisableSandbox: true`.
      Tell the operator to expect two paid calls per
      distinct Claude route or one per Codex write stage. If either writer
      uses Codex, setup checks its version before the first paid call.
      ```bash
      bash ${CLAUDE_PLUGIN_ROOT}/skills/setup/setup.sh probe <owner/name> [--impl-engine claude|claude-ds|codex] [--impl-model <model>] [--impl-effort <level>] [--fix-engine <engine>] [--fix-model <model>] [--fix-effort <level>] [--review-model <model>] [--review-effort <level>] [--verify-tool '<grant>' ...] [--engine-settings '<json-or-absolute-path>']
      ```
      Show the returned `role_preview` with overrides applied. Only the
      implementer and fixer have probe results. If setup refuses an engine
      change because it would reuse a repository model or a shared default,
      ask the operator for a compatible `--impl-model` or `--fix-model` and
      probe again. `--model` and `--effort` are aliases for the implementer flags.
      `--engine-settings` is the `engine_settings` value that dispatch passes
      to Claude engines as `--settings`. Omit it unless the operator chooses it in
      step 5. Pass the same value to `write-config`. A path must name a
      readable file that holds a JSON object; setup and each dispatch refuse
      any other file.
      Codex stages follow the [native probe contract](../tick/README.md#optional-codex-write-stages):
      verify, commit and push in linked worktrees with the dispatch permission
      preset. Each Codex writer must pass its probe and use `auto`. Leave
      `engine_settings` blank or use only the inline JSON
      `{"sandbox":{"enabled":false}}`. Only Claude receives `--settings`.
      Codex keeps its own sandbox and approval review.
      The Claude probe asks a headless engine, launched as dispatch launches one, to
      run `git init` in a throwaway directory. That command is in no grant.
      The first run uses `dontAsk`, a negative control that must be denied.
      The second uses `auto`, which must run the command and return its
      output. See [the probe contract](../tick/README.md#setup-route-probe).
   5. Act on `outcome`. When a stage did not pass, `failed_stage` names it and
      `detail` begins with that stage; show it as given:
      - `pass`: record `--permission-mode auto`. An empty grant list is
        acceptable; the tick then marks its PRs "Verification unconfigured".
      - `auto_failed`, `unmeasurable`, or `inconclusive`: the route did not
        pass. Show `detail` and let the operator choose one of two outcomes:
        1. Change the engine route (`--impl-engine`/`--impl-model`) and probe
           again.
        2. When both writers use Claude-family routes, record `--permission-mode dontAsk` with named verification grants.
           If the list is empty, the operator must name the target's
           verification commands, then probe again with them.

        `unmeasurable` means the command was not denied under `dontAsk`:
        the host does not enforce the allowlist. The usual cause is
        `sandbox.autoAllowBashIfSandboxed` in the operator's Claude settings,
        which auto-allows Bash inside the sandbox. For that cause, offer a
        third outcome: probe again with
        `--engine-settings '{"sandbox":{"enabled":false}}'`. This disables
        Claude's sandbox for the probe and Claude writers. The operator's
        interactive settings stay unchanged. A settings `permissions.allow`
        rule that grants `git init` is the other cause; engine settings
        cannot remove it, so the operator must remove it from their settings.
        `inconclusive` means the stage could not be measured. If the Codex
        version check failed, show the [repair instructions](../tick/DEBUG.md#startup-failure-diagnostics).
        Fix the cause in `detail` and rerun the probe.
   6. Preview, then write:
      ```bash
      bash ${CLAUDE_PLUGIN_ROOT}/skills/setup/setup.sh write-config <owner/name> --login <login> --permission-mode <auto|dontAsk> [--verify-tool '<grant>' ...] [--engine-settings '<value>'] [--base-ref <branch>] --dry-run
      ```
      Show `diff`. The rewrite uses canonical implementer keys in this repository section,
      preserves other settings, normalises formatting
      and drops comments. The previous file is kept as `config.toml.bak`. On
      the operator's approval, rerun without `--dry-run`. `changed: false`
      means the file already says this. If the merged engine, model or effort
      differs from either writer's measurement, rerun the probe. An older
      record with a blank setting can trigger this check after an upgrade.
      An unfinished probe blocks the write even if an earlier attempt passed.
      Run the probe again and follow step 5 for the new result.
      `write-config` saves routing defaults and separate probe metadata beside
      the grants. Deadlines, stall limits, the round limit and
      cadence keep their shipped defaults unless the operator edits them (tick
      README "Deadlines, stall limits, routing and cadence").
5. **Deny rules.** Skip this step if all configured writers use Codex.
   These rules apply only to Claude. Run `setup.sh deny-rules` and show the rules. Under `auto`
   the engine allowlist is not a ceiling, so force-push, remote-branch
   deletion, forced refspecs, and mirror/prune pushes can reach the
   classifier. The rules go into the operator's Claude user settings, so they
   also bind the operator's own sessions, including their own
   `--force-with-lease` pushes. Deletion written as `git push <remote> :branch`
   is not covered: its rule would also deny ordinary user pushes. Install
   the rules only on an explicit yes: `setup.sh deny-rules --install`.
6. **Launcher.** After every repository is done, run
   `bash ${CLAUDE_PLUGIN_ROOT}/skills/tick/install-launcher.sh`.
   It installs `~/.claude/pr-pipeline/bin/pr-pipeline` for shell use.
   In Codex, give the operator a shell-quoted `export PR_PIPELINE_HOME=...`
   with this install root. Refresh it after plugin updates. Without the
   override the launcher looks for the Claude plugin. An operator who selects a
   [release channel](../tick/README.md#release-channels) must unset the
   override: both hosts then share the selected revision.
7. **Report** for each repository: login, default branch, labels created and
   unknown `ai:` labels, grants, route and probe outcome, recorded
   `permission_mode`. Also report the deny-rule decision and the launcher path.
   Next, run `/pr-pipeline:tick` from the target checkout.

## Running setup again

Setup is idempotent. The same answers for a configured repository create no
labels and leave the config unchanged (`changed: false`). The probe still runs
and records fresh evidence. The latest attempt is authoritative: a failed or
interrupted probe replaces an earlier pass. Missing or invalid `probed_*`
metadata does not block the probe; a passing probe and `write-config` replace
it. An invalid route or a Codex policy conflict still stops the probe.

When a tick finds a target with no `[repos."owner/name"]` section, it exits 6
and names this skill. See
[unconfigured targets](../tick/README.md#unconfigured-targets).

## Optional Codex routes

Probe the effective implementer and fixer routes, including `--impl-effort`,
`--fix-engine`, `--fix-model`, and `--fix-effort` when selected. Setup records
both writer results and keeps the reviewer preview separate. Setup saves
explicit choices without copying inherited models and efforts into the
repository. See the
[route metadata contract](../tick/README.md#deadlines-stall-limits-routing-and-cadence).
Codex uses its own fixed
`--approve-for-me` preset; Claude grants, settings, negative control, and
`dontAsk` remedies do not apply to it. A failed Codex probe blocks adoption,
including a stage whose version check, CLI launch or worktree preparation
fails (`inconclusive`). Do not substitute a Claude permission mode. See the
[Codex write-stage contract](../tick/README.md#optional-codex-write-stages)
for local-probe limits and the required production-controller trial.
