"""Run ladder stages L2 and L3 offline: complete scripts, real setup and tick.

Only GitHub is a double: a stateful `gh` and a local bare repository behind the
target's GitHub URL. The canned engines, the controller, its worktrees, its
commit checks and its pushes are real. A prompt or protocol change that the
canned engines no longer satisfy fails here instead of on a release run.

L3 needs real engines, so its runs here prove the script, the observer and the
evidence checks against real controller launches. They prove nothing about an
engine's permissions.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
import shutil
import subprocess
import sys

import pytest

from conftest import PICKUP_SHIM


ROOT = Path(__file__).resolve().parents[3]
TARGET = "test-owner/ladder-target"
NEIGHBOUR = "test-owner/ladder-neighbour"


@pytest.fixture
def github(tmp_path):
    """A GitHub double that keeps issues, PRs, labels, comments and refs."""
    bins = tmp_path / "bin"
    bins.mkdir()
    git = shutil.which("git")
    assert git
    remote = tmp_path / "remote.git"
    env = {
        "PATH": f"{bins}:{os.environ['PATH']}", "HOME": str(tmp_path / "home"),
        "LADDER_WORK": str(tmp_path / "work"),
        "GH_STATE": str(tmp_path / "github.json"), "GH_REMOTE": str(remote), "REAL_GIT": git,
    }
    Path(env["HOME"]).mkdir()
    (Path(env["HOME"]) / ".gitconfig").write_text(
        "[user]\n\tname = Ladder test\n\temail = test@example.invalid\n",
    )
    subprocess.run([git, "init", "-q", "--bare", "-b", "trunk", str(remote)], check=True)
    executable(bins / "gh", f"#!{sys.executable} -S\n" + PICKUP_SHIM + GH_DOUBLE)
    # Network commands reach the bare repository. Everything else, including
    # the controller's own check of the remote's GitHub URL, is unchanged.
    executable(bins / "git", f'''#!/bin/sh
for arg in "$@"; do
  case "$arg" in
    fetch | push | ls-remote)
      export GIT_CONFIG_COUNT=1 GIT_CONFIG_KEY_0="url.file://{remote}.insteadOf"
      export GIT_CONFIG_VALUE_0="https://github.com/{TARGET}.git"
      break ;;
  esac
done
exec {git} "$@"
''')
    # The stage waits for canned engines that exit at once.
    executable(bins / "sleep", f"#!/bin/sh\nexec {shutil.which('sleep')} 1\n")
    executable(bins / "osascript", "#!/bin/sh\n")
    return env


@pytest.mark.parametrize("writer", ["claude", "codex"])
def test_stubbed_stage_completes_the_cycle_through_the_real_controller(github, writer):
    result = subprocess.run(
        ["bash", str(ROOT / "validation/l2-stubbed-tick.sh"), writer, TARGET, str(ROOT)],
        env=github, text=True, capture_output=True, timeout=300,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert f"RESULT  L2 ({writer}) passed" in result.stdout
    assert "FAIL " not in result.stdout
    checkout = Path(github["LADDER_WORK"], "l2-test-owner-ladder-target/checkout")
    reject_corrupt_audits(checkout, next(checkout.parent.glob("run-*/opened.jsonl")))


def test_real_stage_accepts_a_claude_cycle_and_rejects_corrupt_evidence(github, tmp_path):
    result = real_stage(github, tmp_path, "b")
    assert result.returncode == 0, result.stdout + result.stderr
    assert f"RESULT  L3 ({TARGET}) passed" in result.stdout

    observed, checkout = recorded_run(github)
    skill_load = ["skill-load", observed, checkout, "1", "2"]
    launch = ["launch", observed, checkout, ROOT, "1", "2", "dontAsk", "sh ./check.sh", ""]
    fix, implement = stem(observed, "claude", "fix"), stem(observed, "claude", "implement")
    accept(skill_load)
    accept(launch)

    # Each case breaks one recorded fact. The recorded file is restored after.
    stream = Path(f"{fix}.jsonl")
    for old, new in [
        ('"pr-pipeline:review-response-hygiene"', '"review-response-hygiene"'),
        ('"content": "Launching skill"', '"content": ""'),
        ('"content": "Launching skill", "is_error": false', '"content": "Denied", "is_error": true'),
        ('"tool_use_id": "skill-1"', '"tool_use_id": "another-call"'),
        ('"subtype": "success"', '"subtype": "error_during_execution"'),
    ]:
        reject(skill_load, stream, old, new)
    reject(skill_load, Path(f"{fix}.exit"), "0", "1")
    marker = Path(f"{fix}.launch.json")
    identity = json.loads(marker.read_text())["dispatch"]["dispatch_id"]
    reject(skill_load, marker, f'"dispatch_id": "{identity}"', '"dispatch_id": "another-dispatch"')
    reject(skill_load, marker, "worktrees/pr-2", "worktrees/pr-9")
    reject(skill_load, marker, '"pr_number": 2', '"pr_number": 9')
    reject(skill_load, marker, '"stage": "fix"', '"stage": "review"')

    marker = Path(f"{implement}.launch.json")
    for old, new in [
        ("Bash(sh ./check.sh)", "Bash(sh ./check.sh) Bash(python3 -m unittest *)"),
        ("Bash(sh ./check.sh)", "Bash(sh ./check.sh) Bash(git push origin HEAD)"),
        (" Bash(sh ./check.sh)", ""),
        ("Skill(pr-pipeline:definition-of-done)", "Skill(pr-pipeline:tick)"),
        ('"--permission-mode", "dontAsk"', '"--permission-mode", "auto"'),
        ('"--permission-mode"', '"--dangerously-skip-permissions", "--permission-mode"'),
        ('"--verbose"', '"--verbose", "--dangerously-skip-permissions"'),
        ('"--verbose"', '"--verbose", "--settings", "{}"'),
        ('"--verbose"', '"--verbose", "--allowedTools", "Bash(*)"'),
        (f'"--plugin-dir", "{ROOT}"', f'"--plugin-dir", "{checkout}"'),
        (f'"--plugin-dir", "{ROOT}"', f'"--plugin-dir", "{ROOT}", "--json-schema", "{{}}"'),
    ]:
        reject(launch, marker, old, new)
    # The saved `engine_settings` must reach the engine exactly.
    assert evidence([*launch[:-1], '{"sandbox":{"enabled":false}}']).returncode == 1
    marker.unlink()
    assert "no claude implement launch" in evidence(launch).stderr


def test_real_stage_accepts_a_codex_cycle_and_rejects_corrupt_evidence(github, tmp_path):
    config = Path(github["LADDER_WORK"], "l3-operator/config.toml")
    config.parent.mkdir(parents=True)
    config.write_text(
        f'[operator]\nlogin = "test-owner"\n\n[repos."{NEIGHBOUR}"]\n'
        'permission_mode = "dontAsk"\nverify_tools = ["sh ./check.sh"]\n',
    )
    result = real_stage(github, tmp_path, "c")
    assert result.returncode == 0, result.stdout + result.stderr
    assert f"RESULT  L3 ({TARGET}) passed" in result.stdout

    observed, checkout = recorded_run(github)
    check = ["codex", observed, checkout, ROOT, config, TARGET, "1", "2", "agent/issue-1", "python3 checks.py"]
    accept(check)
    for stage in ("implement", "fix"):
        base = stem(observed, "codex", stage)
        launch = Path(f"{base}.launch.json")
        for old, new in [
            ('"--approve-for-me"', '"--sandbox", "danger-full-access"'),
            ('"--approve-for-me"', '"--approve-for-me", "--add-dir", "/"'),
            ('"--approve-for-me"', '"--approve-for-me", "-c", "sandbox_mode=\\"danger-full-access\\""'),
            ("workspace-write with --approve-for-me", "danger-full-access"),
            (f'"repo": "{TARGET}"', f'"repo": "{NEIGHBOUR}"'),
            ('"branch": "agent/issue-1"', '"branch": "agent/issue-9"'),
            ('"remote": "origin"', '"remote": "upstream"'),
            (f"{ROOT}/skills/definition-of-done", f"{checkout}/skills/definition-of-done"),
        ]:
            reject(check, launch, old, new)
        prompt = Path(f"{base}.prompt")
        reject(check, prompt, "agent/issue-1", "agent/issue-9")
        reject(check, prompt, "Operator verification commands are configured.",
               f"Operator verification commands are configured. Push to {NEIGHBOUR}.")
        stream = Path(f"{base}.jsonl")
        reject(check, stream, '"command": "python3 checks.py"', '"command": "python3 -m unittest"')
        reject(check, stream, '"turn.completed"', '"turn.failed"')
        reject(check, Path(f"{base}.exit"), "0", "1")
    reject(check, Path(f"{stem(observed, 'codex', 'implement')}.prompt"),
           "Operator verification commands are configured.",
           "Operator verification commands are configured. Run sh ./check.sh.")
    stream = Path(f"{stem(observed, 'codex', 'fix')}.jsonl")
    reject(check, stream, "cat .agents/skills/pr-pipeline-review-response-hygiene", "cat skills")
    # A successful command that printed something else did not read the skill.
    events = [json.loads(line) for line in stream.read_text().splitlines()]
    text = next(event["item"]["aggregated_output"] for event in events
                if event.get("item", {}).get("command", "").startswith("cat "))
    reject(check, stream, json.dumps(text), '"done"')
    # With no second target there is nothing that could leak.
    config.write_text(config.read_text().replace(NEIGHBOUR, TARGET.upper()).replace(f'[repos."{TARGET}"]', "[x]"))
    assert "target isolation cannot be tested" in evidence(check).stderr


def test_real_stage_fails_when_the_fixer_never_loads_the_skill(github, tmp_path):
    result = real_stage(github, tmp_path, "a", loads_skill=False)
    assert result.returncode == 1, result.stdout + result.stderr
    failures = [line for line in result.stdout.splitlines() if line.startswith("FAIL ")]
    assert len(failures) == 1 and "loaded the hygiene skill" in failures[0], result.stdout + result.stderr


# --- Helpers ---


def real_stage(env, tmp_path, fixture, loads_skill=True):
    """Run L3 with canned engines that also leave a real session's evidence."""
    canned = tmp_path / "canned"
    state = tmp_path / "canned-state"
    canned.mkdir()
    state.mkdir()
    shutil.copy(ROOT / "validation/stubs/writer.py", canned)
    for name in ("claude", "codex"):
        stub = (ROOT / f"validation/stubs/{name}.py").read_text().replace("@STATE_DIR@", str(state))
        (canned / f"{name}.py").write_text(stub)
        executable(tmp_path / "bin" / name, f"#!{sys.executable}\n" + ENGINE.format(
            stub=canned / f"{name}.py", name=name, loads_skill=loads_skill))
    # The loop waits minutes between ticks when no engine is running. Ask for the
    # next tick on every poll instead, through the request that enqueue uses.
    nudge = Path(env["LADDER_WORK"], "l3-test-owner-ladder-target/checkout/.claude/worktrees/.tick-state")
    executable(tmp_path / "bin/sleep", f"""#!/bin/sh
[ -d "{nudge}" ] && touch "{nudge}/wake-request"
exec {shutil.which('sleep')} 1
""")
    return subprocess.run(
        ["bash", str(ROOT / "validation/l3-real-engines.sh"), fixture, TARGET, str(ROOT)],
        env=env, text=True, capture_output=True, timeout=180,
    )


