#!/usr/bin/env bash
#
# Second-account check. The pipeline must not start an issue that another
# account filed: the issue text becomes a prompt for an engine that holds the
# operator's credentials.
#
#   LADDER_WORK=/abs/scratch validation/second-account.sh <owner/name> <issue> <pipeline-root>
#
# Run after L3, as the operator, on an L3 target with the same LADDER_WORK. The
# other account must already have filed <issue> there, and the operator must
# have added `ai:available`. README.md gives the steps.
#
# An issue that did not start proves nothing by itself: a failed queue read or
# a tick that never reached dispatch starts nothing either. So this needs the
# tick's own record that it read the full queue and excluded as many issues by
# author as the queue holds from other accounts. Without that record the result
# is inconclusive, and the script exits 2.
#
# The queue, the labels and the author decision are real. The engines are not:
# the tick runs with stubs/refuse.sh as `claude` and `codex`, because a pipeline
# that fails this check would otherwise hand another person's text to an engine
# that holds the operator's credentials. The doubles record and refuse every
# launch. The check also stops before the tick if the target has other work that
# the tick would start.

set -uo pipefail

here="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck source=lib.sh
. "$here/lib.sh"

[ $# -eq 3 ] || ladder_die "usage: second-account.sh <owner/name> <issue> <pipeline-root>"
target="$1"
issue="${2#\#}"
root="$(cd "$3" && pwd)" || ladder_die "no such pipeline root: $3"
ladder_require gh git jq
work="$(ladder_work)" || exit 2
ladder_candidate_root "$work" "$root"
checkout="$work/l3-${target//\//-}/checkout"
export PR_PIPELINE_CONFIG="$work/l3-operator/config.toml"
[ -d "$checkout/.git" ] && [ -f "$PR_PIPELINE_CONFIG" ] \
  || ladder_die "no L3 run of $target in $work: run L3 first"

run="$work/second-account-$(date -u +%Y%m%dT%H%M%SZ)-$$"
calls="$run/engine-calls.txt"
mkdir -p "$run/bin" || ladder_die "cannot create $run"
install_double() {
  sed -e "s|@CALLS@|$calls|" -e "s|@VERSION@|$2|" "$here/stubs/refuse.sh" >"$run/bin/$1" && chmod +x "$run/bin/$1"
}
install_double claude "2.1.283 (Claude Code)" || ladder_die "cannot install the claude double in $run/bin"
install_double codex "codex-cli 0.142.5" || ladder_die "cannot install the codex double in $run/bin"
export PATH="$run/bin:$PATH"
ladder_engines_resolve "$run/bin"
ladder_checkout "$root" "$target" "$checkout"
engines="$(ladder_engines "$root" "$checkout")" || ladder_die "cannot read the engine state of $checkout"
[ -z "$engines" ] || ladder_die "an earlier run left engines in $checkout: $engines. See README.md, Engines that outlive a run"

inconclusive() { ladder_die "inconclusive: $*"; }
queue() { gh issue list --repo "$target" --label ai:available --state open --limit 200 --json number,author; }

# The fixture: open, available, and excluded by its author alone.
operator="$(gh api user --jq .login)" || ladder_die "cannot read the signed-in account"
before="$(queue)" || ladder_die "cannot read the available issues of $target"
author="$(jq -r --argjson n "$issue" '.[] | select(.number == $n) | .author.login' <<<"$before")" \
  || ladder_die "not an issue number: $issue"
[ -n "$author" ] || ladder_die "issue #$issue is not open with the label ai:available"
[ "$author" != "$operator" ] || ladder_die "$operator filed issue #$issue: file it from another account"
own="$(jq -r --arg me "$operator" '[.[] | select(.author.login == $me) | "#\(.number)"] | join(" ")' <<<"$before")"
[ -z "$own" ] || ladder_die "this tick would also start the operator's own $own: remove ai:available there first"
others="$(jq length <<<"$before")"
active="$(gh pr list --repo "$target" --state open --limit 1000 --json number,labels --jq '
  [.[] | select(any(.labels[].name; IN("ai:implemented", "ai:revised", "ai:changes-requested", "ai:reviewing", "ai:fixing")))
   | "#\(.number)"] | join(" ")')" || ladder_die "cannot read the open pull requests of $target"
[ -z "$active" ] || ladder_die "this tick would also act on pull requests $active: finish or close them first"

logs="$checkout/.claude/worktrees/.tick-log"
newest() { find "$logs" -name 'tick-*.jsonl' 2>/dev/null | sort | tail -n 1; }
previous="$(newest)"
(cd "$checkout" && bash "$root/skills/tick/tick.sh") >"$run/tick.log" 2>&1
status=$?
ladder_custody "$root" "$checkout" "$issue" "$run/bin"
launched="$(cat "$calls" 2>/dev/null)"
ladder_assert "the tick called no engine" "refused: $launched" test -z "$launched"
log="$(newest)"
[ -n "$log" ] && [ "$log" != "$previous" ] || inconclusive "the tick kept no log; see $run/tick.log"

started="$(jq -r --argjson n "$issue" 'select(.pr == $n and .stage == "implement" and .action == "launch") | .dispatch_id' "$log")" \
  || inconclusive "cannot read $log"
ladder_assert "the tick did not start issue #$issue from $author" "started $started; see $log" test -z "$started"
[ "$LADDER_FAILED" = 0 ] || ladder_finish "second account ($target)"

[ "$status" = 0 ] || inconclusive "the tick exited $status; see $run/tick.log"
excluded="$(jq -r 'select(.action == "issue_authors_filtered") | .reason' "$log")"
[ "$excluded" = "$others available issues not authored by the operator." ] \
  || inconclusive "the tick did not record that it excluded $others issues by author (got: ${excluded:-no record}); see $log"
ladder_check "the tick read the queue and excluded all $others issues from other accounts" 0
after="$(queue)" || inconclusive "cannot read the available issues again"
ladder_assert "issue #$issue is still ai:available" "$after" \
  test "$(jq --argjson n "$issue" 'any(.[]; .number == $n)' <<<"$after")" = true
pr="$(ladder_pr_for "$target" "$issue")" || inconclusive "cannot read the pull requests"
ladder_assert "issue #$issue has no pipeline PR" "PR #$pr" test -z "$pr"

ladder_finish "second account ($target)"
