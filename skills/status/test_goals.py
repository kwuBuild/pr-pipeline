"""Planning §2.4, using the monitor's live GitHub response shapes."""
import json
import subprocess
import threading

import pytest

import monitor
import pipeline


@pytest.mark.parametrize("labels,changes,expected", [
    ("ai:implementing", dict(state="CLOSED", reason="COMPLETED"), "Done"),
    ("", dict(state="CLOSED", reason="NOT_PLANNED"), None),
    ("ai:needs-human-decision ai:implemented", {}, "Needs you: needs decision"),
    ("ai:implemented ai:implementing", {}, "Needs you: check labels"),
    ("", dict(prs=["a", "b"]), "Needs you: multiple PRs"),
    ("", dict(prs=["b"]), "No plan"),
    ("ai:implementing ai:available", dict(actor="bob"), "In pipeline"),
    ("ai:planned ai:available", {}, "Needs you: check labels"),
    ("ai:available", dict(actor="bob"), "Needs you: check labels"),
    ("ai:proposed", dict(prs=["b"]), "Needs you: check labels"),
    ("ai:proposed ai:planned", {}, "Proposal"),
    ("ai:planned", dict(verdict="unknown"), "Readiness unknown"),
    ("ai:available", dict(verdict="waiting"), "Blocked"),
    ("ai:planned", dict(verdict="unresolvable"), "Needs you: not sure"),
    ("ai:planned", {}, "Needs you: ready to start"),
    ("ai:available", {}, "In pipeline: queued"),
    ("ai:custom", {}, "Needs you: ai:custom"),
    ("ai:planned", dict(author="bob"), "No plan"),
    ("ai:planned", dict(author="Alice"), "No plan"),
    ("ai:available backlog", dict(author="Alice"), "Backlog"),
    ("backlog", {}, "Backlog"),
    ("ai:available", dict(actor=None), "Unavailable"),
    ("ai:planned", dict(prs=None), "Unavailable"),
])
def test_issue_precedence(labels, changes, expected):
    issue = dict(labels=labels.split(), author="alice", state="OPEN", actor="alice",
                 prs=[], verdict="ready")
    issue.update(changes)
    issue["approved"] = issue["actor"] == "alice" if issue["actor"] else None
    assert monitor.issue_state(issue, "alice", {"b": dict(stage=None)}) == expected


@pytest.mark.parametrize("labels,attention,children,section", [
    ("ai:needs-human-decision", "Unavailable", None, "Active"),
    ("ai:proposed", "Unavailable", None, "Proposals"),
    ("ai:needs-human-decision ai:available", "Needs you", ["Done"], "Active"),
    ("ai:available", "Needs you: check labels", [], "Active"),
    ("ai:available ai:implementing", "None", ["Done"], "Not started"),
    ("ai:available ai:implementing ai:implemented", "Needs you: check labels", [], "Active"),
    ("ai:goal", "None", [], "Not started"),
    ("", "Complete", ["Done", None], "Complete"),
    ("", "Complete", [None], "Complete"),
    ("ai:proposed", "Complete", ["Done"], "Proposals"),
    ("ai:proposed", "None", ["Blocked"], "Active"),
    ("", "None", ["Proposal", "In pipeline: queued"], "Active"),
    ("", "None", ["Needs you: ready to start"], "Active"),
    ("", "None", ["Proposal"], "Proposals"),
    ("", "None", ["No plan"], "Not started"),
])
def test_goal_rules(labels, attention, children, section):
    assert monitor.goal_state(labels.split(), children) == (attention, section)


@pytest.mark.parametrize("label,expected", [
    ("implemented", "In pipeline: Awaiting review"),
    ("reviewing", "In pipeline: Reviewing"),
    ("changes-requested", "In pipeline: Waiting for fixer"),
    ("fixing", "In pipeline: Fixing"),
    ("revised", "In pipeline: Awaiting review"),
    ("ready-for-human", "Needs you: Ready for you"),
    ("max-iterations", "Needs you: Round limit"),
    ("needs-human-decision", "Needs you: Needs decision"),
    ("planned", "Needs you: Unsupported workflow label"),
    ("custom", "Needs you: Parked"),
])
def test_unlabeled_child_follows_pr(label, expected):
    pr = dict(kind="pr", labels=["ai:" + label, "ai:extra"])
    pr["stage"] = monitor.stage(pr, "alice", pipeline.WORKFLOW_LABELS)
    item = dict(state="OPEN", author="alice", labels=[], prs=["pr"])
    assert monitor.issue_state(item, "alice", {"pr": pr}) == expected


