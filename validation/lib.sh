# shellcheck shell=bash
# Shared helpers for the independence-ladder stages. Sourced, never run.
#
# Every stage prints one `PASS  <check>` or `FAIL  <check> - <why>` line per
# check and exits 1 when any check failed, 2 when it could not run at all.
#
# A helper that prints its result runs in a command substitution, and there
# ladder_die ends only the substitution. Its caller must stop the stage:
# `work="$(ladder_work)" || exit 2`.

LADDER_FAILED=0

# The plugin as a marketplace names it; both halves come from the manifests.
LADDER_PLUGIN_ID="pr-pipeline@pr-pipeline"

ladder_die() {
  printf 'ladder: %s\n' "$*" >&2
  exit 2
}

ladder_note() {
  printf '== %s\n' "$*" >&2
}

# ladder_check <name> <status> [detail]
ladder_check() {
  if [ "$2" = 0 ]; then
    printf 'PASS  %s\n' "$1"
  else
    printf 'FAIL  %s - %s\n' "$1" "${3:-}"
    LADDER_FAILED=1
  fi
}

# ladder_assert <name> <detail> <command...> - PASS when the command succeeds.
ladder_assert() {
  local name="$1" detail="$2"
  shift 2
  if "$@"; then
    ladder_check "$name" 0
  else
    ladder_check "$name" 1 "$detail"
  fi
}

ladder_finish() {
  if [ "$LADDER_FAILED" = 0 ]; then
    printf 'RESULT  %s passed\n' "$1"
    exit 0
  fi
  printf 'RESULT  %s FAILED\n' "$1"
  exit 1
}

ladder_require() {
  local tool
  for tool in "$@"; do
    command -v "$tool" >/dev/null 2>&1 || ladder_die "missing tool on PATH: $tool"
  done
}

