"""One-shot tick CLI against offline GitHub and engine subprocess peers."""

import json
import os
from pathlib import Path
import shutil
import signal
import subprocess
import sys
import time

import pipeline
import pytest

from test_review_reports import wait_for_engine_result
from test_smoke_loop import GIT_SHIM, write_peer
from conftest import PICKUP_SHIM, replace_writer_marker, publication_remote


@pytest.fixture
def offline_tick(tmp_path):
    root = tmp_path / "target"
    root.mkdir()
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    real_git = shutil.which("git")
    for args in (("init", "-b", "main"), ("config", "user.name", "Test"),
                 ("config", "user.email", "test@example.invalid"),
                 ("commit", "--allow-empty", "-m", "Initial"),
                 ("remote", "add", "origin", "https://github.com/example/project")):
        subprocess.run([real_git, *args], cwd=root, check=True, capture_output=True)
    head = subprocess.check_output([real_git, "rev-parse", "HEAD"], cwd=root, text=True).strip()
    subprocess.run([real_git, "update-ref", "refs/remotes/origin/main", head], cwd=root, check=True)
    cfg = tmp_path / "operator.toml"
    cfg.write_text('[operator]\nlogin="operator"\n[defaults]\nverify_tools=[]\n[repos."example/project"]\n')
    state = tmp_path / "github.json"
    state.write_text(json.dumps({"labels": ["ai:available"], "pr_labels": [], "body": "", "head": head}))
    write_peer(bin_dir / "git", GIT_SHIM)
    # The label read returns the installed vocabulary, so startup verification
    # passes for every label that pipeline.py defines.
    write_peer(bin_dir / "gh", PICKUP_SHIM + f"VOCABULARY = {sorted(pipeline.WORKFLOW_LABELS)!r}\n" + '''
import json, os, pathlib, sys
args = sys.argv[1:]
path = pathlib.Path(os.environ["OFFLINE_GITHUB"])
s = json.loads(path.read_text())
with open(str(path) + ".calls", "a") as out:
    out.write(json.dumps(args) + "\\n")
fields = args[args.index("--json") + 1] if "--json" in args else ""
labels = [{"name": label} for label in s["labels"]]
issue = {"number": 7, "title": "Work", "author": {"login": "operator"},
         "state": "OPEN", "labels": labels, "body": "Implement the task", "closedByPullRequestsReferences": []}
if s.get("hold_at") == args[:2] and (args[1] == "create" or "--head" in args or "headRepositoryOwner" in fields):
    s["labels"].append("ai:needs-human-decision")
    del s["hold_at"]
    path.write_text(json.dumps(s))
if args[:2] == ["repo", "view"] and fields == "defaultBranchRef":
    payload = {"defaultBranchRef": {"name": "main"}}
elif args[:2] == ["issue", "view"]:
    payload = issue
    if s.get("closed"):
        payload["state"] = "CLOSED"
elif args[:2] == ["api", "graphql"] and "label=ai:available" in args:
    payload = available_page([issue] if "ai:available" in s["labels"] else [])
elif args[:2] == ["api", "graphql"] and any("blockedBy(" in arg for arg in args):
    payload = issue_page(issue, "example/project", "closed" if s.get("closed") else "ready")
elif args[:2] == ["issue", "list"]:
    label = args[args.index("--label") + 1] if "--label" in args else ""
    payload = [issue] if label in s["labels"] else []
elif args[:2] == ["issue", "comment"]:
    if s.get("fail_comment"):
        raise SystemExit(1)
    s.setdefault("comments", []).append(pathlib.Path(args[args.index("--body-file") + 1]).read_text())
    path.write_text(json.dumps(s))
    if s.get("crash_after_comment"):
        import signal
        os.kill(os.getppid(), signal.SIGKILL)
    print("https://github.com/example/project/issues/7#issuecomment-1"); raise SystemExit
elif args[:2] == ["issue", "edit"]:
    if s.get("fail_label"):
        raise SystemExit(1)
    if "--remove-label" in args:
        for label in args[args.index("--remove-label") + 1].split(","):
            if label in s["labels"]: s["labels"].remove(label)
    if "--add-label" in args:
        s["labels"].extend(args[args.index("--add-label") + 1].split(","))
    path.write_text(json.dumps(s)); payload = {}
elif args[:2] == ["pr", "create"]:
    s["title"] = args[args.index("--title") + 1]
    s["existing_pr"] = True
    s["head"] = (path.parent / "target/published-head").read_text()
    s["body"] = pathlib.Path(args[args.index("--body-file") + 1]).read_text() if "--body-file" in args else args[args.index("--body") + 1]
    if "owner_edit" in s:
        s["body"] = s.pop("owner_edit")
    path.write_text(json.dumps(s))
    if s.get("lost_create_response"):
        raise SystemExit(1)
    print("https://github.com/example/project/pull/12"); raise SystemExit
elif args[:2] == ["api", "repos/example/project/branches/fix"]:
    payload = {"name": "fix", "protected": False, "commit": {"sha": s["head"]}}
elif args[:2] == ["pr", "view"]:
    if s.get("branch") == "fix" and (path.parent / "target/published-head").exists():
        s["head"] = (path.parent / "target/published-head").read_text()
    if "headRepositoryOwner" in fields and "confirm_labels" in s:
        if s.get("adopt_first"):
            del s["adopt_first"]
        else:
            s["pr_labels"] = s.pop("confirm_labels")
        path.write_text(json.dumps(s))
    payload = {"labels": [{"name": label} for label in s["pr_labels"]],
               "state": "OPEN", "body": s["body"], "headRefOid": s["head"]}
    if args[2] == "12":
        payload["number"] = s.get("view_number", 12)
        payload["state"] = s.get("pr_state", "OPEN")
    else:
        payload["number"] = int(args[2])
    if s.get("branch") == "fix" or (path.parent / "target/published-head").exists():
        payload.update(headRefName=s.get("branch", "agent/issue-7"), baseRefName="main", isCrossRepository=False,
                       headRepositoryOwner={"login": "example"}, headRepository={"name": "project"})
    payload = {key: payload[key] for key in fields.split(",") if key in payload}
elif args[:2] == ["pr", "list"]:
    payload = [{"number": 12, "isCrossRepository": False}] if s.get("existing_pr") else []
    if "--head" in args:
        if s.get("pr_state", "OPEN") != "OPEN" and args[args.index("--state") + 1] == "open":
            payload = []
        if s.get("replacement"):
            payload.insert(0, {"number": 13, "isCrossRepository": False})
elif args[:2] == ["pr", "comment"]:
    s.setdefault("comments", []).append(pathlib.Path(args[args.index("--body-file") + 1]).read_text())
    path.write_text(json.dumps(s))
    print("https://github.com/example/project/pull/12#issuecomment-1"); raise SystemExit
elif args[:2] == ["pr", "edit"]:
    if s.get("fail_pr_label") and "--add-label" in args:
        raise SystemExit(1)
    if "--body-file" in args:
        s["body"] = pathlib.Path(args[args.index("--body-file") + 1]).read_text()
    if "--remove-label" in args:
        for label in args[args.index("--remove-label") + 1].split(","):
            if label in s["pr_labels"]: s["pr_labels"].remove(label)
    if "--add-label" in args:
        s["pr_labels"].extend(args[args.index("--add-label") + 1].split(","))
    path.write_text(json.dumps(s))
    payload = {}
elif args[0] == "api" and "/labels?" in args[1]:
    payload = [[{"name": name} for name in VOCABULARY]]
elif args[:2] == ["api", "graphql"] and "--slurp" in args and any("comments(first:" in arg for arg in args):
    payload = [{"data": {"repository": {"pullRequest": {"comments": {
        "totalCount": 0, "nodes": [], "pageInfo": {"hasNextPage": False, "endCursor": None}}}}}}]
elif args[:2] == ["api", "user"]:
    payload = {"login": "operator"}
else:
    payload = []
if "-q" in args:
    query = args[args.index("-q") + 1]
    if query == ".[].number": print("\\n".join(str(i["number"]) for i in payload))
    elif query == ".labels[].name": print("\\n".join(i["name"] for i in payload["labels"]))
    elif isinstance(payload, dict): print(payload.get(query.lstrip("."), ""))
    else: print("")
else:
    print(json.dumps(payload))
''')
    write_peer(bin_dir / "osascript", "raise SystemExit(0)\n")
    write_peer(bin_dir / "codex", 'print("codex-cli 0.100.0")\n')
    write_peer(bin_dir / "claude", '''
import json, pathlib, sys
pathlib.Path("engine-argv.json").write_text(json.dumps(sys.argv[1:]))
import subprocess
pathlib.Path("feature").write_text("current")
subprocess.run(["git", "add", "feature"], check=True)
subprocess.run(["git", "commit", "-qm", "feat: feature\\n\\nWhat:\\nFeature\\n\\nWhy:\\nNeeded"], check=True)
prompt = sys.stdin.read()
head = subprocess.check_output(["git", "rev-parse", "HEAD"], text=True).strip()
waiver = "VERIFICATION_UNCONFIGURED_WAIVER\\n" if "VERIFICATION_UNCONFIGURED_WAIVER" in prompt else ""
event = {"type": "result", "is_error": False,
         "result": f"Implementation head: {head}\\n{waiver}IMPLEMENTATION_COMPLETE"}
print(json.dumps(event))
''')
    env = {**os.environ, "PATH": str(bin_dir) + os.pathsep + os.environ["PATH"],
           "LOOP_TEST_GIT": real_git, "LOOP_TEST_ROOT": str(root), "LOOP_TEST_PR_HEAD": "pull/12/head",
           "PR_PIPELINE_CONFIG": str(cfg), "OFFLINE_GITHUB": str(state),
           "PR_PIPELINE_PYTHON": sys.executable,
           "PIPELINE_TRUSTED_AUTHOR": "operator"}
    env.pop("PIPELINE_REPO", None)
    publication_remote(root, env, fix=False)
    return root, state, cfg, env


