#!/usr/bin/env bash
#
# Transparent observer for a real engine binary (ladder stage L3). Installed
# first on PATH as `claude` or `codex` with @REAL@, @NAME@, @SELF_DIR@,
# @LOG_DIR@ and @PYTHON@ rewritten; the reviewer's scrubbed environment carries
# no ladder variables, so nothing is read from the environment.
#
# It runs the real binary with the same argv, stdin and exit status, and tees
# stdout to a log. The pipeline keeps a successful engine's stream nowhere, and
# the stream is the only record of which files a real engine read. For a Codex
# writer, which reads its prompt from stdin (a final `-`), it also keeps the
# prompt. Harvest removes the worktree, so the dispatch marker and the targets
# of the controller's skill links are recorded before the engine starts.
#
# The observer's own directory is removed from PATH first. @REAL@ may itself be
# a wrapper that looks up the next `claude` on PATH (a terminal's shim does);
# with the observer still on PATH that lookup finds the observer again, and the
# two call each other without end. The depth guard is a second stop for a
# wrapper that restores PATH.

real="@REAL@"
name="@NAME@"
self_dir="@SELF_DIR@"
if [ "${LADDER_OBSERVER_DEPTH:-0}" -gt 0 ]; then
  echo "ladder observer: re-entered through $real; refusing to recurse" >&2
  exit 97
fi
export LADDER_OBSERVER_DEPTH=1
path=":$PATH:"
path="${path//:$self_dir:/:}"
path="${path#:}"
export PATH="${path%:}"

log="@LOG_DIR@/$name-$(date -u +%Y%m%dT%H%M%SZ)-$$"
{ pwd; printf '%s\n' "$@"; } >"$log.argv"
# Preserve argument boundaries and the controller's lease before harvest can
# delete it. Version/setup probes legitimately have no dispatch marker.
if ! "@PYTHON@" - "$log.launch.json" "$@" <<'PY'
import json, os, pathlib, sys
marker = pathlib.Path("dispatch.json")
catalog = pathlib.Path(".agents/skills")
entry = {"cwd": os.getcwd(), "argv": sys.argv[2:],
         "dispatch": json.loads(marker.read_text()) if marker.exists() else None,
         "skill_links": {str(link.relative_to(catalog)): str(link.resolve())
                         for link in catalog.glob("pr-pipeline-*/*") if link.is_symlink()}}
pathlib.Path(sys.argv[1]).write_text(json.dumps(entry) + "\n")
PY
then
  exit 96
fi
if [ "$name" = codex ] && [ "${*: -1}" = - ]; then
  tee "$log.prompt" | "$real" "$@" | tee "$log.jsonl"
  status=${PIPESTATUS[1]}
else
  "$real" "$@" | tee "$log.jsonl"
  status=${PIPESTATUS[0]}
fi
printf '%s\n' "$status" >"$log.exit"
exit "$status"
