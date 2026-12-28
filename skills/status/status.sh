#!/usr/bin/env bash
#
# Read-only status dashboard for the PR pipeline. Safe to run continuously in a
# watch loop in a separate terminal pane:
#
#   watch -n 5 '~/.claude/pr-pipeline/bin/pr-pipeline status'
#
# It makes no writes to pipeline state: it never edits labels, dispatches
# engines, or touches markers. (The Python calls below invoke a resolved
# interpreter directly and take no tick lock.) It only *reads* externalized
# state, so it cannot interfere with a running tick/loop:
#
#   1. GitHub labels      = pipeline stage   (queue / reviewing / done)
#   2. worktree markers   = live engine state (pid liveness, deadline, result)
#   3. loop record        = verified local loop identity
#   4. tick logs          = historical dispatch/cadence evidence
#
# Sections:
#   LOOP PROCESS       — read-only classification of the recorded local loop.
#   DISPATCH SCOPE     — the newest tick's scope (full queue, positional target,
#                        or --only list with its expansion; requested but
#                        unresolved after an early failure) and whether that
#                        tick-log evidence is active, ended, or STALE.
#   IN-FLIGHT ENGINES  — one row per live dispatch.json: which PR, stage, engine,
#                        whether the PID is still alive, whether its result file
#                        has landed, how long since the engine last produced
#                        output (`quiet-Nm`, or `STALLED-Nm` past the threshold),
#                        and minutes left before the hung-deadline.
#   PIPELINE STATE     — every open PR/issue carrying an ai: pipeline label,
#                        grouped by label so the queue is visible at a glance.
#                        Planning labels have their own section below; without
#                        Python they stay here as raw rows.
#   HANDED-OFF ISSUES  — open issues with no ai: label and an open closing PR,
#                        shown with each such PR's number and ai: label;
#                        two or more open closing PRs read as ambiguous.
#   PLANNING ITEMS     — items with ai:goal, ai:proposed, or ai:planned, with
#                        all their ai: labels. The tick never dispatches these.
#   PARKED ITEMS       — items with unknown ai: labels and no known workflow
#                        label; no dispatch query selects these items.

set -uo pipefail
# nullglob: suppress errors when globs match nothing. shopt is bash; setopt is zsh.
# Both are tried; the one for the wrong shell is a silent no-op.
shopt -s nullglob 2>/dev/null || true
setopt NULL_GLOB 2>/dev/null || true

# Resolve before looking for Python. Both tick and this dashboard use the
# same local-Git resolver; no configuration file or GitHub request is needed.
SKILL_DIR="$(cd "$(dirname "$0")" && pwd)"
TARGET="$(bash "$SKILL_DIR/../tick/resolve-target.sh")" || exit 2
REPO="${TARGET%%$'\n'*}"
# Anchor on the git common dir, not --show-toplevel: run from inside a linked
# worktree the latter names that worktree, whose .claude/worktrees is empty,
# and the dashboard would report zero in-flight engines for a busy pipeline.
COMMON_DIR="$(git rev-parse --git-common-dir)"
ROOT="$(cd "$(dirname "$COMMON_DIR")" && pwd)"
WT_ROOT="$ROOT/.claude/worktrees"
# Pipeline CODE is resolved relative to this script, not to the target repo:
# under a plugin install the skills live outside the repo entirely. Pipeline
# STATE (WT_ROOT, TICK_LOG_DIR) stays repo-relative — it belongs to the repo
# being operated on. Conflating the two is what makes a moved dashboard report
# a busy pipeline as idle.
TICK_LIB="$SKILL_DIR/../tick/lib"
NOW=$(date +%s)