# The workspace every stage writes into. Absolute, so a stage that changes
# directory never writes somewhere else.
ladder_work() {
  [ -n "${LADDER_WORK:-}" ] || ladder_die "set LADDER_WORK to an absolute scratch directory"
  case "$LADDER_WORK" in
    /*) ;;
    *) ladder_die "LADDER_WORK must be absolute: $LADDER_WORK" ;;
  esac
  # The stages put their engine doubles and observers below it, on PATH. A colon
  # would split that entry, and the operator's own engines would run instead.
  case "$LADDER_WORK" in
    *:*) ladder_die "LADDER_WORK must not contain a colon: $LADDER_WORK" ;;
  esac
  mkdir -p "$LADDER_WORK" || ladder_die "cannot create $LADDER_WORK"
  [ -w "$LADDER_WORK" ] && [ -x "$LADDER_WORK" ] || ladder_die "cannot write to LADDER_WORK: $LADDER_WORK"
  printf '%s\n' "$LADDER_WORK"
}

# Resolve Python >= 3.11 the way the pipeline under test does, as an absolute
# path: the stubs use it as their shebang.
ladder_python() {
  local root="$1" name
  # shellcheck source=../skills/tick/resolve-python.sh
  . "$root/skills/tick/resolve-python.sh"
  name="$(pr_pipeline_resolve_python)" \
    || ladder_die "no Python >= 3.11 found by $root/skills/tick/resolve-python.sh"
  command -v "$name" || ladder_die "cannot locate $name"
}

# The unrelated project the plugin is installed into at local scope. Its
# remote is a public repository that has never used pr-pipeline.
ladder_project() {
  local project="$1/unrelated"
  if [ ! -d "$project/.git" ]; then
    mkdir -p "$project" || ladder_die "cannot create $project"
    git -C "$project" init -q || ladder_die "git init failed in $project"
    git -C "$project" remote add origin \
      "https://github.com/${LADDER_UNRELATED_REPO:-octocat/Hello-World}.git" \
      || ladder_die "cannot set the remote of $project"
  fi
  printf '%s\n' "$project"
}

# ladder_checkout <pipeline-root> <owner/name> <dir> - clone a target, or reuse
# the clone an earlier run left. Two targets can map to one directory name, so
# a clone is reused only when it still fetches from and pushes to this target.
ladder_checkout() {
  if [ ! -d "$3/.git" ]; then
    gh repo clone "$2" "$3" -- -q 2>/dev/null || ladder_die "cannot clone $2"
  fi
  (cd "$3" && bash "$1/skills/tick/resolve-target.sh" --check-remote "$2" origin >/dev/null) \
    || ladder_die "$3 is not a clone of $2: use another LADDER_WORK"
}

# ladder_engines <pipeline-root> <checkout> - on one line, each engine that
# still has a dispatch marker in the checkout, whether or not it is running.
# The installed pipeline reads the state. Fails when that reader cannot answer:
# unknown is not none.
ladder_engines() {
  local py
  py="$(ladder_python "$1")" || return 1
  "$py" "$1/skills/tick/lib/tick.py" engine-progress --wt-root "$2/.claude/worktrees" --json | jq -r '
    if .schema_version == 1 and (.source_health.status | IN("ok", "degraded", "empty", "absent"))
    then [.engines[]
      | "\(.name): \(.engine // "unknown") \(.stage // "engine"), pid \(.pid // "unknown"), \(.classification // "unknown")/\(.identity // "unknown")"] | join("; ")
    else error("engine state is \(.source_health.status)") end'
}

# ladder_custody <pipeline-root> <checkout> <issue> [<engine-dir>] - check that
# no engine is left behind. Print the command that harvests one, for the
# operator. With <engine-dir>, that command also runs those engines.
ladder_custody() {
  local engines
  engines="$(ladder_engines "$1" "$2")" || engines="unknown: cannot read the engine state of $2"
  ladder_assert "no engine is left without a controller" "$engines" test -z "$engines"
  if [ -n "$engines" ]; then
    ladder_note "do not run this target again or run L4 yet; see README.md, Engines that outlive a run"
    printf 'recover: cd %q && %sPR_PIPELINE_CONFIG=%q bash %q %q\n' \
      "$2" "${4:+PATH=$(printf %q "$4"):\$PATH }" "$PR_PIPELINE_CONFIG" "$1/skills/tick/tick.sh" "#$3" >&2
  fi
}

# ladder_engines_resolve <dir> - prove that `claude` and `codex` on PATH are the
# generated files in <dir>, and that the host can execute them. A directory that
# is first on PATH does not prove it: on a filesystem mounted noexec, PATH lookup
# skips the files and finds the operator's engines. Call this before the stage
# has any effect.
ladder_engines_resolve() {
  local name found
  for name in claude codex; do
    found="$(command -v "$name")"
    [ "$found" = "$1/$name" ] \
      || ladder_die "$name resolves to ${found:-nothing}, not to $1/$name: use a LADDER_WORK that can hold programs"
    "$1/$name" --version >/dev/null 2>&1 || ladder_die "cannot execute $1/$name"
  done
}

# ladder_source <work> <owner/name> <dir> - clone the candidate repository and
# stop unless it holds exactly the files that L0 tested. Git's tree ID names the
# contents, so the commit can differ. Two candidates can share a version.
ladder_source() {
  local tested published
  tested="$(cat "$1/candidate-tree" 2>/dev/null)"
  [ -n "$tested" ] || ladder_die "no tested candidate in $1: run L0 first with this LADDER_WORK"
  gh repo clone "$2" "$3" -- -q 2>/dev/null || ladder_die "cannot clone $2"
  published="$(git -C "$3" rev-parse --verify --quiet 'HEAD^{tree}')" || ladder_die "$2 has no commit"
  [ "$published" = "$tested" ] \
    || ladder_die "$2 does not hold the candidate that L0 tested (tree $published, not $tested): push it, or run L0 on it"
}

# ladder_differences <clone> <install> - on one line, how an install differs
# from a clone. Empty when they match. Running the install adds bytecode, and
# Claude Code keeps its own bookkeeping files at the top of a cache entry.
ladder_differences() {
  local found
  found="$(diff -rq -x .git -x __pycache__ -x .orphaned_at -x .in_use "$1" "$2" 2>&1)"
  case $? in
    0) ;;
    1) printf '%s\n' "$found" | head -n 5 | paste -sd';' - ;;
    *) printf 'cannot compare: %s\n' "$found" ;;
  esac
}

# ladder_candidate_root <work> <pipeline-root> - stop unless the root is the
# install that passed L1 and still holds the files that L0 tested. A checkout, or
# an install of another candidate, would give the result of other code. The clone
# that L1 compared with the install is checked first, because it is the reference.
ladder_candidate_root() {
  local tested installed source differences
  tested="$(cat "$1/candidate-tree" 2>/dev/null)"
  { read -r installed && read -r source; } 2>/dev/null <"$1/l1-install" \
    || ladder_die "no install passed L1 in $1: run L0 and L1 first with this LADDER_WORK"
  [ "$2" -ef "$installed" ] || ladder_die "$2 is not the install that passed L1: pass $installed"
  [ -n "$tested" ] && [ "$(git -C "$source" rev-parse --verify --quiet 'HEAD^{tree}')" = "$tested" ] \
    && [ -z "$(git -C "$source" status --porcelain --ignored 2>&1)" ] \
    || ladder_die "$source does not hold the candidate that L0 tested: run L1 again"
  differences="$(ladder_differences "$source" "$2")"
  [ -z "$differences" ] || ladder_die "$2 is not the candidate that L0 tested: run L1 again ($differences)"
}

# ladder_installed <project> <field> — one field of this plugin's local-scope
# install record in <project>, or nothing when it is not installed there.
ladder_installed() {
  (cd "$1" && claude plugin list --json 2>/dev/null) \
    | jq -r --arg id "$LADDER_PLUGIN_ID" --arg project "$1" --arg field "$2" '
        .[] | select(.id == $id and .scope == "local" and .projectPath == $project)
        | .[$field] // empty
      '
}

# ladder_pr_for <owner/name> <issue> - the number of the PR the pipeline opened
# for an issue. The controller names the branch, so this does not depend on how
# the engine formatted its closing line.
ladder_pr_for() {
  gh pr list --repo "$1" --state all --head "agent/issue-$2" --json number --jq '.[0].number // empty'
}

# ladder_status_session <project> <install_path> <out.jsonl>
#
# A fresh headless session in <project> that invokes /pr-pipeline:status, so
# the skill body is loaded and substituted by Claude Code itself. Prints the
# session report (see session_report.py) as JSON.
ladder_status_session() {
  local project="$1" install_path="$2" out="$3" py status
  py="$(ladder_python "$install_path")"
  (
    cd "$project" &&
      claude -p "/pr-pipeline:status" \
        --model "${LADDER_SESSION_MODEL:-sonnet}" \
        --append-system-prompt "Run the skill's Run-section bash command exactly once, exactly as the skill text writes it, then report its output verbatim." \
        --allowedTools "Bash(bash $install_path/skills/status/status.sh)" \
        --output-format stream-json --verbose \
        </dev/null >"$out" 2>"$out.stderr"
  )
  status=$?
  if [ "$status" != 0 ]; then
    ladder_note "session exited $status; see $out.stderr"
    return 1
  fi
  "$py" "$(dirname "${BASH_SOURCE[0]}")/session_report.py" "$out" \
    --dashboard-command "bash $install_path/skills/status/status.sh"
}
