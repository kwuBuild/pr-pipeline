"""Who added a PR's pickup label, and the final check before an engine starts.

The unit tests run the live PR pickup check on GraphQL pages. The subprocess
tests run the real ``tick.sh``; only GitHub, fetch, engine, and notification
executables are local shims. Run from the pipeline checkout::

    .venv/bin/python -m pytest skills/tick/lib/test_pr_pickup.py -q
"""

from __future__ import annotations

import hashlib
import json
import os
import signal
import subprocess
import sys
import time
from pathlib import Path

import pytest
import tick

from conftest import PICKUP_SHIM, TRUSTED_AUTHOR, available_page
from test_comment_trust import approve, comment, comment_cli  # noqa: F401
from test_only_smoke import only_repo  # noqa: F401
from test_review_reports import install_reviewer_shim
from test_smoke_loop import loop_repo  # noqa: F401
from test_verification_cli import offline_tick  # noqa: F401

pytestmark = pytest.mark.real_pr_pickup

TICK_SH = str(Path(__file__).parents[1] / "tick.sh")
STAGES = {"ai:implemented": "review", "ai:revised": "review", "ai:changes-requested": "fix"}

pickup_pages_namespace: dict = {}
exec(PICKUP_SHIM, pickup_pages_namespace)  # noqa: S102 - the same source the gh shims run
pickup_pages = pickup_pages_namespace["pickup_pages"]


# --- Unit: one rule for admission, cadence and the final check ---


@pytest.mark.parametrize("label, events, reason, actor", [
    ("ai:revised", [("mallory", "User", "ai:revised")], "another login", "mallory"),
    ("ai:changes-requested", [("helper", "Bot", "ai:changes-requested")], "a bot", "helper"),
    ("ai:implemented", [(TRUSTED_AUTHOR, "User", "ai:reviewing")], "no label event", ""),
    # Another login added the label again after the operator did.
    ("ai:revised", [(TRUSTED_AUTHOR, "User", "ai:revised"), ("mallory", "User", "ai:revised")],
     "another login", "mallory"),
])
def test_unproven_label_is_refused_by_admission_and_every_cadence_probe(
    monkeypatch, tmp_path, label, events, reason, actor,
):
    serve(monkeypatch, [label], [event(i, *row) for i, row in enumerate(events)])
    log = tick.TickLog.open(str(tmp_path))

    assert not tick._pr_pickup_admitted(
        7, stage=STAGES[label], pre_label=label, engine="codex", tick_log=log)

    [entry] = [json.loads(line) for line in Path(log.path).read_text().splitlines()]
    assert entry["action"] == "skip" and reason in entry["reason"]
    assert entry["details"] == {"label": label, "actor": actor}
    assert cadence_answers() == [False, False, False]


@pytest.mark.parametrize("label", sorted(STAGES))
def test_operator_label_is_admitted_and_counts_as_work(monkeypatch, label):
    serve(monkeypatch, [label], [event(0, TRUSTED_AUTHOR, "User", label)])
    assert tick._pr_pickup_admitted(
        7, stage=STAGES[label], pre_label=label, engine="codex", tick_log=None)
    assert cadence_answers() == [True, True, True]


def test_newest_add_on_a_later_page_decides(monkeypatch):
    events = [event(i, TRUSTED_AUTHOR, "User", "ai:revised") for i in range(100)]
    events.append(event(100, "mallory", "User", "ai:revised"))
    serve(monkeypatch, ["ai:revised"], events)
    verdict = tick._pr_pickup(7)
    assert not verdict.admitted and verdict.details["actor"] == "mallory"


def broken_pages():
    """Each mutation makes the read unable to prove the newest label event."""
    def drop_page(pages): pages.pop()
    def hide_event(pages): pages[0]["data"]["repository"]["pullRequest"]["timelineItems"]["nodes"].pop()
    def errors(pages): pages[0]["errors"] = [{"message": "partial"}]
    def other_pr(pages): pages[0]["data"]["repository"]["pullRequest"]["number"] = 8
    def no_pr(pages): pages[0]["data"]["repository"]["pullRequest"] = None
    def hidden_label(pages): pages[-1]["data"]["repository"]["pullRequest"]["labels"]["totalCount"] = 2
    def bad_event(pages): pages[0]["data"]["repository"]["pullRequest"]["timelineItems"]["nodes"][0]["label"] = None
    def bad_state(pages): pages[-1]["data"]["repository"]["pullRequest"]["state"] = None
    def repeated(pages):
        nodes = pages[0]["data"]["repository"]["pullRequest"]["timelineItems"]["nodes"]
        nodes[1] = nodes[0]
    def bad_time(pages): first_event(pages)["createdAt"] = "yesterday"
    def no_time(pages): del first_event(pages)["createdAt"]
    def bad_label_name(pages): first_event(pages)["label"] = {"name": 7}
    def bad_actor(pages): last_event(pages)["actor"] = {"__typename": "User"}
    return [drop_page, hide_event, errors, other_pr, no_pr, hidden_label, bad_event, bad_state, repeated,
            bad_time, no_time, bad_label_name, bad_actor]


