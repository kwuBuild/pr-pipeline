#!/usr/bin/env bash
#
# L3 - real engines. Run the installed pipeline's real `tick.sh --loop` against
# a throwaway target with real `claude` and `codex`, until the issue's PR
# reaches a terminal label. Paid: expect several engine runs per target.
#
#   LADDER_WORK=/abs/scratch validation/l3-real-engines.sh <a|b|c> <owner/name> <pipeline-root>
#
# <a|b|c> selects fixtures/l3-<a|b|c>/: the target's seed files (repo/), its
# default branch, writer engine, operator configuration and the setup probe
# outcomes that support its permission mode (target.env), and the issue
# (issue.md: title line, then body). Run it once per fixture, each against its
# own throwaway repository, so one operator config holds three differently
# configured targets. The config is isolated in the workspace through
# PR_PIPELINE_CONFIG and shared by the runs. In A and B, Claude implements and
# fixes. In C, Codex does. Run C after A or B is configured: it checks that no
# other target's configuration reaches C's engines.
#
# Setup runs through the installed entry point, including its real route
# probe (two short model calls for Claude, one per stage for Codex). Real
# engines are wrapped by stubs/observer.sh, which records each launch and tees
# its stream to the run directory: a successful harvest keeps no stream, and
# the stream is the only record of which files an engine read.
#
# Checks: the PR targets the fixture's default branch; its label history holds
# a rejection followed by a fix and a re-review that passes (a run approved
# first time proves nothing about the fixer: rerun with a new issue); the
# fixer loaded the hygiene skill from the pipeline root; every writer launch
# carried exactly this target's arguments and grants; and the tick opened no
# file in the target outside .claude/worktrees. No engine may be in flight when
# the loop has stopped: after a timeout, an interrupt or a hold, the stage names
# the engine and prints the command that harvests it.
#
# LADDER_L3_ISSUE names another issue file in the fixture, for a rerun when
# the first review approved. LADDER_ENGINE_MODEL is the implementer and fixer
# model that setup probes and saves; a lighter model makes a rejecting first
# review more likely. LADDER_ENGINE_SETTINGS is the shipped `engine_settings`
# value to save for a Claude target, for a host whose user settings must not
# reach unattended engines, for example '{"sandbox":{"enabled":false}}' where
# the operator's interactive sessions run sandboxed with
# autoAllowBashIfSandboxed: that setting auto-allows Bash, so the engine
# allowlist is not enforced and setup's probe is unmeasurable.
#
# Not covered here: the required check with an issue from a second GitHub
# account. second-account.sh does it.

set -uo pipefail

here="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck source=lib.sh
. "$here/lib.sh"

