"""Label operations for the controller, setup and monitor.

The caller supplies its repository-bound GitHub transport. Keep label fields
in the same read as the state, identity or history they authorize. The shell
entry points in label_store.sh also work on hosts without a supported Python.
"""

from __future__ import annotations

import json
import subprocess
from collections.abc import Callable, Iterable
from typing import Any

import discussion_context
import pipeline


def repository_labels(run: Callable, repo: str) -> frozenset[str]:
    """Read every repository label, including labels beyond GitHub's first page."""
    pages = json.loads(run(
        "api", f"repos/{repo}/labels?per_page=100", "--hostname", "github.com",
        "--paginate", "--slurp",
    ))
    if not isinstance(pages, list) or not all(
        isinstance(page, list) and all(
            isinstance(label, dict) and isinstance(label.get("name"), str)
            and label["name"] for label in page
        ) for page in pages
    ):
        raise ValueError(f"invalid label response for {repo}")
    return frozenset(label["name"] for page in pages for label in page)


def create(run: Callable, repo: str, name: str) -> None:
    run("label", "create", name, "--repo", f"github.com/{repo}")


def pipeline_labels(payload: object) -> list[str] | None:
    """Extract the complete ai:* label set from a gh labels payload."""
    if not isinstance(payload, dict):
        return None
    raw_labels = payload.get("labels")
    if not isinstance(raw_labels, list):
        return None
    labels: list[str] = []
    for label in raw_labels:
        if not isinstance(label, dict) or not isinstance(label.get("name"), str):
            return None
        name = label["name"]
        if name.startswith("ai:"):
            labels.append(name)
    return labels


def view(read: Callable, entity: str, number: int) -> Any:
    return read(entity, "view", str(number), "--json", "labels")


def names(read_text: Callable, entity: str, number: int) -> str:
    return read_text(entity, "view", str(number), "--json", "labels", "-q", ".labels[].name")


def publication_snapshot(read: Callable, entity: str, number: int, fields: str = "") -> Any:
    return read(entity, "view", str(number), "--json", "state,labels" + fields)


def adoption_snapshot(read: Callable, repo: str, number: int) -> Any:
    return read("pr", "view", str(number), "--json",
                "number,state,labels,author,headRepository,isCrossRepository,headRefName,headRefOid,baseRefName",
                repo=repo)


def fixer_snapshot(read: Callable, number: int) -> Any:
    return read("pr", "view", str(number), "--json", "headRefOid,labels,state")


def listed_pr(read: Callable, number: int) -> Any:
    return read("pr", "view", str(number), "--json", "number,state,labels")


def target_snapshot(read: Callable, entity: str, number: int) -> Any:
    fields = "labels,state,author" if entity == "issue" else "labels,state"
    return read(entity, "view", str(number), "--json", fields)


def closing_prs(read: Callable, number: int) -> Any:
    return read("issue", "view", str(number), "--json", "closedByPullRequestsReferences")


def list_numbers(read: Callable, entity: str, label: str, *, limit: int | None = None,
                 lines: bool = False) -> Any:
    args = [entity, "list", "--label", label, "--state", "open"]
    if limit is not None:
        args.extend(["--limit", str(limit)])
    args.extend(["--json", "number"])
    if lines:
        args.extend(["-q", ".[].number"])
    return read(*args)


def queue_page(read: Callable, entity: str, label: str, limit: int) -> Any:
    return read(entity, "list", "--state", "open", "--label", label,
                "--limit", str(limit), "--json", "number,labels")


def reserve(entity: str, number: int, pickup: str) -> None:
    """GitHub custody changes only after the worker starts."""


def edit(write: Callable, entity: str, number: int, *, add: str = "", remove: Iterable[str] = ()) -> None:
    args = ["--add-label", add] if add else []
    for label in remove:
        args.extend(["--remove-label", label])
    write(entity, "edit", str(number), *args)


def handoff(issue: int, pr: int, *, progressed: bool, relabel: Callable, converge: Callable) -> bool:
    """Preserve a progressed PR. Otherwise label it before clearing the issue.

    Use the controller's guarded transitions so a failed second edit retains
    the marker for retry, including when a partial dispatch left two labels.
    """
    if not progressed:
        relabel("pr", pr, "", pipeline.LABEL_IMPLEMENTED)
    return converge("issue", issue, "")