def test_cli_unharvested_writer_blocks_admission_and_names_marker(offline_tick):
    root, state, _, env = offline_tick
    work = root / ".claude/worktrees/issue-8"
    work.mkdir(parents=True)
    marker = work / "dispatch.json"
    head = json.loads(state.read_text())["head"]
    marker.write_text(json.dumps({
        "stage": "implement", "engine": "claude", "pr_number": 8,
        "dispatch_id": "impl-8-old", "pre_label": "ai:available",
        "base_ref": "main", "base_sha": head, "head_sha": head,
        "pid": 4242, "pgid": 4242, "start_time": 1234567.0, "deadline": 9999999999,
    }))
    (work / "result.json").write_text('{"result":"IMPLEMENTATION_COMPLETE"}')
    (work / "completion.json").write_text(json.dumps({
        "dispatch_id": "impl-8-old", "wrapper_pid": 4242, "start_time": 1234567.0,
        "exit_status": 0, "result_valid": True,
    }))

    # A different eligible issue reaches the checkout-wide admission gate.
    run_tick(root, env)
    reasons = [entry["reason"] for entry in tick_log_entries(root) if entry["phase"] == "dispatch"]
    assert any("admission_error" in reason and "issue-8/dispatch.json" in reason for reason in reasons), reasons
    assert json.loads(state.read_text())["labels"] == ["ai:available"]
    assert not (work.parent / "issue-7").exists()
    assert not (root / "published-head").exists()
    assert marker.exists() and (work / "result.json").exists()


@pytest.mark.parametrize("defect", ["duplicate", "truncated", "missing-type", "padded-type", "wrong-engine"])
def test_cli_rejects_ambiguous_claude_completion(offline_tick, defect):
    root, state, _, env = offline_tick
    claude = Path(env["PATH"].split(os.pathsep)[0]) / "claude"
    with claude.open("a") as peer:
        # The previous segment succeeded. Never fall back to it after bad output.
        if defect == "duplicate":
            peer.write("""print('{"result":' + json.dumps(event["result"].replace(head, "a" * 40))
      + ',' + json.dumps(event)[1:])\n""")
        elif defect == "truncated":
            peer.write("print(json.dumps(event)[:-1])\n")
        elif defect == "missing-type":
            peer.write('del event["type"]\nprint(json.dumps(event))\n')
        elif defect == "padded-type":
            peer.write('print(json.dumps({"type": " result ", "result": "NEEDS_HUMAN_DECISION"}))\n')
        else:
            peer.write("""event.update(engine="codex", engine_exit_status=0, turn_completed=True)
print(json.dumps(event))
sys.exit(1)
""")
    run_tick(root, env)
    work = root / ".claude/worktrees/issue-7"
    wait_for_engine_result(work)
    captured = json.loads((work / "result.json").read_text())
    run_tick(root, env)
    assert not (root / "published-head").exists()
    assert json.loads(state.read_text())["labels"] == ["ai:needs-human-decision"]
    if defect == "wrong-engine":
        assert captured["claude_exit_status"] == 1
    else:
        assert captured["is_error"] and "IMPLEMENTATION_COMPLETE" not in captured["result"]


@pytest.mark.parametrize("defect", ["missing-head", "exit", "waiver", "replaced-marker", "valid"])
def test_cli_held_implementation_requires_completion_proof(offline_tick, defect):
    root, state, _, env = offline_tick
    run_tick(root, env)
    work = root / ".claude/worktrees/issue-7"
    wait_for_engine_result(work)
    result = work / "result.json"
    payload = json.loads(result.read_text())
    if defect == "missing-head":
        payload["result"] = payload["result"].split("\n", 1)[1]
    elif defect == "exit":
        payload["claude_exit_status"] = 1
    elif defect == "waiver":
        payload["result"] = payload["result"].replace("VERIFICATION_UNCONFIGURED_WAIVER\n", "")
    elif defect == "replaced-marker":
        replace_writer_marker(work)
    result.write_text(json.dumps(payload))
    data = json.loads(state.read_text())
    data["labels"].append("ai:needs-human-decision")
    data["closed"] = defect == "exit"
    state.write_text(json.dumps(data))
    run_tick(root, env)
    data = json.loads(state.read_text())
    if defect == "replaced-marker":
        assert not data.get("comments") and not (root / "published-head").exists()
        assert "ai:needs-human-decision" in data["labels"]
        assert (work / "dispatch.json").exists() and json.loads(result.read_text()) == payload
        return
    expected = "IMPLEMENTATION_COMPLETE" if defect == "valid" else "unrecognized"
    assert f"Engine outcome: `{expected}`" in data["comments"][-1]
    assert data["labels"] == ["ai:needs-human-decision"]
    assert not (root / "published-head").exists()
    [archive] = (work.parent / ".harvest-evidence").glob("issue-7-*/result.json")
    assert json.loads(archive.read_text()) == payload


