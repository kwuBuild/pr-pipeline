# Developer installation

Run PR Pipeline from one Git checkout of `main` to use merged changes before
the next release. You select the checkout once per machine. Claude Code, Codex
and the terminal then use it in every target repository.

This is optional. The [plugin](../../README.md#quick-start) stays the default,
and plugin users need no step from this guide.

## How each surface finds the checkout

| Surface | What the install adds |
|---|---|
| Claude Code | A link to the checkout at `~/.claude/skills/pr-pipeline`. Claude Code loads it as the plugin `pr-pipeline@skills-dir`. If you set `CLAUDE_CONFIG_DIR`, the link goes into its `skills` folder. |
| Codex | A link to the checkout at `~/.agents/skills/pr-pipeline`. |
| Terminal | A launcher at `~/.claude/pr-pipeline/bin/pr-pipeline`. It sets `PR_PIPELINE_HOME` to the checkout unless your shell already sets that variable. |

Both hosts read the skills directly from the checkout, so a skill and the
scripts that it runs always have the same commit. You use the same names as
with the plugin, for example `pr-pipeline:tick`. The target repository stays
the working directory.

The install also adds a `pr-pipeline-source` skill beside each link. It tells
the agent to run the launcher's `version` command and report the active
checkout and commit. If the command fails, the skill tells the agent to stop.

The install does not change your operator configuration, other skills or
target repositories.

## Install

You need Git, Python 3.11 or later, `jq` and at least one host. Use Claude
Code 2.1.157 or later, or Codex. These steps were tested with Claude Code
2.1.358 and Codex 0.180.0.

1. Stop every running loop and let its agents finish. See
   [Update between runs](#update-between-runs) for the reason.
2. Clone the repository into a folder that you use only for this installation.
   Do your development work in a different clone or worktree.

   ```bash
   git clone https://github.com/kwuBuild/pr-pipeline.git ~/.local/share/pr-pipeline
   ```

3. Remove the plugin from each host that has it. In Claude Code, disabling it
   is not enough, because a disabled plugin still reserves its name.

   ```bash
   claude plugin uninstall pr-pipeline@pr-pipeline
   codex plugin remove pr-pipeline@pr-pipeline
   ```

4. If you use `CLAUDE_CONFIG_DIR`, set it to an absolute path and keep that
   setting for future sessions, retries and removal. Otherwise leave it unset.
   Clear any `PR_PIPELINE_HOME` export that selects a different install.
   An explicit override must be an absolute path to the selected checkout.
5. Select the checkout.

   ```bash
   bash ~/.local/share/pr-pipeline/skills/setup/developer-install.sh install
   ```

   The script checks the Git checkout, plugin lists, skills and launcher
   before it writes. It accepts a standard launcher from this checkout or
   a supported release, and its own generated files. If it reports a
   conflict, resolve it and run the command again. Save any personal files
   before moving them aside.

   The launcher records the Claude configuration directory. If installation
   stops partway through, rerun it from the same checkout with the same
   settings. If another installer holds the lock, wait for it to finish first.

6. Start new Claude Code and Codex sessions. Run `pr-pipeline:setup` for each
   new target as usual. Its launcher step keeps the developer launcher.

If you have [permission rules](../../skills/tick/DEBUG.md#permission-requirements-for-unattended-runs) that contain the
plugin's path, use the absolute path of the Claude Code link in the table
above. It stays the same after updates.

## Show the active source

```bash
~/.claude/pr-pipeline/bin/pr-pipeline version
```

The command prints the source path and the full Git commit. It adds
`with local changes` when the files differ from that commit. In a session, ask
which PR Pipeline source is active, or use the `pr-pipeline-source` skill.

The plugin version cannot answer this question. It changes only with a release,
so many commits have the same version.

## Update between runs

Updates happen only when you run them. A running loop has its Python code in
memory, but it reads prompts and starts scripts from the checkout. Agents also
read skills from it. An update during a run can therefore mix two commits.

1. Stop every loop and [Mission Control](../../skills/status/MONITOR.md) page
   that uses the checkout. Let running agents finish. `pr-pipeline status`
   lists them for the current target.
2. Update the checkout. Git stops without a change if it cannot fast-forward.

   ```bash
   git -C ~/.local/share/pr-pipeline pull --ff-only
   ~/.claude/pr-pipeline/bin/pr-pipeline version
   ```

3. Read the `Unreleased` section of the [changelog](../../CHANGELOG.md) for
   upgrade steps.
4. Start new sessions, then start the loops again.

## Return to the plugin

1. Stop every running loop and let its agents finish.
2. Use the same `CLAUDE_CONFIG_DIR` as at installation. If the installer
   reports a different directory, restore the setting it names. For the
   default location, unset `CLAUDE_CONFIG_DIR`.
3. Clear the development override in your shell and remove its export from
   your shell profile. This includes overrides that name a host link.
   The standard launcher uses an explicit override before Claude plugin
   discovery. If you already use an absolute path to a separate Codex
   plugin and want to keep it, skip the `unset` command.

   ```bash
   unset PR_PIPELINE_HOME
   ```

4. Remove the selection from the original checkout. The installer removes
   its links and generated skills, keeps other files in the skill folders
   and restores the standard launcher. It leaves the checkout, your
   operator configuration and all target state in place.

   ```bash
   bash ~/.local/share/pr-pipeline/skills/setup/developer-install.sh remove
   ```

5. Install the plugin in each host that you use. If the host no longer knows
   the marketplace, follow the [quick start](../../README.md#quick-start).

   ```bash
   claude plugin install pr-pipeline@pr-pipeline
   codex plugin add pr-pipeline@pr-pipeline
   ```

6. Start new sessions. For terminal use with a Codex plugin, set
   [`PR_PIPELINE_HOME`](../../skills/tick/README.md#quick-start-checklist)
   to its current absolute install path. For Claude plugin discovery, leave
   it unset. You do not need to run setup again.

## If the checkout is missing

The launcher exits with code 3 and names the missing path. It does not fall
back to a plugin. The `pr-pipeline-source` skill stays available.

Restore the checkout at its original path. Move it back or repeat the
[clone step](#install) at that path. Keep the launcher and both skill
folders in place. They can contain the original selection or personal files.

To keep using the checkout, rerun `install` and check `pr-pipeline version`.
To [return to the plugin](#return-to-the-plugin), use the restored checkout's
`remove` command with the original Claude configuration directory.