@pytest.mark.parametrize("damage", broken_pages(), ids=lambda f: f.__name__)
def test_unreadable_events_refuse_launch_but_keep_cadence_warm(monkeypatch, damage):
    pages = pickup_pages(7, ["ai:revised"], TRUSTED_AUTHOR, events=[
        event(i, TRUSTED_AUTHOR, "User", "ai:revised") for i in range(101)])
    damage(pages)
    serve(monkeypatch, ["ai:revised"], [], pages=pages)
    assert not tick._pr_pickup_admitted(
        7, stage="review", pre_label="ai:revised", engine="codex", tick_log=None)
    assert cadence_answers() == [True, None, None]


# --- Subprocess: the real tick.sh ---


@pytest.mark.parametrize("label", sorted(STAGES))
@pytest.mark.parametrize("args", [(), ("--only", "pr:7"), ("pr:7",)], ids=["queue", "only", "target"])
def test_operator_label_starts_its_engine(pickup_repo, label, args):
    repo, env = pickup_repo(label)
    result = run_tick(repo, env, *args)
    assert result.returncode == 0, result.stderr
    assert (repo / "label").read_text() == {"review": "ai:reviewing", "fix": "ai:fixing"}[STAGES[label]]
    marker = json.loads((repo / ".claude/worktrees/pr-7/dispatch.json").read_text())
    assert marker["stage"] == STAGES[label] and marker["pid"]


@pytest.mark.parametrize("label", sorted(STAGES))
@pytest.mark.parametrize("args", [(), ("--only", "pr:7"), ("pr:7",)], ids=["queue", "only", "target"])
def test_label_from_another_login_starts_nothing(pickup_repo, label, args):
    repo, env = pickup_repo(label)
    (repo / "label-events.json").write_text(json.dumps([event(0, "mallory", "User", label)]))
    result = run_tick(repo, env, *args)
    assert result.returncode == 0, result.stderr
    assert_nothing_started(repo, label)
    [entry] = [e for e in log_entries(repo) if "another login" in e.get("reason", "")]
    assert entry["action"] == "skip" and entry["stage"] == STAGES[label]
    assert entry["details"] == {"label": label, "actor": "mallory"}
    assert "quiescent=true" in result.stderr


def test_unreadable_event_time_starts_nothing_and_reports_unknown(pickup_repo):
    repo, env = pickup_repo("ai:revised")
    (repo / "label-events.json").write_text(json.dumps([
        {**event(0, "test-owner", "User", "ai:revised"), "createdAt": "yesterday"}]))
    result = run_tick(repo, env)
    assert result.returncode == 0, result.stderr
    assert_nothing_started(repo, "ai:revised")
    assert "queue=unknown quiescent=unknown" in result.stderr


@pytest.mark.parametrize("change", ["planned", "hold", "closed", "relabelled", "unreadable"])
@pytest.mark.parametrize("label, engine", [
    ("ai:implemented", "codex"), ("ai:changes-requested", "claude"), ("ai:changes-requested", "codex"),
])
def test_change_during_setup_refuses_the_launch(pickup_repo, label, engine, change):
    repo, env = pickup_repo(label, engine=engine)
    name, text = {
        "planned": ("label", f"{label}\nai:planned"),
        "hold": ("label", f"{label}\nai:needs-human-decision"),
        "closed": ("pr-state", "CLOSED"),
        "relabelled": ("label-events.json", json.dumps([
            event(0, "test-owner", "User", label), event(1, "mallory", "User", label)])),
        "unreadable": ("fail-pickup", ""),
    }[change]
    during_setup(env, repo / name, text)
    publication_dir = repo / ".claude/worktrees/.tick-state/publication"
    before = {p.name: p.read_text() for p in publication_dir.glob("*.json")}

    args = ("--impl-engine", engine) if STAGES[label] == "fix" else ()
    result = run_tick(repo, env, *args)

    assert result.returncode == 0, result.stderr
    assert (repo / "setup-ran").exists(), "the change must land during worktree setup"
    assert_nothing_started(repo, text if name == "label" else label)
    [entry] = [e for e in log_entries(repo) if e["action"] == "launch_refused"]
    assert entry["stage"] == STAGES[label]
    assert not [e for e in log_entries(repo) if e["action"] in ("launch_failed", "escalate", "launch")]
    assert {p.name: p.read_text() for p in publication_dir.glob("*.json")} == before