def test_cli_dispatch_and_harvest_empty_verification(offline_tick):
    root, state, cfg, env = offline_tick
    run_tick(root, env)
    wt = root / ".claude" / "worktrees" / "issue-7"
    assert (wt / "dispatch.json").exists()
    wait_for_engine_result(wt)
    marker = json.loads((wt / "dispatch.json").read_text())
    # The assertion fails on the baseline after exercising the actual CLI.
    assert marker.get("verification_unconfigured") is True
    assert "VERIFICATION_UNCONFIGURED_WAIVER" in (wt / "prompt.txt").read_text()
    argv = json.loads((wt / "engine-argv.json").read_text())
    assert "pytest" not in argv[argv.index("--allowedTools") + 1]
    # The dispatch snapshot survives a later operator configuration change.
    cfg.write_text('[operator]\nlogin="operator"\n[defaults]\nverify_tools=["custom-check *"]\n[repos."example/project"]\n')
    run_tick(root, env)
    assert "Verification unconfigured:" in json.loads(state.read_text())["body"]
    owner = json.loads((root / ".claude/worktrees/.tick-state/publication/pr-12.json").read_text())
    assert owner["head"] == (root / "published-head").read_text()
    assert owner["branch"] == "agent/issue-7" and owner["managed"] is True


@pytest.mark.parametrize("head_lines", [
    "Implementation head: aaaaaaaa\n",
    ("Implementation head: " + "a" * 40 + "\n") * 2,
], ids=["abbreviated", "duplicate"])
def test_implementation_completion_requires_one_full_head(head_lines):
    result = {"is_error": False, "claude_exit_status": 0,
              "result": head_lines + "VERIFICATION_UNCONFIGURED_WAIVER\nIMPLEMENTATION_COMPLETE"}
    decision = pipeline.harvest_implementation(
        result=json.dumps(result), verification_unconfigured=True)
    assert decision["action"] == "escalate"
    assert decision["label"] == pipeline.LABEL_NEEDS_HUMAN
    assert "Implementation head:" in decision["reason"]
    assert "candidate" not in decision


@pytest.mark.parametrize("defect", ["replaced", "missing", "duplicate-key"])
def test_cli_requires_verified_implementation_head(offline_tick, defect):
    root, state, _, env = offline_tick
    run_tick(root, env)
    work = root / ".claude/worktrees/issue-7"
    wait_for_engine_result(work)
    verified = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=work, text=True).strip()
    result = json.loads((work / "result.json").read_text())
    line = f"Implementation head: {verified}\n"
    assert line in result["result"]
    if defect == "replaced":
        # A different valid, clean sibling commit passes the structural checks.
        subprocess.run(["git", "switch", "--detach", "HEAD^"], cwd=work, check=True)
        (work / "other").write_text("unverified")
        subprocess.run(["git", "add", "other"], cwd=work, check=True)
        subprocess.run(["git", "commit", "-qm", "feat: other\n\nWhat:\nOther\n\nWhy:\nNeeded"],
                       cwd=work, check=True)
    elif defect == "duplicate-key":
        other = result["result"].replace(verified, "a" * 40)
        (work / "result.json").write_text('{"result":' + json.dumps(other) + ',' + json.dumps(result)[1:])
    else:
        result["result"] = result["result"].replace(line, "")
        (work / "result.json").write_text(json.dumps(result))
    run_tick(root, env)
    data = json.loads(state.read_text())
    assert not (root / "published-head").exists()
    assert not data.get("existing_pr") and data["labels"] == ["ai:needs-human-decision"]
    if defect == "duplicate-key":
        assert "duplicate" in data["comments"][-1].lower()
    else:
        assert ("local HEAD" if defect == "replaced" else "Implementation head:") in data["comments"][-1]
    [receipt] = (work.parent / ".tick-state/publication").glob("*.json")
    assert json.loads(receipt.read_text())["status"] == "pending"


@pytest.mark.parametrize("race", ["prepared", "up-to-date", "rejected"])
def test_cli_matching_commit_cannot_prove_branch_creation(offline_tick, race):
    root, state, _, env = offline_tick
    run_tick(root, env)
    work = root / ".claude/worktrees/issue-7"
    wait_for_engine_result(work)
    [receipt] = (work.parent / ".tick-state/publication").glob("*.json")
    candidate = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=work, text=True).strip()
    (root / "published-head").write_text(candidate)
    if race == "prepared":
        # Resume at the checkpoint immediately before Git ran. A different
        # actor has already published the same object and opened the PR.
        record = json.loads(receipt.read_text())
        receipt.write_text(json.dumps({**record, "status": "prepared", "candidate": candidate}))
        subprocess.run(["git", "push", env["LOOP_TEST_REMOTE"], f"{candidate}:refs/heads/agent/issue-7"],
                       cwd=root, check=True, capture_output=True)
        state.write_text(json.dumps({**json.loads(state.read_text()), "existing_pr": True,
                                     "head": candidate, "body": "Owner edit"}))
    else:
        env["LOOP_TEST_CREATE_RACE"] = race
    run_tick(root, env)
    data = json.loads(state.read_text())
    assert subprocess.check_output(["git", "rev-parse", "refs/heads/agent/issue-7"],
                                   cwd=env["LOOP_TEST_REMOTE"], text=True).strip() == candidate
    assert not (receipt.parent / "pr-12.json").exists()
    assert not data["pr_labels"] and data["labels"] == ["ai:needs-human-decision"]
    assert data["body"] == ("Owner edit" if race == "prepared" else "")
    assert json.loads(receipt.read_text())["status"] == "prepared"