[ $# -eq 3 ] || ladder_die "usage: l3-real-engines.sh <a|b|c> <owner/name> <pipeline-root>"
fixture="$here/fixtures/l3-$1"
target="$2"
root="$(cd "$3" && pwd)" || ladder_die "no such pipeline root: $3"
[ -f "$fixture/target.env" ] || ladder_die "no fixture: $fixture"
# shellcheck source=fixtures/l3-a/target.env
. "$fixture/target.env"
ladder_require claude codex gh git jq
work="$(ladder_work)" || exit 2
ladder_candidate_root "$work" "$root"
run="$work/l3-${target//\//-}/run-$(date -u +%Y%m%dT%H%M%SZ)"
mkdir -p "$run/setup-bin" "$run/bin" "$run/hook" "$run/observed-setup" "$run/observed" \
  || ladder_die "cannot create $run"
py="$(ladder_python "$root")" || exit 2
export PR_PIPELINE_CONFIG="$work/l3-operator/config.toml"
# The setup lock is a directory here. If it could never be created, the wait
# for it would not end.
mkdir -p "$work/l3-operator" && [ -w "$work/l3-operator" ] || ladder_die "cannot write to $work/l3-operator"
settings="${LADDER_ENGINE_SETTINGS:-}"
# The tick refuses a Codex writer unless `engine_settings` is empty.
[ "$WRITER" = claude ] || settings=""

# Observers go first on PATH; each wraps the binary PATH resolved before it. An
# engine that ran without its observer would leave paid work with no evidence, so
# each observer must first run its engine's version check and record it. The
# record has no dispatch, so it is not one of the run's launches.
install_observers() {
  local dir="$1" logs="$2" name real
  for name in claude codex; do
    real="$(command -v "$name")" || return 1
    sed -e "s|@REAL@|$real|" -e "s|@NAME@|$name|" -e "s|@LOG_DIR@|$logs|" \
      -e "s|@PYTHON@|$py|" \
      -e "s|@SELF_DIR@|$dir|" \
      "$here/stubs/observer.sh" >"$dir/$name" || return 1
    chmod +x "$dir/$name" || return 1
  done
  # shellcheck disable=SC2030 # the check's own subshell
  (export PATH="$dir:$PATH" && ladder_engines_resolve "$dir") || return 1
  for name in claude codex; do
    compgen -G "$logs/$name-*.exit" >/dev/null || return 1
  done
}
install_observers "$run/setup-bin" "$run/observed-setup" || ladder_die "cannot install the observers in $run/setup-bin"
install_observers "$run/bin" "$run/observed" || ladder_die "cannot install the observers in $run/bin"
cp "$here/stubs/sitecustomize.py" "$run/hook/" || ladder_die "cannot install the audit hook in $run/hook"

# --- The target -----------------------------------------------------------

if ! gh repo view "$target" >/dev/null 2>&1; then
  ladder_note "creating private throwaway $target (default branch $DEFAULT_BRANCH)"
  gh repo create "$target" --private \
    --description "Throwaway target for the pr-pipeline independence ladder (L3). Safe to delete." >&2 \
    || ladder_die "cannot create $target"
  seed="$run/seed"
  gh repo clone "$target" "$seed" -- -q 2>/dev/null || ladder_die "cannot clone $target"
  git -C "$seed" checkout -q -b "$DEFAULT_BRANCH"
  cp -R "$fixture/repo/." "$seed/"
  git -C "$seed" add -A
  git -C "$seed" commit -q -m "chore: seed the L3 ladder target"
  git -C "$seed" push -q -u origin "$DEFAULT_BRANCH" || ladder_die "cannot push the seed commit"
  gh repo edit "$target" --default-branch "$DEFAULT_BRANCH" >&2 || ladder_die "cannot set the default branch"
fi
default_branch="$(gh repo view "$target" --json defaultBranchRef --jq .defaultBranchRef.name)"
ladder_assert "target default branch is $DEFAULT_BRANCH" "got $default_branch" \
  test "$default_branch" = "$DEFAULT_BRANCH"
checkout="$work/l3-${target//\//-}/checkout"
ladder_checkout "$root" "$target" "$checkout"
engines="$(ladder_engines "$root" "$checkout")" \
  || ladder_die "cannot read the engine state of $checkout"
[ -z "$engines" ] || ladder_die "an earlier run left engines in $checkout: $engines. See README.md, Engines that outlive a run"

# --- Setup, serialised: the targets share one operator config ------------

# A run killed inside this block leaves the lock directory behind, and every
# later run waits on it: remove it by hand once no setup is running.
lock="$PR_PIPELINE_CONFIG.ladder-lock"
ladder_note "waiting for the setup lock $lock"
until mkdir "$lock" 2>/dev/null; do sleep 2; done
# The loop starts Mission Control by default. That page outlives the loop, so it
# would still run from the install that L4 replaces. It also locks the target's
# .git directory, an open that the audit below does not allow.
grep -qs '^mission_control = false$' "$PR_PIPELINE_CONFIG" \
  || printf '\n[defaults]\nmission_control = false\n' >>"$PR_PIPELINE_CONFIG" \
  || { rmdir "$lock"; ladder_die "cannot write $PR_PIPELINE_CONFIG"; }
(
  # shellcheck disable=SC2030,SC2031 # the observers apply to setup's subshell only
  export PATH="$run/setup-bin:$PATH"
  setup() { (cd "$checkout" && bash "$root/skills/setup/setup.sh" "$@"); }
  login="$(setup login | jq -r .login)"
  setup labels "$target" >"$run/setup-labels.json" || exit 1
  # An empty --fix-engine clears a saved choice, so the fixer uses the writer.
  setup probe "$target" --impl-engine "$WRITER" --fix-engine "" \
    --impl-model "${LADDER_ENGINE_MODEL:-}" --engine-settings "$settings" \
    --verify-tool "$VERIFY_TOOL" >"$run/setup-probe.json"
  setup write-config "$target" --login "$login" --permission-mode "$PERMISSION_MODE" \
    --engine-settings "$settings" --verify-tool "$VERIFY_TOOL" >"$run/setup-write-config.json"
)
setup_status=$?
rmdir "$lock"
outcome="$(jq -r .outcome "$run/setup-probe.json" 2>/dev/null)"
case " $PROBE_OUTCOMES " in *" ${outcome:-none} "*) supported=0 ;; *) supported=1 ;; esac
ladder_check "setup probe outcome supports $PERMISSION_MODE ($PROBE_OUTCOMES)" "$supported" \
  "outcome=$outcome; see $run/setup-probe.json"