# GitHub's ``totalCount`` ignores ``itemTypes``. ``filteredCount`` counts the
# label events after the cursor, so it is the count that proves completeness.
_PR_PICKUP_QUERY = """query(
    $owner: String!, $name: String!, $number: Int!, $endCursor: String
) {
    repository(owner: $owner, name: $name) {
        pullRequest(number: $number) {
            number state
            labels(first: 100) { totalCount nodes { name } }
            timelineItems(first: 100, after: $endCursor, itemTypes: [LABELED_EVENT]) {
                filteredCount
                nodes {
                    __typename
                    ... on LabeledEvent {
                        id createdAt actor { __typename login } label { name }
                    }
                }
                pageInfo { hasNextPage endCursor }
            }
        }
    }
}"""


_ISSUE_PICKUP_QUERY = """query IssuePickup(
    $owner: String!, $name: String!, $number: Int!, $blockers: String, $events: String
) {
    repository(owner: $owner, name: $name) {
        issue(number: $number) {
            number state repository { nameWithOwner } author { login }
            labels(first: 100) { totalCount nodes { name } }
            subIssuesSummary { total }
            closedByPullRequestsReferences(first: 100, includeClosedPrs: false) {
                totalCount nodes { number state repository { nameWithOwner } }
            }
            issueDependenciesSummary { totalBlockedBy }
            blockedBy(first: 100, after: $blockers) {
                totalCount pageInfo { hasNextPage endCursor }
                nodes { number state stateReason repository { nameWithOwner } }
            }
            timelineItems(first: 100, after: $events, itemTypes: [LABELED_EVENT]) {
                filteredCount pageInfo { hasNextPage endCursor }
                nodes {
                    __typename
                    ... on LabeledEvent {
                        id createdAt actor { __typename login } label { name }
                    }
                }
            }
        }
    }
}"""


def issue_pickup(gh_json: Callable, repo: str, number: int) -> tuple[dict, list[dict], str]:
    """Fetch both connections together, advancing their cursors independently.

    A finished connection repeats its final page while the other advances.
    Refuse a changed page, a repeated cursor or an incomplete event history.
    The dependency classifier checks the blocker totals after the last page.
    """
    owner, name = repo.split("/", 1)
    args = ("api", "graphql", "--hostname", "github.com", "-f", f"query={_ISSUE_PICKUP_QUERY}",
            "-f", f"owner={owner}", "-f", f"name={name}", "-F", f"number={number}")
    cursors: dict[str, str] = {}
    seen: set[tuple[str, str]] = set()
    finished: dict[str, dict] = {}
    pages: list[dict] = []
    events: list[dict] = []
    remaining: int | None = None
    total_blockers = None
    while True:
        after = [arg for key, cursor in cursors.items() for arg in ("-f", f"{key}={cursor}")]
        try:
            page = gh_json(*args, *after)
        except subprocess.CalledProcessError as exc:
            # gh exits nonzero even for GraphQL field errors with partial data.
            page = json.loads(exc.stdout or "null")
            if not isinstance(page, dict) or not page.get("errors"):
                raise
        issue = page["data"]["repository"]["issue"]
        if pipeline.github_item_identity(issue) != (repo.casefold(), number):
            raise ValueError("issue identity changed")
        if page.get("errors"):
            pages.append(page)
            break
        summary = issue["issueDependenciesSummary"]["totalBlockedBy"]
        if "blockers" in finished:
            if summary != total_blockers:
                raise ValueError("dependency summary changed during pagination")
        else:
            total_blockers = summary
            pages.append(page)
        for key, field in (("blockers", "blockedBy"), ("events", "timelineItems")):
            connection = issue[field]
            if key in finished:
                if connection != finished[key]:
                    raise ValueError("issue changed during pagination")
                continue
            nodes, info = connection["nodes"], connection["pageInfo"]
            if not isinstance(nodes, list) or type(info["hasNextPage"]) is not bool:
                raise ValueError("invalid issue page")
            if key == "events":
                count = connection["filteredCount"]
                if (type(count) is not int or count < len(nodes)
                        or (remaining is not None and count != remaining)):
                    raise ValueError("label event count changed")
                remaining = count - len(nodes)
                events.extend(nodes)
            if not info["hasNextPage"]:
                finished[key] = connection
                continue
            cursor = info["endCursor"]
            if not nodes or not isinstance(cursor, str) or not cursor or (key, cursor) in seen:
                raise ValueError("invalid issue cursor")
            seen.add((key, cursor))
            cursors[key] = cursor
        if len(finished) == 2:
            break

    verdict = pipeline.dependency_verdict(pages)
    if verdict == "unknown":
        raise ValueError("incomplete dependency read")
    if not page.get("errors") and (
        remaining != 0 or len({event["id"] for event in events}) != len(events)
        or any(event["__typename"] != "LabeledEvent" or not isinstance(event["id"], str)
               or not event["id"] for event in events)
    ):
        raise ValueError("incomplete label events")
    return issue, events, verdict


