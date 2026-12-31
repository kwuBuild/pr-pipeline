#!/usr/bin/env python3
"""A stand-in for ``gh`` that answers from one JSON file, for runs of the real controller without GitHub.

It keeps the parts of GitHub that pr-pipeline uses as a label store and a
discussion board: an issue, its PR, labels and comments. A call it does not know
fails and is written to ``out/unexpected.log``.

    python3 -I github_mock.py ROOT <gh arguments>

ROOT holds ``github.json`` (the state), ``labels.json`` (the repository's labels),
``settings.json`` (``wake``: the file that wakes the controller loop),
``remote.git`` (the repository behind the PR) and ``out/``. ``pipeline_trial.py``
creates them. Python 3.11+, standard library only.
"""

from __future__ import annotations

import contextlib
import fcntl
import json
import re
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import unquote

REPO, OPERATOR = "bench/task", "bench-operator"
OWNER, NAME = REPO.split("/")
URL = f"https://github.com/{REPO}"
VERSION = "gh version 2.75.0 (mock)"
REPOSITORY = {"id": "R_1", "name": NAME, "nameWithOwner": REPO, "owner": {"id": "U_1", "login": OWNER}}


# The GraphQL fields this mock answers, by type. "x:Type" has fields of its own, and "x:Type*" is a paged list.
# Name a field only where every record has it, because a request is checked before any record is looked up.
_RECORD = "id url body author:Actor editor:Actor createdAt updatedAt lastEditedAt includesCreatedEdit"
_ITEM = f"{_RECORD} number title state repository:Repository labels:Label* comments:Record* timelineItems:Event*"
_TYPES = {
    "Query": "repository:Root node:Node",
    "Root": "name nameWithOwner owner:Actor issue:Issue pullRequest:PullRequest",
    "Repository": "name nameWithOwner owner:Actor",
    "Node": "Issue PullRequest",
    "Issue": f"{_ITEM} subIssuesSummary:SubIssues issueDependenciesSummary:Dependencies blockedBy:Blocker*"
             " closedByPullRequestsReferences:PullRequest*",
    "PullRequest": f"{_ITEM} reviews:Review* reviewThreads:Thread* closingIssuesReferences:Issue*",
    "Record": _RECORD, "Review": f"{_RECORD} submittedAt state commit:Commit", "Commit": "oid",
    "Thread": "id path line originalLine startLine originalStartLine diffSide startDiffSide isResolved isOutdated"
              " resolvedBy:Actor",
    "Blocker": "number state stateReason repository:Repository",
    "SubIssues": "total", "Dependencies": "totalBlockedBy", "Label": "name",
    "Actor": "login", "Labeler": "__typename login",
    "Event": "__typename LabeledEvent RenamedTitleEvent",
    "LabeledEvent": "id createdAt actor:Labeler label:Label", "RenamedTitleEvent": "actor:Actor currentTitle"}
TYPES = {name: dict(field.partition(":")[::2] for field in fields.split()) for name, fields in _TYPES.items()}
TYPES |= {f"{name}*": {"totalCount": "", "filteredCount": "", "pageInfo": "Page", "nodes": name} for name in _TYPES}
TYPES["Page"] = {"hasNextPage": "", "endCursor": ""}
# The arguments of a field, all required. A paged list has those of page(), and no other field has any.
ARGUMENTS = {("Query", "repository"): {"owner", "name"}, ("Query", "node"): {"id"},
             ("Root", "issue"): {"number"}, ("Root", "pullRequest"): {"number"}}
EVENTS = {"[LABELED_EVENT]": "LabeledEvent", "[RENAMED_TITLE_EVENT]": "RenamedTitleEvent"}


# What ``--json`` can ask for. ``view`` returns these, and ``-q`` can select only a plain value.
ANY_FIELDS = "id number title body state url author comments createdAt updatedAt labels".split()
FIELDS = {
    "issue": {*ANY_FIELDS, "closedByPullRequestsReferences"},
    "pr": {*ANY_FIELDS, *"""baseRefName headRefName headRefOid isCrossRepository headRepository headRepositoryOwner
                            statusCheckRollup reviews closingIssuesReferences""".split()}}