# Resolve an interpreter that can actually run the lib — the same resolution the
# tick itself uses, so the dashboard cannot report on a tick it could not run.
# A too-old interpreter would fail every render into `?` — a dashboard reporting
# false idle, which is exactly the signal an operator uses to decide the
# pipeline is safe to touch. Unlike the tick, this is a warning and not an
# abort: the raw label sections below need no interpreter, and a dashboard
# that still shows the queue is worth more than one that refuses to start.
# shellcheck source=../tick/resolve-python.sh
. "$SKILL_DIR/../tick/resolve-python.sh"
PY="$(pr_pipeline_resolve_python || true)"
if [[ -z "$PY" ]]; then
  pr_pipeline_python_requirement_error WARN
  echo "      Loop process, engine progress, tick logs, and parked-item classification are unavailable." >&2
fi

# Progress verdicts, one `name<TAB>label` line per marker, from the same code
# the loop's stall watcher runs. A stall is "quiet past the threshold" *and*
# identity-verified live, and this script can prove neither: `kill -0` cannot
# tell a dispatched engine from whatever process inherited its PID, and the
# thresholds would have to be duplicated in a second language. A dashboard
# raising STALLED where the tick log stays silent teaches the operator to
# distrust both surfaces, so the verdict is computed once, in Python.
#
# Takes no pipeline lock and makes no pipeline state transition, so it is safe
# against a live tick. The interpreter is the one resolved above, not bare
# `python3`: tick.py is stdlib-only but needs 3.11+ for `tomllib`, and the
# ambient `python3` is whatever the operator's PATH resolves (3.9 on a stock
# macOS box), which would fail every render into `?`. If the call cannot be
# made at all the column reads `?` (see below) rather than guessing.
PROGRESS_VERDICTS=$("$PY" "$TICK_LIB/tick.py" engine-progress \
                      --wt-root "$WT_ROOT" 2>/dev/null || true)

echo "PR PIPELINE  ·  $(date '+%Y-%m-%d %H:%M:%S')  ·  repo $REPO"
echo "================================================================"

