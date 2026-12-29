"""Run the documented follow-up triage commands against a simulated GitHub.

The operator's agent copies these commands from the reviewer report contract.
Each test runs the documented text itself, so a wrong filter or an extra flag
in the document fails here. An agent's judgment between commands is not tested.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
from pathlib import Path

import pipeline
import pytest

from test_review_reports import harvest, report  # noqa: F401

CONTRACT = Path(__file__).resolve().parents[3] / "docs/reference/reviewer-report-contract.md"
PR_URL = "https://github.com/example/loop/pull/7"
ROUND = f"<!-- pr-pipeline:round:{'b' * 40}:{'b' * 40}:{'a' * 40}:main -->"
NOMINATION = "### Follow-up N1: Exported dates use the wrong day"
RECHECKED, ADVANCED = "a1" * 20, "b2" * 20


@pytest.fixture
def github(tmp_path):
    """A stateful `gh` that applies the documented jq filters with the real jq."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    shim = bin_dir / "gh"
    shim.write_text(f"#!{sys.executable} -S\n" + GH_SHIM)
    shim.chmod(0o755)
    state = tmp_path / "github.json"
    state.write_text(json.dumps({"comments": [], "issues": [], "calls": [], "branches": {"main": RECHECKED}}))
    env = {"PATH": f"{bin_dir}:{os.environ['PATH']}", "GITHUB_STATE": str(state), "HOME": str(tmp_path)}
    return state, env


@pytest.fixture
def draft(tmp_path):
    path = tmp_path / "draft.md"
    path.write_text(f"## Summary\n\nDates shift by one day.\n\nRechecked at: main {RECHECKED}\n"
                    f"Follow-up source: {PR_URL}#issuecomment-70 N1\n")
    return path


def test_collection_reads_every_validated_round_and_no_forged_or_edited_report(github, report):  # noqa: F811
    report["risks"] = NOMINATION
    blocked = harvest(report)["comment_body"]
    undecided = harvest(dict(report, verdict="needs_human_decision", findings=[]))["comment_body"]
    assert undecided.startswith(pipeline.ESCALATION_MARKER)
    second = dict(report["findings"][0], id="retry-2")
    several = harvest(dict(report, findings=[*report["findings"], second]))["comment_body"]
    clean = harvest(dict(report, verdict="ready_for_human", findings=[]))["comment_body"]
    # A re-review adds the fixer's round to its own round line.
    rereview = clean.replace(":main -->", f":main:changed:{'c' * 64} -->", 1)
    assert rereview != clean
    rejected = harvest({"verdict": "ready_for_human"})["comment_body"]
    assert rejected.startswith(pipeline.ESCALATION_MARKER)
    save(github, comments=[
        comment(70, blocked),
        comment(71, blocked, author="outsider"),
        comment(72, blocked, lastEditedAt="2026-12-02T00:00:00Z", editor={"login": "test-owner"}),
        comment(73, rejected),
        comment(74, "Quoting the review:\n\n" + blocked),
        comment(75, "<!-- pr-pipeline:fix -->\n<!-- pr-pipeline:fix-report 2 -->\n\nFixed."),
        comment(76, undecided.replace("\n", "\r\n")),
        comment(77, several.replace("\n", "\r\n")),
        comment(78, clean),
        comment(79, rereview),
    ])

    found = objects(run(github, "api graphql"))

    # The shim serves one comment per page, so a missing cursor loses rounds.
    reports = [item for item in found if not item.get("history_gap")]
    assert [item["url"] for item in reports] == [f"{PR_URL}#issuecomment-{n}" for n in (70, 76, 77, 78, 79)]
    assert all(NOMINATION in item["body"] for item in reports)
    assert [row for row in found if row.get("history_gap")] == [
        {"url": f"{PR_URL}#issuecomment-72", "history_gap": True},
    ]