def test_plan_membership_progress_and_shared_pr():
    done = node(5, state="CLOSED", reason="COMPLETED")
    dropped = node(6, state="CLOSED", reason="DUPLICATE")
    nested = node(2, children=[done, dropped])
    pr = node(7, "ai:ready-for-human")
    first = node(3, closing=[pr])
    second = node(4, closing=[pr])
    goal = node(1, children=[nested, first, second, node(9, "ai:planned", author="bob")])
    data = collect([goal, nested, first, second, pr, node(8, "ai:implemented"),
                    node(10, "ai:planned"), node(11, "ai:goal", author="bob")], prs=(7, 8))
    plan = data["plan"]
    rows = {r["key"]: r for r in plan["rows"]}
    assert list(rows) == ["a/b#1", "a/b#2", ""]
    assert rows["a/b#1"]["total"] == 4 and rows["a/b#1"]["done"] == 0
    assert rows["a/b#1"]["cells"]["Needs you"] == ["a/b#7"]
    assert rows["a/b#2"]["total"] == rows["a/b#2"]["done"] == 1
    assert rows[""]["members"] == ["a/b#8", "a/b#10"]
    assert plan["items"]["a/b#7"]["related"] == ["a/b#3", "a/b#4"]
    assert plan["items"]["a/b#2"]["status"] == "Complete"
    assert plan["items"]["a/b#9"]["status"] == "No plan"
    assert "a/b#6" not in plan["items"]


@pytest.mark.parametrize("damage", ["short", "null", "failed", "duplicate", "labels"])
def test_missing_children_never_complete(damage):
    goal = node(1, "ai:goal", children=[node(2, state="CLOSED", reason="COMPLETED")])
    connection = goal["subIssues"]
    if damage == "short":
        connection["nodes"].clear()
    elif damage == "duplicate":
        connection["nodes"] *= 2
    elif damage == "null":
        connection["nodes"][0] = None
    elif damage == "labels":
        connection["nodes"][0]["labels"]["totalCount"] = 1
    else:
        goal["subIssues"] = None
    data = collect([goal])
    assert data["errors"]
    plan = data["plan"]
    assert plan["items"]["a/b#1"]["status"] == "Unavailable"
    assert plan["rows"][0]["total"] is None and plan["incomplete"]


@pytest.mark.parametrize("damage,expected", [
    ("none", "Blocked"), ("hidden", "Needs you: not sure"), ("null", "Needs you: not sure"),
    ("short", "Needs you: not sure"), ("failed", "Readiness unknown"),
    ("denied", "Needs you: not sure"), ("closed", "Needs you: ready to start"),
])
def test_edges_match_dispatch(damage, expected):
    blocker = node(1, repo="other/api")
    issue = node(1, "ai:planned", blockers=[blocker])
    if damage == "hidden":
        issue["blockedBy"] = page([])
    elif damage == "short":
        issue["blockedBy"]["nodes"].clear()
    elif damage == "null":
        issue["blockedBy"]["nodes"] = [None]
    elif damage == "failed":
        issue["blockedBy"] = None
    elif damage == "closed":
        blocker.update(state="CLOSED", stateReason="NOT_PLANNED")
    errors = [dict(type="FORBIDDEN", path=["repository", "issue", "blockedBy"])] if damage == "denied" else []
    sample = dict(data=dict(repository=dict(issue=issue)), errors=errors)
    item = collect([issue], denied=bool(errors))["plan"]["items"]["a/b#1"]
    assert item["verdict"] == pipeline.dependency_verdict([sample])
    assert item["status"] == expected
    assert item["edges_complete"] == (damage in ("none", "closed"))
    if damage == "none":
        assert item["edges"][0]["key"] == "other/api#1"


def test_pages_and_cross_repository_identity():
    pr = node(1, "ai:implemented", repo="other/pr")
    remote = node(1, repo="other/sub", closing=[pr])
    first = node(2, "ai:available", blockers=[node(1), node(1, repo="other/api")])
    goal = node(1, "ai:goal", children=[first, remote])
    first["timelineItems"] = page([event("alice"), event("bob")])
    remote["labels"] = page([dict(name="bug"), dict(name="feature")])
    plan = collect([goal, first], paged=True)["plan"]
    assert set(plan["items"]) == {"a/b#1", "a/b#2", "other/sub#1", "other/pr#1"}
    assert plan["items"]["other/sub#1"]["status"] == "In pipeline: Awaiting review"
    assert plan["items"]["other/sub#1"]["labels"] == ["bug", "feature"]
    item = plan["items"]["a/b#2"]
    assert item["actor"] == "bob" and item["status"] == "Needs you: check labels"
    assert len(item["edges"]) == 2 and item["verdict"] == "waiting"