def recorded_run(env):
    base = Path(env["LADDER_WORK"], "l3-test-owner-ladder-target")
    return next(base.glob("run-*")) / "observed", base / "checkout"


def stem(observed, engine, stage):
    found = [path for path in observed.glob(f"{engine}-*.launch.json")
             if (json.loads(path.read_text())["dispatch"] or {}).get("stage") == stage]
    assert len(found) == 1, found
    return str(found[0]).removesuffix(".launch.json")


def evidence(args):
    return subprocess.run(
        [sys.executable, str(ROOT / "validation/evidence.py"), *map(str, args)],
        text=True, capture_output=True, timeout=30,
    )


def accept(args):
    result = evidence(args)
    assert result.returncode == 0, result.stdout + result.stderr


def reject(args, path, old, new):
    """Change one recorded fact, require a failure, and restore the record."""
    original = path.read_text()
    assert old in original, f"{path.name} does not record {old}"
    path.write_text(original.replace(old, new))
    try:
        result = evidence(args)
        assert result.returncode == 1, f"accepted {path.name} with {old!r} -> {new!r}: {result.stdout}"
        assert result.stderr.startswith("invalid "), result.stderr
    finally:
        path.write_text(original)


def reject_corrupt_audits(checkout, log):
    check = ["audit", log, checkout, ROOT]
    accept(check)
    original = log.read_text()
    source = {"cwd": str(checkout), "path": str(checkout / "AGENTS.md")}
    unrelated = {"cwd": str(checkout), "path": str(ROOT / "unrelated.py")}
    for text in ("", original + "truncated-json\n", original + json.dumps(source) + "\n",
                 json.dumps(unrelated) + "\n"):
        log.write_text(text)
        assert evidence(check).returncode == 1, text[-200:]
    log.unlink()
    assert evidence(check).returncode == 1


