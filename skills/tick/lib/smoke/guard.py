"""Log the actual executable and arguments before running any fixture code."""

import json
import os
from pathlib import Path
import sys

# Codex reviewers receive a scrubbed environment. Locate the fixture via bin/.
root = Path(__file__).resolve().parents[1] / "consumer"
name = Path(sys.argv[0]).name
args = sys.argv[1:]
call = {"argv": [name, *args], "cwd": os.getcwd(), "pid": os.getpid(),
        "ppid": os.getppid(), "pgid": os.getpgrp()}
with (root / "argv.jsonl").open("a") as log:
    log.write(json.dumps(call) + "\n")


def unexpected(kind, error, traceback):
    # The tick can legitimately ignore a failed probe. Never let a shim
    # assertion disappear in a redirected stderr or a best-effort call.
    with (root / "unexpected").open("a") as log:
        log.write(f"{call!r}: {error}\n")
    sys.__excepthook__(kind, error, traceback)


def check_read(kind, operation, params):
    # Every supported option takes one value. Reject duplicates as well as
    # extra arguments, even when the list would return no matching items.
    if operation == "view":
        number, *params = params
        assert number.isascii() and number.isdecimal() and not number.startswith("0")
    options = dict(zip(params[::2], params[1::2], strict=True))
    assert len(options) * 2 == len(params)
    fields = options.pop("--json").split(",")
    assert len(fields) == len(set(fields))
    query = options.pop("-q", None)
    if operation == "view":
        assert not options
        allowed = {"number", "title", "body", "state", "author", "labels"}
        if kind == "issue":
            allowed.add("closedByPullRequestsReferences")
        else:
            allowed.update({"baseRefName", "headRefName", "headRefOid", "headRepository",
                            "headRepositoryOwner", "isCrossRepository", "closingIssuesReferences"})
        assert set(fields) <= allowed
        if query is not None:
            assert len(fields) == 1
            if fields == ["labels"]:
                assert query == ".labels[].name"
            else:
                assert fields[0] in {"state", "body", "baseRefName", "headRefName", "headRefOid"}
                assert query == "." + fields[0]
        return

    assert options.pop("--state") == "open"
    label = options.pop("--label")
    active = {"ai:implementing"} if kind == "issue" else {"ai:reviewing", "ai:fixing"}
    if label in active:
        assert fields == ["number"]
    elif kind == "pr" and label == "ai:ready-for-human":
        assert options.pop("--limit") == "1000000"
        assert fields == ["number"] and query == ".[].number"
    else:
        assert options.pop("--limit") == "200"
        if kind == "issue":
            assert label == "ai:available"
            if fields != ["number"]:
                assert options.pop("--author") == "test-owner"
                assert fields in (["number", "title", "author"], ["labels", "author"])
        else:
            assert label in {"ai:implemented", "ai:revised", "ai:changes-requested", "ai:needs-human-decision"}
            assert fields in (["number"], ["number", "labels"])
    assert not options
    assert query is None or (query == ".[].number" and fields == ["number"])