PLAIN = set("id number title body state url createdAt updatedAt baseRefName headRefName headRefOid".split())
REPEATABLE = {"-f", "-F", "--add-label", "--remove-label"}


class Unsupported(Exception):
    """A call this mock does not know. Guessing an answer could change the workflow."""


def gh(root: Path, args: list[str]) -> int:
    if args == ["--version"]:
        print(VERSION)
        return 0
    try:
        with github(root) as hub:
            result = hub.answer(args)
    except Exception as error:  # whatever went wrong, this call has no true answer, so count it
        message = f"mock GitHub does not support: {error!r} in gh {args}"
        with (root / "out/unexpected.log").open("a") as log:
            log.write(message + "\n")
        print(message, file=sys.stderr)
        return 1
    if result is not None:
        print(result if isinstance(result, str) else json.dumps(result))
    return 0


@contextlib.contextmanager
def github(root: Path):
    with (root / "github.lock").open("w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        hub = GitHub(root)
        yield hub
        temporary = root / "github.json.new"
        temporary.write_text(json.dumps({"items": hub.items, "events": hub.events}, indent=1))
        temporary.replace(root / "github.json")


class GitHub:
    def __init__(self, root: Path):
        self.root = root
        path = root / "github.json"
        state = json.loads(path.read_text()) if path.exists() else {"items": {}, "events": 0}
        self.items, self.events = state["items"], state["events"]

    def answer(self, args: list[str]):
        words, flags = parse(args)
        if flags.pop("--repo", [f"github.com/{REPO}"]) != [f"github.com/{REPO}"]:
            raise Unsupported("another repository")
        if flags.pop("--hostname", ["github.com"]) != ["github.com"]:
            raise Unsupported("another host")
        match words:
            case ["api", "graphql"]:
                only(flags, "--paginate", "--slurp", "-f", "-F")
                values = dict(pair.split("=", 1) for flag in ("-f", "-F") for pair in flags.get(flag, []))
                page = {"data": select(parse_query(values.pop("query"), values), "Query", self.root_node())}
                return [page] if "--slurp" in flags else page
            case ["api", path] if re.fullmatch(rf"repos/{REPO}/labels(\?per_page=\d+)?", path):
                only(flags, "--paginate", "--slurp")
                page = [{"name": name} for name in self.known_labels()]
                return [page] if "--slurp" in flags else page
            case ["api", path] if match := re.fullmatch(rf"repos/{REPO}/branches/([^/?]+)", path):
                only(flags)
                branch = unquote(match[1])
                return {"name": branch, "protected": False, "commit": {"sha": self.head(branch)}}
            case ["repo", "view", name] if name == f"github.com/{REPO}":
                only(flags, "--json")
                return projection(flags, {"defaultBranchRef"})({"defaultBranchRef": {"name": "main"}})
            case ["issue" | "pr" as kind, "list"]:
                only(flags, "--state", "--label", "--limit", "--json", "-q", *(["--head"] if kind == "pr" else []))
                state, label, head, limit = (flags.get(f, [d])[0] for f, d in (
                    ("--state", "open"), ("--label", None), ("--head", None), ("--limit", "30")))
                if state not in ("open", "closed", "all"):
                    raise Unsupported(f"state {state}")
                # Check everything before the search, which can find nothing.
                show = projection(flags, FIELDS[kind], many=True)
                self.check_labels({label} - {None})
                # The controller looks for a pull request before it pushes the branch, so the branch can be new.
                if head and not re.fullmatch(r"[\w./-]+", head):
                    raise Unsupported(f"head {head}")
                found = [item for item in self.items.values() if item["kind"] == kind
                         and state in ("all", item["state"].lower()) and label in (None, *item["labels"])
                         and head in (None, item.get("branch"))]
                shown = [show(self.view(item)) for item in found[:int(limit)]]
                return "\n".join(shown) if "-q" in flags else shown
            case ["issue" | "pr" as kind, "view", number]:
                only(flags, "--json", "-q")
                return projection(flags, FIELDS[kind])(self.view(self.item(kind, number)))
            case ["issue" | "pr" as kind, "edit", number]:
                only(flags, "--add-label", "--remove-label", "--body-file")
                self.edit(self.item(kind, number), flags)
            case ["issue" | "pr" as kind, "comment", number]:
                only(flags, "--body", "--body-file")
                item = self.item(kind, number)
                item["comments"].append(self.record("comment", text(flags)))
                return f"{item['url']}#{item['comments'][-1]['id']}"
            case ["pr", "create"]:
                only(flags, "--head", "--base", "--title", "--body", "--body-file")
                if flags.get("--base", ["main"]) != ["main"]:
                    raise Unsupported("another base branch")
                branch = flags["--head"][0]
                self.head(branch)  # fails if nobody pushed it
                if any(item.get("branch") == branch for item in self.items.values()):
                    raise Unsupported("a second pull request for one branch")
                return self.open("pr", flags["--title"][0], text(flags), branch)["url"]
            case _:
                raise Unsupported("command")

    def root_node(self) -> dict:
        """What a GraphQL query starts from. A function takes the arguments of its field."""
        def repository(owner: str, name: str) -> dict:
            if (owner, name) != (OWNER, NAME):
                raise Unsupported("another repository")
            return {**REPOSITORY, "issue": lambda number: self.node(self.item("issue", number)),
                    "pullRequest": lambda number: self.node(self.item("pr", number))}
        by_id = {item["id"]: item for item in self.items.values()}
        return {"repository": repository, "node": lambda id: self.node(by_id[id])}

    def open(self, kind: str, title: str, body: str, branch: str = "") -> dict:
        number = len(self.items) + 1
        item = self.record(kind, body) | {
            "kind": kind, "number": number, "title": title, "state": "OPEN", "labels": [], "history": [],
            "comments": [], "url": f"{URL}/{'pull' if kind == 'pr' else 'issues'}/{number}"}
        if kind == "pr":
            item["branch"] = branch
            # The controller also fetches refs/pull/N/head. Let it follow the branch.
            bare(self.root, "symbolic-ref", f"refs/pull/{number}/head", f"refs/heads/{branch}")
            # Ask the loop to look again now, as a webhook would, instead of after its 60 s poll.
            Path(json.loads((self.root / "settings.json").read_text())["wake"]).touch()
        self.items[str(number)] = item
        return item

    def edit(self, item: dict, flags: dict) -> None:
        removed, added = ([name for value in flags.get(flag, []) for name in value.split(",")]
                          for flag in ("--remove-label", "--add-label"))
        self.check_labels({*removed, *added})
        for name in removed:
            item["labels"] = [label for label in item["labels"] if label != name]
        for name in added:
            if name not in item["labels"]:
                item["labels"].append(name)
                item["history"].append({
                    "__typename": "LabeledEvent", "id": self.next_id("event"), "createdAt": now(),
                    "actor": {"__typename": "User", "login": OPERATOR}, "label": {"name": name}})
        if "--body-file" in flags:
            item |= {"body": text(flags), "lastEditedAt": now(), "editor": {"login": OPERATOR}, "includesCreatedEdit": True}
        item["updatedAt"] = now()

    def known_labels(self) -> list[str]:
        return json.loads((self.root / "labels.json").read_text())

    def check_labels(self, names: set[str]) -> None:
        if unknown := names - set(self.known_labels()):
            raise Unsupported(f"label {sorted(unknown)}")

    def item(self, kind: str, number: str) -> dict:
        item = self.items[str(number)]
        if item["kind"] != kind:
            raise Unsupported(f"{number} is not a {kind}")
        return item

    def closing(self, issue: dict) -> list[dict]:
        return [item for item in self.items.values() if item["kind"] == "pr" and item["state"] == "OPEN"
                and issue["number"] in closes(item["body"])]

    def closed_by(self, pull: dict) -> list[dict]:
        linked = (self.items.get(str(number), {}) for number in closes(pull["body"]))
        return [item for item in linked if item.get("kind") == "issue"]

    def view(self, item: dict) -> dict:
        """The shape of ``gh issue view`` and ``gh pr view``."""
        shown = {key: item[key] for key in ("id", "number", "title", "body", "state", "url", "author", "comments",
                                            "createdAt", "updatedAt")}
        shown["labels"] = [{"name": label} for label in item["labels"]]
        if item["kind"] == "issue":
            shown["closedByPullRequestsReferences"] = [
                {"id": pr["id"], "number": pr["number"], "url": pr["url"], "repository": REPOSITORY}
                for pr in self.closing(item)]
            return shown
        return shown | {
            "baseRefName": "main", "headRefName": item["branch"], "headRefOid": self.head(item["branch"]),
            "isCrossRepository": False, "headRepository": REPOSITORY, "headRepositoryOwner": REPOSITORY["owner"],
            "statusCheckRollup": [], "reviews": [], "closingIssuesReferences": [
                {"number": issue["number"], "repository": REPOSITORY} for issue in self.closed_by(item)]}

    def node(self, item: dict) -> dict:
        """The GraphQL record of an issue or PR."""
        shown = item | {"repository": REPOSITORY, "labels": [{"name": label} for label in item["labels"]],
                        "timelineItems": item["history"]}
        if item["kind"] == "pr":
            return shown | {"__typename": "PullRequest", "reviews": [], "reviewThreads": [],
                            "closingIssuesReferences": lambda: [self.node(issue) for issue in self.closed_by(item)]}
        return shown | {"__typename": "Issue", "subIssuesSummary": {"total": 0},
                        "issueDependenciesSummary": {"totalBlockedBy": 0}, "blockedBy": [],
                        "closedByPullRequestsReferences": lambda: [self.node(pr) for pr in self.closing(item)]}

    def record(self, kind: str, body: str) -> dict:
        identity, stamp = self.next_id(kind), now()
        return {"id": identity, "url": f"{URL}#{identity}", "body": body, "author": {"login": OPERATOR},
                "createdAt": stamp, "updatedAt": stamp, "lastEditedAt": None, "editor": None,
                "includesCreatedEdit": False}

    def next_id(self, kind: str) -> str:
        self.events += 1
        return f"{kind}_{self.events}"

    def head(self, branch: str) -> str:
        return bare(self.root, "rev-parse", "--verify", f"refs/heads/{branch}")


def only(flags: dict, *known: str) -> None:
    if unknown := set(flags) - set(known):
        raise Unsupported(f"option {sorted(unknown)}")
    if repeated := {flag for flag, values in flags.items() if len(values) > 1} - REPEATABLE:
        raise Unsupported(f"repeated option {sorted(repeated)}")


def parse(args: list[str]) -> tuple[list[str], dict[str, list[str]]]:
    words, flags, rest = [], {}, iter(args)
    for arg in rest:
        if arg in ("--paginate", "--slurp"):
            flags[arg] = []
        elif arg.startswith("-"):
            flags.setdefault(arg, []).append(next(rest, ""))
        else:
            words.append(arg)
    return words, flags


def projection(flags: dict, known: set[str], many: bool = False):
    """Check ``--json`` and ``-q``, then return a function that applies them to one record."""
    fields, query = flags["--json"][0].split(","), flags.get("-q", [""])[0]
    if unknown := set(fields) - known:
        raise Unsupported(f"field {sorted(unknown)}")
    match = re.fullmatch(r"\.\[\]\.(\w+)" if many else r"\.(\w+)", query)
    names = query == ".labels[].name" and not many and "labels" in fields
    if query and not names and not (match and match[1] in PLAIN & set(fields)):
        raise Unsupported(f"-q {query}")

    def apply(record: dict):
        if names:
            return "\n".join(label["name"] for label in record["labels"])
        return str(record[match[1]]) if query else {field: record[field] for field in fields}
    return apply


def parse_query(query: str, values: dict) -> list[tuple]:
    """Read a GraphQL query and check every field and argument, also those that no record will reach.

    The result is a list of (field, arguments, selected fields).
    """
    header, _, body = query.partition("{")
    declared = set(re.findall(r"\$(\w+):", header))
    if not header.strip().startswith("query") or set(values) - declared:
        raise Unsupported(f"GraphQL operation {header.strip()} with {sorted(values)}")
    tokens = re.findall(r"\.\.\.|\[\w+\]|\$?\w+|\S", body)

    def fields(kind: str) -> list[tuple]:
        found = []
        while (name := tokens.pop(0)) != "}":
            if name == "..." and tokens.pop(0) == "on":  # "... on Issue { }" is stored like a field "Issue"
                name = tokens.pop(0)
                if name not in TYPES or name not in TYPES[kind] or tokens[0] != "{":
                    raise Unsupported(f"GraphQL fragment {name} of {kind}")
                inner = name
            elif name in TYPES or name not in TYPES[kind]:
                raise Unsupported(f"GraphQL field {name} of {kind}")
            elif name in (one[0] for one in found):
                raise Unsupported(f"GraphQL field {name} twice")  # GitHub would merge them
            else:
                inner = TYPES[kind][name]
            arguments = {}
            if tokens[0] == "(":
                tokens.pop(0)
                while (key := tokens.pop(0)) != ")":
                    colon, value = tokens.pop(0), tokens.pop(0)
                    if colon != ":" or key in arguments or value[0] == "$" and value[1:] not in declared:
                        raise Unsupported(f"GraphQL argument {key}")
                    arguments[key] = values.get(value[1:]) if value[0] == "$" else value
                    if tokens[0] == ",":
                        tokens.pop(0)
            if inner.endswith("*"):
                page([], name, **arguments)
            elif set(arguments) != ARGUMENTS.get((kind, name), set()):
                raise Unsupported(f"GraphQL arguments {sorted(arguments)} of {name}")
            if bool(inner) != (tokens[0] == "{"):
                raise Unsupported(f"GraphQL selection of {name}")
            found.append((name, arguments, fields(inner) if inner and tokens.pop(0) else []))
        return found
    selected = fields("Query")
    if tokens:
        raise Unsupported("a second GraphQL operation")
    return selected


def select(fields: list[tuple], kind: str, record: dict) -> dict:
    """Return the selected fields of one record, and nothing else."""
    shown = {}
    for name, arguments, selected in fields:
        if name in TYPES:
            shown |= select(selected, name, record) if record["__typename"] == name else {}
            continue
        inner, value = TYPES[kind][name], record[name]
        if inner.endswith("*"):
            value = page(value() if callable(value) else value, name, **arguments)
        elif callable(value):
            value = value(**arguments)
        if inner and isinstance(value, list):
            shown[name] = [select(selected, inner, one) for one in value]
        else:
            shown[name] = select(selected, inner, value) if inner and value is not None else value
    return shown


def page(nodes: list, field: str, first=None, last=None, after=None, itemTypes=None, includeClosedPrs=None) -> dict:
    """One page of a list. Everything fits on the first page, so a cursor is never needed."""
    if (first, last) not in (("100", None), (None, "1")) or after is not None or len(nodes) > 100:
        raise Unsupported(f"GraphQL page of {field}")
    if (itemTypes in EVENTS) != (field == "timelineItems"):
        raise Unsupported(f"GraphQL events of {field}")
    if includeClosedPrs != ("false" if field == "closedByPullRequestsReferences" else None):
        raise Unsupported(f"GraphQL pull requests of {field}")
    if itemTypes:  # nobody can rename an item here, so that list is always empty
        nodes = [node for node in nodes if node["__typename"] == EVENTS[itemTypes]]
    return {"totalCount": len(nodes), "filteredCount": len(nodes), "nodes": nodes[-1:] if last else nodes,
            "pageInfo": {"hasNextPage": False, "endCursor": "end" if nodes else None}}


def text(flags: dict) -> str:
    if ("--body-file" in flags) == ("--body" in flags):
        raise Unsupported("a text needs exactly one source")
    return Path(flags["--body-file"][0]).read_text() if "--body-file" in flags else flags["--body"][0]


def closes(body: str) -> list[int]:
    return [int(n) for n in re.findall(r"(?im)^\s*(?:[-*]\s+|\d+\.\s+)?closes\s+#(\d+)\s*$", body)]


def now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def git(where: Path, *args: str, env: dict | None = None) -> str:
    """Run Git. A file name that is not UTF-8 survives the way out and back in."""
    return subprocess.run(["git", "-C", str(where), *args], env=env, check=True, stdout=subprocess.PIPE,
                          encoding="utf-8", errors="surrogateescape").stdout.strip("\n")


def bare(root: Path, *args: str) -> str:
    return git(root / "remote.git", *args)


if __name__ == "__main__":
    sys.exit(gh(Path(sys.argv[1]), sys.argv[2:]))