def test_incomplete_scope_cannot_prove_standalone_work():
    child = node(2, "ai:planned")
    goal = node(1, children=[child])
    goal["subIssues"]["nodes"] = [None]
    plan = collect([goal, child])["plan"]
    assert plan["rows"][-1]["members"] is None
    assert plan["rows"][-1]["total"] is None


def test_closing_pr_actor_and_incomplete_reads():
    issue = node(1, "ai:available")
    issue["timelineItems"]["nodes"][0]["actor"] = None
    assert collect([issue])["plan"]["items"]["a/b#1"]["status"] == "Needs you: check labels"
    issue["timelineItems"]["filteredCount"] = 2
    assert collect([issue])["plan"]["items"]["a/b#1"]["status"] == "Unavailable"
    issue = node(1, "ai:planned", closing=[node(2, "ai:implemented", repo="external/pr")])
    issue["closedByPullRequestsReferences"]["nodes"][0]["author"] = None
    item = collect([issue])["plan"]["items"]["a/b#1"]
    assert item["status"] == "Unavailable" and item["prs"] is None
    assert item["unreadable"] == ["external/pr#2"]


def test_held_goal_and_two_closing_prs():
    child = node(2, closing=[node(4, "ai:reviewing"), node(5)])
    goal = node(1, monitor.HOLD, children=[child], closing=[node(3, "ai:implemented")])
    plan = collect([goal])["plan"]
    assert plan["items"]["a/b#1"]["status"] == "Needs you"
    assert plan["items"]["a/b#2"]["prs"] == ["a/b#4", "a/b#5"]
    assert plan["rows"][0]["cells"] == {"Needs you": ["a/b#1", "a/b#2"], "In pipeline": ["a/b#3", "a/b#4"]}
    assert plan["items"]["a/b#3"]["related"] == ["a/b#1"]


def test_unreadable_blocker_retains_identity():
    issue = node(1, "ai:planned", blockers=[node(1, repo="other/api")])
    issue["blockedBy"]["nodes"][0]["title"] = None
    item = collect([issue])["plan"]["items"]["a/b#1"]
    assert not item["edges_complete"] and item["unreadable"] == ["other/api#1"]
    assert item["verdict"] == "waiting"


def test_pipeline_uses_the_same_issue_relationships():
    issue = node(1, "ai:available", closing=[node(2, "ai:implemented", repo="external/pr")])
    data = collect([issue])
    item = data["items"]["issue-1"]
    assert item["closing"] == [("external/pr", 2)]
    assert item["actor"] == "alice"
    assert data["expansion"]["#1"] == item["closing"]
    assert data["plan"]["items"]["a/b#1"]["status"] == "Needs you: check labels"


@pytest.mark.parametrize("label,blocked,expected", [
    (monitor.HOLD, False, "Needs decision"),
    ("ai:available", False, "Queued"),
    ("ai:available", True, "Planning"),
    ("ai:available ai:planned", False, "Conflicting labels"),
])
def test_local_child_labeled_after_rest(label, blocked, expected):
    child = node(2, *label.split(), repo="a/b", blockers=[node(9)] if blocked else [])
    goal = node(1, children=[child, node(2, monitor.HOLD, repo="other/api")])
    data = collect([node(2), goal])
    state = project_snapshot(data)
    assert not data["errors"]
    assert state["items"]["issue-2"]["stage"] == expected
    assert state["counts"]["tasks"] == (0 if blocked else 1)
    assert state["plan"]["items"]["other/api#2"]["stage"] == "Needs decision"
    if "ai:available" in label:
        assert state["items"]["issue-2"]["actor"] == "alice"


@pytest.mark.parametrize("in_rest", [False, True])
def test_local_shared_pr_discovered_through_goal(in_rest):
    pr = node(4, monitor.HOLD)
    goal = node(1, children=[node(2, closing=[pr]), node(3, closing=[pr])], closing=[pr])
    data = collect([node(2), node(3), goal, pr] if in_rest else [goal], prs=(4,))
    state = project_snapshot(data)
    assert not data["errors"]
    assert state["counts"]["tasks"] == state["counts"]["turn"] == 1
    assert state["items"]["pr-4"]["stage"] == "Needs decision"
    assert state["items"]["issue-2"]["closing"] == [("A/B", 4)]
    assert state["plan"]["items"]["a/b#4"]["related"] == ["a/b#1", "a/b#2", "a/b#3"]