def pr_pickup(gh_json: Callable, repo: str, number: int) -> tuple[str, list[str], list[dict]]:
    """Read one PR's state, labels, and every label event.

    Returns:
        ``(state, labels, events)``. State and labels come from the last page,
        so they are not older than the events.

    Raises:
        subprocess.CalledProcessError: When ``gh`` exits with an error.
        ValueError: When the query cannot run or the pages cannot prove
            the complete current state.
    """
    owner, name = repo.split("/", 1)
    try:
        pages = gh_json(
            "api", "graphql", "--hostname", "github.com", "--paginate", "--slurp",
            "-f", f"query={_PR_PICKUP_QUERY}", "-f", f"owner={owner}",
            "-f", f"name={name}", "-F", f"number={number}",
        )
    except OSError as exc:
        raise ValueError("could not run gh to read PR label events") from exc
    if not isinstance(pages, list) or not pages:
        raise ValueError("label event read returned no pages")
    events: list[dict] = []
    remaining: int | None = None
    try:
        for index, page in enumerate(pages):
            pr = page["data"]["repository"]["pullRequest"]
            state, labels, timeline = pr["state"], pr["labels"], pr["timelineItems"]
            nodes, count = timeline["nodes"], timeline["filteredCount"]
            if (
                page.get("errors") or pr["number"] != number
                or state not in ("OPEN", "CLOSED", "MERGED")
                or labels["totalCount"] != len(labels["nodes"])
                or type(count) is not int
                or (remaining is not None and count != remaining)
                or timeline["pageInfo"]["hasNextPage"] is not (index < len(pages) - 1)
            ):
                raise ValueError("label event read is incomplete or changed")
            if any(
                node["__typename"] != "LabeledEvent" or not node["label"]["name"]
                for node in nodes
            ):
                raise ValueError("label event read returned a malformed event")
            events.extend(nodes)
            remaining = count - len(nodes)
        names = pipeline_labels({"labels": labels["nodes"]})
        unique = len({node["id"] for node in events}) == len(events)
    except (AttributeError, KeyError, TypeError) as exc:
        raise ValueError("label event read returned a malformed page") from exc
    if remaining != 0 or not unique or names is None:
        raise ValueError("label event read is incomplete")
    return state, names, events


_GOAL_FIELDS = """
    id number state author { login }
    labels(first: 100) { totalCount pageInfo { hasNextPage } nodes { name } }
    subIssuesSummary { total }
    subIssues(first: 100) {
        totalCount pageInfo { hasNextPage }
        nodes { number state repository { nameWithOwner } }
    }
"""
_GOAL_QUEUE_QUERY = """query(
    $owner: String!, $name: String!, $login: String!, $cursor: String
) {
    repository(owner: $owner, name: $name) {
        issues(first: 100, after: $cursor, filterBy: {createdBy: $login, states: [OPEN]}) {
            totalCount pageInfo { hasNextPage endCursor }
            nodes { %s }
        }
    }
}""" % _GOAL_FIELDS
_GOAL_RECHECK = """
    repository(owner: $owner, name: $name) {
        issue(number: $number) {
            %s
            comments(last: 1) { totalCount nodes { id body viewerDidAuthor } }
        }
    }
""" % _GOAL_FIELDS
_GOAL_QUERY = """query($owner: String!, $name: String!, $number: Int!) {
    %s
}""" % _GOAL_RECHECK
_GOAL_RECEIPT_QUERY = """query($owner: String!, $name: String!, $number: Int!, $receipt: ID!) {
    %s
    node(id: $receipt) { ... on IssueComment { id body viewerDidAuthor } }
}""" % _GOAL_RECHECK