@pytest.mark.parametrize("when", ["push", "closed", "create", "prepared", "published"])
def test_cli_issue_authority_through_implementation_handoff(offline_tick, when):
    root, state, _, env = offline_tick
    run_tick(root, env)
    work = root / ".claude/worktrees/issue-7"
    wait_for_engine_result(work)
    [receipt] = (work.parent / ".tick-state/publication").glob("*.json")
    data = json.loads(state.read_text())
    if when in ("push", "closed"):
        # Change the originating issue only when the server accepts the ref.
        hook = root.parent / "remote.git/hooks/post-receive"
        write_peer(hook, f"""
import json, pathlib
state = pathlib.Path({str(state)!r})
data = json.loads(state.read_text())
if {when == 'closed'!r}:
    data["closed"] = True
else:
    data["labels"].append("ai:needs-human-decision")
state.write_text(json.dumps(data))
""")
    elif when == "create":
        state.write_text(json.dumps({**data, "hold_at": ["pr", "create"]}))
    else:
        state.write_text(json.dumps({**data, "fail_pr_label": True}))
        run_tick(root, env)
        data = json.loads(state.read_text())
        assert data["existing_pr"] and not data["pr_labels"]
        # Resume at either durable checkpoint with a hold after reconciliation.
        record = json.loads(receipt.read_text())
        if when == "prepared":
            # This checkpoint predates PR creation.
            record.pop("handoff_pr", None)
        receipt.write_text(json.dumps({**record, "status": when}))
        # One retry needs a notice edit. The other has only the label left.
        if when == "prepared":
            data["body"] = "Owner edit"
        state.write_text(json.dumps({**data, "fail_pr_label": False, "hold_at": ["pr", "view"]}))
    run_tick(root, env)
    data = json.loads(state.read_text())
    assert data.get("closed") or "ai:needs-human-decision" in data["labels"]
    assert bool(data.get("existing_pr")) == (when not in ("push", "closed"))
    assert not data["pr_labels"]
    if when == "prepared":
        assert data["body"] == "Owner edit"
    assert (work / "dispatch.json").is_file() and (work / "result.json").is_file()
    assert json.loads(receipt.read_text())["candidate"] == (root / "published-head").read_text()


@pytest.mark.parametrize("resume,initial,final", [
    (False, [], ["ai:changes-requested"]),
    (True, [], ["ai:reviewing"]),
    (True, ["ai:reviewing"], ["ai:ready-for-human"]),
    (True, ["ai:implemented"], []),
])
def test_cli_pr_workflow_changes_at_confirmation(offline_tick, resume, initial, final):
    root, state, cfg, env = offline_tick
    cfg.write_text(cfg.read_text().replace("verify_tools=[]", 'verify_tools=["custom-check *"]'))
    run_tick(root, env)
    work = root / ".claude/worktrees/issue-7"
    wait_for_engine_result(work)
    data = json.loads(state.read_text())
    if resume:
        state.write_text(json.dumps({**data, "fail_pr_label": True}))
        run_tick(root, env)
        data = json.loads(state.read_text())
        assert data["existing_pr"] and not data["pr_labels"]
    state.write_text(json.dumps({**data, "fail_pr_label": False, "adopt_first": resume,
                                 "pr_labels": initial, "confirm_labels": final}))
    run_tick(root, env)
    data = json.loads(state.read_text())
    assert "confirm_labels" not in data and data["pr_labels"] == final
    assert data["labels"] == ["ai:implementing"]
    assert (work / "dispatch.json").exists() and (work / "result.json").exists()
    # A stable retry may finish the handoff without resetting a progressed PR.
    run_tick(root, env)
    data = json.loads(state.read_text())
    assert data["pr_labels"] == (final or ["ai:implemented"])
    assert not data["labels"] and not (work / "result.json").exists()


@pytest.mark.parametrize("lost_response,terminal,replacement", [
    (False, "CLOSED", False), (False, "MERGED", True),
    (True, "CLOSED", False), (True, "CLOSED", True), (True, "OPEN", False),
    (True, "UNKNOWN", False),
])
def test_cli_recovery_cannot_replace_implementation_pr(offline_tick, lost_response, terminal, replacement):
    root, state, cfg, env = offline_tick
    cfg.write_text(cfg.read_text().replace("verify_tools=[]", 'verify_tools=["custom-check *"]'))
    run_tick(root, env)
    work = root / ".claude/worktrees/issue-7"
    wait_for_engine_result(work)
    [receipt] = (work.parent / ".tick-state/publication").glob("*.json")
    data = json.loads(state.read_text())
    if lost_response:
        data["lost_create_response"] = True
    else:
        data["confirm_labels"] = ["ai:changes-requested"]
    state.write_text(json.dumps(data))
    run_tick(root, env)
    data = json.loads(state.read_text())
    assert data["existing_pr"] and data["labels"] == ["ai:implementing"]
    assert (work / "result.json").exists()
    assert (receipt.parent / "pr-12.json").exists() == (not lost_response)
    assert json.loads(receipt.read_text())["handoff_pr"] == ("creating" if lost_response else 12)
    state.write_text(json.dumps({**data, "lost_create_response": False, "pr_state": terminal,
                                 "existing_pr": terminal != "UNKNOWN",
                                 "replacement": replacement, "pr_labels": [], "body": "Owner edit"}))
    run_tick(root, env)
    data = json.loads(state.read_text())
    calls = [json.loads(line) for line in Path(str(state) + ".calls").read_text().splitlines()]
    assert sum(args[:2] == ["pr", "create"] for args in calls) == 1
    assert not (receipt.parent / "pr-13.json").exists()
    if terminal == "OPEN":
        assert data["pr_labels"] == ["ai:implemented"] and not data["labels"]
        assert json.loads(receipt.read_text())["handoff_pr"] == 12
        assert not (work / "result.json").exists()
    else:
        assert not any(args[:2] == ["pr", "edit"] for args in calls)
        assert data["labels"] == ["ai:needs-human-decision"] and not data["pr_labels"]
        assert data["body"] == "Owner edit"
        assert list((work.parent / ".harvest-evidence").glob("issue-7-*/result.json"))
    assert json.loads(receipt.read_text())["candidate"] == (root / "published-head").read_text()


@pytest.mark.parametrize("resume,changed", [
    (False, "closed"), (False, "branch"),
    (True, "branch"), (True, "number"), (True, "receipt"),
])
def test_cli_checks_pr_identity_before_repairing_notices(offline_tick, resume, changed):
    root, state, _, env = offline_tick
    run_tick(root, env)
    wait_for_engine_result(root / ".claude/worktrees/issue-7")
    if resume:
        state.write_text(json.dumps({**json.loads(state.read_text()), "fail_pr_label": True}))
        run_tick(root, env)
    data = json.loads(state.read_text())
    assert bool(data.get("existing_pr")) == resume and not data["pr_labels"]
    if changed == "closed":
        data["pr_state"] = "CLOSED"
    elif changed == "branch":
        data["branch"] = "other"
    elif changed == "number":
        data["view_number"] = 13
    else:
        receipt = root / ".claude/worktrees/.tick-state/publication/implement-7.json"
        receipt.write_text(json.dumps({**json.loads(receipt.read_text()), "handoff_pr": True}))
    data["body" if resume else "owner_edit"] = "Owner edit"
    state.write_text(json.dumps({**data, "fail_pr_label": False}))
    run_tick(root, env)
    data = json.loads(state.read_text())
    assert data["body"] == "Owner edit"
    assert not data["pr_labels"] and data["labels"] == ["ai:needs-human-decision"]


