#!/usr/bin/env bash
# Copied outside the plugin cache by install-launcher.sh. Resolve on every call;
# neither this file's location nor a session's CLAUDE_PLUGIN_ROOT pins a version.
#
# Order: PR_PIPELINE_HOME, then the operator's release channel, then the enabled
# Claude plugin. A channel revision runs its own copy of this script, so its
# command list always matches its code.
set -uo pipefail

usage() {
  echo 'Usage: pr-pipeline {tick|enqueue|status|events|monitor|preflight|labels|adopt} [arguments...]'
  echo '       pr-pipeline channel [use stable|edge | unset | rollback] [--repo owner/name]'
  echo '       pr-pipeline update [stable|edge]'
  echo '       pr-pipeline version [--json]'
}

setup_error() {
  echo "FAIL: $*" >&2
  echo 'Setup: install and enable pr-pipeline@pr-pipeline, then rerun the launcher installation step (skills/tick/install-launcher.sh).' >&2
  echo 'For development, export PR_PIPELINE_HOME with an absolute checkout path.' >&2
  exit 3
}

# In an install the helpers keep their source layout. The copied launcher has
# them beside it. A launcher copied without them still finds the plugin.
here="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
manager="$here/lib/channels.py"
[[ -f "$manager" ]] || manager="$here/channels.py"

channel_manager() {
  local interpreter
  [[ -f "$manager" && -f "$here/resolve-python.sh" ]] \
    || setup_error 'This launcher has no channel support files.'
  # shellcheck source=resolve-python.sh
  . "$here/resolve-python.sh"
  if ! interpreter="$(pr_pipeline_resolve_python)"; then
    pr_pipeline_python_requirement_error
    exit 3
  fi
  exec "$interpreter" "$manager" "$@"
}

case "${1:-}" in
  -h|--help) usage; exit 0 ;;
  channel|update|version|session) channel_manager "$@"; exit ;;
  tick|enqueue) target=skills/tick/tick.sh ;;
  status) target=skills/status/status.sh ;;
  events) target=skills/status/events.sh ;;
  monitor) target=skills/status/monitor.py ;;
  preflight) target=skills/tick/preflight.sh ;;
  labels) target=skills/tick/lib/labels.py ;;
  adopt) target=skills/tick/lib/adopt.py ;;
  # channels.py asks which install a target without a channel would run.
  fallback-root) target=skills/tick/tick.sh ;;
  '') usage >&2; exit 2 ;;
  *) target='' ;;
esac

# An unselected channel needs no interpreter, so the dashboard still degrades
# instead of failing on a host without a usable Python.
channel_configured() {
  local config="${PR_PIPELINE_CONFIG:-${CLAUDE_CONFIG_DIR:-${HOME:-}/.claude}/pr-pipeline/config.toml}"
  # A running loop keeps its revision even after its channel is unselected.
  [[ -d "$(dirname "$config")/channels" ]] \
    || grep -Eqs "^[[:space:]]*(\[[[:space:]]*)?[\"']?channel" "$config"
}

if [[ "${PR_PIPELINE_HOME+x}" == x ]]; then
  install_root="$PR_PIPELINE_HOME"
  [[ "$install_root" == /* ]] || setup_error 'PR_PIPELINE_HOME must be a nonempty absolute checkout path; fix it or unset it.'
else
  selected=''
  if [[ "$1" != fallback-root ]] && channel_configured; then
    selected="$(channel_manager resolve "$@")" || exit 3
  fi
  if [[ -n "$selected" ]]; then
    # The second variable says that this is a selection and not an operator's pin.
    export PR_PIPELINE_HOME="$selected" PR_PIPELINE_SELECTED="$selected"
    exec bash "$selected/skills/tick/pr-pipeline.sh" "$@"
  fi
  if [[ -z "$target" ]]; then
    usage >&2
    exit 2
  fi
  command -v claude >/dev/null 2>&1 || setup_error 'claude is missing from PATH.'
  command -v jq >/dev/null 2>&1 || setup_error 'jq is missing from PATH.'
  plugins="$(claude plugin list --json)" || setup_error 'Could not list installed Claude plugins.'
  # Use Claude's inventory, including its enabled state and configured home,
  # instead of depending on its private registry layout or guessing by mtime.
  # Multiple enabled records are ambiguous; never launch an arbitrary version.
  scope=checkout
  if [[ "$1" == fallback-root && "${2:-}" == operator ]]; then
    scope=operator
  fi
  install_root="$(printf '%s' "$plugins" | jq -er --arg scope "$scope" '
    if type != "array" then error("expected plugin array") else . end
    | if all(.[]; type == "object") then . else error("invalid plugin record") end
    | map(select(.id == "pr-pipeline@pr-pipeline" and .enabled == true))
    | if length == 1 then .[0] else error("expected one enabled pr-pipeline install") end
    | if $scope == "checkout" or .scope == "user" or .scope == "managed"
      then .installPath else error("need an operator-wide plugin or the target checkout") end
    | if type == "string" then . else error("missing installPath") end
    | if startswith("/") and (test("[\\r\\n]") | not) then . else error("invalid installPath") end
  ')" || setup_error 'No unique enabled pr-pipeline install with an absolute path was found.'
fi

if [[ -z "$target" ]]; then
  # A newer override can have a command that this copy does not know.
  newer="$install_root/skills/tick/pr-pipeline.sh"
  if [[ -f "$newer" && ! "$newer" -ef "${BASH_SOURCE[0]}" ]]; then
    exec bash "$newer" "$@"
  fi
  usage >&2
  exit 2
fi
command_name="$1"
if [[ "$command_name" != enqueue ]]; then
  shift
fi

[[ -d "$install_root" && -f "$install_root/$target" ]] \
  || setup_error "The resolved install is missing $target: $install_root"
if [[ "$command_name" == fallback-root ]]; then
  printf '%s\n' "$install_root"
  exit 0
fi

# The selection may have changed while Claude looked up a legacy plugin.
if [[ "$command_name" == tick && -z "${PR_PIPELINE_HOME+x}" &&
      ! -f "$install_root/skills/tick/lib/channels.py" && -f "$manager" ]]; then
  channel_manager start-release "$install_root" "$@"
fi

# An explicit checkout bypasses resolution. Older dashboards cannot report
# that pin themselves. Keep their queue readable even without Python.
if [[ "$command_name" == status && -n "${PR_PIPELINE_HOME:-}" &&
      ! -f "$install_root/skills/tick/lib/channels.py" &&
      ! -f "$install_root/skills/tick/channel/channels.py" && -f "$manager" ]]; then
  if revision="$(channel_manager status-line "$install_root")"; then
    printf 'REVISION: %s\n' "$revision"
  fi
fi

# Keep the target checkout as cwd and replace this process so signals and exit
# status reach the existing entry points without another supervising wrapper.
if [[ "$command_name" == labels || "$command_name" == adopt || "$command_name" == monitor ]]; then
  [[ -f "$install_root/skills/tick/resolve-python.sh" ]] \
    || setup_error 'The resolved install is missing resolve-python.sh.'
  # shellcheck source=resolve-python.sh
  . "$install_root/skills/tick/resolve-python.sh"
  if ! interpreter="$(pr_pipeline_resolve_python)"; then
    pr_pipeline_python_requirement_error
    exit 3
  fi
  exec "$interpreter" "$install_root/$target" "$@"
fi
exec bash "$install_root/$target" "$@"