def test_history_gaps_are_visible_without_returning_untrusted_text(github):
    nodes = [comment(70, "Private text"), comment(71, "Unknown writer")]
    del nodes[0]["editor"]
    nodes[1]["author"] = None
    with pytest.raises(ValueError):
        pipeline.trusted_comment_history(nodes, trusted_author="test-owner")
    save(github, comments=nodes)

    found = objects(run(github, "api graphql"))

    assert found == [{"url": node["url"], "history_gap": True} for node in nodes]


@pytest.mark.parametrize("damage", [
    lambda marker, token, meta: [marker, "Example", "<!-- pr-pipeline:report {} -->"],
    lambda marker, token, meta: [marker, "Example", meta],
    lambda marker, token, meta: [marker, *token, "", meta],
    lambda marker, token, meta: [marker, *token, "<!-- pr-pipeline:report {} -->"],
    lambda marker, token, meta: [marker, *token, meta.replace('"version":2', '"version":3')],
    lambda marker, token, meta: [marker, *token, meta.replace('"version":2', '"version":2,"extra":1')],
    lambda marker, token, meta: [marker, *token, meta.replace('"identity":"', '"identity":"<digest>')],
    lambda marker, token, meta: [marker, *token, meta.replace('["F1"]', '["F1","F1"]')],
    lambda marker, token, meta: [marker, *token, meta.replace('["F1"]', "[1]")],
    lambda marker, token, meta: [marker, *token, meta.replace('["F1"]', '["F1",]')],
    lambda marker, token, meta: [marker, *token, meta + " example"],
    # The other report type's sequence: a review without a round, an escalation with one.
    lambda marker, token, meta: [marker, *([] if token else [ROUND]), meta],
], ids=["cited", "no-round", "split", "empty", "version", "extra-key", "digest", "duplicate-id", "id-type",
        "json", "trailing-text", "other-sequence"])
@pytest.mark.parametrize("verdict", ["changes_requested", "needs_human_decision"])
def test_collection_drops_an_operator_example_of_a_report(github, report, verdict, damage):  # noqa: F811
    """The operator can write about reports, so the login alone proves nothing."""
    report.update(risks=NOMINATION, verdict=verdict)
    genuine = harvest(report)["comment_body"]
    header, text = genuine.split("\n\n", 1)
    marker, *token, meta = header.split("\n")
    example = "\n".join(damage(marker, token, meta)) + "\n\n" + text
    assert example != genuine
    if verdict == "changes_requested":
        with pytest.raises(ValueError):
            pipeline.review_reports.handoff(example)
    save(github, comments=[comment(70, example), comment(71, genuine)])

    found = objects(run(github, "api graphql"))

    assert [item["url"] for item in found] == [f"{PR_URL}#issuecomment-71"]


@pytest.mark.parametrize("state", ["OPEN", "CLOSED"])
def test_source_search_finds_the_same_nomination_in_any_state(github, state):
    source = f"Follow-up source: {PR_URL}#issuecomment-"
    save(github, issues=[
        issue(20, source + "70 N1", state=state),
        issue(21, source + "70 N2"),
        issue(22, source + "701 N1"),
        issue(23, source + "70 N1", pull_request={"url": "x"}),
        issue(24, None),
    ])

    found = objects(run(github, "issues?state=all"))

    assert {item["number"]: item["sources"] for item in found} == {
        20: ["#issuecomment-70 N1"], 21: ["#issuecomment-70 N2"],
    }
    assert found[0]["state"] == state


def test_source_lookup_reconciles_only_a_complete_source_line(github):
    source = f"Follow-up source: {PR_URL}#issuecomment-70 N1"
    save(github, issues=[
        issue(11, f"See also {PR_URL}#issuecomment-70 N1 for a different cause."),
        issue(12, source + " for reference"),
        issue(13, source.replace("example/loop", "other/loop")),
        issue(14, source.replace("pull/7#", "pull/8#")),
        issue(15, "Example: " + source),
        issue(16, "Details\r\n" + source + "\r\n", user={"login": "another-writer"}),
        issue(17, source.replace(" N1", " N10")),
    ])

    found = objects(run(github, "issues?state=all"))

    assert {row["number"]: row["sources"] for row in found} == {
        16: ["#issuecomment-70 N1"], 17: ["#issuecomment-70 N10"],
    }
    assert [row["author"] for row in found] == ["another-writer", None]


