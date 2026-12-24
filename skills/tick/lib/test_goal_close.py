"""Goal closure through the installed tick entry point and a stateful gh peer."""

import json
from pathlib import Path

import pytest
import tick

from test_only_smoke import calls, log_entries, only_repo, run_tick, write_items


def test_full_queue_loop_closes_goal_then_stops(only_repo):
    repo, env = only_repo
    with Path(env["PR_PIPELINE_CONFIG"]).open("a") as config:
        config.write("loop_quiescent_stop_after=1\n")
    prepare(repo, goal(5, child(6), child(7, "NOT_PLANNED")))

    result = run_tick(repo, env, "--loop")

    assert result.returncode == 0, result.stderr
    assert "stop=true" in result.stderr
    assert any(line["action"] == "loop_quiescent_stop" for line in log_entries(repo))
    assert goals(repo)["5"]["state"] == "CLOSED"
    [comment] = goals(repo)["5"]["comments"]["nodes"]
    body = comment["body"]
    assert body.splitlines() == [
        "<!-- pr-pipeline:goal-close -->", "All sub-issues are closed.", "",
        "- example/loop#6", "- example/loop#7",
    ]
    target = ["--repo", "github.com/example/loop"]
    assert writes(repo) == [
        ["gh", "issue", "comment", "5", "--body", body, *target],
        ["gh", "issue", "close", "5", "--reason", "completed", *target],
    ]
    history = calls(repo)
    post, close = (history.index(call) for call in writes(repo))
    for i in (post, close):
        read = history[i - 1]
        assert read[:5] == ["gh", "api", "graphql", "--hostname", "github.com"]
        assert "number=5" in read and any("subIssues(first: 100)" in arg for arg in read)
    assert close < next(i for i, call in enumerate(history) if "ai:implemented" in call)


def test_full_tick_closes_only_complete_trusted_parents(only_repo):
    repo, env = only_repo
    parent = goal(6, child(12), child(12, "DUPLICATE", "example/other"), labels=[])
    parent["comments"] = connection([{"id": "foreign", "body": "<!-- pr-pipeline:goal-close -->",
                                      "viewerDidAuthor": False}])
    prepare(repo, goal(1), goal(2, child(8), child(9, "REOPENED")),
            goal(3, child(10), labels=["ai:needs-human-decision", "ai:goal"]),
            goal(4, child(11), login="another"), goal(5, labels=[]),
            *(goal(n, labels=[]) for n in range(100, 195)), parent)

    result = run_tick(repo, env)

    assert result.returncode == 0, result.stderr
    assert [call[2:4] for call in writes(repo)] == [["comment", "6"], ["close", "6"]]
    assert "example/other#12" in writes(repo)[0][5]
    assert [key for key, issue in goals(repo).items() if issue["state"] == "CLOSED"] == ["6"]


@pytest.mark.parametrize("argv", [("--only", "#5"), ("#5",)])
def test_scoped_tick_skips_goal_scan_even_for_listed_goal(only_repo, argv):
    repo, env = only_repo
    prepare(repo, goal(5, child(6)))
    result = run_tick(repo, env, *argv)
    assert result.returncode == 0, result.stderr
    assert not writes(repo)
    assert not any("subIssues(" in arg for call in calls(repo) for arg in call)


def test_incomplete_or_changed_evidence_blocks_each_write(only_repo):
    repo, env = only_repo
    missing = goal(1, child(10))
    missing["subIssuesSummary"]["total"] = 2
    partial = goal(2, child(11))
    partial["subIssues"]["pageInfo"]["hasNextPage"] = True
    history = goal(3, child(12))
    history["comments"]["totalCount"] = 1
    held = goal(4, child(13))
    held["onRead"] = {"labels": connection([{"name": "ai:needs-human-decision"}])}
    reopened = goal(5, child(14))
    reopened["afterComment"] = {"subIssues": connection([child(14, "REOPENED")])}
    late_hold = goal(6, child(15))
    late_hold["afterComment"] = held["onRead"]
    prepare(repo, missing, partial, history, held, reopened, late_hold)

    result = run_tick(repo, env)

    assert result.returncode == 0, result.stderr
    assert [call[2:4] for call in writes(repo)] == [["comment", "5"], ["comment", "6"]]
    assert all(issue["state"] == "OPEN" for issue in goals(repo).values())