_AVAILABLE_QUERY = """query AvailableIssues(
    $owner: String!, $name: String!, $login: String!, $label: String!, $cursor: String
) {
    repository(owner: $owner, name: $name) {
        issues(first: 100, after: $cursor, orderBy: {field: CREATED_AT, direction: DESC},
               filterBy: {createdBy: $login, states: [OPEN], labels: [$label]}) {
            totalCount pageInfo { hasNextPage endCursor }
            nodes { number title author { login } }
        }
    }
}"""


def goal_queue(read: Callable, repo: str, login: str) -> list[dict]:
    return _operator_issue_queue(read, repo, login, _GOAL_QUEUE_QUERY)


def available_issues(read: Callable, repo: str, login: str) -> list[dict]:
    return _operator_issue_queue(read, repo, login, _AVAILABLE_QUERY, label=pipeline.LABEL_AVAILABLE)


def _operator_issue_queue(
    gh_json: Callable, repo: str, login: str, query: str, *, label: str = "",
) -> list[dict]:
    """Finish the scan before closing or relabeling anything that could move a page."""
    owner, name = repo.split("/", 1)
    variables: dict[str, object] = dict(owner=owner, name=name, login=login)
    if label:
        variables["label"] = label
    issues: dict[int, dict] = {}
    total = None
    while True:
        data = discussion_context.request(gh_json, query, variables, "issue queue")
        page = data["repository"]["issues"]
        nodes, info, count = page["nodes"], page["pageInfo"], page["totalCount"]
        if (type(count) is not int or count < 0 or (total is not None and count != total)
                or not isinstance(nodes, list) or len(nodes) > 100):
            raise ValueError("invalid or changing issue queue")
        total = count
        for issue in nodes:
            number = issue["number"]
            if type(number) is not int or number < 1 or number in issues:
                raise ValueError("invalid or duplicate issue number")
            issues[number] = issue
        if len(issues) == total and info["hasNextPage"] is False:
            return list(issues.values())
        cursor = info["endCursor"]
        # Keep the Goal scan's full-page requirement. For pickup the
        # cursor and the final distinct count establish completeness.
        if (len(issues) >= total or not nodes or (not label and len(nodes) != 100)
                or info["hasNextPage"] is not True or not isinstance(cursor, str)
                or not cursor or cursor == variables.get("cursor")):
            raise ValueError("incomplete issue queue")
        variables["cursor"] = cursor


def goal_snapshot(read: Callable, repo: str, number: int, receipt_id: str | None) -> dict:
    owner, name = repo.split("/", 1)
    variables: dict[str, object] = dict(owner=owner, name=name, number=number)
    query = _GOAL_QUERY
    if receipt_id is not None:
        variables["receipt"] = receipt_id
        query = _GOAL_RECEIPT_QUERY
    return discussion_context.request(read, query, variables, "Goal")


def _require(condition: object) -> None:
    if not condition:
        raise ValueError("Invalid observation")


def open_items(repo: str, run: Callable) -> list[dict]:
    pages = json.loads(run(["gh", "api", f"repos/{repo}/issues?state=open&per_page=100",
                                "--paginate", "--slurp"], timeout=25))
    _require(isinstance(pages, list) and pages and all(isinstance(page, list) for page in pages))
    return [item for page in pages for item in page]


