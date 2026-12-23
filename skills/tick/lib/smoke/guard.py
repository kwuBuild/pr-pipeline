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
                            "isCrossRepository", "closingIssuesReferences"})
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


sys.excepthook = unexpected
assert Path.cwd().is_relative_to(root)
if name == "git":
    command = args[2:] if args[:1] == ["-C"] else args
    if command != args:
        assert Path(args[1]).resolve().is_relative_to(root)
    assert command[0] in {
        "branch", "diff", "fetch", "merge-base", "remote", "rev-parse", "status", "worktree",
        "merge", "write-tree", "ls-remote",
    }
    if command[0] == "remote":
        assert len(command) == 1 or command[1] == "get-url"
    if command[0] == "ls-remote":
        assert args == ["ls-remote", "--exit-code", "origin", "HEAD"]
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
    if name == "claude":
        assert args[0] == "-p" and "--allowedTools" in args and "stream-json" in args
    else:
        assert args[:2] == ["exec", "--json"]
        if "LOOP_TEST_ROOT" in os.environ:
            assert args[2:5] == ["--color", "never", "--approve-for-me"] and args[-1] == "-"