def check_graphql(params):
    assert params[:2] == ["--hostname", "github.com"]
    target = ["-f", "owner=example", "-f", "name=loop", "-F", "number=7"]
    comment = ("id url body author { login } createdAt updatedAt "
               "lastEditedAt editor { login } includesCreatedEdit")
    review = comment + " submittedAt state commit { oid }"
    if "--slurp" in params:
        assert params[2:5] == ["--paginate", "--slurp", "-f"] and params[6:] == target
        # Pin the selections independently of the controller. A missing field
        # or a different variable binding must not yield the fixture evidence.
        page = "pageInfo { hasNextPage endCursor }"
        selections = [
            f"comments(first: 100, after: $endCursor) {{ totalCount nodes {{ {comment} }} {page} }}",
            f"reviews(first: 100, after: $endCursor) {{ totalCount nodes {{ {review} }} {page} }}",
            # Pickup needs the state, all labels and who added each label.
            "number state labels(first: 100) { totalCount nodes { name } } "
            "timelineItems(first: 100, after: $endCursor, itemTypes: [LABELED_EVENT]) "
            "{ filteredCount nodes { __typename ... on LabeledEvent { "
            f"id createdAt actor {{ __typename login }} label {{ name }} }} }} {page} }}",
        ]
        assert " ".join(params[5].split()) in {
            "query=query( $owner: String!, $name: String!, $number: Int!, $endCursor: String ) "
            "{ repository(owner: $owner, name: $name) { pullRequest(number: $number) { "
            f"{selection} }} }} }}"
            for selection in selections
        }
        return

    assert params[2] == "-f"
    query = " ".join(params[3].split())
    if "issues(first:" in query:
        queue = ["-f", "owner=example", "-f", "name=loop", "-f", "login=test-owner"]
        if query.startswith("query=query AvailableIssues("):
            assert params[4:] == [*queue, "-f", "label=ai:available"]
            assert query == (
                "query=query AvailableIssues( $owner: String!, $name: String!, $login: String!, "
                "$label: String!, $cursor: String ) { repository(owner: $owner, name: $name) { "
                "issues(first: 100, after: $cursor, orderBy: {field: CREATED_AT, direction: DESC}, "
                "filterBy: {createdBy: $login, states: [OPEN], labels: [$label]}) { totalCount "
                "pageInfo { hasNextPage endCursor } nodes { number title author { login } } } } }"
            )
        else:
            assert params[4:] == queue
            assert query == (
                "query=query( $owner: String!, $name: String!, $login: String!, $cursor: String ) "
                "{ repository(owner: $owner, name: $name) { issues(first: 100, after: $cursor, "
                "filterBy: {createdBy: $login, states: [OPEN]}) { totalCount pageInfo { hasNextPage endCursor } "
                "nodes { id number state author { login } labels(first: 100) { totalCount pageInfo "
                "{ hasNextPage } nodes { name } } subIssuesSummary { total } subIssues(first: 100) "
                "{ totalCount pageInfo { hasNextPage } nodes { number state repository { nameWithOwner } } } } } } }"
            )
        return
    if query.startswith("query=query IssuePickup("):
        # A targeted loop can follow an issue while the original PR holds a slot.
        # Derive the target from the fixture, independently of the requested number.
        scope = root / "target-items.json"
        if scope.exists():
            issues = [key for key in json.loads(scope.read_text()) if key.startswith("issue:")]
            if issues:
                selected, = issues
                target[-1] = "number=" + selected.removeprefix("issue:")
        assert params[4:] == target
        assert query == (
            "query=query IssuePickup( $owner: String!, $name: String!, $number: Int!, "
            "$blockers: String, $events: String ) { repository(owner: $owner, name: $name) { "
            "issue(number: $number) { number state repository { nameWithOwner } author { login } "
            "labels(first: 100) { totalCount nodes { name } } subIssuesSummary { total } "
            "closedByPullRequestsReferences(first: 100, includeClosedPrs: false) { "
            "totalCount nodes { number state repository { nameWithOwner } } } "
            "issueDependenciesSummary { totalBlockedBy } blockedBy(first: 100, after: $blockers) { "
            "totalCount pageInfo { hasNextPage endCursor } nodes { number state stateReason "
            "repository { nameWithOwner } } } timelineItems(first: 100, after: $events, "
            "itemTypes: [LABELED_EVENT]) { filteredCount pageInfo { hasNextPage endCursor } "
            "nodes { __typename ... on LabeledEvent { id createdAt actor { __typename login } "
            "label { name } } } } } } }"
        )
        return
    if params[4:] == target:
        assert query == (
            "query=query Source($owner: String!, $name: String!, $number: Int!) "
            "{ repository(owner: $owner, name: $name) { pullRequest(number: $number) "
            f"{{ {comment} number repository {{ nameWithOwner }} title "
            "timelineItems(last: 1, itemTypes: [RENAMED_TITLE_EVENT]) { filteredCount "
            "nodes { ... on RenamedTitleEvent { actor { login } currentTitle } } } } } }"
        )
        return

    # The guarded PR has no linked issues, inline threads or second pages.
    # The separate loop_repo suites provide their own discussion fixtures.
    assert params[4:] == ["-f", "id=PR"]
    selections = {
        "closingIssuesReferences": "number repository { name owner { login } }",
        "comments": comment,
        "reviews": review,
        "reviewThreads": ("id path line originalLine startLine originalStartLine "
                          "diffSide startDiffSide isResolved isOutdated resolvedBy { login }"),
    }
    assert query in {
        "query=query DiscussionPage($id: ID!, $cursor: String) { node(id: $id) { ... on PullRequest { "
        f"{field}(first: 100, after: $cursor) {{ totalCount nodes {{ {fields} }} "
        "pageInfo { hasNextPage endCursor } } } } }"
        for field, fields in selections.items()
    }


def writer_options(params, allowed):
    options = dict(zip(params[::2], params[1::2], strict=True))
    assert 2 * len(options) == len(params)
    assert options.keys() <= allowed
    assert all(value.strip() and not value.startswith("-") for value in options.values())
    return options