# Engine runs cost money, and none can repair a check that already failed.
[ "$LADDER_FAILED" = 0 ] || ladder_finish "L3 ($target)"
[ "$setup_status" = 0 ] || ladder_die "setup failed; see $run/setup-*.json"
if [ "$WRITER" = codex ]; then
  "$py" "$here/evidence.py" neighbours "$PR_PIPELINE_CONFIG" "$target" \
    || ladder_die "run target A or B first with this LADDER_WORK"
fi

# --- The run --------------------------------------------------------------

issue_file="$fixture/${LADDER_L3_ISSUE:-issue.md}"
[ -f "$issue_file" ] || ladder_die "no such issue fixture: $issue_file"
title="$(head -n 1 "$issue_file")"
issue_url="$(tail -n +2 "$issue_file" \
  | gh issue create --repo "$target" --label ai:available --title "$title" --body-file -)" \
  || ladder_die "cannot seed the issue"
issue="${issue_url##*/}"
ladder_note "seeded issue #$issue; starting the loop"

ai_labels() {
  gh "$1" view "$2" --repo "$target" --json labels \
    --jq '[.labels[].name | select(startswith("ai:"))] | join(",")' 2>/dev/null
}
(
  # shellcheck disable=SC2031 # the loop's own subshell, not setup's
  export PATH="$run/bin:$PATH" PYTHONPATH="$run/hook" OPEN_AUDIT_LOG="$run/opened.jsonl"
  cd "$checkout" && exec bash "$root/skills/tick/tick.sh" --loop "#$issue"
) >"$run/loop.log" 2>&1 &
loop_pid=$!
started=$(date +%s)
terminal=""
pr=""
interrupted=""
trap 'interrupted=1' INT TERM
while kill -0 "$loop_pid" 2>/dev/null; do
  sleep 60
  if [ -n "$interrupted" ]; then
    terminal="interrupted"
    break
  fi
  pr="$(ladder_pr_for "$target" "$issue")"
  issue_labels="$(ai_labels issue "$issue")"
  pr_labels=""
  [ -n "$pr" ] && pr_labels="$(ai_labels pr "$pr")"
  ladder_note "$(( ($(date +%s) - started) / 60 ))m: issue #$issue ${issue_labels:-none}; PR ${pr:-none} ${pr_labels}"
  case ",$pr_labels,$issue_labels," in
    *,ai:ready-for-human,* | *,ai:needs-human-decision,* | *,ai:max-iterations,*)
      terminal="${pr_labels:-$issue_labels}"
      break ;;
  esac
  if [ $(( $(date +%s) - started )) -gt $(( ${LADDER_L3_MAX_MINUTES:-180} * 60 )) ]; then
    terminal="timeout"
    break
  fi
