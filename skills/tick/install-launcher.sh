#!/usr/bin/env bash
# Setup's idempotent installation primitive. No plugin/config/target writes.
#
# The launcher selects a revision before any revision's code can run, so the
# files it needs for that travel with it. Each file is replaced atomically and
# the launcher comes last: an interrupted install leaves a working launcher.
set -euo pipefail

if [[ "${HOME:-}" != /* ]]; then
  echo 'FAIL: launcher setup requires HOME to be an absolute directory.' >&2
  exit 3
fi
source_dir="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
destination="$HOME/.claude/pr-pipeline/bin"
mkdir -p "$destination"
staged=""
trap 'rm -f "$staged"' EXIT
trap 'exit 130' INT
trap 'exit 143' TERM

install_file() {
  staged="$(mktemp "$destination/.pr-pipeline.XXXXXX")"
  cp "$source_dir/$1" "$staged"
  chmod "$3" "$staged"
  mv -f "$staged" "$destination/$2"
}

install_file resolve-python.sh resolve-python.sh 644
install_file resolve-target.sh resolve-target.sh 644
install_file lib/channels.py channels.py 644
install_file pr-pipeline.sh pr-pipeline 755
printf 'Installed %s\n' "$destination/pr-pipeline"
