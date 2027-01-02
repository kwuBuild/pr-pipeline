#!/usr/bin/env bash
# Select this Git checkout for Claude Code, Codex and the terminal, or return
# to the plugin. Each host finds the checkout through a link in its own skills
# folder. Beside the link, the pr-pipeline-source skill reports the checkout and
# still works when the checkout is missing. The launcher supplies
# PR_PIPELINE_HOME. Nothing here runs the pipeline.
# Guide: docs/guides/developer-installation.md
set -euo pipefail

root="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd -P)"
case "${1:-}" in
  install|remove) ;;
  *) echo 'Usage: developer-install.sh {install|remove}' >&2; exit 2 ;;
esac
# Take the same lock as setup before inspecting any destination.
# shellcheck source=../tick/install-launcher.sh
. "$root/skills/tick/install-launcher.sh"
claude_home="${CLAUDE_CONFIG_DIR:-$HOME/.claude}"
hosts=("$claude_home/skills" "$HOME/.agents/skills")
problems=0

problem() {
  printf 'FAIL: %s\n' "$*" >&2
  problems=1
}

links_here() {
  [[ -L "$1" && "$1" -ef "$root" ]]
}

source_skill() {
  cat <<SKILL
---
name: pr-pipeline-source
description: Show which Git checkout and commit PR Pipeline uses on this machine. Also use this skill when the user asks for PR Pipeline setup, status or tick and the matching pr-pipeline skill is not available in this session.
---

PR Pipeline runs from one Git checkout on this machine.

Checkout: $root

1. Run \`"$launcher" version\`.
2. If the command fails, show its error and stop. Do not search for, install or run another copy of PR Pipeline.
3. Otherwise report the source and the commit. If the user asked for setup, status or tick and that skill is not available, ask the user to start a new session, then stop.
SKILL
}

developer_launcher() {
  # Stable shell quoting across locales, including for non-ASCII paths.
  local LC_ALL=C
  echo '#!/usr/bin/env bash'
  echo '# pr-pipeline developer launcher. Written by skills/setup/developer-install.sh.'
  printf '# CLAUDE_CONFIG_DIR: %s\ncheckout=%q\n' "$claude_home" "$root"
  cat <<'LAUNCHER'
export PR_PIPELINE_HOME="${PR_PIPELINE_HOME-$checkout}"
launcher="$PR_PIPELINE_HOME/skills/tick/pr-pipeline.sh"
if [[ "$PR_PIPELINE_HOME" != /* || ! -f "$launcher" ]]; then
  echo "FAIL: the selected PR Pipeline checkout is missing: $PR_PIPELINE_HOME" >&2
  echo 'Restore the checkout at that path. If you set PR_PIPELINE_HOME yourself, unset it.' >&2
  echo 'Repair it or use the plugin: https://github.com/kwuBuild/pr-pipeline/blob/main/docs/guides/developer-installation.md#if-the-checkout-is-missing' >&2
  exit 3
fi
if [[ "${1:-}" == version ]]; then
  # Git hooks and shell aliases export the target repository's local variables.
  # Clear them only in this branch. Delegated commands still need the target.
  locals="$(git rev-parse --local-env-vars)" || exit 3
  while read -r name; do unset "$name"; done <<< "$locals"
  root="$(cd "$PR_PIPELINE_HOME" && pwd -P)" || exit 3
  if [[ "$(git -C "$root" rev-parse --show-toplevel 2>/dev/null)" != "$root" ]]; then
    echo "FAIL: $root is not the root of a Git checkout." >&2
    exit 3
  fi
  commit="$(git -C "$root" rev-parse --verify HEAD)" || exit 3
  changes="$(git -C "$root" status --porcelain)" || exit 3
  [[ -z "$changes" ]] || commit+=' with local changes'
  printf 'Source: %s\nCommit: %s\n' "$root" "$commit"
  exit 0
fi
exec bash "$launcher" "$@"
LAUNCHER
}

# A link to this checkout grants no authority over the file beside it.
generated() {
  [[ ! -L "$1" && -f "$1" ]] && "$2" | cmp -s - "$1"
}

recoverable_skill() {
  # Only an interrupted write beside our link can leave an empty skill.
  links_here "$1/pr-pipeline" && [[ ! -L "$2" ]] &&
    [[ ! -e "$2" || ( -f "$2" && ! -s "$2" ) ]]
}

standard_launcher() {
  [[ -f "$launcher" && ! -L "$launcher" ]] || return 1
  cmp -s "$source_dir/pr-pipeline.sh" "$launcher" && return 0
  # Setup copies the whole file. Match released copies byte for byte as well.
  "$interpreter" - "$launcher" <<'PYTHON'
import hashlib, sys
with open(sys.argv[1], 'rb') as script:
    digest = hashlib.file_digest(script, 'sha256').hexdigest()
sys.exit(digest not in {
    '578292c0718ccbed01eeb22f5ca4de43c794f99ba2dee71a452537afc4ef12b5',  # v0.3.0
    '3df0cb6c5b789e706df8774b5b674cd48e0ca741ab8d3c019064df4dde806196',  # v0.4.0
})
PYTHON
}

# Publish only complete regular files. Never redirect into a user's path.
publish() (
  local path="$1" render="$2" mode="$3" staged
  mkdir -p "$(dirname "$path")"
  staged="$(mktemp "$path.XXXXXX")"
  trap 'rm -f "$staged"' EXIT
  "$render" > "$staged"
  chmod "$mode" "$staged"
  mv -f "$staged" "$path"
)

# Print one removal command for each plugin that would hide or duplicate the
# checkout. The jq filter joins them, so a listing with no JSON still fails.
check_plugins() {
  local cli="$1" host="$2" filter="$3" found
  command -v "$cli" >/dev/null 2>&1 || return 0
  if ! found="$("$cli" plugin list --json 9<&- | jq -er "[$filter] | join(\"\\n\")")"; then
    problem "Could not read the $host plugins with '$cli plugin list --json'."
  elif [[ -n "$found" ]]; then
    problem "$host has the plugin installed. Remove it, then run this again:"$'\n'"$found"
  fi
}

install() {
  local host link folder skill
  # Exercise the exact version query before changing any host.
  developer_launcher | bash -s -- version >/dev/null || problems=1
  if [[ -e "$launcher" || -L "$launcher" ]] && ! generated "$launcher" developer_launcher && ! standard_launcher; then
    problem "$launcher already exists. Move it or remove its developer installation first."
  fi
  for host in "${hosts[@]}"; do
    link="$host/pr-pipeline"
    folder="$host/pr-pipeline-source"
    skill="$folder/SKILL.md"
    if ! links_here "$link" && [[ -e "$link" || -L "$link" ]]; then
      problem "$link already exists. Move it, or run 'developer-install.sh remove' in the checkout it links to."
    fi
    if [[ -L "$folder" || ( -e "$folder" && ! -d "$folder" ) ]]; then
      problem "$folder already exists. Move it first."
    elif [[ -d "$folder" ]] && ! generated "$skill" source_skill && ! recoverable_skill "$host" "$skill"; then
      problem "$folder already exists. Move it, or remove its developer installation first."
    fi
  done
  # Claude Code prefers an installed plugin over a linked folder with the same
  # name in any scope, even while the plugin is disabled.
  # shellcheck disable=SC2016
  check_plugins claude 'Claude Code' '
    if type == "array" then .[] else error("expected an array") end
    | select((.id | startswith("pr-pipeline@")) and .id != "pr-pipeline@skills-dir")
    | "claude plugin uninstall --scope \(.scope) \(.id)"
      + (if .projectPath then " (in \(.projectPath))" else "" end)'
  # Codex offers both copies under one name unless its plugin is disabled.
  # shellcheck disable=SC2016
  check_plugins codex Codex '
    .installed[] | select(.name == "pr-pipeline" and .enabled) | "codex plugin remove \(.pluginId)"'
  [[ "$problems" == 0 ]] || exit 1

  # Record the original Claude home before the first link. Keep it until
  # removal finishes so an interrupted operation can resume in the same home.
  publish "$launcher" developer_launcher 755
  for host in "${hosts[@]}"; do
    mkdir -p "$host"
    link="$host/pr-pipeline"
    links_here "$link" || "$interpreter" -c 'import os, sys; os.symlink(*sys.argv[1:])' "$root" "$link"
    publish "$host/pr-pipeline-source/SKILL.md" source_skill 644
    echo "Linked $link"
  done
  echo "Installed $launcher"
  "$launcher" version
  echo 'Start new Claude Code and Codex sessions to use this checkout.'
}

remove() {
  local host folder selected=0
  # A changed launcher may still select this checkout. Leave the selection
  # intact until the operator has saved their edits and resolved the conflict.
  if [[ -e "$launcher" || -L "$launcher" ]] && ! generated "$launcher" developer_launcher && ! standard_launcher; then
    for host in "${hosts[@]}"; do
      if links_here "$host/pr-pipeline"; then
        problem "Unexpected launcher at $launcher. Save it and move it aside before retrying."
        exit 1
      fi
    done
  fi
  for host in "${hosts[@]}"; do
    if links_here "$host/pr-pipeline"; then
      rm "$host/pr-pipeline"
      echo "Removed $host/pr-pipeline"
      selected=1
    fi
    folder="$host/pr-pipeline-source"
    if [[ ! -L "$folder" ]] && generated "$folder/SKILL.md" source_skill; then
      rm "$folder/SKILL.md"
      rmdir "$folder" 2>/dev/null || true
      selected=1
    fi
  done
  if generated "$launcher" developer_launcher || [[ "$selected" == 1 && ! -e "$launcher" && ! -L "$launcher" ]]; then
    install_standard_launcher
    selected=1
  fi
  if [[ "$selected" == 0 ]]; then
    echo "This checkout is not selected: $root"
    return
  fi
  echo 'To use the plugin, run the command for each host, then start new sessions:'
  echo '  claude plugin install pr-pipeline@pr-pipeline'
  echo '  codex plugin add pr-pipeline@pr-pipeline'
}

# The launcher records this path on a single comment line.
if [[ "$claude_home" != /* || "$claude_home" == *$'\n'* || "$claude_home" == *$'\r'* ]]; then
  problem "CLAUDE_CONFIG_DIR must be an absolute path on one line. Fix it or unset it."
fi
if [[ "${PR_PIPELINE_HOME+x}" == x ]]; then
  if [[ "$PR_PIPELINE_HOME" != /* || ( "$1" == install && ! "$PR_PIPELINE_HOME" -ef "$root" ) ||
        ( "$1" == remove && "$PR_PIPELINE_HOME" -ef "$root" ) ]]; then
    problem "Run unset PR_PIPELINE_HOME and clear the override in your shell profile first."
  fi
fi
if [[ -f "$launcher" && ! -L "$launcher" ]]; then
  original="$(sed -n '3s/^# CLAUDE_CONFIG_DIR: //p' "$launcher")"
  if [[ -n "$original" && "$original" != "$claude_home" ]]; then
    problem "Restore CLAUDE_CONFIG_DIR to '$original' before running $1."
  fi
fi
[[ "$problems" == 0 ]] || exit 1
"$1"