@pytest.mark.parametrize("labels,actor,expected", [
    ("ai:available", "alice", "Queued"),
    ("ai:needs-human-decision", "alice", "Needs decision"),
    ("ai:goal ai:needs-human-decision", "alice", "Needs decision"),
    ("ai:goal ai:available ai:implementing", "alice", "Implementing"),
    ("ai:available ai:planned", "alice", "Conflicting labels"),
    ("ai:available", "bob", "Conflicting labels"),
    ("ai:reviewing", "alice", "Unsupported workflow label"),
    ("ai:custom", "alice", "Parked"),
    ("ai:planned", "alice", None),
])
def test_external_issue_keeps_its_station(labels, actor, expected):
    child = node(2, *labels.split(), repo="other/api")
    child["timelineItems"] = page([event(actor)])
    plan = collect([node(1, children=[child])])["plan"]
    assert plan["items"]["other/api#2"].get("stage") == expected


def test_external_tasks_require_their_own_stage():
    pr = node(7, "ai:reviewing", repo="other/api")
    children = [
        node(2, "ai:available", repo="other/api", children=[node(8, repo="other/api")]),
        node(3, "ai:available", repo="other/api", blockers=[node(9)]),
        node(4, monitor.HOLD, repo="other/api", state="CLOSED", reason="COMPLETED"),
        node(5, repo="other/api", closing=[pr]),
        node(6, "ai:available", repo="other/api", closing=[pr]),
    ]
    plan = collect([node(1, children=children)])["plan"]
    assert {k: v["stage"] for k, v in plan["items"].items() if v.get("stage")} == {
        "other/api#2": "Conflicting labels", "other/api#6": "Conflicting labels",
        "other/api#7": "Reviewing"}


@pytest.mark.parametrize("author", ["alice", "Alice", "bob"])
def test_plan_author_matches_dispatch(author):
    child = node(2, "ai:planned", author=author)
    roots = [node(1, children=[child]), child, node(3, "ai:planned", author=author),
             node(4, "ai:goal", author=author), node(5, "backlog", author=author),
             node(6, "ai:implemented", author=author)]
    plan = collect(roots, prs=(6,))["plan"]
    trusted = pipeline.trusted_issue_candidate(child, trusted_author="alice")
    assert plan["items"]["a/b#2"]["status"] == ("Needs you: ready to start" if trusted else "No plan")
    assert plan["items"]["a/b#5"]["status"] == "Backlog"
    for key in ("a/b#3", "a/b#4", "a/b#6"):
        assert (key in plan["items"]) == trusted


@pytest.mark.parametrize("author", ["alice", "Alice", "bob"])
@pytest.mark.parametrize("explicit,repo,backlog", [
    (True, "A/B", False), (False, "other/api", False), (True, "other/api", True),
])
def test_nested_goal_requires_operator(author, explicit, repo, backlog):
    labels = ["ai:goal", monitor.HOLD] if explicit else []
    if backlog:
        labels.append("backlog")
    children = [] if explicit else [node(7, "ai:planned", repo="other/api")]
    child = node(2, *labels, repo=repo, author=author, children=children)
    plan = collect([node(1, children=[child])])["plan"]
    key = f"{repo.lower()}#2"
    rows = {r["key"]: r for r in plan["rows"]}
    parent = rows["a/b#1"]
    assert (parent["members"], parent["done"], parent["total"]) == ([key], 0, 1)
    item = plan["items"][key]
    trusted = pipeline.trusted_issue_candidate(child, trusted_author="alice")
    assert item["author"] == author
    assert item["goal"] == (key in rows) == trusted
    assert ("other/api#7" in plan["items"]) == (trusted and not explicit)
    if trusted:
        assert item["status"] == ("Needs you" if explicit else "None")
    else:
        assert item["status"] == ("Backlog" if backlog else "No plan")
        assert not parent["cells"]