@pytest.mark.parametrize("permission_mode", ["auto", "dontAsk"])
def test_cli_implementer_scope_proof_grants(offline_tick, permission_mode):
    """Real dispatch supplies scope checks without granting arbitrary Git writes."""
    import re
    from fnmatch import fnmatchcase

    root, state, cfg, env = offline_tick
    cfg.write_text(
        '[operator]\nlogin="operator"\n[defaults]\n'
        f'permission_mode="{permission_mode}"\n'
        'verify_tools=["sh ./check.sh"]\n[repos."example/project"]\n'
    )
    run_tick(root, env)
    wt = root / ".claude" / "worktrees" / "issue-7"
    wait_for_engine_result(wt)
    argv = json.loads((wt / "engine-argv.json").read_text())
    assert argv[argv.index("--permission-mode") + 1] == permission_mode
    grants = re.findall(r"Bash\(([^)]+)\)", argv[argv.index("--allowedTools") + 1])
    for command in ("git status --porcelain", "git rev-parse HEAD",
                    "git merge-base --is-ancestor BASE HEAD"):
        assert any(fnmatchcase(command, grant) for grant in grants), (command, grants)
    for command in ("git init", "git reset --hard", "git push origin HEAD --force"):
        assert not any(fnmatchcase(command, grant) for grant in grants), (command, grants)
    assert [grant for grant in grants if grant.startswith("git push")] == []
    assert not (wt / "skills").exists()


def test_cli_implementer_uses_installed_completion_guidance(offline_tick, tmp_path):
    """An installed tick binds its own guidance before launch in a bare target."""
    root, state, cfg, env = offline_tick
    install = copy_install(tmp_path)
    doc = install / "definition-of-done" / "SKILL.md"
    launch_receipt = tmp_path / "engine-launched"
    write_receipt_engine(env, launch_receipt)
    result = run_installed_tick(install, root, env, ["#7"])
    assert result.returncode == 0, result.stdout + result.stderr
    wt = root / ".claude" / "worktrees" / "issue-7"
    data = json.loads(state.read_text())
    wait_until(launch_receipt.exists)
    assert f"installed source `{doc}`" in launch_receipt.read_text()
    assert "invoke `pr-pipeline:definition-of-done`" in launch_receipt.read_text()
    assert not (wt / "skill-context.json").exists()
    assert not wt.with_name("issue-7-scrub").exists()
    assert data["labels"] == ["ai:implementing"]
    assert (wt / "dispatch.json").is_file()
    assert not (wt / "skills").exists()


@pytest.mark.parametrize("defect", ["missing", "empty"])
@pytest.mark.parametrize(
    ("target", "blocked_stages"),
    [(["#7"], ["implement"]), ([], ["review", "implement", "fix"])],
    ids=["targeted", "global"],
)
def test_cli_unreadable_installed_doc_blocks_dispatch_until_repaired(
    offline_tick, tmp_path, defect, target, blocked_stages,
):
    """One packaging defect holds DISPATCH, not the backlog.

    The install is checked once per tick before any worktree or label change,
    so repeated ticks leave every eligible item where it was. Repairing the
    install is the whole recovery: the next tick dispatches the same issue.
    """
    root, state, cfg, env = offline_tick
    install = copy_install(tmp_path)
    doc = install / "definition-of-done" / "SKILL.md"
    original = doc.read_text()
    launch_receipt = tmp_path / "engine-launched"
    write_receipt_engine(env, launch_receipt)
    if defect == "missing":
        doc.unlink()
    else:
        doc.write_text(" \n")

    for _ in range(2):
        result = run_installed_tick(install, root, env, target)
        assert result.returncode == 2, result.stdout + result.stderr
        assert result.stderr.count(str(doc)) == 1, result.stderr
        assert (
            "Status: PARTIAL (dispatch blocked: installed guidance unreadable)"
            in result.stderr
        ), result.stderr

    data = json.loads(state.read_text())
    assert data["labels"] == ["ai:available"]
    assert "comments" not in data
    assert not launch_receipt.exists()
    assert not (root / ".claude" / "worktrees" / "issue-7").exists()
    calls = [json.loads(line) for line in Path(str(state) + ".calls").read_text().splitlines()]
    assert not [call for call in calls if call[:2] in (
        ["issue", "edit"], ["issue", "comment"], ["pr", "edit"], ["pr", "comment"],
    )], calls
    reports = [entry for entry in tick_log_entries(root) if entry["action"] == "skill_unresolved"]
    assert len(reports) == 2, "the failed paths are reported once per tick"
    for report in reports:
        assert report["pr"] is None
        assert report["details"]["blocked_stages"] == blocked_stages
        assert report["details"]["skills"] == ["definition-of-done"]
        assert report["details"]["probe_paths"] == [str(doc)]

    doc.write_text(original)
    result = run_installed_tick(install, root, env, target)
    assert result.returncode == 0, result.stdout + result.stderr
    wait_until(launch_receipt.exists)
    assert json.loads(state.read_text())["labels"] == ["ai:implementing"]
    assert (root / ".claude" / "worktrees" / "issue-7" / "dispatch.json").is_file()


def test_cli_blocked_dispatch_still_harvests_finished_work(offline_tick, tmp_path):
    """HARVEST does not depend on the guidance that only DISPATCH needs."""
    root, state, cfg, env = offline_tick
    install = copy_install(tmp_path)
    doc = install / "definition-of-done" / "SKILL.md"
    first = run_installed_tick(install, root, env, ["#7"])
    assert first.returncode == 0, first.stdout + first.stderr
    wt = root / ".claude" / "worktrees" / "issue-7"
    wait_for_engine_result(wt)
    doc.unlink()

    result = run_installed_tick(install, root, env, ["#7"])

    assert result.returncode == 2, result.stdout + result.stderr
    data = json.loads(state.read_text())
    assert data.get("existing_pr") is True, "the finished engine was not harvested"
    assert "ai:implementing" not in data["labels"]
    assert not (wt / "dispatch.json").exists()
    actions = [entry["action"] for entry in tick_log_entries(root)]
    assert "harvest" in actions
    assert actions.index("skill_unresolved") > actions.index("harvest")


