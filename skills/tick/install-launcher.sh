#!/usr/bin/env bash
# Setup's idempotent installation primitive. No plugin/config/target writes.
set -euo pipefail

if [[ "${HOME:-}" != /* ]]; then
  echo 'FAIL: launcher setup requires HOME to be an absolute directory.' >&2
  exit 3
fi
source_dir="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd -P)"
destination="$HOME/.claude/pr-pipeline/bin"
launcher="$destination/pr-pipeline"

# Both writers lock the same open directory, independent of CLAUDE_CONFIG_DIR.
# The shell keeps fd 9 open across preflight and all writes. A killed installer
# releases the lock without leaving a lock file to clean up.
# shellcheck source=resolve-python.sh
. "$source_dir/resolve-python.sh"
if ! interpreter="$(pr_pipeline_resolve_python)"; then
  pr_pipeline_python_requirement_error
  exit 3
fi
exec 9< "$HOME"
"$interpreter" -c '
import fcntl
try:
    fcntl.flock(9, fcntl.LOCK_EX | fcntl.LOCK_NB)
except BlockingIOError:
    raise SystemExit("FAIL: Another PR Pipeline installer is running. Retry after it finishes.")
'

install_standard_launcher() (
  mkdir -p "$destination"
  staged="$(mktemp "$destination/.pr-pipeline.XXXXXX")"
  trap 'rm -f "$staged"' EXIT
  trap 'exit 130' INT
  trap 'exit 143' TERM
  cp "$source_dir/pr-pipeline.sh" "$staged"
  chmod 755 "$staged"
  mv -f "$staged" "$launcher"
  printf 'Installed %s\n' "$launcher"
)

# developer-install.sh sources this file and restores the standard launcher
# only after checking ownership. Ordinary setup must keep a selection.
if [[ "${BASH_SOURCE[0]}" == "$0" ]]; then
  if [[ -f "$launcher" ]] && grep -qs '^# pr-pipeline developer launcher' "$launcher"; then
    printf 'Kept the developer launcher %s\n' "$launcher"
    echo 'Restore a missing checkout at its original path before running developer-install.sh remove.'
    exit 0
  fi
  install_standard_launcher
fi