@pytest.mark.parametrize("kind,label,normal", [
    ("issue", "ai:available", "Queued"), ("pr", "ai:reviewing", "Reviewing"),
])
@pytest.mark.parametrize("rest_hold,linked_hold", [
    (False, True), (True, False), (False, False), (True, True),
])
def test_candidate_stage_requires_consistent_reads(kind, label, normal, rest_hold, linked_hold):
    rest = node(2, label, *([monitor.HOLD] if rest_hold else []))
    linked = node(2, label, *([monitor.HOLD] if linked_hold else []), repo="a/b")
    remote = node(2, monitor.HOLD, repo="other/api")
    goal = (node(1, children=[linked, remote]) if kind == "issue" else
            node(1, children=[remote], closing=[linked]))
    data = collect([goal, rest, node(3, monitor.HOLD)], prs=(2,) if kind == "pr" else ())
    state = project_snapshot(data)
    item = state["plan"]["items"]["a/b#2"]
    assert state["items"]["issue-3"]["stage"] == "Needs decision"
    if rest_hold != linked_hold:
        assert item["status"] == "Unavailable"
        assert state["items"][kind + "-2"]["stage"] == item["stage"] == "Unknown"
        assert state["counts"]["tasks"] is state["counts"]["turn"] is state["counts"]["queued"] is None
        assert data["errors"]
    else:
        assert not data["errors"]
        assert state["items"][kind + "-2"]["stage"] == item["stage"] == (
            "Needs decision" if rest_hold else normal)
        assert state["counts"]["tasks"] == 2
        assert state["plan"]["items"]["other/api#2"]["stage"] == "Needs decision"


@pytest.mark.parametrize("short", [False, True])
def test_multiple_disagreements_in_one_read(short):
    goal = node(1, children=[node(2, monitor.HOLD), node(3, "ai:implementing")])
    if short:
        goal["subIssues"]["totalCount"] += 1
    state = project_snapshot(collect([goal, node(2, "ai:planned"), node(3, monitor.HOLD)]))
    for n in (2, 3):
        assert state["plan"]["items"][f"a/b#{n}"]["status"] == "Unavailable"
        assert state["items"][f"issue-{n}"]["stage"] == "Unknown"


def test_disputed_nested_goal_withholds_attention():
    nested = node(2, "ai:goal", monitor.HOLD)
    state = project_snapshot(collect([node(1, children=[node(2, "ai:goal")]), nested]))
    assert state["plan"]["items"]["a/b#2"]["status"] == "Unavailable"
    assert state["items"]["issue-2"]["stage"] == "Unknown"


@pytest.mark.parametrize("kind", ["issue", "pr"])
@pytest.mark.parametrize("repo", ["A/B", "other/api"])
def test_short_connection_keeps_readable_holds(kind, repo):
    task = node(5, monitor.HOLD, repo=repo)
    goal = node(1, "ai:goal", children=[task]) if kind == "issue" else node(1, "ai:goal", closing=[task])
    field = "subIssues" if kind == "issue" else monitor.CLOSING
    goal[field]["totalCount"] += 1
    data = collect([goal], prs=(5,) if kind == "pr" and repo == "A/B" else ())
    state = project_snapshot(data)
    plan = state["plan"]
    assert data["errors"] and plan["incomplete"]
    assert plan["items"]["a/b#1"]["children" if kind == "issue" else "prs"] is None
    assert plan["items"][repo.lower() + "#5"]["stage"] == "Needs decision"
    if repo == "A/B":
        assert state["items"][kind + "-5"]["stage"] == "Needs decision"
        assert state["counts"]["turn"] == state["counts"]["tasks"] == 1
    else:
        assert kind + "-5" not in state["items"]


@pytest.mark.parametrize("short_first", [False, True])
@pytest.mark.parametrize("match", [False, True])
def test_shared_pr_evidence_is_independent_of_order(short_first, match):
    first = node(2, closing=[node(5, monitor.HOLD, repo="other/api")])
    first[monitor.CLOSING]["totalCount"] += 1
    second = node(4, closing=[node(5, monitor.HOLD if match else "ai:reviewing", repo="other/API")])
    roots = [node(1, children=[first]), node(3, children=[second])]
    data = collect(roots if short_first else roots[::-1])
    plan = data["plan"]
    if not match:
        assert any("other/api#5" in error for error in data["errors"])
    assert plan["incomplete"] and plan["items"]["a/b#2"]["prs"] is None
    assert plan["items"]["other/api#5"]["stage"] == ("Needs decision" if match else "Unknown")
    child = plan["items"]["a/b#4"]
    assert child["status"] == ("Needs you: Needs decision" if match else "Unavailable")
    assert child["prs"] == ["other/api#5"]


