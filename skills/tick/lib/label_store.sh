#!/usr/bin/env bash
# Read-only shell entry points for label_store. The status dashboard must
# still show raw labels when no supported Python interpreter is available.

label_store_open_items() {
  gh api --hostname github.com \
    "repos/$1/issues?state=open&per_page=100" --paginate --slurp \
    | jq -ce '
        if type == "array" and all(.[]; type == "array")
          and all(.[][]; type == "object" and (.number | type) == "number"
            and (.title | type) == "string" and (.labels | type) == "array"
            and all(.labels[]; type == "object" and (.name | type) == "string"))
        then [.[][]] else error("invalid open-item response") end
      '
}

# $1: a JSON array of PRs, each {id, number} from the linkage read. Prints an
# object that maps each ID to the PR's ai: labels. The IDs travel as a GraphQL
# variable in the request body on stdin, so the query text holds no response
# data. Each node must repeat the linkage read's number for its ID. A label
# name with a control character is rejected: a tab or newline breaks the row.
label_store_pr_batch() {
  local fields='id number labels(first: 100) { pageInfo { hasNextPage } nodes { name } }'
  printf '%s' "$1" \
    | jq -c --arg fields "$fields" '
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