@pytest.mark.parametrize("damage", ["duplicate", "count", "labels", "self"])
def test_inconsistent_goal_cannot_authorize_closure(monkeypatch, damage):
    issue = goal(5, child(6), child(7))
    if damage == "duplicate":
        issue["subIssues"]["nodes"][1] = child(6, repo="Example/Loop")
    elif damage == "count":
        issue["subIssues"]["totalCount"] = 3
    elif damage == "labels":
        issue["labels"]["pageInfo"]["hasNextPage"] = True
    else:
        issue["subIssues"]["nodes"][1] = child(5)
    monkeypatch.setattr(tick, "TRUSTED_HEAD_REPO", "example/loop")
    with pytest.raises(ValueError):
        tick._closed_goal_children(issue)


@pytest.mark.parametrize("failure", ["scan", "close", "comment-response"])
def test_next_tick_recovers_without_reposting(only_repo, failure):
    repo, env = only_repo
    prepare(repo, goal(5, child(6)))

    first = run_tick(repo, dict(env, FAIL_GOAL=failure))

    assert first.returncode == 0, first.stderr
    assert goals(repo)["5"]["state"] == "OPEN"
    assert [call[2] for call in writes(repo)] == {
        "scan": [], "close": ["comment", "close"], "comment-response": ["comment"],
    }[failure]
    assert any(line["action"] == "goal_close_failed" for line in log_entries(repo))

    second = run_tick(repo, env)

    assert second.returncode == 0, second.stderr
    assert goals(repo)["5"]["state"] == "CLOSED"
    [comment] = goals(repo)["5"]["comments"]["nodes"]
    assert comment["body"].endswith("- example/loop#6")
    assert [call[2] for call in writes(repo)].count("comment") == 1
    assert not any(call[2] == "graphql" for call in writes(repo))


def test_loop_retry_corrects_the_original_comment_before_closing(only_repo):
    repo, env = only_repo
    with Path(env["PR_PIPELINE_CONFIG"]).open("a") as config:
        config.write("loop_quiescent_stop_after=1\n")
    prepare(repo, goal(5, child(6)))
    first = run_tick(repo, dict(env, FAIL_GOAL="close"))
    assert first.returncode == 0, first.stderr
    issue = goals(repo)["5"]
    assert issue["state"] == "OPEN"
    [original] = issue["comments"]["nodes"]
    assert original["body"].endswith("- example/loop#6")
    issue["subIssues"] = connection([child(7, "NOT_PLANNED", "example/other")])
    prepare(repo, issue)

    retry = run_tick(repo, env, "--loop")

    assert retry.returncode == 0, retry.stderr
    assert "stop=true" in retry.stderr
    current = goals(repo)["5"]
    assert current["state"] == "CLOSED"
    [updated] = current["comments"]["nodes"]
    assert updated["id"] == original["id"]
    assert updated["body"] == original["body"].replace("example/loop#6", "example/other#7")
    post, failed, edit, close = writes(repo)
    assert post[2] == "comment" and failed == close and close[2] == "close"
    assert edit[:5] == ["gh", "api", "graphql", "--hostname", "github.com"]
    assert "id=" + original["id"] in edit and "body=" + updated["body"] in edit
    history = calls(repo)
    index = history.index(edit)
    for read in (history[index - 1], history[index + 1]):
        assert "number=5" in read and "receipt=" + original["id"] in read
        assert any("subIssues(first: 100)" in arg for arg in read)
    assert history[index + 2] == close


def test_unrecognized_or_ambiguous_receipts_leave_goals_open(only_repo):
    repo, env = only_repo
    edited = goal(5, child(6))
    duplicate = goal(7, child(8))
    edited["comments"] = connection([receipt("a", "Operator note in place of the list")])
    duplicate["comments"] = connection([receipt("b"), receipt("c")])
    missing = goal(9, child(8))
    missing["comments"] = connection([receipt("d", "All sub-issues are closed.\n\n")])
    prepare(repo, edited, duplicate, missing)

    result = run_tick(repo, env)

    assert result.returncode == 0, result.stderr
    assert not writes(repo)
    assert goals(repo) == {"5": edited, "7": duplicate, "9": missing}
    assert failed_goals(repo) == {5, 7, 9}