@pytest.mark.parametrize("failure", ["exit", "timeout"])
def test_broken_codex_stops_before_work(offline_tick, failure):
    root, state, _, env = offline_tick
    skills = Path(__file__).resolve().parents[2]
    bin_dir = Path(env["PATH"].split(os.pathsep)[0])
    codex = bin_dir / "codex"
    codex.write_text(
        '#!/usr/bin/env sh\necho "$@" >> calls\necho private-diagnostic >&2\n'
        + ("sleep 8\n" if failure == "timeout" else "") + "exit 17\n"
    )
    # A non-Node wrapper must not trigger an unrelated Node installation.
    write_peer(bin_dir / "node", 'open("unexpected-node", "w").close()\n')
    options = dict(cwd=root, env=env, capture_output=True, text=True, timeout=12)
    setup = subprocess.run(["bash", skills / "setup/setup.sh", "prereqs"], **options)
    preflight = subprocess.run(["bash", skills / "tick/preflight.sh"], **options)
    tick = subprocess.run(["bash", skills / "tick/tick.sh", "#7"], **options)

    assert tick.returncode == 3 and "tick-state: status=FAILED" in tick.stderr
    assert setup.returncode == preflight.returncode == 1
    problem = json.loads(setup.stdout)["codex_problem"]
    assert str(codex) in problem and "--version" in problem and "repair" in problem.lower()
    assert ("timed out" if failure == "timeout" else "17") in problem
    assert shutil.which("sh", path=env["PATH"]) in problem
    assert "private-diagnostic" not in problem and "Node:" not in problem
    assert problem in preflight.stdout and problem in tick.stderr
    assert any(e["action"] == "startup_probe_failed" and problem in e["reason"]
               for e in tick_log_entries(root))
    assert (root / "calls").read_text().splitlines() == ["--version"] * 3
    assert not (root / "unexpected-node").exists()
    assert not Path(str(state) + ".calls").exists()
    assert json.loads(state.read_text())["labels"] == ["ai:available"]
    assert not (root / ".claude/worktrees/issue-7").exists()


def test_ambiguous_path_stops_before_changing_directory(offline_tick):
    root, state, _, env = offline_tick
    cwd = root / "operator:bin"
    cwd.mkdir()
    env["PATH"] = f".:{env['PATH']}"
    skills = Path(__file__).resolve().parents[2]
    for script, args, expected in [
        ("setup/setup.sh", ["prereqs"], 1),
        ("tick/preflight.sh", [], 1),
        ("tick/tick.sh", ["#7"], 3),
    ]:
        run = subprocess.run(["bash", skills / script, *args], cwd=cwd, env=env,
                             capture_output=True, text=True, timeout=12)
        assert run.returncode == expected and "absolute PATH" in run.stdout + run.stderr
    assert not Path(str(state) + ".calls").exists()


def test_cli_malformed_verification_is_a_startup_error(offline_tick):
    root, state, cfg, env = offline_tick
    cfg.write_text('[operator]\nlogin="operator"\n[defaults]\nverify_tools=7\n')
    cli = Path(__file__).resolve().parent.parent / "tick.sh"
    result = subprocess.run(["bash", str(cli), "#7"], cwd=root, env=env,
                            capture_output=True, text=True, timeout=30)
    assert result.returncode == 3
    assert "verify_tools" in result.stderr
    assert not list((root / ".claude" / "worktrees").glob("issue-*/dispatch.json"))
    assert json.loads(state.read_text())["labels"] == ["ai:available"]


@pytest.mark.parametrize("existing", [False, True])
def test_cli_warning_survives_existing_pr_and_unclosed_html(offline_tick, existing):
    from conftest import REVISED_PR_BODY
    from pipeline import VERIFICATION_WARNING

    root, state, cfg, env = offline_tick
    run_tick(root, env)
    wt = root / ".claude" / "worktrees" / "issue-7"
    wait_for_engine_result(wt)
    assert (wt / "result.json").exists()
    body = REVISED_PR_BODY + "\n<!--"
    if existing:
        data = json.loads(state.read_text())
        data.update(fail_pr_label=True)
        state.write_text(json.dumps(data))
        run_tick(root, env)
        data = json.loads(state.read_text())
        assert data["existing_pr"]
        data.update(fail_pr_label=False, body=body, pr_labels=["ai:changes-requested"])
        state.write_text(json.dumps(data))
    else:
        (wt / ".pr-body.md").write_text("Title\n" + body)
    run_tick(root, env)
    data = json.loads(state.read_text())
    assert data["body"].startswith(VERIFICATION_WARNING + "\n\n")
    assert body.strip() in data["body"]
    assert data["labels"] == []
    assert data["pr_labels"] == (["ai:changes-requested"] if existing else ["ai:implemented"])
    assert not (wt / "dispatch.json").exists()


@pytest.mark.parametrize("failure", ["", "comment", "label", "hold"])
def test_cli_implementer_escalation_explains_denials_and_retries(offline_tick, failure):
    root, state, cfg, env = offline_tick
    cfg.write_text('[operator]\nlogin="operator"\n[defaults]\npermission_mode="dontAsk"\nverify_tools=["sh ./check.sh"]\n[repos."example/project"]\n')
    write_peer(Path(env["PATH"].split(os.pathsep)[0]) / "claude", '''
import json, pathlib, sys
pathlib.Path("engine-argv.json").write_text(json.dumps(sys.argv[1:]))
sys.stdin.read()
print(json.dumps({"type": "result", "is_error": False,
    "result": "Please grant Bash permission so I can run the tests.",
    "permission_denials": [
        {"tool_name": "Bash", "tool_input": {"command": "python3 -m pytest tests/"}},
        {"tool_name": "Bash", "tool_input": {"command": "python3 -m unittest tests | head"}}
    ]}))
''')
    run_tick(root, env)
    wt_root = root / ".claude" / "worktrees"
    wt = wt_root / "issue-7"
    wait_for_engine_result(wt)
    assert (wt / "result.json").stat().st_size
    marker = json.loads((wt / "dispatch.json").read_text())
    argv = json.loads((wt / "engine-argv.json").read_text())
    # Harvest must use the launch snapshot, not this later configuration.
    cfg.write_text('[operator]\nlogin="operator"\n[defaults]\npermission_mode="auto"\nverify_tools=["changed-check *"]\n[repos."example/project"]\n')
    if failure:
        data = json.loads(state.read_text())
        data["fail_" + ("label" if failure == "hold" else failure)] = True
        state.write_text(json.dumps(data))
    run_tick(root, env)
    data = json.loads(state.read_text())
    if failure:
        assert data["labels"] == ["ai:implementing"]
        assert (wt / "dispatch.json").exists()
        assert (wt / "result.json").exists()
        assert len(data.get("comments", [])) == (0 if failure == "comment" else 1)
        if failure in ("label", "hold"):
            body = data["comments"][0]
            published_path = Path(next(
                line for line in body.splitlines() if "/.harvest-evidence/" in line
            ))
            expected_result = (wt / "result.json").read_text()
            assert (published_path / "result.json").read_text() == expected_result
            if failure == "hold":
                data["labels"].append("ai:needs-human-decision")
                state.write_text(json.dumps(data))
            # Keep the label write failing. A late hold must also retain the
            # published evidence when releasing the in-flight label fails.
            run_tick(root, env)
            data = json.loads(state.read_text())
            assert data["comments"] == [body]
            expected_labels = ["ai:implementing"]
            if failure == "hold":
                expected_labels.append("ai:needs-human-decision")
            assert data["labels"] == expected_labels
            assert (wt / "dispatch.json").exists()
            assert (wt / "result.json").read_text() == expected_result
            assert (published_path / "result.json").read_text() == expected_result
            assert list((wt_root / ".harvest-evidence").iterdir()) == [published_path]
        data["fail_" + ("label" if failure == "hold" else failure)] = False
        state.write_text(json.dumps(data))
        run_tick(root, env)
        data = json.loads(state.read_text())
    assert len(data.get("comments", [])) == 1, data
    body = data["comments"][0]
    assert "ended without a completion sentinel" in body
    assert "Please grant Bash permission" in body
    assert "python3 -m pytest tests/" in body
    assert "python3 -m unittest tests | head" in body
    assert "dontAsk" in body and "sh ./check.sh" in body
    assert "changed-check" not in body
    assert marker["permission_mode"] == argv[argv.index("--permission-mode") + 1] == "dontAsk"
    assert marker["verify_tools"] == ["sh ./check.sh"]
    assert "Bash(sh ./check.sh)" in argv[argv.index("--allowedTools") + 1]
    archives = list((wt_root / ".harvest-evidence").iterdir())
    assert len(archives) == 1
    assert str(archives[0]) in body
    assert (archives[0] / "result.json").exists()
    assert (archives[0] / "scratch" / "engine-argv.json").exists()
    assert data["labels"] == ["ai:needs-human-decision"]
    assert not wt.exists()
    run_tick(root, env)
    assert json.loads(state.read_text())["comments"] == [body]