done
# Stop the loop instead of waiting for its quiet heartbeats. It finishes the tick
# it is in, and starts nothing more.
kill -TERM "$loop_pid" 2>/dev/null
wait "$loop_pid"
loop_status=$?
trap - INT TERM
ladder_note "loop stopped (exit $loop_status) at: ${terminal:-loop exited by itself}"

# The loop's exit stops no engine: each one has its own session. After a normal
# end the last harvest has released them all. After a timeout, an interrupt or
# a human hold, a paid engine can still be running with nothing to harvest it.
ladder_custody "$root" "$checkout" "$issue"

# --- Assertions -----------------------------------------------------------

ladder_assert "the harvest opened a PR closing #$issue" "no PR" test -n "$pr"
[ -n "$pr" ] || ladder_finish "L3 ($target)"
base="$(gh pr view "$pr" --repo "$target" --json baseRefName --jq .baseRefName)"
ladder_assert "PR #$pr targets the default branch ($DEFAULT_BRANCH)" "base=$base" \
  test "$base" = "$DEFAULT_BRANCH"
ladder_assert "PR #$pr ends at ai:ready-for-human" "ended at: ${terminal:-unknown}" \
  test "$(ai_labels pr "$pr")" = "ai:ready-for-human"

history="$(gh api "repos/$target/issues/$pr/timeline" --paginate \
  --jq '.[] | select(.event == "labeled") | .label.name | select(startswith("ai:"))' | paste -sd, -)"
printf '%s\n' "$history" >"$run/pr-label-history.txt"
# shellcheck disable=SC2329 # invoked through ladder_assert
fixed_after_rejection() {
  [[ ",$history," =~ ,ai:changes-requested,ai:fixing,ai:revised,ai:reviewing,.*ai:ready-for-human, ]]
}
ladder_assert "a review rejected, the fixer ran, and a re-review passed" \
  "history=$history" fixed_after_rejection

head_ref="$(gh pr view "$pr" --repo "$target" --json headRefName --jq .headRefName)"
if [ "$WRITER" = codex ]; then
  ladder_assert "both Codex writers carried only this target's setup and used the installed skill" \
    "see $run/observed and the tick launch log" \
    "$py" "$here/evidence.py" codex "$run/observed" "$checkout" "$root" \
      "$PR_PIPELINE_CONFIG" "$target" "$issue" "$pr" "$head_ref" "$VERIFY_TOOL"
else
  ladder_assert "a real fixer loaded the hygiene skill" \
    "see $run/observed and the tick launch log" \
    "$py" "$here/evidence.py" skill-load "$run/observed" "$checkout" "$issue" "$pr"
  ladder_assert "all claude launches carried exactly $PERMISSION_MODE, this target's grants and the install" \
    "see $run/observed/*.launch.json" \
    "$py" "$here/evidence.py" launch "$run/observed" "$checkout" "$root" "$issue" "$pr" \
      "$PERMISSION_MODE" "$VERIFY_TOOL" "$settings"
fi

ladder_assert "the tick opened no file in the target outside .claude/worktrees" \
  "see $run/opened.jsonl" \
  "$py" "$here/evidence.py" audit "$run/opened.jsonl" "$checkout" "$root"

cost="$(cat "$run"/observed/claude-*.jsonl 2>/dev/null | jq -Rn '
  [inputs | fromjson? | select(.type == "result") | .total_cost_usd // 0] | add // 0')"
tokens="$(cat "$run"/observed/codex-*.jsonl 2>/dev/null | jq -Rn '
  [inputs | fromjson? | select(.type == "turn.completed")
   | (.usage.input_tokens // 0) + (.usage.output_tokens // 0)] | add // 0')"
ladder_note "cost: claude engines ${cost} USD; codex ${tokens} tokens; wall $(( ($(date +%s) - started) / 60 ))m"
ladder_note "evidence: $run"
ladder_finish "L3 ($target)"