def test_final_pickup_start_error_clears_reviewer_lease(pickup_repo, tmp_path):
    repo, env = pickup_repo("ai:revised")
    # Fail before the gh shim starts, with the reviewer lease already in place.
    (tmp_path / "sitecustomize.py").write_text("""
import sys
from pathlib import Path

def fail_final_read(event, args):
    if event != "subprocess.Popen" or args[0] != "gh":
        return
    marker = Path(".claude/worktrees/pr-7/dispatch.json")
    if marker.exists() and any("LABELED_EVENT" in arg for arg in args[1]):
        Path("lease-at-read.json").write_bytes(marker.read_bytes())
        raise BlockingIOError(11, "Resource temporarily unavailable")

sys.addaudithook(fail_final_read)
""")
    first = run_tick(repo, {**env, "PYTHONPATH": str(tmp_path)})
    assert json.loads((repo / "lease-at-read.json").read_text())["state"] == "launching"
    assert first.returncode == 0, first.stderr
    assert_nothing_started(repo, "ai:revised")
    [entry] = [e for e in log_entries(repo) if e["action"] == "launch_refused"]
    assert entry["stage"] == "review" and "could not run gh" in entry["reason"]

    # Reconciliation must find no ambiguous lease on the next tick.
    second = run_tick(repo, env)
    assert second.returncode == 0, second.stderr
    assert (repo / "label").read_text() == "ai:reviewing"
    assert json.loads((repo / ".claude/worktrees/pr-7/dispatch.json").read_text())["pid"]


def test_refused_fixer_keeps_its_approved_input_for_a_later_start(comment_cli):
    root, state, env = comment_cli
    approve(env, ["alice"])
    data = json.loads(state.read_text())
    data["history"] = [{**comment("Continue", "alice"), "id": "source-1"}]
    state.write_text(json.dumps(data))
    during_setup(env, state, json.dumps({
        **data, "pr_labels": ["ai:changes-requested", "ai:needs-human-decision"]}))
    receipt = Path(tick._comment_receipt_path(
        str(root / ".claude/worktrees"), "pr", 12, tick._APPROVED_INPUT_KIND))

    first = run_tick(root, env, "pr:12")
    assert first.returncode == 0, first.stderr
    assert (state.parent / "setup-ran").exists()
    assert json.loads(state.read_text())["pr_labels"] == ["ai:changes-requested", "ai:needs-human-decision"]
    assert not (root / ".claude/worktrees/pr-12").exists()
    assert not receipt.exists()

    # The operator removes the hold. The same comment starts the fixer.
    data = json.loads(state.read_text())
    data["pr_labels"] = ["ai:changes-requested"]
    state.write_text(json.dumps(data))
    second = run_tick(root, env, "pr:12")
    assert second.returncode == 0, second.stderr
    marker = json.loads((root / ".claude/worktrees/pr-12/dispatch.json").read_text())
    assert marker["approved_input_sha256"] == hashlib.sha256(b"id:source-1").hexdigest()
    assert json.loads(receipt.read_text()) == ["id:source-1"]


def test_answered_hold_with_a_foreign_pickup_label_keeps_the_hold(comment_cli):
    root, state, env = comment_cli
    approve(env, ["alice"])
    data = json.loads(state.read_text())
    labels = ["ai:needs-human-decision", "ai:changes-requested"]
    data.update(pr_labels=labels, history=[{**comment("Continue", "alice"), "id": "source-1"}])
    state.write_text(json.dumps(data))
    peer = Path(env["PATH"].split(":")[0]) / "gh"
    peer.write_text(peer.read_text().replace(
        'pickup_pages(12, s["pr_labels"], "operator"', 'pickup_pages(12, s["pr_labels"], "mallory"'))
    result = run_tick(root, env, "pr:12")
    assert result.returncode == 0, result.stderr
    assert json.loads(state.read_text())["pr_labels"] == labels
    assert not (root / ".claude/worktrees/pr-12").exists()