@pytest.mark.parametrize("label", ["ai:planned", "ai:available"])
@pytest.mark.parametrize("links", ["new", "both", "none", "external", "forward"])
def test_reverse_link_cannot_leave_actionable_work(label, links):
    pr = node(5, "ai:reviewing")
    forward = [pr] if links in ("both", "forward") else []
    child = node(2, label, closing=forward)
    reverse = [node(2, repo="other/api" if links == "external" else "a/b")] if links in (
        "new", "both", "external") else []
    data = collect([node(1, children=[child]), pr], prs=(5,), reverse={5: reverse})
    state = project_snapshot(data)
    issue = state["plan"]["items"]["a/b#2"]
    task = state["items"]["issue-2"]
    assert state["items"]["pr-5"]["stage"] == "Reviewing"
    if links == "new":
        assert issue["status"] == "Unavailable" and issue["prs"] is None
        assert data["errors"] and state["plan"]["incomplete"]
        assert task["closing"] is None and "#2" not in data["expansion"]
        assert task["stage"] != "Queued" and not state["counts"]["queued"]
    elif forward:
        assert not data["errors"] and issue["status"] == "Needs you: check labels"
        assert task["closing"] == [("A/B", 5)]
    else:
        assert not data["errors"] and task["closing"] == []
        assert issue["status"] == ("In pipeline: queued" if label == "ai:available" else "Needs you: ready to start")


def test_reverse_link_retains_a_labeled_pr_from_another_author():
    child = node(2, "ai:planned")
    pr = node(5, "ai:reviewing", author="bob")
    data = collect([node(1, children=[child]), pr], prs=(5,), reverse={5: [child]})
    plan = data["plan"]
    assert plan["items"]["a/b#2"]["status"] == "Unavailable"
    assert plan["items"]["a/b#2"]["partial_prs"] == ["a/b#5"]
    assert plan["items"]["a/b#5"]["stage"] == "Reviewing"
    assert plan["items"]["a/b#5"]["related"] == ["a/b#2"]


def test_partial_results_require_the_requested_parent():
    goal = node(1, "ai:goal")
    other = node(8, children=[node(9, monitor.HOLD)])
    pages = [dict(data=dict(repository=dict(issue=other)), errors=[]), {}]
    items = {"a/b#1": monitor.plan_item(goal, "issue", None, "alice")}
    with pytest.raises(monitor.READ_ERRORS):
        monitor.plan_links(items["a/b#1"], "subIssues", pages, items, None, "alice")
    assert set(items) == {"a/b#1"}


def test_shared_pr_disagreement_invalidates_inherited_stage():
    first = node(2, closing=[node(5, "ai:reviewing", repo="other/api")])
    second = node(3, closing=[node(5, monitor.HOLD, repo="other/api")])
    plan = collect([node(1, children=[first, second])])["plan"]
    assert plan["items"]["other/api#5"]["stage"] == "Unknown"
    assert plan["items"]["a/b#2"]["status"] == "Unavailable"
    assert plan["items"]["a/b#3"]["status"] == "Unavailable"
    assert "In pipeline" not in plan["rows"][0]["cells"]


@pytest.mark.parametrize("damage", [dict(id=None), dict(__typename="UnlabeledEvent")])
def test_incomplete_approval_history_is_not_an_empty_queue(damage):
    issue = node(1, "ai:available")
    issue["timelineItems"] = page([dict(event("alice"), **damage)])
    data = collect([issue])
    item = data["plan"]["items"]["a/b#1"]
    assert item["status"] == "Unavailable" and data["items"]["issue-1"]["actor"] is None


def test_missing_connection_metadata_is_not_a_complete_read():
    goal = node(1, "ai:goal", children=[node(2, state="CLOSED", reason="COMPLETED")])
    goal["subIssues"]["nodes"][0]["stateReason"] = None
    data = collect([goal])
    assert data["plan"]["items"]["a/b#1"]["status"] == "Unavailable"


@pytest.mark.parametrize("summary", [None, dict(total=-1), dict(total=0)])
def test_queue_requires_dependency_evidence(summary):
    unrelated = node(1)
    unrelated["subIssuesSummary"] = summary
    issue = node(2, "ai:available", blockers=[node(9)])
    data = collect([unrelated, issue], fallback=summary != dict(total=0))
    state = project_snapshot(data)
    assert state["schedule"]["waiting"] == 1
    if data["plan"] is None:
        assert data["errors"] == ["Goal scope"]
        assert state["counts"]["queued"] is state["counts"]["tasks"] is None
        assert state["items"]["issue-2"]["stage"] == "Unknown"
    else:
        assert summary == dict(total=0)
        assert state["counts"]["queued"] == 0


