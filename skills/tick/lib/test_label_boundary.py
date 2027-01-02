"""Keep GitHub label requests inside the label store, including the status reader."""

import ast
from pathlib import Path
import re
import shlex

import pytest


SKILLS = Path(__file__).resolve().parents[2]
STORE = {"tick/lib/label_store.py", "tick/lib/label_store.sh"}


PYTHON_REQUESTS = [
    'gh_json("issue", "list", "--search", "is:open label:ai:planned -is:blocked", "--json", "number")',
    """run(["gh", "pr", "list", "-S", 'label:"ai:implemented"', "--json", "number"], timeout=25)""",
    """gh_text("pr", "ls", "--state", opts["state"], '--search=-label:"needs work"')""",
    'gh_json("pr", "list", "-dSlabel:bug")',
    'gh_json("pr", "list", "--search=", "-l", "ai:implemented")',
    'gh_json("issue", "list", "-S", "is:open (label:bug OR no:label)")',
    'gh_json("search", "issues", "--", "-label:bug")',
    'gh_json("search", "issues", "-l", "ai:available", "--json", "number")',
    'run(["gh", "search", "prs", "-l", "ai:implemented", "--json", "number"], timeout=25)',
    'gh_json("search", "prs", "--lab" "el=ai:implemented")',
    'gh_json("search", "-R", opts["repo"], "issues", "#123 label:ai:planned")',
    'subprocess.run("gh issue list --search \'#123 label:ai:planned\'", shell=True)',
    'gh_json(entity, "list", "--search", "label:bug")',
    'subprocess.run("gh pr list -S label:bug", shell=True)',
    'subprocess.run("gh issue list -l bug", shell=True)',
    'gh_json("issue", "list", "--label", "ai:available")',
    'gh_json("pr", "list", "-l", "ai:implemented", "--json", "number")',
    'gh_json("pr", "list", "--state", opts["state"], "-l", "ai:implemented", "--json", "number")',
    'gh_text("issue", "list", "--limit", str(int(opts["limit"])), "-lbug")',
    'run(["gh", "pr", "list", "--state", opts["state"], "-l", name], timeout=25)',
    'gh_json("api", "--hostname", opts["host"], "issues?filter=all&labels=ai:available")',
    'run(["gh", "api", "--hostname", opts["host"], "issues"], timeout=25)',
    'args = ("api", "--hostname", resolve(hosts[0]), f"issues?filter={scope}")',
    'gh_text("pr", "list", "--limit", str(limit), "-l", name)',
    'run(["gh", "issue", "list", "--state", "open",\n     "-l", name], timeout=25)',
    'gh_text("issue", "create", "-lai:available")',
    'run(["gh", "pr", "-R", repo, "list", "-l", name], timeout=25)',
    'gh_json("pr", "list", "-dlbug")',
    'gh("pr", "edit", "5", "--add-label", name)',
    'gh_json("pr", "edit", "7", "--add-" "label", "ai:implemented")',
    'run(["gh", "issue", "edit", "7", "--remove-la" "bel=bug"], timeout=25)',
    'gh("la" "bel", "create", name)',
    'run(["gh", "label", "-R", repo, "list"], timeout=25)',
    'gh_json("pr", "view", "5", "--json", "number,labels,state")',
    'gh_json("pr", "view", "7", "--json",  # check for a hold\n    "labels")',
    'run(["gh", "pr", "view", "7", "--json",  # check for a hold\n    "labels"], timeout=25)',
    'gh_json("issue", "list", "--json=" "lab" "els")',
    'fields = "number,labels"',
    'fields = "labels,state"',
    'fields = "number,la" "bels"',
    'gh_json("pr", "view", "5", "--json", f"state,{field},labels")',
    'gh("label", "create", name)',
    'query = "mutation { addLabelsToLabelable(input: $input) { clientMutationId } }"',
    'query = "issues(filterBy: {labels: $names}) { totalCount }"',
    'run(["gh", "api", f"repos/{repo}/issues?state=open"])',
    'gh_json("api", "repos/example/project/"\n        "issues/7")',
    'run(["gh", "api", f"repos/{repo}/pu" "lls/7"], timeout=25)',
    'endpoint = "repos/example/project/la" "bels"',
    'gh_json("api", "issues?filter=all&labels=ai:available")',
    'run(["gh", "api", "--paginate", "issues"], timeout=25)',
    'query = "issue(number: 5) { labels(first: 10) { nodes { name } } }"',
    'gh_json("api", "graphql", "-f", "query={ issue(number:7) { labels("\n'
    '        "first:10) { nodes { name } } } }")',
    'run(["gh", "api", "graphql", "-f", "query={ lab" "els { totalCount } }"], timeout=25)',
    'query = "timelineItems(itemTypes: [UNLABE" "LED_EVENT]) { nodes { id } }"',
    'query = "... on Lab" "eledEvent { actor { login } }"',
    'query = "mutation { removeLabelsFrom" "Labelable(input: $input) { clientMutationId } }"',
    'query = "timelineItems(itemTypes: [LABELED_EVENT]) { nodes { id } }"',
    'query = "... on LabeledEvent { actor { login } }"',
]
GRAPHQL_REQUESTS = [
    'query={repository(owner:"example",name:"project"){' + field + '}}'
    for field in (
        'issue(number:7){labels @include(if:true){totalCount}}',
        'issue(number:7){timelineItems(first:1){nodes{... on,# audit\n LabeledEvent{createdAt}}}}',
        'issues(first:10,filterBy:{states:[OPEN],labels # holds\n: "ai:available"}){nodes{number}}',
        'issue(number:7){labels( # read holds\n first:10){nodes{name}}}',
        'issues(first:10,filterBy:{labels:"ai:available"}){nodes{number}}',
        'issues(first:10,labels:"ai:available"){nodes{number}}',
        'pullRequests(first:10,labels:"ai:revised"){nodes{number}}',
        'issues(first:10,filterBy:{ # check (open)\n labels:"ai:planned"}){nodes{number}}',
        'pullRequests(first:10,after:"abc(12)",labels:"ai:available"){nodes{number}}',
    )
]
SHELL_REQUESTS = [
    """query='query={issue(number:7){labels, # read holds\n (first:10){totalCount}}}'\n"""
    'gh api graphql -f "$query"',
    "gh search issues -l ai:available --json number",
    "gh search prs -lai:implemented --json number",
    "gh issue list --search '#123 label:ai:planned' --json number",
    'gh pr ls -S "#123 -label:bug"',
    "gh search prs -- '#123 no:label'",
    "gh search --limit 5 prs -- '#123 -label:bug'",
    "gh issue list --search '| label:bug'",
    "gh issue list --search 'is:open label:ai:planned -is:blocked' --json number",
    """gh pr list -S 'label:"ai:implemented"' --json number""",
    """gh -R "$REPO" issue ls --search='is:open -label:"help wanted"'""",
    "gh pr list -S=no:label",
    "gh search prs --no-label",
    "gh search issues --no-label=true",
    'gh pr ls -l=ai:implemented',
    'gh -R "$REPO" issue list \\\n    -l "$name"',
    'gh issue --repo owner/repo list -l bug',
    'gh pr edit 5 --remove-label=ai:implemented',
    "gh pr edit 7 --add-'label' ai:implemented",
    "gh issue edit 7 --remove-la'bel'=bug",
    "gh la'bel' list",
    "gh label ls",
    "gh api repos/example/project/iss'ues'/7",
    "gh api graphql -f 'query={ lab''els(first:10) { totalCount } }'",
    'gh issue view 5 --json labels',
    "gh pr view 7 --json=lab'els'",
    'gh api repos/$REPO/pulls/5',
    'gh api --hostname github.com "issues?filter=all"',
    'gh api repos/$REPO/issues/5',
    'gh api repos/$REPO/issues/5/labels',
    'gh api repos/$REPO/labels',
]