@pytest.mark.parametrize("change, actor, reason", [
    ({"pr_labels": ["ai:needs-human-decision", "ai:changes-requested"]}, "mallory", "another login"),
    ({"pr_labels": ["ai:needs-human-decision", "ai:planned"]}, "operator", "ai:planned present"),
    ({"pr_state": "CLOSED"}, "operator", "PR is CLOSED"),
    ({"pr_labels": []}, "operator", "no longer held"),
    ({"fail_pickup": True}, "operator", "unreadable"),
    ({"label_events": [{"__typename": "LabeledEvent", "id": "LE_0", "createdAt": "bad",
                        "label": {"name": "ai:needs-human-decision"},
                        "actor": {"__typename": "User", "login": "operator"}}]},
     "operator", "malformed label event"),
], ids=["foreign-label", "planned", "closed", "hold-removed", "unreadable", "bad-hold-time"])
def test_change_during_the_comment_read_does_not_release_the_hold(comment_cli, change, actor, reason):
    root, state, env = answered_hold(comment_cli, change, actor)
    result = run_tick(root, env, "pr:12")
    assert result.returncode == 0, result.stderr
    data = json.loads(state.read_text())
    assert "during_comments" not in data, "the change must land during the comment read"
    assert data["pr_labels"] == change.get("pr_labels", ["ai:needs-human-decision"])
    calls = [json.loads(line) for line in Path(str(state) + ".calls").read_text().splitlines()]
    assert not any(call[:2] == ["pr", "edit"] for call in calls)
    assert not Path(tick._comment_receipt_path(
        str(root / ".claude/worktrees"), "pr", 12, tick._APPROVED_INPUT_KIND)).exists()
    [entry] = [e for e in log_entries(root) if e["action"] == "hold_retained"]
    assert reason in entry["reason"]
    assert not (root / ".claude/worktrees/pr-12").exists()


def test_pending_pickup_without_marker_blocks_hold_release(comment_cli):
    root, state, env = answered_hold(comment_cli, {}, "operator")
    request = root / ".claude/worktrees/.tick-state/pickup-pr-12.json"
    request.parent.mkdir(parents=True, exist_ok=True)
    request.write_text("{")
    result = run_tick(root, env, "pr:12")
    assert result.returncode == 0, result.stderr
    assert json.loads(state.read_text())["pr_labels"] == ["ai:needs-human-decision"]
    assert request.read_text() == "{"
    assert any(e["action"] == "hold_retained" for e in log_entries(root))


def test_operator_label_during_the_comment_read_still_resumes(comment_cli):
    labels = ["ai:needs-human-decision", "ai:changes-requested"]
    root, state, env = answered_hold(comment_cli, {"pr_labels": labels}, "operator")
    result = run_tick(root, env, "pr:12")
    assert result.returncode == 0, result.stderr
    assert json.loads(state.read_text())["pr_labels"] == ["ai:fixing"]


def test_queue_of_only_refused_prs_reaches_the_quiescent_stop(only_repo):
    repo, env = only_repo
    with Path(env["PR_PIPELINE_CONFIG"]).open("a") as config:
        config.write("loop_quiescent_stop_after=1\n")
    state = {f"pr:{number}": [label] for number, label in enumerate(sorted(STAGES), 7)}
    (repo / "items.json").write_text(json.dumps(state))
    (repo / "actors.json").write_text(json.dumps(dict.fromkeys(state, "mallory")))

    result = run_tick(repo, env, "--loop")

    assert result.returncode == 0, result.stderr
    assert "loop stopped after consecutive quiescent heartbeats" in result.stderr
    assert json.loads((repo / "items.json").read_text()) == state
    assert not list((repo / ".claude/worktrees").glob("pr-*"))
    refused = {e["pr"] for e in log_entries(repo) if "another login" in e.get("reason", "")}
    assert refused == {7, 8, 9}


# --- Fixtures used only here ---


@pytest.fixture
def pickup_repo(loop_repo):
    """Return a factory for a one-PR checkout whose engines wait to be killed."""
    repo, env = loop_repo

    def build(label, engine="claude"):
        stage = STAGES[label]
        env.update(LOOP_TEST_STAGE=stage, LOOP_TEST_ENGINE=engine)
        (repo / "label").write_text(label)
        if stage == "review":
            install_reviewer_shim(repo, env, {})
        elif engine == "codex":
            bin_dir = Path(env["PATH"].split(os.pathsep)[0])
            (bin_dir / "codex").write_text((bin_dir / "claude").read_text())
        return repo, env

    yield build
    for marker in (repo / ".claude/worktrees").glob("*/dispatch.json"):
        try:
            os.killpg(json.loads(marker.read_text())["pid"], signal.SIGKILL)
        except (ProcessLookupError, KeyError, ValueError, PermissionError):
            pass