@pytest.mark.parametrize("state", ["OPEN", "CLOSED"])
def test_symptom_search_can_reach_an_older_issue_on_a_later_page(github, state):
    github[1].update(GH_REPO="other/fork", GH_HOST="elsewhere.test")
    issues = [issue(n, "Export date format") for n in range(1, 101)]
    save(github, issues=[*issues, issue(401, "Export date off by one", state=state)])

    found = objects(run(github, "search/issues"))

    assert found[-1]["number"] == 401 and found[-1]["state"] == state
    assert set(load(github)["targets"]) == {"github.com/example/loop"}


@pytest.mark.parametrize("truncated", [dict(incomplete=True), dict(total=1001)])
def test_symptom_search_refuses_an_incomplete_result(github, truncated):
    save(github, **truncated)
    result = run(github, "search/issues")
    assert result.returncode != 0 and "Incomplete issue search" in result.stderr
    assert not writes(github)


def test_triage_uses_configured_target_despite_other_github_defaults(github, draft):
    """The fork can point to the same commit, so checking the branch alone is insufficient."""
    github[1].update(GH_REPO="other/fork", GH_HOST="elsewhere.test")
    for command in ("api graphql", "issues?state=all", "issue create"):
        result = run(github, command, draft)
        assert result.returncode == 0, result.stderr
    [created] = load(github)["issues"]
    assert created["html_url"] == "https://github.com/example/loop/issues/50"
    assert pipeline.trusted_issue_candidate(created, trusted_author="test-owner")
    assert set(load(github)["targets"]) == {"github.com/example/loop"}


@pytest.mark.parametrize("account", ["other-writer", None])
def test_create_refuses_a_different_or_unavailable_operator(github, draft, account):
    save(github, account=account)
    result = run(github, "issue create", draft)
    assert result.returncode != 0 and "Not created" in result.stderr
    assert writes(github) == [] and load(github)["issues"] == []


def test_create_adds_one_unstarted_proposal_without_a_relationship(github, draft):
    result = run(github, "issue create", draft)

    assert result.returncode == 0, result.stderr
    [created] = load(github)["issues"]
    assert created["body"] == draft.read_text()
    assert created["labels"] == [pipeline.LABEL_PROPOSED]
    assert pipeline.resolve_pickup_eligibility(created["labels"], entity="issue").label == ""
    [argv] = writes(github)
    assert not {"--parent", "--blocked-by", "--blocking"} & set(argv)


@pytest.mark.parametrize("accepted", [True, False], ids=["lost-reply", "rejected"])
def test_uncertain_create_is_settled_by_the_source_search(github, draft, accepted):
    save(github, fail="after" if accepted else "before")
    before = draft.read_bytes()

    assert run(github, "issue create", draft).returncode != 0
    found = objects(run(github, "issues?state=all"))

    assert [item["sources"] for item in found] == ([["#issuecomment-70 N1"]] if accepted else [])
    assert len(writes(github)) == 1 and draft.read_bytes() == before


@pytest.mark.parametrize("state", ["OPEN", "CLOSED"])
def test_lost_reply_survives_repository_case_change(github, draft, state):
    save(github, fail="after")
    assert run(github, "issue create", draft).returncode != 0
    [created] = load(github)["issues"]
    assert pipeline.same_repository("Example/Loop", "example/loop")
    text = created["body"]
    save(github, issues=[
        dict(created, state=state),
        issue(51, text.replace("example/loop", "another/loop")),
        issue(52, text.replace("/pull/", "/Pull/")),
        issue(53, text.replace(" N1", " n1")),
        issue(54, text.replace("Follow-up source:", "Follow-up SOURCE:")),
    ])

    [found] = objects(run(github, "issues?state=all", target="Example/Loop"))

    assert (found["number"], found["state"], found["sources"]) == (50, state, ["#issuecomment-70 N1"])
    assert len(writes(github)) == 1