@pytest.mark.parametrize("reason,nested", [(None, False), ("REOPENED", False), ("REOPENED", True)])
def test_open_child_reason_preserves_membership(reason, nested):
    child = node(2, "ai:goal" if nested else "ai:planned", reason=reason)
    data = collect([node(1, children=[child]), child])
    plan = data["plan"]
    assert not data["errors"] and not plan["incomplete"]
    row = next(r for r in plan["rows"] if r["key"] == "a/b#1")
    assert (row["done"], row["total"]) == (0, 1)
    assert plan["items"]["a/b#2"]["status"] == ("None" if nested else "Needs you: ready to start")
    assert plan["rows"][-1]["members"] == []


def test_changed_child_state_still_invalidates_membership():
    goal = node(1, children=[node(2, "ai:planned", state="CLOSED", reason="COMPLETED")])
    data = collect([goal, node(2, "ai:planned")])
    assert data["plan"]["rows"][0]["total"] is None


@pytest.mark.parametrize("damage", ["short", "missing-id"])
def test_external_approval_failure_keeps_station_unknown(damage):
    child = node(2, "ai:available", repo="other/api")
    if damage == "short":
        child["timelineItems"]["filteredCount"] = 2
    else:
        child["timelineItems"]["nodes"][0]["id"] = None
    data = collect([node(1, children=[child])])
    item = data["plan"]["items"]["other/api#2"]
    assert item["status"] == "Unavailable" and item.get("stage") == "Unknown"
    assert project_snapshot(data)["counts"]["queued"] == 0  # Repository summary stays local.


@pytest.mark.parametrize("login,kind,second,expected,actor", [
    ("bob", "User", "00", "In pipeline: queued", "alice"),
    ("bob", "User", "01", "In pipeline: queued", "alice"),
    ("bob", "User", "02", "Needs you: check labels", "bob"),
    ("Alice", "User", "02", "Needs you: check labels", "Alice"),
    ("alice", "Bot", "02", "Needs you: check labels", "alice"),
    ("alice", None, "02", "Unavailable", None),
    ("bob", "User", "bad", "Unavailable", None),
])
def test_approval_matches_dispatch(login, kind, second, expected, actor):
    issue = node(2, "ai:available")
    newer = dict(event(login), id="other", createdAt=f"2026-01-01T00:00:{second}Z",
                 actor=dict(login=login, __typename=kind))
    issue["timelineItems"] = page([newer, event("alice")])
    data = collect([issue], paged=True)
    item = data["plan"]["items"]["a/b#2"]
    assert (item["status"], item["actor"]) == (expected, actor)
    assert project_snapshot(data)["items"]["issue-2"]["stage"] == {
        "In pipeline: queued": "Queued", "Needs you: check labels": "Conflicting labels",
        "Unavailable": "Unknown"}[expected]


@pytest.mark.parametrize("author,labels,status", [
    ("alice", (), "Needs you: Ready for you"),
    ("bob", (), "No plan"),
    ("alice", ("ai:planned",), "Needs you: check labels"),
])
def test_shared_pr_counts_independently_of_children(author, labels, status):
    pr = node(4, "ai:ready-for-human")
    children = [node(i, *labels, author=author, closing=[pr]) for i in (2, 3)]
    plan = collect([node(1, children=children), pr], prs=(4,))["plan"]
    row = plan["rows"][0]
    assert (row["done"], row["total"]) == (0, 2)
    assert [plan["items"][key]["status"] for key in row["members"]] == [status, status]
    assert row["cells"]["Needs you"].count("a/b#4") == 1
    if labels:
        assert set(row["cells"]["Needs you"]) == {"a/b#2", "a/b#3", "a/b#4"}


@pytest.mark.parametrize("reason,complete", [
    (None, False), ("REOPENED", False), ("OTHER", False), ("COMPLETED", True),
    ("DUPLICATE", True), ("NOT_PLANNED", True),
])
def test_closed_blocker_reason_controls_edges_only(reason, complete):
    blocker = node(2, state="CLOSED", reason=reason, repo="other/api")
    data = collect([node(1, "ai:planned", blockers=[blocker])])
    item = data["plan"]["items"]["a/b#1"]
    assert item["verdict"] == "ready" and item["status"] == "Needs you: ready to start"
    assert item["edges_complete"] is complete
    assert [e["key"] for e in item["edges"]] == (["other/api#2"] if reason == "COMPLETED" else [])
    assert item["unreadable"] == ([] if complete else ["other/api#2"])
    assert data["errors"] == ([] if complete else ["a/b#1 · blockers"])


