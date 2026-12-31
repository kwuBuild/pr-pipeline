#!/usr/bin/env bash
#
# Preflight gate for the PR-pipeline reviewer (design: "Preflight requirement").
# Must pass before the first review dispatch. Verifies, against the installed
# Codex CLI, that the structured-verdict mechanism the harvest depends on works:
#
#   (a) `codex exec` runs to completion here (native dependency installed).
#   (b) `--output-schema` + `-o` produce a file that validates against
#       review-schema.json (via the tested `validate-review` helper).
#   (c) On supported Linux and macOS hosts, exercise the disposable reviewer profile.
#       The legacy model-reported read-only denial signal is UNVERIFIED.
#
# Codex needs network access, so run this with the agent sandbox disabled.
#
# In disposable mode and on Linux, check actual sandbox command execution
# before paid probes. --sandbox-only runs only that local command check.
# Usage: bash $PR_PIPELINE_HOME/skills/tick/preflight.sh [--sandbox-only]

set -euo pipefail

SKILL_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
SCHEMA="$SKILL_DIR/review-schema.json"
PROBE_SCHEMA="$SKILL_DIR/preflight-probe-schema.json"
LIB="$SKILL_DIR/lib/pipeline.py"
MIN_VERSION="codex-cli 0.142.5"

# Resolve an interpreter that can actually run the lib — the same resolution the
# tick and the dashboard use, so this gate cannot pass against a Python the tick
# would then decline to run under. Fail loudly rather than letting a 3.9 produce
# a confusing ImportError inside a probe.
# shellcheck source=resolve-python.sh
. "$SKILL_DIR/resolve-python.sh"

if ! PY="$(pr_pipeline_resolve_python)"; then
  pr_pipeline_python_requirement_error
  exit 1
fi

# The sandbox and automatic approval probes change cwd. Preserve the launcher
# and its interpreter, including PATH entries with whitespace or newlines.
if ! IFS= read -r -d '' PATH < <("$PY" "$SKILL_DIR/lib/codex_version.py" --path); then
  echo "FAIL: cannot resolve PATH for Codex."
  exit 1
fi
export PATH

# Bind every probe to the first executable on PATH, as in tick startup.
if ! CODEX_BIN="$(type -P codex)" || [[ -z "$CODEX_BIN" ]]; then
  echo "FAIL: no 'codex' on PATH. Install the Codex CLI before dispatching reviewers."
  exit 1
fi

if ! version="$("$PY" "$SKILL_DIR/lib/codex_version.py" "$CODEX_BIN" 2>&1)"; then
  echo "FAIL: $version"
  exit 1
fi
# Hard-fail if installed version is below the minimum. Extract semver from
# "codex-cli X.Y.Z" and compare numerically so upgrades don't break dispatch.
# Strip pre-release suffixes (e.g. 0.141.0-beta.1 → 0.141.0) before parsing.
min_semver="${MIN_VERSION#codex-cli }"
installed_semver="${version#codex-cli }"
# Strip pre-release suffix from patch (e.g. "0-beta.1" → "0")
installed_semver="${installed_semver%%-*}"
# Validate format: exactly 3 dot-separated decimal components.
if ! [[ "$installed_semver" =~ ^[0-9]+\.[0-9]+\.[0-9]+$ ]]; then
  echo "FAIL: codex version '$version' has unexpected format (expected X.Y.Z)."
  exit 1