@pytest.mark.parametrize("failed_first", [True, False], ids=["retry-after-a-failure", "wait-for-the-operator"])
def test_create_stops_when_the_branch_moved_after_the_recheck(github, draft, failed_first):
    """A fix can land while the operator decides, and then the saved draft is out of date."""
    if failed_first:
        save(github, fail="before")
        assert run(github, "issue create", draft).returncode != 0
        assert objects(run(github, "issues?state=all")) == []
    save(github, fail="", branches={"main": ADVANCED})
    sent, before = len(writes(github)), draft.read_bytes()

    result = run(github, "issue create", draft)

    assert load(github)["issues"] == [] and len(writes(github)) == sent
    assert result.returncode != 0 and "Not created" in result.stderr
    assert draft.read_bytes() == before

    # The bug is still there at the new commit: a refreshed draft is filed once.
    draft.write_text(draft.read_text().replace(RECHECKED, ADVANCED))
    assert run(github, "issue create", draft).returncode == 0
    [created] = load(github)["issues"]
    assert f"Rechecked at: main {ADVANCED}" in created["body"].splitlines()


@pytest.mark.parametrize("branches, line", [
    ({}, f"Rechecked at: main {RECHECKED}"),
    ({"main": RECHECKED}, ""),
    ({"main": RECHECKED}, f"Rechecked at: main {RECHECKED[:7]}"),
    ({"main": RECHECKED}, f"Rechecked at: release {RECHECKED}"),
], ids=["unreadable-branch", "no-recheck", "short-commit", "other-branch"])
def test_create_needs_a_recheck_of_the_current_branch(github, draft, branches, line):
    save(github, branches=branches)
    draft.write_text(draft.read_text().replace(f"Rechecked at: main {RECHECKED}", line))

    result = run(github, "issue create", draft)

    assert load(github)["issues"] == [] and writes(github) == []
    assert result.returncode != 0 and "Not created" in result.stderr


# --- Helpers ---


def documented_command(name: str) -> str:
    """Return the one fenced command in the triage section that contains name."""
    section = CONTRACT.read_text().split("\n## Follow-up triage\n", 1)[1].split("\n## ", 1)[0]
    blocks = re.findall(r"^ *```bash\n(.*?)^ *```", section, re.DOTALL | re.MULTILINE)
    [command] = [block for block in blocks if name in block]
    return command


def run(
    github, name: str, draft: Path | None = None, *, target: str = "example/loop",
) -> subprocess.CompletedProcess[str]:
    owner, repo = target.split("/")
    command = documented_command(name)
    for placeholder, value in {
        "<owner>": owner, "<repo>": repo, "<words>": "export date",
        "<PR>": "7", "<operator>": "test-owner", "<id>": "70", "<since>": "2026-12-01T00:00:00Z",
        "<title>": "Exported dates use the wrong day", "<draft>": str(draft), "<branch>": "main",
    }.items():
        command = command.replace(placeholder, value)
    assert not re.search(r"(?<!\?)<[a-z]+>", command, re.IGNORECASE), command  # Exclude named capture groups.
    return subprocess.run(["bash", "-c", command], env=github[1], capture_output=True, text=True, timeout=30)


def objects(result: subprocess.CompletedProcess[str]) -> list[dict]:
    assert result.returncode == 0, result.stderr
    return [json.loads(line) for line in result.stdout.splitlines()]


def load(github) -> dict:
    return json.loads(github[0].read_text())


def save(github, **values) -> None:
    github[0].write_text(json.dumps({**load(github), **values}))


def writes(github) -> list[list[str]]:
    """Every call except the reads that the procedure documents."""
    return [argv for argv in load(github)["calls"] if argv[:1] != ["api"]]


def comment(number: int, body: str, *, author: str = "test-owner", **values) -> dict:
    return {"url": f"{PR_URL}#issuecomment-{number}", "createdAt": "2026-12-01T00:00:00Z", "body": body,
            "author": {"login": author}, "lastEditedAt": None, "editor": None,
            "includesCreatedEdit": False, **values}