# The canned engine does the work. This adds what a real session's stream also
# holds: the skill load, a denied call whose `message` is text, and the
# commands that a Codex writer ran.
ENGINE = r'''
import json, os, subprocess, sys
done = subprocess.run([sys.executable, "{stub}", *sys.argv[1:]], stdout=subprocess.PIPE, text=True)
if "--version" in sys.argv:
    print(done.stdout, end="")
    sys.exit(done.returncode)
stage = json.load(open("dispatch.json"))["stage"] if os.path.exists("dispatch.json") else ""
events = []
def tool(name, inputs, output):
    events.append({{"type": "assistant", "message": {{"content": [
        {{"type": "tool_use", "id": "skill-1", "name": name, "input": inputs}}]}}}})
    events.append({{"type": "user", "message": {{"content": [
        {{"type": "tool_result", "tool_use_id": "skill-1", "content": output, "is_error": False}}]}}}})
def command(text):
    ran = subprocess.run(text, shell=True, capture_output=True, text=True)
    events.append({{"type": "item.completed", "item": {{"type": "command_execution", "command": text,
        "aggregated_output": ran.stdout + ran.stderr, "exit_code": ran.returncode, "status": "completed"}}}})
if "{name}" == "claude" and stage:
    events.append({{"type": "system", "subtype": "permission_denied", "message": "Permission denied"}})
    if stage == "fix" and {loads_skill}:
        tool("Skill", {{"skill": "pr-pipeline:review-response-hygiene"}}, "Launching skill")
if "{name}" == "codex" and stage in ("implement", "fix"):
    command("python3 checks.py")
    if stage == "fix":
        skill = "review-response-hygiene"
        command("cat .agents/skills/pr-pipeline-" + skill + "/" + skill + "/SKILL.md")
lines = done.stdout.splitlines()
at = next((i for i, line in enumerate(lines)
           if json.loads(line).get("type") in ("result", "turn.completed")), len(lines))
print("\n".join(lines[:at] + [json.dumps(event) for event in events] + lines[at:]))
sys.exit(done.returncode)
'''