def test_only_label_store_accesses_github_labels():
    assert direct_requests(SKILLS) == []


@pytest.mark.parametrize("file,request_text", [
    *((file, source) for file in ("tick/lib/tick.py", "status/monitor.py") for source in PYTHON_REQUESTS),
    *(("status/status.sh", source) for source in SHELL_REQUESTS),
    *(("tick/lib/tick.py", f'gh_json("api", "graphql", "-f", {q!r})') for q in GRAPHQL_REQUESTS),
    *(("status/monitor.py", f'run(["gh", "api", "graphql", "-f", {q!r}], timeout=25)') for q in GRAPHQL_REQUESTS),
    *(("status/status.sh", f"gh api graphql -f {shlex.quote(q)}") for q in GRAPHQL_REQUESTS),
])
def test_label_guard_rejects_direct_requests(tmp_path, file, request_text):
    path = tmp_path / file
    path.parent.mkdir(parents=True)
    path.write_text(request_text)
    assert direct_requests(tmp_path) == [f"{file}:1"]


@pytest.mark.parametrize("source", [
    """gh api graphql -f 'query={issues(first:10, # labels(first:1)\n states:[OPEN]){totalCount}}'""",
    'query = "issues(first:10, # labels: \\"ai:planned\\"\\n states:[OPEN]){totalCount}"',
    """gh api user --jq '{labels: "none"}'""",
    """gh issue create --body 'old labels: "triage"'""",
    'query = "issues(first:10,filterBy:{states:[OPEN]}){nodes{number}}"',
    'labels = response["labels"]',
    "gh api graphql -f 'query={ viewer { login } }' --jq '.data.viewer.labels'",
    'gh_json("issue", "list", "--search", "is:open", "--json", "number")',
    'run(["gh", "pr", "list", "-S", "is:open no:assignee"], timeout=25)',
    'gh_json("pr", "list", "-S", "is:open")\nmessage = "label:bug"',
    'gh issue list --search is:open --json number',
    'gh issue list --search "-linked:pr"',
    'gh issue list --search is:open # just open\nwc -l',
    'gh issue list --search is:open # label:ai:planned',
    'gh search issues -- -linked:pr',
    'gh search code issues "label:bug"',
    'gh search prs -L 10 --json number',
    'gh_json("search", "issues", "-L", "10", "--json", "number")',
    'run(["gh", "search", "prs", "-L", "10", "--json", "number"], timeout=25)',
    'gh pr list -S is:open | grep label:bug',
    'gh issue create --title "label:bug"',
    'gh issue list --search "mylabel:bug"',
    """gh issue list --search '"mentions label:bug"'""",
    'gh_json("pr", "view", "7", "--json", "state")',
    'gh_json("pr", "view", "7", "--json",  # check the state\n    "state")',
    'run(["gh", "pr", "view", "7", "--json",  # check the state\n    "state"], timeout=25)',
    'gh issue list --json=number,state',
    'run(["gh", "pr", "list", "-L", "10"], timeout=25)',
    'gh_json("pr", "list", "--state", opts["state"], "-L", "10", "--json", "number")',
    'run(["gh", "api", "--hostname", opts["host"], "user"], timeout=25)',
    'gh repo list -l Python',
    'gh pr list --limit 5',
    'gh issue list | wc -l',
    'gh api user\nissues',
    'gh_json("api", "user")\nitems = response["issues"]',
    'gh_json("api", "us" "er")\nitems = response["la" "bels"]',
    'run(["gh", "pr", "view", "7", "--json", "st" "ate"], timeout=25)',
    'gh_json("api", "graphql", "-f", "query={ viewer { lo" "gin } }")',
    "gh api us'er' --jq '.labels[].name'",
    "gh pr view 7 --json st'ate'",
    'gh search issues -- label list',
    'gh search issues --json number',
])
def test_label_guard_allows_unrelated_arguments(tmp_path, source):
    path = tmp_path / ("example.sh" if source.startswith("gh ") else "example.py")
    path.write_text(source)
    assert direct_requests(tmp_path) == []