# --- Helpers ---


def event(index, login, kind, label):
    return {"__typename": "LabeledEvent", "id": f"LE_{index}",
            "createdAt": f"2026-12-06T10:{index // 60:02d}:{index % 60:02d}Z",
            "actor": {"__typename": kind, "login": login}, "label": {"name": label}}


def first_event(pages):
    return pages[0]["data"]["repository"]["pullRequest"]["timelineItems"]["nodes"][0]


def last_event(pages):
    return pages[-1]["data"]["repository"]["pullRequest"]["timelineItems"]["nodes"][-1]


def answered_hold(comment_cli, change, actor):
    """Hold PR 12 with an unused answer, and apply ``change`` during the comment read."""
    root, state, env = comment_cli
    approve(env, ["alice"])
    data = json.loads(state.read_text())
    data.update(pr_labels=["ai:needs-human-decision"], during_comments=change,
                history=[{**comment("Continue", "alice"), "id": "source-1"}])
    state.write_text(json.dumps(data))
    peer = Path(env["PATH"].split(":")[0]) / "gh"
    source = peer.read_text()
    for old, new in [
        ('pickup_pages(12, s["pr_labels"], "operator"', f'pickup_pages(12, s["pr_labels"], {actor!r}'),
        ('    payload = pickup_pages(', '    if s.get("fail_pickup"): raise SystemExit(1)\n    payload = pickup_pages('),
        ('            s[field + "_reads"] = reads + 1\n',
         '            s[field + "_reads"] = reads + 1\n'
         '            if field == "comments": s.update(s.pop("during_comments", {}))\n'),
    ]:
        assert source.count(old) == 1, old
        source = source.replace(old, new)
    peer.write_text(source)
    return root, state, env


def serve(monkeypatch, labels, events, pages=None):
    """Answer the reads that admission and cadence make for one open PR."""
    names = [{"name": label} for label in labels]
    if pages is None:
        pages = pickup_pages(7, labels, "", events=events)

    def read(*args, repo=None):
        if "label=ai:available" in args:
            return available_page([])
        if args[:2] == ("api", "graphql"):
            assert "LABELED_EVENT" in " ".join(args) and "--paginate" in args
            return pages
        if args[1] == "list":
            return [{"number": 7, "labels": names}] if args[0] == "pr" and labels[0] in args else []
        return {"number": 7, "state": "OPEN", "labels": names}

    monkeypatch.setattr(tick, "gh_json", read)


def cadence_answers():
    """Ask the queue, target and ``--only`` probes whether PR 7 is work."""
    return [
        tick._has_actionable_queue(),
        tick._observe_target_state(("pr", 7)).actionable,
        tick._observe_only_state(tick.OnlyScope(
            listed=(("pr", 7),), items=(("pr", 7),), closing_prs=())).actionable,
    ]


def during_setup(env, path, text):
    """Make the git shim apply one remote change right after ``worktree add``."""
    git = Path(env["PATH"].split(os.pathsep)[0]) / "git"
    real = git.with_name("git-without-change")
    git.rename(real)
    ran = path.parent / "setup-ran"
    git.write_text(f"""#!{sys.executable}
import subprocess, sys
from pathlib import Path
code = subprocess.run([{str(real)!r}, *sys.argv[1:]]).returncode
if "worktree" in sys.argv and "add" in sys.argv and not Path({str(ran)!r}).exists():
    Path({str(path)!r}).write_text({text!r})
    Path({str(ran)!r}).touch()
sys.exit(code)
""")
    git.chmod(0o755)


def run_tick(repo, env, *args):
    return subprocess.run(["bash", TICK_SH, *args], cwd=repo, env=env,
                          capture_output=True, text=True, timeout=120)


def assert_nothing_started(repo, labels):
    time.sleep(0.3)  # An engine that did start needs a moment to leave its trace.
    assert not (repo / "engine-started").exists() and not (repo / "reviewer-argv.json").exists()
    assert not (repo / ".claude/worktrees/pr-7").exists()
    assert not (repo / ".claude/worktrees/pr-7-scrub").exists()
    assert (repo / "label").read_text() == labels
    calls = [json.loads(line) for line in (repo / "calls.jsonl").read_text().splitlines()]
    assert not [call for call in calls if call[2:3] in (["edit"], ["comment"])]


def log_entries(repo):
    return [json.loads(line) for log in (repo / ".claude/worktrees/.tick-log").glob("*.jsonl")
            for line in log.read_text().splitlines()]