def executable(path, text):
    path.write_text(text)
    path.chmod(0o755)


GH_DOUBLE = r'''
import fcntl, json, os, subprocess, sys
a = sys.argv[1:]
path = os.environ["GH_STATE"]
lock = open(path + ".lock", "w")
fcntl.flock(lock, fcntl.LOCK_EX)
OWNER, NAME = "test-owner", "ladder-target"
REPO = OWNER + "/" + NAME
state = json.load(open(path)) if os.path.exists(path) else {
    "exists": False, "default": "trunk", "labels": [], "items": {}, "comments": [], "next": 1}

def save():
    json.dump(state, open(path, "w"))

def flag(name, default=None):
    return a[a.index(name) + 1] if name in a else default

def flags(name):
    return [part for i, arg in enumerate(a) if arg == name for part in a[i + 1].split(",")]

def out(value):
    query = flag("--jq") or flag("-q")
    text = json.dumps(value)
    if query:
        text = subprocess.run(["jq", "-r", query], input=text, text=True,
                              capture_output=True, check=True).stdout
        sys.stdout.write(text)
    else:
        print(text)
    sys.exit(0)

def git(*args):
    return subprocess.run([os.environ["REAL_GIT"], "--git-dir", os.environ["GH_REMOTE"], *args],
                          text=True, capture_output=True, check=True).stdout.strip()

def body():
    if "--body-file" in a:
        name = flag("--body-file")
        return sys.stdin.read() if name == "-" else open(name).read()
    return flag("--body", "")

def relabel(item, add, remove=()):
    for name in add:
        if name not in item["labels"]:
            item["labels"].append(name)
            item["events"].append(name)
    item["labels"] = [name for name in item["labels"] if name not in remove]

def comment_node(entry):
    return {"id": "C%d" % entry["id"], "url": entry["url"], "body": entry["body"],
            "author": {"login": OWNER}, "createdAt": "2026-01-01T00:00:00Z",
            "updatedAt": "2026-01-01T00:00:00Z", "lastEditedAt": None, "editor": None,
            "includesCreatedEdit": False}

def comments(number):
    return [comment_node(entry) for entry in state["comments"] if entry["item"] == number]

def view(item):
    number = item["number"]
    result = {"number": number, "title": item["title"], "body": item["body"], "state": item["state"],
              "author": {"login": OWNER}, "labels": [{"name": n} for n in item["labels"]],
              "url": "https://github.com/%s/%s/%d" % (REPO, "pull" if item["pr"] else "issues", number),
              "comments": comments(number), "closedByPullRequestsReferences": [],
              "createdAt": "2026-01-01T00:00:00Z", "updatedAt": "2026-01-01T00:00:00Z"}
    if item["pr"]:
        head = git("rev-parse", "refs/heads/" + item["head"])
        result.update(
            headRefName=item["head"], baseRefName=item["base"], headRefOid=head,
            isCrossRepository=False, headRepositoryOwner={"login": OWNER},
            headRepository={"name": NAME, "nameWithOwner": REPO}, isDraft=False,
            statusCheckRollup=[], mergeable="MERGEABLE", reviews=[],
            closingIssuesReferences=[{"number": item["closes"],
                "repository": {"name": NAME, "owner": {"login": OWNER}, "nameWithOwner": REPO}}])
    else:
        result["closedByPullRequestsReferences"] = [
            {"number": pr["number"], "id": "ITEM%d" % pr["number"],
             "url": "https://github.com/%s/pull/%d" % (REPO, pr["number"]),
             "repository": {"name": NAME, "owner": {"login": OWNER}, "nameWithOwner": REPO}}
            for pr in state["items"].values() if pr["pr"] and pr["closes"] == number]
    return result

def items(kind):
    wanted = [i for i in state["items"].values() if i["pr"] == (kind == "pr")]
    if flag("--state", "open") != "all":
        wanted = [i for i in wanted if i["state"] == "OPEN"]
    for name in flags("--label"):
        wanted = [i for i in wanted if name in i["labels"]]
    if "--head" in a:
        wanted = [i for i in wanted if i["head"] == flag("--head")]
    return [view(i) for i in wanted]

def create(kind, **fields):
    number = state["next"]
    state["next"] += 1
    item = {"number": number, "title": flag("--title"), "body": body(), "state": "OPEN",
            "labels": [], "events": [], "pr": kind == "pr", **fields}
    relabel(item, flags("--label"))
    state["items"][str(number)] = item
    save()
    print("https://github.com/%s/%s/%d" % (REPO, "pull" if kind == "pr" else "issues", number))
    sys.exit(0)

def page(nodes):
    return {"totalCount": len(nodes), "nodes": nodes,
            "pageInfo": {"hasNextPage": False, "endCursor": "end" if nodes else None}}

if a == ["--version"]:
    print("gh version 2.75.0")
    sys.exit(0)
if a[:2] == ["auth", "status"]:
    sys.exit(0)
if a[:2] == ["repo", "view"]:
    if not state["exists"]:
        sys.exit(1)
    out({"defaultBranchRef": {"name": state["default"]}, "nameWithOwner": REPO})
if a[:2] == ["repo", "create"]:
    state["exists"] = True
    save()
    sys.exit(0)
if a[:2] == ["repo", "edit"]:
    state["default"] = flag("--default-branch")
    git("symbolic-ref", "HEAD", "refs/heads/" + state["default"])
    save()
    sys.exit(0)
if a[:2] == ["repo", "clone"]:
    real = os.environ["REAL_GIT"]
    subprocess.run([real, "clone", "-q", os.environ["GH_REMOTE"], a[3]], check=True)
    subprocess.run([real, "-C", a[3], "remote", "set-url", "origin",
                    "https://github.com/%s.git" % REPO], check=True)
    sys.exit(0)
if a[:2] == ["label", "create"]:
    state["labels"].append(a[2])
    save()
    sys.exit(0)
if a[:2] == ["issue", "create"]:
    create("issue")
if a[:2] == ["pr", "create"]:
    text = body()
    closes = int(text.split("Closes #", 1)[1].split()[0])
    head, number = flag("--head"), state["next"]
    # GitHub serves every PR head as a ref; keep it on the branch.
    git("symbolic-ref", "refs/pull/%d/head" % number, "refs/heads/" + head)
    create("pr", head=head, base=flag("--base"), closes=closes)
if a[:2] in (["issue", "list"], ["pr", "list"]):
    out(items(a[0]))
if a[:2] in (["issue", "view"], ["pr", "view"]):
    out(view(state["items"][a[2]]))
if a[:2] in (["issue", "edit"], ["pr", "edit"]):
    item = state["items"][a[2]]
    relabel(item, flags("--add-label"), flags("--remove-label"))
    if "--body-file" in a or "--body" in a:
        item["body"] = body()
    save()
    sys.exit(0)
if a[:2] in (["issue", "comment"], ["pr", "comment"]):
    identity = len(state["comments"]) + 1
    url = "https://github.com/%s/issues/%s#issuecomment-%d" % (REPO, a[2], identity)
    state["comments"].append({"id": identity, "item": int(a[2]), "body": body(), "url": url})
    save()
    print(url)
    sys.exit(0)
if a[:2] == ["api", "user"]:
    out({"login": OWNER})
if a[0] == "api" and "/labels?" in a[1]:
    out([[{"name": name} for name in state["labels"]]])
if a[0] == "api" and a[1].endswith("/timeline"):
    item = state["items"][a[1].split("/")[-2]]
    out([{"event": "labeled", "label": {"name": name}} for name in item["events"]])
if a[0] == "api" and "/branches/" in a[1]:
    name = a[1].split("/branches/", 1)[1].replace("%2F", "/")
    out({"name": name, "protected": False, "commit": {"sha": git("rev-parse", "refs/heads/" + name)}})
if a[:2] == ["api", "graphql"]:
    values = dict(arg.split("=", 1) for arg in a if "=" in arg)
    query = values["query"]
    if "query AvailableIssues(" in query:
        out(available_page([view(i) for i in state["items"].values()
                            if not i["pr"] and "ai:available" in i["labels"]]))
    if "query IssuePickup(" in query:
        out(issue_page(view(state["items"][values["number"]]), REPO))
    if "LABELED_EVENT" in query:
        item = state["items"][values["number"]]
        out(pickup_pages(item["number"], item["labels"], OWNER, item["state"]))
    if "query Source(" in query:
        kind = "pullRequest" if "pullRequest(number:" in query else "issue"
        item = state["items"][values["number"]]
        record = {**view(item), "id": "ITEM%d" % item["number"], "lastEditedAt": None, "editor": None,
                  "includesCreatedEdit": False, "repository": {"nameWithOwner": REPO},
                  "timelineItems": {"nodes": [], "filteredCount": 0}}
        out({"data": {"repository": {kind: record}}})
    if "query DiscussionPage(" in query:
        field = next(name for name in ("closingIssuesReferences", "reviewThreads", "reviews", "comments")
                     if name + "(first:" in query)
        number = int(values["id"].removeprefix("ITEM"))
        nodes = {"comments": comments(number),
                 "closingIssuesReferences": view(state["items"][str(number)]).get("closingIssuesReferences", []),
                 }.get(field, [])
        out({"data": {"node": {field: page(nodes)}}})
    if "--slurp" in a and ("comments(first:" in query or "reviews(first:" in query):
        field = "reviews" if "reviews(first:" in query else "comments"
        nodes = comments(int(values["number"])) if field == "comments" else []
        out([{"data": {"repository": {"pullRequest": {field: page(nodes)}}}}])
print("gh double: unhandled call " + json.dumps(a), file=sys.stderr)
sys.exit(1)
'''