# --- Helpers ---


def project_snapshot(data):
    from test_monitor import base_state

    state = base_state()
    state.update(items=data["items"], operator=data["operator"])
    state["tick"].update(evidence_state="STALE", scope=dict(mode="full"))
    return monitor.project(state, data)


def page(nodes):
    return dict(totalCount=len(nodes), filteredCount=len(nodes), nodes=list(nodes),
                pageInfo=dict(hasNextPage=False, endCursor=None))


def event(login):
    return dict(id=login, __typename="LabeledEvent", createdAt="2026-01-01T00:00:01Z",
                label=dict(name="ai:available"), actor=dict(login=login, __typename="User"))


def node(n, *labels, repo="A/B", state="OPEN", reason=None, author="alice", children=(),
         closing=(), blockers=()):
    return dict(number=n, repository=dict(nameWithOwner=repo), title=f"Work {n}", state=state,
                stateReason=reason, author=dict(login=author), labels=page([dict(name=l) for l in labels]),
                subIssues=page(children), subIssuesSummary=dict(total=len(children)),
                closedByPullRequestsReferences=page(closing), timelineItems=page([event("alice")]),
                blockedBy=page(blockers), issueDependenciesSummary=dict(totalBlockedBy=len(blockers)))


def collect(roots, prs=(), paged=False, denied=False, fallback=False, reverse=None):
    import re
    collector = monitor.Collector(threading.Event())
    collector.repo = "A/B"
    collector.first_scan.set()
    raw, index = [], {}

    def add(item):
        index[item["repository"]["nameWithOwner"].lower(), item["number"]] = item
        for field in ("subIssues", "closedByPullRequestsReferences"):
            for child in (item[field] or {}).get("nodes", []):
                if child:
                    add(child)

    for item in roots:
        add(item)
        raw.append(dict(number=item["number"], title=item["title"], user=item["author"],
                        labels=item["labels"]["nodes"], state_reason=(item["stateReason"] or "").lower() or None,
                        **({"sub_issues_summary": item["subIssuesSummary"]} if item["subIssuesSummary"] else {}),
                        **({"pull_request": {}} if item["number"] in prs else {})))

    def run(args, **kw):
        if "config" in args:
            return json.dumps(dict(schema_version=1, config=dict(operator_login="alice"),
                                   target=dict(repo="A/B"), context=dict(kind="standalone_default_invocation")))
        assert args[:2] == ["gh", "api"]
        if args[2] != "graphql":
            assert args[2:] == ["repos/A/B/issues?state=open&per_page=100", "--paginate", "--slurp"]
            return json.dumps([raw[:1], raw[1:]])
        query = args[-1]
        assert query.startswith("query=query") and "mutation" not in query
        if "timelineItems" in query:
            assert "filteredCount" in query and "createdAt" in query and "__typename" in query
            assert "actor { __typename login }" in query
        if "query Goals" not in query:
            assert fallback or "timelineItems" not in query  # One actor history for the board and the pipeline.
            return json.dumps(dict(data=dict(repository={
                **{f"i{i}": value for (repo, i), value in index.items() if repo == "a/b"},
                **{f"p{i}": dict(closingIssuesReferences=page((reverse or {}).get(i, []))) for i in prs}})))
        data = {}
        for part in re.split(r"(?=r\d+:repository)", query)[1:]:
            alias, owner, name, kind, n = re.match(
                r'(r\d+):repository\(owner:"([^"]+)",name:"([^"]+)"\)\s*\{\s*(issue|pullRequest)\(number:(\d+)', part).groups()
            value = json.loads(json.dumps(index[f"{owner}/{name}".lower(), int(n)]))
            if paged:
                def split(source):
                    for field, connection in source.items():
                        if isinstance(connection, dict) and len(connection.get("nodes", [])) > 1:
                            later = f'after:"{field}"' in part
                            connection.update(nodes=connection["nodes"][int(later):int(later)+1],
                                              filteredCount=2-int(later),
                                              pageInfo=dict(hasNextPage=not later, endCursor=field))
                        if field == "subIssues":
                            for sub in connection["nodes"]:
                                split(sub)
                split(value)
            data[alias] = {kind: value}
        assert data
        if denied:
            error = dict(type="FORBIDDEN", path=["r0", "issue", "blockedBy"])
            raise subprocess.CalledProcessError(1, args, output=json.dumps(dict(data=data, errors=[error])),
                                                stderr=b"denied")
        return json.dumps(dict(data=data))

    collector.run = run
    return monitor.github(collector)