# --- LOOP PROCESS (local identity evidence) -------------------------------
# Render the shared JSON classification; shell never derives loop liveness.
if [[ -n "$PY" ]] && LOOP=$("$PY" -B "$TICK_LIB/tick.py" loop-status \
    --wt-root "$WT_ROOT" 2>/dev/null) \
    && LOOP_LINE=$(printf '%s' "$LOOP" | jq -er '
      "LOOP PROCESS: \(.state) · record_present=\(.record_present) · \(.reason)" +
      " · source=\(.source_health.record)/\(.source_health.process)" +
      " · observed_at=\(.observed_at)" +
      (if .record == null then "" else
        " · pid=\(.record.pid) · scope=\(.record.scope.mode) \(.record.scope.targets | join(","))"
       end)'); then
  echo "$LOOP_LINE"
else
  echo "LOOP PROCESS: unavailable · record_present=null · classifier_unavailable"
fi

# --- DISPATCH SCOPE (tick-log evidence) ------------------------------------
# This separate banner reports what the newest tick log recorded and whether its advertised next wake has passed, so a
# list-scoped loop that died reads STALE rather than as a live scope.
PIPELINE="$SKILL_DIR/../tick/lib/pipeline.py"
TICK_LOG_DIR="$ROOT/.claude/worktrees/.tick-log"
if [[ -n "$PY" ]] && SCOPE=$("$PY" "$PIPELINE" dispatch-scope --log-dir "$TICK_LOG_DIR" 2>/dev/null) \
   && [[ -n "$SCOPE" ]]; then
  echo "DISPATCH SCOPE: $SCOPE"
else
  echo "DISPATCH SCOPE: unavailable — scope report could not be produced"
fi

# Last confirmed local observations. Only the tick can verify a revision.
for notice in "$WT_ROOT"/.tick-state/comment-history/pr-*.json; do
  jq -r --arg repo "$REPO" '
    select(.repo == $repo) | .pr as $pr | .notices[] |
    "COMMENT HISTORY: PR #\($pr) " + gsub("[[:cntrl:]]"; " ")
  ' "$notice" || echo "COMMENT HISTORY: unreadable local evidence"
done

# --- IN-FLIGHT ENGINES (worktree markers) ---------------------------------
echo
echo "IN-FLIGHT ENGINES"
found=0
# Scan both pr-* (review/fix engines) and issue-* (implement engines).
for marker in "$WT_ROOT"/pr-*/dispatch.json "$WT_ROOT"/issue-*/dispatch.json; do
  found=1
  dir="$(dirname "$marker")"
  pr=$(jq -r '.pr_number // "?"' "$marker")
  stage=$(jq -r '.stage // "?"' "$marker")
  engine=$(jq -r '.engine // "?"' "$marker")
  pid=$(jq -r '.pid // 0' "$marker")
  # tick.py writes deadline (and start_time) as floats, and bash arithmetic
  # rejects a decimal point — so floor at the read boundary. A non-number
  # falls back to 0 rather than letting jq write an error to stderr. pid
  # needs no floor: it only reaches `kill -0` and printf, never $(( )).
  deadline=$(jq -r '
      if (.deadline | type) == "number" then (.deadline | floor) else 0 end
    ' "$marker")

  if kill -0 "$pid" 2>/dev/null; then alive="alive"; else alive="DEAD"; fi

  # Progress column. Liveness above proves the process exists; this says
  # whether it is still producing — `quiet-Nm`, `STALLED-Nm`, or `-` where no
  # progress clock exists (for example, a marker without a start time). The
  # verdict is looked up, never derived: `?` means the report above could not
  # be produced, which is different from "no progress contract" and must not
  # be rendered as either a clean row or a stall.
  progress=$(printf '%s\n' "$PROGRESS_VERDICTS" \
    | awk -F'\t' -v key="$(basename "$dir")" '$1 == key { print $2; exit }')
  [ -n "$progress" ] || progress="?"

  # -s, not -f: implement/fix engines redirect stdout into result.json, so it
  # exists at zero bytes from the moment of spawn. tick.py's classifier applies
  # the same size>0 rule (_nonempty_file), and the two must agree on what
  # "has a result" means or this column contradicts the harvest that follows.
  if [ -s "$dir/review.json" ] || [ -s "$dir/result.json" ]; then result="result-ready"; else result="working"; fi
  ttl=$(( (deadline - NOW) / 60 ))

  printf "  PR#%-5s %-7s %-6s pid=%-7s %-5s %-13s %-12s %4sm-to-deadline\n" \
    "$pr" "$stage" "$engine" "$pid" "$alive" "$result" "$progress" "$ttl"
done
[ "$found" = 0 ] && echo "  (none — no engines dispatched)"

# --- PIPELINE STATE (GitHub labels) ---------------------------------------
# The REST issues endpoint includes PRs. Read all pages once so older parked
# items cannot disappear behind the most recent 100 issues or pull requests.
# A failed or malformed read is unavailable, never an empty pipeline.
if ! ITEMS=$(gh api --hostname github.com \
    "repos/$REPO/issues?state=open&per_page=100" --paginate --slurp \
    | jq -ce '
        if type == "array" and all(.[]; type == "array")
          and all(.[][]; type == "object" and (.number | type) == "number"
            and (.title | type) == "string" and (.labels | type) == "array"
            and all(.labels[]; type == "object" and (.name | type) == "string"))
        then [.[][]] else error("invalid open-item response") end
      '); then
  ITEMS=""
  echo "WARN: GitHub pipeline state unavailable; could not read all open items." >&2
fi

# Planning labels come from the installed vocabulary, like the parked check
# below. Classify before the label rows: the rows leave the planning labels to
# their own section only when that section can show them. Otherwise
# PLANNING_LABELS stays empty and the raw rows keep every ai: label.
PLANNING_LABELS=""
PLANNING_ROWS=""
PLANNING_ERROR="Python planning-label read failed"
if [[ -n "$ITEMS" && -n "$PY" ]] \
   && PLANNING_LABELS=$("$PY" "$TICK_LIB/labels.py" planning 2>/dev/null \
     | jq -ce 'if type == "array" and all(.[]; type == "string") then .
               else error("invalid planning labels") end' 2>/dev/null); then
  if ! PLANNING_ROWS=$(printf '%s' "$ITEMS" | jq -r --argjson planning "$PLANNING_LABELS" '
      .[] | [.labels[].name | select(startswith("ai:"))] as $ai
      | select(any($ai[]; . as $name | any($planning[]; . == $name)))
      | "\(if has("pull_request") then "PR" else "issue" end)\t#\(.number)\t\($ai | sort | join(", "))\t\(.title[0:60])"
    '); then
    PLANNING_LABELS=""
    PLANNING_ROWS=""
    PLANNING_ERROR="planning classification failed"
  fi
else
  PLANNING_LABELS=""
fi

for kind in PRs issues; do
  echo
  echo "PIPELINE STATE (open $kind by ai: label)"
  if [[ -z "$ITEMS" ]]; then
    echo "  (unavailable — GitHub read failed)"
    continue
  fi
  # Retain every ai: label, including markerless in-flight states and unknown
  # labels, even when Python is unavailable for the classification below.
  # Planning labels leave these rows only when PLANNING ITEMS lists them.
  # The variable is `ai_label` because `label` is a jq keyword, and jq 1.6
  # rejects the whole program when a keyword names a variable.
  printf '%s' "$ITEMS" \
    | jq -r --arg kind "$kind" --argjson planning "${PLANNING_LABELS:-[]}" '
        .[] | select(has("pull_request") == ($kind == "PRs"))
        | . as $item
        | (.labels[].name | select(startswith("ai:"))) as $ai_label
        | select(any($planning[]; . == $ai_label) | not)
        | "\($ai_label)\t#\($item.number)\t\($item.title[0:60])"
      ' \
    | sort \
    | awk -F'\t' '{ printf "  %-22s %-6s %s\n", $1, $2, $3 }'
done

# --- HANDED-OFF ISSUES (GitHub closing-PR linkage) -------------------------
# When an implementer opens its PR, the issue loses its ai: label and the PR's
# label carries the stage. Without this section that issue reads as backlog.
# Candidates are open issues with no ai: label. The section reads, in order:
#   1. each candidate's issue-side linkage (closedByPullRequestsReferences, the
#      field _resolve_stage_targets reads), in GraphQL batches, not per issue;
#   2. the ai: labels of the open closing PRs the ITEMS read did not list (PRs
#      in another repository, or opened after that read), by PR node ID, in
#      GraphQL batches. A PR that ITEMS listed keeps its label from ITEMS, so
#      its row agrees with the PR's row in PIPELINE STATE.
# Each response is validated strictly. Any failed, partial, or malformed read
# makes the whole section unavailable, never "(none)" or a short list.
HANDOFF_BATCH=100
HANDOFF_FIELDS='number closedByPullRequestsReferences(first: 100, includeClosedPrs: false) {'
HANDOFF_FIELDS+=' pageInfo { hasNextPage } nodes { id number state repository { nameWithOwner } } }'
HANDOFF_LABEL_FIELDS='id number labels(first: 100) { pageInfo { hasNextPage } nodes { name } }'

# Print READER's validated results for each slice of up to HANDOFF_BATCH
# elements of the JSON array $1, joined with jq's `+` onto the start value $3.
# The loop is counted and has no input redirection: a here-string needs a
# temporary file under bash 3.2, and a failed loop redirection skips the
# loop without failing the script. Any failure returns 1.
read_in_batches() {
  local all=$1 reader=$2 merged=$3 count offset=0 chunk part
  count=$(printf '%s' "$all" | jq 'length') || return 1
  while (( offset < count )); do
    chunk=$(printf '%s' "$all" | jq -c --argjson offset "$offset" --argjson size "$HANDOFF_BATCH" \
              '.[$offset:$offset + $size]') \
      && part=$("$reader" "$chunk") \
      && merged=$(jq -cn --argjson a "$merged" --argjson b "$part" '$a + $b') \
      || return 1
    offset=$(( offset + HANDOFF_BATCH ))
  done
  printf '%s' "$merged"
}

# $1: a JSON array of issue numbers. Prints the issues that have one or more
# open closing PRs, each PR as its number, repository and node ID. The query
# text holds only aliases and validated integers; owner and name are variables.
# A repository name must match the tick config grammar (_CONFIG_REPO_RE);
# \A and \z also reject a final newline, which a `$` anchor would accept.
read_linkage_batch() {
  local query
  query=$(printf '%s' "$1" | jq -r --arg fields "$HANDOFF_FIELDS" '
      "query($owner: String!, $name: String!) { repository(owner: $owner, name: $name) { "
      + (map("i\(.): issue(number: \(.)) { \($fields) }") | join(" ")) + " } }"') || return 1
  gh api --hostname github.com graphql \
      -f owner="${REPO%%/*}" -f name="${REPO#*/}" -f query="$query" </dev/null \
    | jq -ce --argjson want "$1" '
        def positive: type == "number" and . > 0 and . == floor;
        def repository_name: type == "string"
          and test("\\A[A-Za-z0-9][A-Za-z0-9._-]*/[A-Za-z0-9._-]+\\z")
          and (split("/")[1] | . != "." and . != "..");
        def reference: type == "object" and (.number | positive)
          and (.id | type == "string" and length > 0)
          and (.state == "OPEN" or .state == "CLOSED" or .state == "MERGED")
          and (.repository | type == "object")
          and (.repository.nameWithOwner | repository_name);
        def linkage($n): type == "object" and .number == $n
          and (.closedByPullRequestsReferences | type == "object")
          and (.closedByPullRequestsReferences.pageInfo | type == "object")
          and .closedByPullRequestsReferences.pageInfo.hasNextPage == false
          and (.closedByPullRequestsReferences.nodes | type == "array")
          and all(.closedByPullRequestsReferences.nodes[]; reference);
        if type == "object" and (.data | type == "object")
          and (.data.repository | type == "object")
          and (.data.repository | keys) == ($want | map("i\(.)") | sort)
          and ([$want[] as $n | .data.repository["i\($n)"] | linkage($n)] | all)
        then [$want[] as $n
              | .data.repository["i\($n)"].closedByPullRequestsReferences.nodes
              | {number: $n, prs: [.[] | select(.state == "OPEN")
                                   | {number, id, repo: .repository.nameWithOwner}]}
              | select(.prs | length > 0)]
        else error("invalid closing-PR linkage response") end'
}

# $1: a JSON array of PRs, each {id, number} from the linkage read. Prints an
# object that maps each ID to the PR's ai: labels. The IDs travel as a GraphQL
# variable in the request body on stdin, so the query text holds no response
# data. Each node must repeat the linkage read's number for its ID. A label
# name with a control character is rejected: a tab or newline breaks the row.
read_label_batch() {
  printf '%s' "$1" \
    | jq -c --arg fields "$HANDOFF_LABEL_FIELDS" '
        {query: "query($ids: [ID!]!) { nodes(ids: $ids) { ... on PullRequest { \($fields) } } }",
         variables: {ids: map(.id)}}' \
    | gh api --hostname github.com graphql --input - \
    | jq -ce --argjson want "$1" '
        def label_name: type == "string" and all(explode[]; . >= 32 and . != 127);
        def pull($pr): type == "object" and .id == $pr.id and .number == $pr.number
          and (.labels | type == "object")
          and (.labels.pageInfo | type == "object")
          and .labels.pageInfo.hasNextPage == false
          and (.labels.nodes | type == "array")
          and all(.labels.nodes[]; type == "object" and (.name | label_name));
        if type == "object" and (.data | type == "object")
          and (.data.nodes | type == "array")
          and (.data.nodes | length) == ($want | length)
          and ([range(0; $want | length) as $k | .data.nodes[$k] | pull($want[$k])] | all)
        then .data.nodes
             | map({key: .id, value: [.labels.nodes[].name | select(startswith("ai:"))]})
             | from_entries
        else error("invalid closing-PR label response") end'
}

echo
echo "HANDED-OFF ISSUES (open issues with no ai: label → open closing PR and its label)"
if [[ -z "$ITEMS" ]]; then
  echo "  (unavailable — GitHub read failed)"
elif ! HANDOFF_CANDIDATES=$(printf '%s' "$ITEMS" | jq -c '
    [.[] | select((has("pull_request") | not)
                  and all(.labels[]; .name | startswith("ai:") | not))
         | .number
         | if . > 0 and . == floor then . else error("invalid issue number") end]
    | unique'); then
  echo "  (unavailable — candidate selection failed)"
# Mark each open closing PR as in this repository or not, and attach its ai:
# labels from ITEMS when ITEMS listed it; null marks a label to read by ID.
elif ! HANDOFFS=$(read_in_batches "$HANDOFF_CANDIDATES" read_linkage_batch '[]') \
     || ! HANDOFFS=$(printf '%s' "$ITEMS" | jq -c --argjson handoffs "$HANDOFFS" --arg repo "$REPO" '
          (map(select(has("pull_request")) | {key: (.number | tostring),
                value: [.labels[].name | select(startswith("ai:"))]}) | from_entries) as $listed
          | $handoffs
          | map(.prs |= map(((.repo | ascii_downcase) == ($repo | ascii_downcase)) as $here
                            | . + {here: $here,
                                   labels: (if $here then $listed[.number | tostring] else null end)}))'); then
  echo "  (unavailable — GitHub closing-PR linkage read failed)"
  echo "WARN: GitHub closing-PR linkage unavailable; handed-off issues are not shown." >&2
elif ! HANDOFF_UNREAD=$(printf '%s' "$HANDOFFS" \
          | jq -c '[.[].prs[] | select(.labels == null) | {id, number}] | unique') \
     || ! HANDOFF_LABELS=$(read_in_batches "$HANDOFF_UNREAD" read_label_batch '{}'); then
  echo "  (unavailable — GitHub closing-PR label read failed)"
  echo "WARN: GitHub closing-PR labels unavailable; handed-off issues are not shown." >&2
elif ! HANDOFF_ROWS=$(printf '%s' "$ITEMS" | jq -r --argjson handoffs "$HANDOFFS" \
          --argjson fetched "$HANDOFF_LABELS" '
      (map(select(has("pull_request") | not) | {key: (.number | tostring), value: .title})
       | from_entries) as $titles
      | $handoffs | sort_by(.number)[]
      | [.prs[] | (.labels // $fetched[.id] // error("closing-PR label not read")) as $ai
                | "PR \(if .here then "" else .repo end)#\(.number) \(if ($ai | length) == 0 then "no ai: label" else ($ai | join(",")) end)"] as $prs
      | "#\(.number)\t\(if ($prs | length) > 1 then "ambiguous: " else "" end)\($prs | join(", "))\t\(($titles[.number | tostring] // "")[0:60])"
    '); then
  echo "  (unavailable — handed-off issue rendering failed)"
elif [[ -n "$HANDOFF_ROWS" ]]; then
  printf '%s\n' "$HANDOFF_ROWS" \
    | awk -F'\t' '{ printf "  %-6s → %-32s %s\n", $1, $2, $3 }'
else
  echo "  (none)"
fi

echo
PLANNING_NAMES=$(printf '%s' "${PLANNING_LABELS:-[]}" | jq -r 'join(", ")' 2>/dev/null)
echo "PLANNING ITEMS (${PLANNING_NAMES:-planning labels} — tick never dispatches these)"
if [[ -z "$ITEMS" ]]; then
  echo "  (unavailable — GitHub read failed)"
elif [[ -z "$PLANNING_LABELS" ]]; then
  echo "  (unavailable — $PLANNING_ERROR; raw labels shown above)"
elif [[ -n "$PLANNING_ROWS" ]]; then
  printf '%s\n' "$PLANNING_ROWS" \
    | awk -F'\t' '{ printf "  %-5s %-6s %-28s %s\n", $1, $2, $3, $4 }'
else
  echo "  (none)"
fi

echo
echo "PARKED ITEMS (unknown ai: labels only — no dispatch query selects these)"
if [[ -z "$ITEMS" ]]; then
  echo "  (unavailable — GitHub read failed)"
elif ! VOCABULARY=$("$PY" "$TICK_LIB/labels.py" vocabulary 2>/dev/null); then
  echo "  (unavailable — Python vocabulary read failed; raw labels shown above)"
else
  if ! PARKED=$(printf '%s' "$ITEMS" | jq -r --argjson known "$VOCABULARY" '
      .[] | [.labels[].name | select(startswith("ai:"))] as $ai
      | select(($ai | length) > 0 and ($ai - $known) == $ai)
      | "\(if has("pull_request") then "PR" else "issue" end)\t#\(.number)\t\($ai | sort | join(", "))\t\(.title[0:60])"
    '); then
    echo "  (unavailable — vocabulary classification failed; raw labels shown above)"
  elif [[ -n "$PARKED" ]]; then
    printf '%s\n' "$PARKED" \
      | awk -F'\t' '{ printf "  %-5s %-6s %-28s %s\n", $1, $2, $3, $4 }'
  else
    echo "  (none)"
  fi
fi

# --- LAST TICK LOG SUMMARY ------------------------------------------------------
echo
echo "LAST TICK AUDIT LOG"
if entries=$("$PY" "$PIPELINE" tick-log-tail --log-dir "$TICK_LOG_DIR" 2>/dev/null) \
   && [ "$(printf '%s' "$entries" | jq 'length' 2>/dev/null)" -gt 0 ]; then
  printf '%s' "$entries" \
    | jq -r '.[] | "\(.ts|tonumber|strftime("%H:%M:%S"))  PR#\(.pr // "-")\t\(.phase)\t\(.stage)\t\(.action)\t\(.dispatch_id // "")\t\((.reason // "")[0:30])\t\(.engine // "")"' \
    | awk -F'\t' '{ printf "  %s  %-8s %-10s %-16s %-24s %-30s %s\n", $1, $2, $3, $4, $5, $6, $7 }' 2>/dev/null \
    || echo "  (could not render entries)"
else
  echo "  (no tick log entries found)"
fi
echo
echo "SKILLS (recent records; observations do not prove compliance)"
printf '%s' "${entries:-[]}" | jq -r '
  .[] | select(.action == "skill_context" or .action == "engine_result_summary" or .action == "reviewer_skill_observation")
  | .details as $d
  | "  PR#\(.pr) \(.stage) [\(.dispatch_id // "unknown")] " +
    (if .action == "skill_context" then
       "requested: " + (if ($d.requested_skills | type) != "array" then "unknown"
                        elif ($d.requested_skills | length) == 0 then "none"
                        else ($d.requested_skills | join(", ")) end)
     elif .action == "engine_result_summary" then
       if $d.skill_usage_status != "active" then "observation unavailable"
       elif ($d.skills_used | length) == 0 then "no observation; use unknown"
       else "Skill calls: " + ($d.skills_used | join(", ")) end
     else
       if $d.status == "unavailable" then "observation unavailable"
       elif ($d.observed_skills | length) == 0 then "no observation; use unknown"
       else "command references (\($d.status)): " + ($d.observed_skills | map(.name + " [" + .source + "]") | join(", ")) end
     end)
' 2>/dev/null || echo "  (skill observations unavailable)"
echo