# --- Helpers ---


def argument(node):
    """Keep dynamic expressions in their own argument slot."""
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    if isinstance(node, ast.JoinedStr):
        return "".join(argument(part) for part in node.values)
    return "{}"


def python_commands(source):
    for node in ast.walk(ast.parse(source)):
        # A query or endpoint can be declared separately from the call.
        # The AST has already joined adjacent string literals.
        if isinstance(node, ast.JoinedStr) or (
            isinstance(node, ast.Constant) and isinstance(node.value, str)
        ):
            value = argument(node)
            yield node.lineno, [value]
            if value.startswith("gh "):
                for line, args in shell_commands(value):
                    yield node.lineno + line - 1, args
        if isinstance(node, ast.Call):
            args = node.args
        elif isinstance(node, (ast.List, ast.Tuple)):
            args = node.elts
        else:
            continue
        if len(args) >= 2:
            yield node.lineno, [argument(arg) for arg in args]


# Skip escapes and quoted spans before looking for a command boundary. Once
# shlex strips the quotes, '#123' and a real comment both start with '#'.
SHELL_PART = re.compile(r"""\\.|'[^']*'|"(?:\\.|[^"\\])*"|(?P<end>(?<!\S)\#|[\n;|&)])""")


def shell_commands(source):
    for match in re.finditer(r"\bgh(?=\s)", source):
        command = source[match.end():].replace("\\\n", "")
        for part in SHELL_PART.finditer(command):
            if part.lastgroup == "end":
                command = command[:part.start()]
                break
        yield source.count("\n", 0, match.start()) + 1, shlex.split(command)


def label_filter(query):
    # A quoted phrase can mention a qualifier. A quoted label name leaves
    # the qualifier itself outside the quotes.
    query = re.sub(r'"(?:\\.|[^"\\])*"', '""', query)
    return re.search(r"(?:^|[\s(])-?(?:label:|no:label\b)", query, re.IGNORECASE)