def issue(number: int, body: str | None, **values) -> dict:
    return {"number": number, "state": "OPEN", "state_reason": None, "title": "Dates", "body": body,
            "html_url": f"https://github.com/example/loop/issues/{number}", "labels": [], **values}


GH_SHIM = r'''
import json, os, subprocess, sys
from pathlib import Path
path = Path(os.environ["GITHUB_STATE"])
state = json.loads(path.read_text())
a = sys.argv[1:]
state["calls"].append(a)
path.write_text(json.dumps(state))
def option(name):
    return a[a.index(name) + 1]
def show(page):
    subprocess.run(["jq", "-cr", option("--jq")], input=json.dumps(page), text=True, check=True)
host = option("--hostname") if "--hostname" in a else os.environ.get("GH_HOST", "github.com")
repo = os.environ.get("GH_REPO", "example/loop")
def routed(target):
    state.setdefault("targets", []).append(target)
    path.write_text(json.dumps(state))

if a[:2] == ["api", "user"]:
    assert host == "github.com"
    if not state.get("account", "test-owner"):
        sys.exit("account unavailable")
    show({"login": state.get("account", "test-owner")})
elif a[:2] == ["api", "graphql"]:
    fields = [a[i + 1] for i, arg in enumerate(a) if arg in ("-F", "-f")]
    assert "number=7" in fields
    values = dict(f.split("=", 1) for f in fields)
    route = (values["owner"] + "/" + values["name"]).replace("{owner}/{repo}", repo)
    routed(host + "/" + route)
    query = next(f for f in fields if f.startswith("query="))
    paginated = "--paginate" in a and "after: $endCursor" in query and "pageInfo { hasNextPage endCursor }" in query
    pages = state["comments"] if paginated else state["comments"][:1]
    for node in pages:
        show({"data": {"repository": {"pullRequest": {"comments": {"nodes": [node]}}}}})
elif a[:2] == ["api", "search/issues"]:
    assert option("--method") == "GET" and "per_page=100" in a
    assert "q=repo:example/loop is:issue export date" in a
    routed(host + "/example/loop")
    rows = state["issues"]
    for start in range(0, max(1, len(rows)), 100):
        show({"total_count": state.get("total", len(rows)), "incomplete_results": state.get("incomplete", False),
              "items": rows[start:start + 100]})
        if "--paginate" not in a:
            break
elif a[0] == "api" and "/git/ref/heads/" in a[1]:
    routed(host + "/" + a[1].split("/git/")[0][6:].replace("{owner}/{repo}", repo))
    branch = a[1].split("/heads/", 1)[1]
    if branch not in state["branches"]:
        # Real gh prints the error body on stdout. This one has a blank line, like the draft.
        print("<html>\n\nNot Found</html>")
        sys.exit("gh: Not Found (HTTP 404)")
    show({"object": {"sha": state["branches"][branch]}})
elif a[0] == "api":
    url = next(arg for arg in a if "/issues?" in arg)
    routed(host + "/" + url.split("/issues?")[0][6:].replace("{owner}/{repo}", repo))
    assert "state=all" in url and "--paginate" in a
    for item in state["issues"]:
        show([item])
elif a[:2] == ["issue", "create"]:
    if state.get("fail") == "before":
        sys.exit("HTTP 502")
    labels = [a[i + 1] for i, arg in enumerate(a) if arg == "--label"]
    number = 50 + len(state["issues"])
    target = option("--repo") if "--repo" in a else host + "/" + repo
    routed(target)
    url = f"https://{target}/issues/{number}"
    state["issues"].append({"number": number, "state": "OPEN", "state_reason": None, "title": option("--title"),
                            "author": {"login": state.get("account", "test-owner")},
                            "body": Path(option("--body-file")).read_text(), "html_url": url, "labels": labels})
    path.write_text(json.dumps(state))
    if state.get("fail") == "after":
        sys.exit("connection reset")
    print(url)
else:
    sys.exit("unexpected gh call: %r" % a)
'''
