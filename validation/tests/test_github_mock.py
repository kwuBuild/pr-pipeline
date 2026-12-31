"""The mock must refuse what it does not know. A guessed answer could change the workflow unnoticed."""

import json
import subprocess
import sys
from pathlib import Path

import pytest

MOCK = Path(__file__).resolve().parents[1] / "github_mock.py"
HERE = ("--repo", "github.com/bench/task")
QUERY = ("query($owner: String!, $name: String!, $number: Int!) { repository(owner: $owner, name: $name) "
         "{ issue(number: $number) { id number %s } } }")
TASK = ("-f", "owner=bench", "-f", "name=task", "-F", "number=1")
NONE = "blockedBy(first: 100) { totalCount nodes { number state stateReason } }"  # the mock has no such records


@pytest.fixture
def hub(tmp_path):
    (tmp_path / "out").mkdir()
    (tmp_path / "labels.json").write_text(json.dumps(["ai:available", "ai:implementing"]))
    (tmp_path / "settings.json").write_text(json.dumps({"wake": str(tmp_path / "wake")}))
    remote = tmp_path / "remote.git"
    subprocess.run(["git", "init", "-q", "--bare", "-b", "main", remote], check=True)
    tree = git(remote, "mktree")
    commit = git(remote, "-c", "user.name=t", "-c", "user.email=t@example.invalid", "commit-tree", tree, "-m", "base")
    for branch in ("main", "agent/1"):
        git(remote, "update-ref", f"refs/heads/{branch}", commit)
    sys.path.insert(0, str(MOCK.parent))
    import github_mock
    with github_mock.github(tmp_path) as state:
        state.open("issue", "Task", "The task text")
        state.open("pr", "Change", "Closes #1", "agent/1")
    return tmp_path


def test_labels_and_comments_are_kept_between_calls(hub):
    ok(hub, "issue", "edit", "1", "--add-label", "ai:available", *HERE)
    ok(hub, "issue", "edit", "1", "--add-label", "ai:implementing", "--remove-label", "ai:available", *HERE)
    ok(hub, "issue", "comment", "1", "--body", "Hello", *HERE)
    shown = json.loads(ok(hub, "issue", "view", "1", "--json", "labels,comments,body", *HERE))
    assert shown["labels"] == [{"name": "ai:implementing"}] and shown["body"] == "The task text"
    assert [comment["body"] for comment in shown["comments"]] == ["Hello"]
    assert ok(hub, "issue", "list", "--label", "ai:implementing", "--json", "number", "-q", ".[].number", *HERE) == "1\n"
    assert not (hub / "out/unexpected.log").exists()


def test_the_pull_request_is_linked_to_the_issue_it_closes(hub):
    pull = json.loads(ok(hub, "pr", "view", "2", "--json", "headRefName,closingIssuesReferences", *HERE))
    assert pull["headRefName"] == "agent/1" and [i["number"] for i in pull["closingIssuesReferences"]] == [1]


def test_a_known_filter_can_match_nothing(hub):
    for args in (("--label", "ai:implementing"), ("--head", "not-pushed-yet"), ("--state", "closed")):
        assert ok(hub, "pr", "list", *args, "--json", "number", *HERE) == "[]\n"
    assert not (hub / "out/unexpected.log").exists()


def test_a_query_returns_exactly_the_selected_fields(hub):
    ok(hub, "issue", "edit", "1", "--add-label", "ai:available", *HERE)
    events = ("timelineItems(first: 100, itemTypes: [LABELED_EVENT]) "
              "{ filteredCount nodes { __typename ... on LabeledEvent { label { name } } } }")
    links = "closedByPullRequestsReferences(first: 100, includeClosedPrs: false) { nodes { number state } }"
    assert graphql(hub, QUERY % f"title {events} {links} {NONE}", *TASK) == {"repository": {"issue": {
        "id": "issue_1", "number": 1, "title": "Task",
        "timelineItems": {"filteredCount": 1, "nodes": [{"__typename": "LabeledEvent", "label": {"name": "ai:available"}}]},
        "closedByPullRequestsReferences": {"nodes": [{"number": 2, "state": "OPEN"}]},
        "blockedBy": {"totalCount": 0, "nodes": []}}}}
    page = "query($id: ID!, $cursor: String) { node(id: $id) { ... on PullRequest { %s(first: 100, after: $cursor) { %s } } } }"
    assert graphql(hub, page % ("closingIssuesReferences", "nodes { number repository { owner { login } } }"), "-f", "id=pr_2") == {
        "node": {"closingIssuesReferences": {"nodes": [{"number": 1, "repository": {"owner": {"login": "bench"}}}]}}}
    assert graphql(hub, page % ("reviews", "totalCount pageInfo { hasNextPage endCursor }"), "-f", "id=pr_2") == {
        "node": {"reviews": {"totalCount": 0, "pageInfo": {"hasNextPage": False, "endCursor": None}}}}