@pytest.mark.parametrize("recovery", ["repost", "cap", "cap_hold"])
def test_cli_published_evidence_survives_unreceipted_post(offline_tick, recovery):
    from pipeline import MAX_DISPATCH_ATTEMPTS

    root, state, cfg, env = offline_tick
    write_peer(Path(env["PATH"].split(os.pathsep)[0]) / "claude", '''
import json, sys
sys.stdin.read()
print(json.dumps({"type": "result", "is_error": False,
                  "result": "Please grant Bash permission."}))
''')
    run_tick(root, env)
    wt_root = root / ".claude" / "worktrees"
    wt = wt_root / "issue-7"
    wait_for_engine_result(wt)
    expected_result = (wt / "result.json").read_text()
    assert expected_result
    data = json.loads(state.read_text())
    data["crash_after_comment"] = True
    state.write_text(json.dumps(data))
    cli = Path(__file__).resolve().parent.parent / "tick.sh"
    crashed = subprocess.run(["bash", str(cli), "#7"], cwd=root, env=env,
                             capture_output=True, text=True, timeout=30)
    assert crashed.returncode == -signal.SIGKILL
    data = json.loads(state.read_text())
    assert len(data["comments"]) == 1
    body = data["comments"][0]
    published = Path(next(line for line in body.splitlines() if "/.harvest-evidence/" in line))
    assert (published / "result.json").read_text() == expected_result
    assert not list((wt_root / ".receipts").glob("*fix-comment*.json"))
    data.update(crash_after_comment=False, fail_comment=True)
    state.write_text(json.dumps(data))

    def assert_pending_evidence():
        assert (published / "result.json").read_text() == expected_result
        assert list(published.parent.iterdir()) == [published]
        assert (wt / "result.json").read_text() == expected_result
        assert (wt / "dispatch.json").is_file()
        assert (wt_root / ".terminal" / "issue-7.json").is_file()

    run_tick(root, env)
    assert_pending_evidence()
    data = json.loads(state.read_text())
    assert data["comments"] == [body]
    assert data["labels"] == ["ai:implementing"]
    counter = wt_root / "issue-7-attempts"
    assert int(counter.read_text()) > 0
    if recovery != "repost":
        # Reach the cap through real failed ticks, then fail its terminal write.
        for _ in range(MAX_DISPATCH_ATTEMPTS):
            if int(counter.read_text()) >= MAX_DISPATCH_ATTEMPTS:
                break
            run_tick(root, env)
            assert_pending_evidence()
        assert int(counter.read_text()) == MAX_DISPATCH_ATTEMPTS
        data["fail_label"] = True
        state.write_text(json.dumps(data))
        run_tick(root, env)
        assert_pending_evidence()
        intent = json.loads((wt_root / ".terminal" / "issue-7.json").read_text())
        assert intent["kind"] == "cap"
        assert int(counter.read_text()) == MAX_DISPATCH_ATTEMPTS
        data = json.loads(state.read_text())
        assert data["comments"] == [body]
        assert data["labels"] == ["ai:implementing"]
        if recovery == "cap_hold":
            data["labels"].append("ai:needs-human-decision")
            state.write_text(json.dumps(data))
        run_tick(root, env)
        assert_pending_evidence()
        assert int(counter.read_text()) == MAX_DISPATCH_ATTEMPTS
        retried = json.loads(state.read_text())
        assert retried["comments"] == [body]
        assert retried["labels"] == data["labels"]
    # Ordinary recovery may duplicate the unreceipted post. At the cap, a
    # failed explanation must still allow the terminal label/hold release.
    data = json.loads(state.read_text())
    data.update(fail_comment=recovery == "cap_hold", fail_label=False)
    state.write_text(json.dumps(data))
    run_tick(root, env)
    data = json.loads(state.read_text())
    assert data["comments"][0] == body
    if recovery == "repost":
        assert data["comments"] == [body, body]
    elif recovery == "cap":
        assert len(data["comments"]) == 2
        assert "supersedes" in data["comments"][1]
    else:
        assert data["comments"] == [body]
    assert data["labels"] == ["ai:needs-human-decision"]
    assert (published / "result.json").read_text() == expected_result
    assert (published / "scratch" / "result.json").read_text() == expected_result
    assert list(published.parent.iterdir()) == [published]
    assert not wt.exists()
    assert not counter.exists()
    assert not (wt_root / ".terminal" / "issue-7.json").exists()
    assert not list((wt_root / ".receipts").glob("*.json"))
    run_tick(root, env)
    assert json.loads(state.read_text())["comments"] == data["comments"]


@pytest.mark.parametrize("crash", ["after_mkdir", "torn_copy"])
def test_cli_interrupted_archive_is_completed_before_publication(
    offline_tick, tmp_path, crash,
):
    root, state, cfg, env = offline_tick
    write_peer(Path(env["PATH"].split(os.pathsep)[0]) / "claude", '''
import json, sys
sys.stdin.read()
print(json.dumps({"type": "result", "is_error": False,
                  "result": "Please grant Bash permission."}))
''')
    run_tick(root, env)
    wt_root = root / ".claude" / "worktrees"
    wt = wt_root / "issue-7"
    wait_for_engine_result(wt)
    expected_result = (wt / "result.json").read_text()
    expected_marker = (wt / "dispatch.json").read_text()
    assert expected_result
    # Kill the real tick inside archive preparation, after the intent is saved.
    crash_python = tmp_path / "crash-python"
    write_peer(crash_python, CRASH_DURING_ARCHIVE)
    cli = Path(__file__).resolve().parent.parent / "tick.sh"
    crashed = subprocess.run(
        ["bash", str(cli), "#7"], cwd=root,
        env={**env, "PR_PIPELINE_PYTHON": str(crash_python), "CRASH_ARCHIVE": crash},
        capture_output=True, text=True, timeout=30,
    )
    assert crashed.returncode == -signal.SIGKILL, crashed.stdout + crashed.stderr
    [archive] = (wt_root / ".harvest-evidence").iterdir()
    if crash == "after_mkdir":
        assert list(archive.iterdir()) == []
    else:
        # The torn copy never completed, so the archive is not marked prepared.
        assert not (archive / ".prepared").exists()
    assert (wt_root / ".terminal" / "issue-7.json").is_file()
    data = json.loads(state.read_text())
    assert not data.get("comments")
    data["fail_label"] = True
    state.write_text(json.dumps(data))

    run_tick(root, env)
    data = json.loads(state.read_text())
    assert len(data["comments"]) == 1
    body = data["comments"][0]
    published = Path(next(line for line in body.splitlines() if "/.harvest-evidence/" in line))
    assert published == archive
    assert (published / "result.json").read_text() == expected_result
    assert (published / "dispatch.json").read_text() == expected_marker
    assert data["labels"] == ["ai:implementing"]
    assert (wt / "result.json").read_text() == expected_result

    data["fail_label"] = False
    state.write_text(json.dumps(data))
    run_tick(root, env)
    data = json.loads(state.read_text())
    assert data["comments"] == [body]
    assert data["labels"] == ["ai:needs-human-decision"]
    assert (published / "result.json").read_text() == expected_result
    assert (published / "scratch" / "result.json").read_text() == expected_result
    assert list(published.parent.iterdir()) == [published]
    assert not wt.exists()