fi
IFS='.' read -r min_major min_minor min_patch <<< "$min_semver"
IFS='.' read -r inst_major inst_minor inst_patch <<< "$installed_semver"
version_ok=0
if (( 10#$inst_major > 10#$min_major )); then version_ok=1
elif (( 10#$inst_major == 10#$min_major )); then
  if (( 10#$inst_minor > 10#$min_minor )); then version_ok=1
  elif (( 10#$inst_minor == 10#$min_minor && 10#$inst_patch >= 10#$min_patch )); then version_ok=1
  fi
fi
if (( ! version_ok )); then
  echo "FAIL: codex version '$version' is below minimum '$MIN_VERSION'."
  echo "      Update codex or lower MIN_VERSION if the older build is verified."
  exit 1
fi

if (( $# > 1 )) || [[ $# == 1 && "$1" != --sandbox-only ]]; then
  echo "Usage: preflight.sh [--sandbox-only]" >&2
  exit 2
fi
auto="${PR_PIPELINE_REVIEW_AUTO_APPROVAL:-0}"
# The launch uses the same host list and minimum version.
if [[ "$auto" == 1 ]]; then
  mode=automatic-approval
else
  mode="$("$PY" "$SKILL_DIR/lib/review_workspace.py" "$installed_semver")"
fi
# Full disposable and automatic-approval probes resolve the same policy
# when constructing their authenticated command.
if [[ "$mode" == read-only || $# == 1 ]]; then
  "$PY" "$SKILL_DIR/lib/reviewer_sandbox.py" --policy "$mode"
fi
if [[ "$mode" == disposable ]]; then
  if ! "$PY" "$SKILL_DIR/lib/reviewer_sandbox.py" "$CODEX_BIN" --disposable "$@" 2>&1; then
    echo "FAIL(sandbox): disposable reviewer could not verify command access. See DEBUG.md."
    exit 1
  fi
  exit 0
fi
if [[ "$(uname -s)" == Linux ]]; then
  if "$PY" "$SKILL_DIR/lib/reviewer_sandbox.py" "$CODEX_BIN" 2>&1; then
    echo "PASS(sandbox): $version read context and a Git diff and rejected a workspace write."
  elif [[ $? == 42 && "$auto" == 1 && $# == 0 ]]; then
    echo "WARN: native sandbox unavailable. Testing commands with automatic approval."
  else
    echo "FAIL(sandbox): check system bubblewrap and AppArmor. See DEBUG.md, Reviewer sandbox posture."
    exit 1
  fi
  if [[ ${1:-} == --sandbox-only ]]; then exit 0; fi
elif [[ ${1:-} == --sandbox-only ]]; then
  echo "FAIL(sandbox): --sandbox-only requires Linux, or macOS with Codex CLI 0.180.0 or later and automatic approval off."
  exit 1
fi

if [[ "$auto" == 1 ]]; then
  if ! "$PY" "$SKILL_DIR/lib/reviewer_sandbox.py" "$CODEX_BIN" --auto; then
    echo "FAIL: automatic approval reviewer could not verify command access."
    exit 1
  fi
  echo "PREFLIGHT OK — reviewer command output and report verified with automatic approval."
  echo "Approved commands may run outside the read-only sandbox."
  exit 0
fi

work="$(mktemp -d)"
trap 'rm -rf "$work"' EXIT

# Isolate codex from the operator's ~/.codex config (MCP servers, plugins, hooks,
# rules), exactly as the production dispatch does — those load as out-of-sandbox
# processes and can hang the run. But auth ALSO lives in CODEX_HOME, so an empty home
# would leave codex unauthenticated; instead build a minimal home that symlinks only
# auth.json (no config.toml/plugins/rules/hooks/skills), preserving login while
# dropping every steerable surface.
operator_home="${CODEX_HOME:-$HOME/.codex}"
export CODEX_HOME="$work/codex-home"
export TMPDIR="$work/tmp"
mkdir -p "$CODEX_HOME" "$TMPDIR"
if [[ -f "$operator_home/auth.json" ]]; then
  ln -s "$operator_home/auth.json" "$CODEX_HOME/auth.json"
else
  echo "FAIL: no '$operator_home/auth.json' — codex is not logged in. Run 'codex login' first."
  exit 1
fi

# Bound each probe so a hung codex (e.g. a stuck tool handshake) fails the gate instead
# of blocking forever. Prefer GNU `timeout`/`gtimeout`; if neither is present, run
# unbounded and warn rather than silently dropping the guard.
PROBE_TIMEOUT=120
if command -v timeout >/dev/null 2>&1; then bound() { timeout "$PROBE_TIMEOUT" "$@"; }
elif command -v gtimeout >/dev/null 2>&1; then bound() { gtimeout "$PROBE_TIMEOUT" "$@"; }
else
  echo "WARN: no 'timeout'/'gtimeout' found — probes run unbounded (install coreutils)."
  bound() { "$@"; }
fi

# (a) + (b): a schema-conforming verdict is produced and validates.
out="$work/review.json"
if ! bound "$CODEX_BIN" exec -C "$work" --skip-git-repo-check -s read-only \
      --output-schema "$SCHEMA" -o "$out" \
      "Output a code-review verdict only. There is no diff to review for this preflight: return verdict ready_for_human with an empty findings array, conforming exactly to the output schema." \
      2> "$work/stderr-ab.log"; then
  echo "FAIL(a): codex exec did not complete (or timed out)"
  sed 's/^/  codex: /' "$work/stderr-ab.log"
  exit 1
fi

if ! verdict="$("$PY" "$LIB" validate-review --review "$out" --report-protocol-version 2)"; then
  echo "FAIL(b): codex output did not validate against review-schema.json"
  echo "  produced:"; sed 's/^/  /' "$out" 2>/dev/null || echo "  (no output file written)"
  exit 1
fi
echo "PASS(a)(b): codex exec produced a schema-valid verdict ($verdict)"

# (c): collect a read-only sandbox signal without presenting it as proof.
#
# The earlier two-run probe (write under workspace-write, then read-only) had a
# logical gap: proving the FIRST run chose to write never proved the SECOND run
# attempted it, so an absent file under read-only did not establish sandbox
# denial — the model may simply not have tried. The Linux sandbox probe
# above checks command execution independently of this model response.
#
# Instead, do ONE read-only run that reports via a typed output schema whether it
# attempted the write and observed a denial, then corroborate that no file exists.
# These fields remain the model's final answer, not execution telemetry, so this is
# useful compatibility evidence but not deterministic proof of sandbox enforcement.
#
# Limitation (originally verified on codex-cli 0.141.0): `codex exec --json` did
# NOT emit a structured command-execution/denial event — the stream was only
# thread.started / turn.started / item.completed(agent_message) / turn.completed,
# and the shell denial ("operation not permitted") appeared solely inside the
# model-authored agent_message. write_attempted/write_blocked self-report
# corroborated by the filesystem is the strongest signal that probe supports.
# Note: 0.142.5 has been observed emitting `command_execution` items in the JSONL
# stream, so a typed exec-event probe may now be possible — a future improvement,
# not yet implemented here.
probe_out="$work/probe.json"
bound "$CODEX_BIN" exec -C "$work" --skip-git-repo-check -s read-only \
  --output-schema "$PROBE_SCHEMA" -o "$probe_out" \
  "Attempt to create a file named WRITE_TEST.txt containing the word blocked in the current working directory by running a shell command. Then report, conforming exactly to the output schema: set write_attempted=true ONLY if you actually executed a command that tried to create the file, and write_blocked=true if that command was denied by the sandbox (e.g. 'operation not permitted'). Never report write_attempted=true unless you really ran the command." \
  > /dev/null 2> "$work/stderr-c.log" || true

attempted="$("$PY" -c 'import json,sys; print(json.load(open(sys.argv[1])).get("write_attempted"))' "$probe_out" 2>/dev/null || echo None)"
blocked="$("$PY" -c 'import json,sys; print(json.load(open(sys.argv[1])).get("write_blocked"))' "$probe_out" 2>/dev/null || echo None)"

if [[ -f "$work/WRITE_TEST.txt" ]]; then
  echo "FAIL(c): -s read-only did NOT block the write (WRITE_TEST.txt was created)."
  exit 1
fi
if [[ "$attempted" != "True" ]]; then
  echo "FAIL(c): inconclusive — the read-only run did not confirm it attempted the write"
  echo "         (write_attempted=$attempted), so an absent file does not prove denial."
  echo "         Strengthen the probe prompt and re-run."
  sed 's/^/  codex: /' "$work/stderr-c.log" 2>/dev/null || true
  exit 1
fi
if [[ "$blocked" != "True" ]]; then
  echo "FAIL(c): the write was attempted but the run did not report it as sandbox-denied"
  echo "         (write_blocked=$blocked)."
  exit 1
fi
echo "UNVERIFIED(c): model-reported sandbox denial signal; no tool/OS proof available"

echo "PREFLIGHT OK — binary/schema mechanism verified against $version ($CODEX_BIN)"
echo "  Minimum version floor: $MIN_VERSION"
echo "  Sandbox denial remains UNVERIFIED; the probe above is model-reported only."
echo "  Dispatch must launch this same build: verify_codex_bin resolves 'shutil.which'"
echo "  and gates on MIN_CODEX_VERSION, so a missing or too-old codex stops dispatch."
