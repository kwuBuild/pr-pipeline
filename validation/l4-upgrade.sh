#!/usr/bin/env bash
#
# L4 - upgrade survival. Publish a version bump of the installed candidate,
# update the install the way an adopter does, and prove two things: the newly
# installed code is what a fresh session runs, and the operator config is
# byte-for-byte unchanged.
#
#   LADDER_WORK=/abs/scratch [PR_PIPELINE_CONFIG=/abs/config.toml] \
#     validation/l4-upgrade.sh <owner/name> [<l3-target>...]
#
# Run after L1, with the same LADDER_WORK and <owner/name>: L1's local-scope
# install in the unrelated project is the one updated. Point PR_PIPELINE_CONFIG
# at the config L3 wrote, and name the L3 targets, to check that their
# configuration survives. Without it, the operator's default config path is
# checked. The config must exist and configure a target: a missing file has
# nothing that could be lost. <owner/name> and the install must hold the files
# that L0 tested, so a second run needs the candidate pushed and installed again.
#
# Stop every tick loop running from the install first: the update replaces
# the versioned cache entry those loops run from. The stage refuses to start
# while an engine from an L2 or L3 run in this workspace is still in flight.
#
# The procedure is explicit because a marketplace refresh completing is not
# evidence of anything:
#   1. bump `version` in both plugin manifests, in one commit, and push it from
#      a new clone of <owner/name>;
#   2. `claude plugin marketplace update` refreshes the catalog;
#   3. `claude plugin update` updates the installed plugin, whose files must then
#      equal the pushed commit's;
#   4. a fresh session (a running one keeps its old CLAUDE_PLUGIN_ROOT) runs
#      the dashboard, and the root it ran from must hold the bumped version.
#
# Step 4 makes one short model call (LADDER_SESSION_MODEL, default sonnet).

set -uo pipefail

here="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck source=lib.sh
. "$here/lib.sh"

[ $# -ge 1 ] || ladder_die "usage: l4-upgrade.sh <owner/name of the candidate marketplace repo> [<l3-target>...]"
source_repo="$1"
shift
ladder_require claude gh git jq shasum
work="$(ladder_work)" || exit 2
project="$(ladder_project "$work")" || exit 2
old_version="$(ladder_installed "$project" version)"
old_path="$(ladder_installed "$project" installPath)"
[ -n "$old_version" ] || ladder_die "no local install in $project: run L1 first"

config="${PR_PIPELINE_CONFIG:-${CLAUDE_CONFIG_DIR:-$HOME/.claude}/pr-pipeline/config.toml}"
py="$(ladder_python "$old_path")" || exit 2
"$py" "$here/evidence.py" config "$config" "$@" >&2 || ladder_die "no saved configuration to check in $config"
digest() { shasum -a 256 "$1" | cut -d' ' -f1; }
config_before="$(digest "$config")" || ladder_die "cannot read $config"
for checkout in "$work"/l[23]-*/checkout; do
  [ -d "$checkout" ] || continue
  engines="$(ladder_engines "$old_path" "$checkout")" \
    || ladder_die "cannot read the engine state of $checkout"
  [ -z "$engines" ] || ladder_die "engines still use the install, from $checkout: $engines"
done
ladder_note "installed $old_version at $old_path; config $config ($config_before)"

# 1. Publish the bump. A new clone each time: one that an earlier run left can
# belong to another candidate repository. The repository and the install must
# still hold the candidate that L0 tested, whatever version they report.
source="$(mktemp -d "$work/l4-source.XXXXXX")" || ladder_die "cannot create a clone directory in $work"
ladder_source "$work" "$source_repo" "$source"
differences="$(ladder_differences "$source" "$old_path")"
[ -z "$differences" ] || ladder_die "the install is not the candidate: rerun L1 ($differences)"
new_version="$(printf '%s' "$old_version" | awk -F. -v OFS=. '{ $NF = $NF + 1; print }')"
# The release contract keeps one version in both files.
for manifest in .claude-plugin/plugin.json plugin.json; do
  published="$(jq -r .version "$source/$manifest")"
  [ "$published" = "$old_version" ] \
    || ladder_die "$source_repo has version ${published:-unknown} in $manifest but $old_version is installed: rerun L1"
  sed -i.bak "s/\"version\": \"$old_version\"/\"version\": \"$new_version\"/" "$source/$manifest" \
    && rm "$source/$manifest.bak"
  [ "$(jq -r .version "$source/$manifest")" = "$new_version" ] || ladder_die "version bump did not apply to $manifest"
done
git -C "$source" commit -q -am "chore: bump the ladder candidate to $new_version" || ladder_die "cannot commit the bump"
git -C "$source" push -q origin HEAD || ladder_die "cannot push the bump"
ladder_note "published $new_version to $source_repo"

# 2 and 3. Refresh the catalog, then update the installed plugin.
(cd "$project" && claude plugin marketplace update pr-pipeline) >&2 \
  || ladder_die "marketplace update failed"
(cd "$project" && claude plugin update "$LADDER_PLUGIN_ID" --scope local) >&2 \
  || ladder_die "plugin update failed"
new_path="$(ladder_installed "$project" installPath)"
installed="$(ladder_installed "$project" version)"
ladder_assert "the install record moved to $new_version" "installed=$installed at $new_path" \
  test "$installed" = "$new_version"
differences="$(ladder_differences "$source" "$new_path")"
ladder_assert "the updated files are the published bump's" "$differences" test -z "$differences"
old_kept="no"
[ -d "$old_path" ] && old_kept="yes"
ladder_note "previous cache entry $old_path still present after update: $old_kept"

# 4. A fresh session must run the new code.
report="$(ladder_status_session "$project" "$new_path" "$work/l4-session.jsonl")"
session_status=$?
printf '%s\n' "$report" >"$work/l4-session-report.json"
command="$(printf '%s' "$report" | jq -r '.bash[0].command // ""')"
running_root="${command#bash }"
running_root="${running_root%/skills/status/status.sh}"
running_version="$(jq -r .version "$running_root/.claude-plugin/plugin.json" 2>/dev/null)"
ladder_assert "a fresh session runs the dashboard from the new install" \
  "session exit=$session_status; ran: ${command:-nothing}" \
  test "$session_status" = 0 -a "$command" = "bash $new_path/skills/status/status.sh"
ladder_assert "the code that ran reports version $new_version" \
  "running root $running_root reports ${running_version:-nothing}" \
  test "$running_version" = "$new_version"
ladder_note "session cost: $(printf '%s' "$report" | jq -r '.cost_usd') USD"

config_after="$(digest "$config")" || config_after="unreadable"
ladder_assert "operator config unchanged by the update ($config)" \
  "before $config_before, after $config_after" test "$config_before" = "$config_after"

ladder_finish "L4"