def requests_labels(args):
    # Check each decoded argument before any command-specific return.
    # Keep argument boundaries so unrelated words cannot form a request.
    for i, arg in enumerate(args):
        if REQUEST.search(arg) or ("label" in arg.lower() and graphql_labels(arg)):
            return True
        option, attached, fields = arg.partition("=")
        if option == "--json":
            if not attached and i + 1 < len(args):
                fields = args[i + 1]
            if any(field.strip() == "labels" for field in fields.split(",")):
                return True

    for i, arg in enumerate(args):
        if arg == "--":
            break
        if arg == "label":
            # A repository selector can precede the label subcommand.
            options = iter(args[i + 1:])
            for value in options:
                if value in {"-R", "--repo"}:
                    next(options, None)
                elif not value.startswith("-"):
                    return value in {"create", "edit", "delete", "list", "ls", "clone"}
        # The authenticated user's issues endpoint needs no leading slash.
        if arg == "api":
            return any(re.match(r"issues(?:[?/]|$)", value) for value in args[i + 1:])
        if arg == "search":
            # Flags such as -R can precede the subcommand. A later "issues"
            # in a code search is just a search term.
            options = args[i + 1:]
            kinds = {"code", "commits", "issues", "prs", "repos"}
            kind = next((value for value in options if value in kinds), None)
            if kind in {"issues", "prs"}:
                return any(label_filter(value) for value in options) or label_options(options)
        if arg in {"list", "ls", "create", "new"} and {"issue", "pr", "{}"}.intersection(args[:i]):
            return label_options(args[i + 1:])
    return False


def label_options(options):
    remaining = iter(options)
    for option in remaining:
        if option == "--":
            break
        # Also flag attempts to use list's -l shorthand on issue/PR searches,
        # even on gh versions that require --label there. Repo -l is language.
        if option.partition("=")[0] in {"--label", "--no-label"} or re.match(r"-[defw]*l", option):
            return True
        search = re.match(r"(?:--search(?:=|$)|-[dw]*S=?)", option)
        if search:
            # Consume a separate query so e.g. -linked:pr cannot become -l.
            query = option[search.end():]
            if not query and not option.endswith("="):
                query = next(remaining, "")
            if label_filter(query):
                return True
    return False


# Match request syntax, not response keys, jq projections or policy decisions.
# Match both decoded arguments and source fragments outside a parsed command.
GRAPHQL_IGNORED = r"#[^\r\n]*|[,\ufeff]"
GRAPHQL = re.compile(r"""
    (?<![.\w])labels\s*(?:\(\s*\w+\s*:|\{|@\s*(?:include|skip)\b|:\s*[\[$])
    # A list filter also accepts a single string. Require the filter context
    # to avoid matching ordinary text or jq fields.
    | \b(?:filterBy\s*:\s*\{|(?:issues|pullRequests)\s*\() [^()]*? \blabels\s*:\s*"
    | \b(?:UN)?LABELED_EVENT\b | \bon\s+(?:Unlabeled|Labeled)Event\b
    | \b(?:addLabelsToLabelable|removeLabelsFromLabelable|labelIds|createLabel|updateLabel|deleteLabel)\b
""", re.VERBOSE)


def graphql_labels(value):
    # Ignore GraphQL comments and commas outside strings. Keep the quotes
    # around a string argument but ignore any punctuation inside it.
    tokens = re.sub(r'"(?:\\.|[^"\\])*"|' + GRAPHQL_IGNORED,
                    lambda m: '""' if m[0].startswith('"') else ' ', value)
    return GRAPHQL.search(tokens)


REQUEST = re.compile(r"""
    # gh options, label subcommands and JSON field lists (including fragments).
    (?<!`)--(?:add-|remove-)?label\b
    | (?:gh\s+label\s+|["']label["'],\s*["'])(?:create|edit|delete|list|clone)\b
    | --json["']?[\s,=\\]+f?["']?(?:[\w{}]+,\s*)*labels\b
    | (?:^|["'])(?:(?:[\w{}]+,)+labels\b|labels,\w)
    # REST collections and individual items. Exclude the CLI filename and
    # the issue-link pattern used to parse text in the controller.
    | /(?:issues|pulls|labels)\b(?!\.py|/\\d)
""", re.VERBOSE)


def direct_requests(root):
    hits = set()
    for path in root.rglob("*"):
        name = path.relative_to(root).as_posix()
        if (path.suffix not in {".py", ".sh"} or name in STORE
                or path.name.startswith("test_") or path.name == "conftest.py"
                or name.startswith("tick/lib/smoke/")):
            continue
        source = path.read_text()
        commands = python_commands if path.suffix == ".py" else shell_commands
        for line, args in commands(source):
            if requests_labels(args):
                hits.add(f"{name}:{line}")
        fragments = [(REQUEST, source)]
        if path.suffix == ".sh":
            # Include queries in shell assignments and here documents.
            fragments.append((GRAPHQL, re.sub(GRAPHQL_IGNORED, " ", source)))
        for pattern, text in fragments:
            for match in pattern.finditer(text):
                line = text.count("\n", 0, match.start()) + 1
                hits.add(f"{name}:{line}")
    return sorted(hits)