def check_writer():
    # Keep the accepted CLI grammar independent of the launch builders.
    stage = os.environ["LOOP_TEST_STAGE"]
    assert stage in {"implement", "fix"}
    assert name == os.environ.get("LOOP_TEST_ENGINE", "claude")
    if name == "codex":
        assert args[:5] == ["exec", "--json", "--color", "never", "--approve-for-me"]
        assert args[-1] == "-"
        options = writer_options(args[5:-1], {"--model", "-c"})
        if "-c" in options:
            assert options["-c"] in {
                f'model_reasoning_effort="{effort}"' for effort in ("low", "medium", "high", "xhigh")
            }
        return

    assert args[:2] == ["-p", "--permission-mode"] and args[2] in {"auto", "dontAsk"}
    assert args[3] == "--allowedTools"
    assert args[5:8] == ["--output-format", "stream-json", "--verbose"]
    options = writer_options(args[8:], {"--model", "--settings", "--plugin-dir", "--json-schema"})
    expected = json.loads((root.parent / "writer.json").read_text())
    grants = expected["tools"]
    if "--plugin-dir" in options:
        assert options["--plugin-dir"] == expected["plugin"]
        grants += "".join(f" Skill(pr-pipeline:{skill})" for skill in expected[stage])
    assert args[4] == grants
    if "--settings" in options:
        value = options["--settings"]
        if not value.startswith("{"):
            path = Path(value)
            assert path.is_absolute() and path.resolve().is_relative_to(root.parent) and path.is_file()
            value = path.read_text()
        assert isinstance(json.loads(value), dict)
    if stage == "fix":
        assert options["--json-schema"] == expected["schema"]
    else:
        assert "--json-schema" not in options


sys.excepthook = unexpected
assert Path.cwd().is_relative_to(root)
if name == "git":
    command = args[2:] if args[:1] == ["-C"] else args
    if command != args:
        assert Path(args[1]).resolve().is_relative_to(root)
    if command[:3] == ["-c", "rerere.enabled=false", "merge"]:
        command = command[2:]
    assert command[0] in {
        "branch", "diff", "fetch", "merge-base", "remote", "rev-parse", "status", "worktree",
        "merge", "write-tree", "ls-remote", "merge-tree", "cat-file", "ls-files", "show-ref", "check-ref-format",
    }
    if command[0] == "check-ref-format":
        assert args == ["check-ref-format", "--branch", "main"]
    if command[0] == "show-ref":
        assert command == ["show-ref", "--verify", "--hash", "refs/remotes/origin/main"]
    if command[0] == "remote":
        assert len(command) == 1 or command[1] == "get-url"
    if command[0] == "ls-remote":
        assert args in (["ls-remote", "--exit-code", "origin", "HEAD"],
                        ["ls-remote", "--refs", "origin", "refs/heads/main"])
    if command[0] == "ls-files":
        assert command == ["ls-files", "--stage", "-z"]
    if command[0] == "cat-file":
        assert command == ["cat-file", "-e", os.environ["LOOP_TEST_SHA"] + "^{commit}"]
    if command[0] == "merge-tree":
        head = os.environ["LOOP_TEST_SHA"]
        assert command == ["merge-tree", "--write-tree", "--name-only", "--no-messages", "-z", head, head]
    if command[0] == "merge":
        assert command[1:4] == ["--squash", "--no-commit", "--"] and len(command) == 5
        assert command[4] == os.environ["LOOP_TEST_SHA"]
    if command[0] == "write-tree":
        assert len(command) == 1
    if command[0] == "fetch":
        assert command[1:3] == ["--quiet", "origin"] and len(command) == 4
elif name == "gh" and args != ["--version"]:
    if args[:2] == ["api", "graphql"]:
        check_graphql(args[2:])
    elif args[:2] == ["repo", "view"]:
        assert args == ["repo", "view", "github.com/example/loop", "--json", "defaultBranchRef"]
    elif args[:2] == ["api", "repos/example/loop/branches/fix"]:
        assert args[2:] == ["--hostname", "github.com"]
    elif args[0] == "api":
        assert args == ["api", "repos/example/loop/labels?per_page=100",
                        "--hostname", "github.com", "--paginate", "--slurp"]
    else:
        assert args[0] in ("issue", "pr") and args[1] in ("list", "view", "edit", "comment")
        assert args[-2:] == ["--repo", "github.com/example/loop"]
        if args[1] in ("list", "view"):
            check_read(args[0], args[1], args[2:-2])
        if args[1] == "edit":
            assert args[2:4] == ["7", "--add-label"] and args[5] == "--remove-label"
            assert len(args) == 9 and args[6] == (root / "label").read_text()
        if args[1] == "comment":
            assert args[2:4] == ["7", "--body-file"] and len(args) == 7
elif name == "osascript":
    assert len(args) == 2 and args[0] == "-e" and args[1].startswith("display notification ")
elif name in ("claude", "codex") and args != ["--version"]:
    assert (Path.cwd() / ".git").is_file()
    if name == "claude" or "LOOP_TEST_ROOT" in os.environ:
        check_writer()
    else:
        # The scrubbed reviewer has its own argument checks in reviewer.py.
        assert args[:2] == ["exec", "--json"]