@pytest.mark.parametrize("failure", ["torn_copy", "copy_enospc"])
def test_cli_archive_repair_keeps_published_contents(offline_tick, tmp_path, failure):
    root, state, cfg, env = offline_tick
    write_peer(Path(env["PATH"].split(os.pathsep)[0]) / "claude", '''
import json, sys
sys.stdin.read()
print(json.dumps({"type": "result", "is_error": False,
                  "result": "Please grant Bash permission."}))
''')
    run_tick(root, env)
    wt_root = root / ".claude" / "worktrees"
    wt = wt_root / "issue-7"
    wait_for_engine_result(wt)
    expected_result = (wt / "result.json").read_text()
    assert expected_result
    data = json.loads(state.read_text())
    data["fail_label"] = True
    state.write_text(json.dumps(data))
    run_tick(root, env)
    data = json.loads(state.read_text())
    [body] = data["comments"]
    published = Path(next(line for line in body.splitlines() if "/.harvest-evidence/" in line))
    assert (published / "result.json").read_text() == expected_result
    # Main's held-result path and earlier heads leave complete, published
    # archives without the marker; recovery must repair them non-destructively.
    (published / ".prepared").unlink()

    crash_python = tmp_path / "crash-python"
    write_peer(crash_python, CRASH_DURING_ARCHIVE)
    cli = Path(__file__).resolve().parent.parent / "tick.sh"
    repaired = subprocess.run(
        ["bash", str(cli), "#7"], cwd=root,
        env={**env, "PR_PIPELINE_PYTHON": str(crash_python), "CRASH_ARCHIVE": failure},
        capture_output=True, text=True, timeout=30,
    )
    expected_code = -signal.SIGKILL if failure == "torn_copy" else 0
    assert repaired.returncode == expected_code, repaired.stdout + repaired.stderr
    assert (published / "result.json").read_text() == expected_result
    assert not (published / ".prepared").exists()
    data = json.loads(state.read_text())
    assert data["comments"] == [body]
    assert data["labels"] == ["ai:implementing"]
    assert (wt / "result.json").read_text() == expected_result

    data["fail_label"] = False
    state.write_text(json.dumps(data))
    run_tick(root, env)
    data = json.loads(state.read_text())
    assert data["comments"] == [body]
    assert data["labels"] == ["ai:needs-human-decision"]
    assert (published / "result.json").read_text() == expected_result
    assert (published / "scratch" / "result.json").read_text() == expected_result
    assert list(published.parent.iterdir()) == [published]
    assert not wt.exists()


# --- Helpers ---


CRASH_DURING_ARCHIVE = '''
import errno, os, runpy, shutil, signal, sys
if sys.argv[1:2] == ["-c"]:
    os.execv(sys.executable, [sys.executable, *sys.argv[1:]])
mode = os.environ.get("CRASH_ARCHIVE")

def crash():
    os.kill(os.getpid(), signal.SIGKILL)

if mode == "after_mkdir":
    real_mkdir = os.mkdir

    def mkdir(path, *args, **kwargs):
        real_mkdir(path, *args, **kwargs)
        if "/.harvest-evidence/issue-7-" in os.fspath(path):
            crash()

    os.mkdir = mkdir
elif mode in ("torn_copy", "copy_enospc"):
    real_copy = shutil.copyfileobj

    # Match the destination by name so a temporary sibling is torn as well.
    def copy_evidence(src, dst, *args, **kwargs):
        path = getattr(dst, "name", "")
        if isinstance(path, str) and "/.harvest-evidence/" in path and "result.json" in os.path.basename(path):
            data = src.read()
            dst.write(data[: len(data) // 2])
            dst.flush()
            if mode == "torn_copy":
                crash()
            raise OSError(errno.ENOSPC, "No space left on device")
        return real_copy(src, dst, *args, **kwargs)

    shutil.copyfileobj = copy_evidence
script = sys.argv[1]
sys.argv = sys.argv[1:]
sys.path[0] = os.path.dirname(os.path.abspath(script))
runpy.run_path(script, run_name="__main__")
'''


def copy_install(tmp_path):
    """Copy the pipeline the way a plugin cache holds it; return its skills root."""
    install = tmp_path / "plugin-cache" / "pr-pipeline" / "skills"
    source = Path(__file__).resolve().parents[2]
    shutil.copytree(source, install, ignore=shutil.ignore_patterns("__pycache__"))
    shutil.copytree(source.parent / ".claude-plugin", install.parent / ".claude-plugin")
    return install


def write_receipt_engine(env, receipt):
    write_peer(Path(env["PATH"].split(os.pathsep)[0]) / "claude", f'''
import json, pathlib, sys
pathlib.Path({str(receipt)!r}).write_text(sys.stdin.read())
print(json.dumps({{"type": "result", "is_error": False,
                  "result": "NEEDS_HUMAN_DECISION"}}))
''')


def run_installed_tick(install, root, env, args):
    return subprocess.run(
        ["bash", str(install / "tick" / "tick.sh"), *args],
        cwd=root, env=env, capture_output=True, text=True, timeout=30,
    )


def tick_log_entries(root):
    return [
        json.loads(line)
        for log in sorted((root / ".claude" / "worktrees" / ".tick-log").glob("*.jsonl"))
        for line in log.read_text().splitlines()
    ]


def wait_until(predicate):
    for _ in range(1500):
        if predicate():
            return
        time.sleep(0.02)
    raise AssertionError("condition not reached")


def run_tick(root, env):
    cli = Path(__file__).resolve().parent.parent / "tick.sh"
    result = subprocess.run(["bash", str(cli), "#7"], cwd=root, env=env,
                            capture_output=True, text=True, timeout=30)
    assert result.returncode == 0, result.stdout + result.stderr