def test_every_field_that_is_accepted_without_records_has_an_answer_with_records(hub):
    """Otherwise a wrong request passes for as long as the list is empty."""
    from github_mock import TYPES
    ok(hub, "issue", "edit", "1", "--add-label", "ai:available", *HERE)
    for kind, number in (("issue", "1"), ("pr", "2")):
        ok(hub, kind, "comment", number, "--body", "Hello", *HERE)

    def everything(kind, above=()):
        found = []
        for name, inner in TYPES[kind].items():
            if name in TYPES:
                found.append(f"... on {name} {{ {everything(name, (*above, kind))} }}")
            elif inner not in (*above, kind):  # an issue has pull requests, which have issues
                extra = {"timelineItems": ", itemTypes: [LABELED_EVENT]",
                         "closedByPullRequestsReferences": ", includeClosedPrs: false"}.get(name, "")
                found.append(name + (f"(first: 100{extra})" if inner.endswith("*") else "")
                             + (f" {{ {everything(inner, (*above, kind))} }}" if inner else ""))
        return " ".join(found)
    for item in ("Issue", "PullRequest"):
        shown = graphql(hub, "query($id: ID!) { node(id: $id) { ... on %s { %s } } }" % (item, everything(item)),
                        "-f", f"id={'issue_1' if item == 'Issue' else 'pr_2'}")["node"]
        assert set(shown) == set(TYPES[item]) and shown["comments"]["nodes"][0]["author"] == {"login": "bench-operator"}