def test_changed_authority_blocks_edit_or_close_even_at_the_same_count(only_repo):
    repo, env = only_repo
    held = goal(1, child(6))
    held["comments"] = connection([receipt("held")])
    held["onRead"] = {"labels": connection([{"name": "ai:needs-human-decision"}])}
    competing = goal(2, child(6))
    competing["comments"] = connection([receipt("raced")])
    competing["onRead"] = {"comments": connection([receipt("raced", "Operator note")])}
    changed = goal(3, child(6))
    changed["comments"] = connection([receipt("changed")])
    changed["afterEdit"] = {"subIssues": connection([child(6, "REOPENED")])}
    replaced = goal(4, child(6))
    replaced["afterComment"] = {"comments": connection([receipt("new")])}
    unidentified = goal(5, child(8))
    unidentified["afterComment"] = {"comments": connection([receipt("")])}
    prepare(repo, held, competing, changed, replaced, unidentified)

    result = run_tick(repo, env)

    assert result.returncode == 0, result.stderr
    assert all(item["state"] == "OPEN" for item in goals(repo).values())
    edit, *posts = writes(repo)
    assert "id=changed" in edit
    assert [call[2:4] for call in posts] == [["comment", "4"], ["comment", "5"]]
    assert failed_goals(repo) == {1, 2, 3, 4, 5}


@pytest.mark.parametrize("failure", ["edit", "edit-response"])
def test_failed_correction_waits_for_a_fresh_tick(only_repo, failure):
    repo, env = only_repo
    issue = goal(5, child(8, repo="example/other"))
    issue["comments"] = connection([receipt("original"), {**receipt("foreign"), "viewerDidAuthor": False}])
    prepare(repo, issue)

    result = run_tick(repo, dict(env, FAIL_GOAL=failure))

    assert result.returncode == 0, result.stderr
    assert goals(repo)["5"]["state"] == "OPEN"
    assert [call[2] for call in writes(repo)] == ["graphql"]
    assert any(line["action"] == "goal_close_failed" for line in log_entries(repo))
    retry = run_tick(repo, env)
    assert retry.returncode == 0, retry.stderr
    current = goals(repo)["5"]
    assert current["state"] == "CLOSED"
    corrected, foreign = current["comments"]["nodes"]
    assert corrected["id"] == "original" and corrected["body"].endswith("- example/other#8")
    assert foreign == issue["comments"]["nodes"][1]
    edits = 2 if failure == "edit" else 1
    assert [call[2] for call in writes(repo)] == ["graphql"] * edits + ["close"]


# --- Helpers ---


def receipt(identity, text="All sub-issues are closed.\n\n- example/loop#8"):
    return {"id": identity, "viewerDidAuthor": True,
            "body": "<!-- pr-pipeline:goal-close -->\n" + text}


def failed_goals(repo):
    return {entry["pr"] for entry in log_entries(repo) if entry["action"] == "goal_close_failed"}


def child(number, reason="COMPLETED", repo="example/loop"):
    return {"number": number, "repository": {"nameWithOwner": repo},
            "state": "OPEN" if reason == "REOPENED" else "CLOSED", "stateReason": reason}


def connection(nodes):
    return {"nodes": list(nodes), "totalCount": len(nodes),
            "pageInfo": {"hasNextPage": False, "endCursor": "end" if nodes else None}}


def goal(number, *children, labels=("ai:goal",), login="test-owner"):
    return {"number": number, "id": f"I_{number}", "author": {"login": login},
            "state": "OPEN", "labels": connection([{"name": name} for name in labels]),
            "subIssuesSummary": {"total": len(children)}, "subIssues": connection(children),
            "comments": connection([])}


def prepare(repo, *issues):
    write_items(repo, {f"issue:{item['number']}": [n["name"] for n in item["labels"]["nodes"]]
                       for item in issues})
    (repo / "goals.json").write_text(json.dumps({item["number"]: item for item in issues}))


def goals(repo):
    return json.loads((repo / "goals.json").read_text())


def writes(repo):
    return [call for call in calls(repo) if call[2] in ("comment", "close", "edit")
            or any(arg.startswith("query=mutation") for arg in call)]