CLOSING = "closedByPullRequestsReferences"
_IDENTITY = "number title state repository { nameWithOwner }"
_LABEL_FIELDS = "labels(first:100) { totalCount nodes { name } pageInfo { hasNextPage endCursor } }"
_PLAN_FIELDS = {
    "subIssues": _IDENTITY + " stateReason subIssuesSummary { total } author { login } " + _LABEL_FIELDS,
    CLOSING: _IDENTITY + " author { login } " + _LABEL_FIELDS,
    "timelineItems": "__typename ... on LabeledEvent { id createdAt actor { __typename login } label { name } }",
    "blockedBy": _IDENTITY + " stateReason",
    "labels": "name",
}


def plan_page(batch: list, run: Callable) -> dict:
    """Alias repositories so that a page can include children from other repositories."""
    fields = []
    for i, (item, pending) in enumerate(batch):
        owner, name = item["repo"].split("/")
        entity = "issue" if item["kind"] == "issue" else "pullRequest"
        selections = [_IDENTITY]
        for field, cursor in pending.items():
            args = "first:100" + (",after:" + json.dumps(cursor) if cursor else "")
            if field == "timelineItems":
                args += ",itemTypes:[LABELED_EVENT]"
            elif field == CLOSING:
                args += ",includeClosedPrs:false"
            elif field == "blockedBy":
                selections.append("issueDependenciesSummary { totalBlockedBy }")
            count = "filteredCount" if field == "timelineItems" else "totalCount"
            selections.append(f"{field}({args}) {{ {count} pageInfo {{ hasNextPage endCursor }} "
                              f"nodes {{ {_PLAN_FIELDS[field]} }} }}")
        fields.append(f'r{i}:repository(owner:{json.dumps(owner)},name:{json.dumps(name)}) '
                      f'{{ {entity}(number:{item["number"]}) {{ {" ".join(selections)} }} }}')
    query = "query Goals { " + " ".join(fields) + " }"
    return json.loads(run(["gh", "api", "graphql", "-f", "query=" + query], timeout=25))


def relationship_pages(repo: str, items: Iterable[dict], targets: Iterable[int], run: Callable) -> dict:
    """Batch independent connections and advance each cursor separately."""
    owner, name = repo.split("/")
    pending = {}
    refs = "number state repository { nameWithOwner }"
    for item in items:
        n = item["number"]
        if item["kind"] == "pr":
            pending[f"p{n}"] = {"closingIssuesReferences": refs}
        elif pipeline.LABEL_AVAILABLE in item["labels"]:
            pending[f"i{n}"] = {"closedByPullRequestsReferences": refs,
                               "timelineItems": _PLAN_FIELDS["timelineItems"]}
    for n in targets:
        pending.setdefault(f"i{n}", {"closedByPullRequestsReferences": refs})
    pages, cursors = {}, {}
    while pending:
        batch = list(pending)[:20]
        fields = []
        for alias in batch:
            entity = "issue" if alias[0] == "i" else "pullRequest"
            parts = []
            for field, selection in pending[alias].items():
                cursor = cursors.get((alias, field))
                args = "first:100" + (",after:" + json.dumps(cursor) if cursor else "")
                count = ""
                if field == "timelineItems":
                    args += ",itemTypes:[LABELED_EVENT]"
                    count = "filteredCount "
                parts.append(f"{field}({args}) {{ {count}nodes {{ {selection} }} pageInfo {{ hasNextPage endCursor }} }}")
            fields.append(f"{alias}:{entity}(number:{alias[1:]}) {{ {' '.join(parts)} }}")
        query = ('query { repository(owner:' + json.dumps(owner) + ',name:' + json.dumps(name)
                 + ') { ' + ' '.join(fields) + ' } }')
        result = json.loads(run(["gh", "api", "graphql", "-f", "query=" + query], timeout=25))
        _require(not result.get("errors"))
        for alias in batch:
            node = result["data"]["repository"][alias]
            for field in list(pending[alias]):
                connection = node[field]
                _require(isinstance(connection["nodes"], list))
                pages.setdefault((alias, field), []).append(connection)
                info = connection["pageInfo"]
                if info["hasNextPage"] is False:
                    del pending[alias][field]
                else:
                    cursor = info["endCursor"]
                    _require(info["hasNextPage"] is True and cursor and cursor != cursors.get((alias, field)))
                    cursors[alias, field] = cursor
            if not pending[alias]:
                del pending[alias]
    return pages