@pytest.mark.parametrize("args", [
    ("pr", "merge", "2", *HERE),
    ("api", "repos/bench/task/issues?state=open&per_page=100", "--paginate", "--slurp"),
    ("issue", "view", "1", "--json", "body", "--repo", "github.com/other/repository"),
    ("api", "repos/bench/task/labels", "--hostname", "example.com"),
    ("issue", "view", "2", "--json", "body", *HERE),
    ("pr", "view", "2", "--json", "number,reviewDecision", *HERE),
    ("pr", "view", "2", "--comments", "--json", "number", *HERE),
    ("pr", "view", "2", "--json", "number", "-q", ".number + 1", *HERE),
    ("pr", "list", "--author", "someone", "--json", "number", *HERE),
    ("pr", "edit", "2", "--title", "New", *HERE),
    ("pr", "create", "--draft", "--head", "agent/1", "--title", "T", "--body", "B", *HERE),
    ("pr", "create", "--base", "release", "--head", "agent/1", "--title", "T", "--body", "B", *HERE),
    ("issue", "comment", "1", "--edit-last", "--body", "B", *HERE),
    ("repo", "view", "github.com/bench/task", "--json", "defaultBranchRef,isArchived"),
    ("api", "graphql", "-f", f"query={QUERY % 'title'}", *TASK, "-f", "filter=x"),
    # The request is wrong even though no record matches it.
    ("pr", "list", "--label", "ai:implementing", "--json", "number,reviewDecision", *HERE),
    ("pr", "list", "--label", "ai:implementing", "--json", "number", "-q", ".[].title", *HERE),
    ("pr", "list", "--state", "stale", "--json", "number", *HERE),
    ("pr", "list", "--label", "ai:available", "--label", "ai:implementing", "--json", "number", *HERE),
    ("issue", "edit", "1", "--add-label", "not-a-label", *HERE),
    ("api", "repos/bench/task/labels/extra"),
    ("api", "repos/bench/task/labels?page=2"),
    ("api", "repos/bench/task/branches/main/protection"),
    ("issue", "list", "--head", "agent/1", "--json", "number", *HERE),  # an option of `pr list` only
    ("pr", "list", "--label", "not-a-label", "--json", "number", *HERE),
    ("pr", "list", "--head", "other:agent/1", "--json", "number", *HERE),
    ("api", "graphql", "-f", f"query={QUERY % 'title'}", "-f", "owner=other", "-f", "name=task", "-F", "number=1"),
    ("api", "graphql", "-f", f"query={QUERY % 'title'}", "-f", "owner=bench", "-f", "name=other", "-F", "number=1"),
    ("api", "graphql", "-f", f"query={QUERY % 'title'}", "-F", "number=1"),
    ("api", "graphql", "-f", f"query={QUERY % 'title'}", *TASK[:4], "-F", "number"),
    *(("api", "graphql", "-f", f"query={QUERY % fields}", *TASK) for fields in (
        "isPinned", "stateReason", "alias: title", "author", "title { name }", "reviews(first: 100) { totalCount }",
        NONE.replace("stateReason", "title"), NONE.replace("first: 100", "first: 100, orderBy: $name"),
        "comments(first: 5) { totalCount }", "comments(first: 100, after: $name) { totalCount }",
        "timelineItems(first: 100, itemTypes: [CLOSED_EVENT]) { filteredCount }",
        "closedByPullRequestsReferences(first: 100, includeClosedPrs: true) { totalCount }",
        # The issue has no blockers and no comments, so nothing below them is ever looked up.
        NONE.replace("number", "number(foo: 1)"), NONE.replace("state ", "state(foo: 1) "),
        "comments(first: 100) { nodes { id author { login(foo: 1) } } }",
        "comments(first: 100) { nodes { author { __typename } } }",  # known only for the actor of an event
        "blockedBy(first: 100) { nodes { repository { issue { id } } } }",
        "blockedBy(first: 100) { nodes { repository { issue(number: 1) { id } } } }",
        "blockedBy(first: 5, first: 100) { totalCount }", "labels(first: 100) { totalCount } labels(first: 100) { nodes { name } }")),
    ("api", "graphql", "-f", "query=query($id: ID!) { node(id: $id) { ... on Issue { title(foo: 1) } ... on PullRequest { id } } }",
     "-f", "id=pr_2"),
    ("api", "graphql", "-f", "query=query($id: ID!) { node(id: $id) { ... on Issue { id } } }", "-f", "id=unknown"),
    ("api", "graphql", "-f", "query=query($id: ID!) { node(id: $id) { ... on Commit { oid } } }", "-f", "id=pr_2"),
    ("api", "graphql", "-f", "query=mutation { deleteIssue { id } }"),
    ("pr", "create", "--head", "agent/1", "--title", "T", "--body", "B", *HERE),  # it already has a pull request
    ("pr", "create", "--head", "no-such-branch", "--title", "T", "--body", "B", *HERE),
    ("issue", "comment", "1", "--body-file", "/no/such/file", *HERE),
], ids=" ".join)
def test_what_the_mock_does_not_know_fails_and_changes_nothing(hub, args):
    before = (hub / "github.json").read_text()
    done = call(hub, *args)
    assert done.returncode == 1 and "mock GitHub does not support" in done.stderr and not done.stdout
    assert (hub / "out/unexpected.log").read_text().count("\n") == 1
    assert (hub / "github.json").read_text() == before


# --- Helpers ---


def call(root, *args):
    return subprocess.run([sys.executable, "-I", MOCK, root, *args], capture_output=True, text=True)


def ok(root, *args):
    done = call(root, *args)
    assert done.returncode == 0, done.stderr
    return done.stdout


def graphql(root, query, *values):
    return json.loads(ok(root, "api", "graphql", "-f", f"query={query}", *values))["data"]


def git(where, *args):
    return subprocess.run(["git", "-C", where, *args], check=True, capture_output=True, text=True, input="").stdout.strip()
