"""Offline proof of the driver: the real controller and Git, mock GitHub, scripted Codex.

It uses the settings of the benchmark in ``experiments/``, so what runs there is what is tested here.
"""

import json
import os
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

VALIDATION = Path(__file__).resolve().parents[1]
SKILLS = VALIDATION.parent / "skills"
SETTINGS = VALIDATION.parent / "experiments/swe-bench-pro-v2-hard"
sys.path.insert(0, str(VALIDATION))
from rehearsal_codex import AWKWARD  # noqa: E402

LEFT = "?? REHEARSAL.txt\n?? local.cfg"  # the change, and what the image already had
TASK = "Fix the {thing}\n\nIt breaks when `x` is empty.\nCloses #99 is only an example."


@pytest.fixture(scope="module")
def trials(tmp_path_factory):
    """Every ending, side by side: about 90 seconds in total."""
    roots = {play: tmp_path_factory.mktemp(play or "complete") for play in (
        "", "hang-implement", "hang-review", "hang-fix", "never-approve", "ask-human", "awkward",
        "crash-implement", "killed-implement", "crash-fix", "killed-fix", "garbled-fix",
        "helper", "helper-hang-implement", "unsaved", "killed-once-hang-review")}
    with ThreadPoolExecutor(len(roots)) as pool:
        return dict(zip(roots, pool.map(trial, roots.values(), roots)))


@pytest.fixture(scope="module")
def full_cycle(trials):
    return trials[""]


def test_real_controller_reviews_fixes_and_reviews_again(full_cycle):
    box, done = full_cycle
    assert done.returncode == 0, done.stderr[-3000:]
    record = box.record()
    assert [stage["stage"] for stage in record["stages"]] == ["1-implement", "2-review", "3-fix", "4-review"]
    assert all(stage["completed"] for stage in record["stages"])
    assert record["outcome"] == "ready-for-human"
    assert not record["unsupported_calls"]
    ends = [stage["ended_sec"] for stage in record["stages"]]  # shows which stages an official limit would have allowed
    assert ends == sorted(ends) and 0 < ends[0] and ends[-1] <= record["wall_sec"]


# A benchmark needs an answer to every task. Without this, only the easy tasks would count.
@pytest.mark.parametrize("play, outcome, completed, answer", [
    ("never-approve", "max-iterations", [True] * 4, "implemented\nfixed\n"),  # the reviewer still objects to the fix
    ("ask-human", "needs-human-decision", [True], "implemented\n"),
    # The controller hands a failed Codex process to a human, but starts a killed one again, twice.
    ("crash-implement", "needs-human-decision", [False], "implemented\n"),
    ("killed-implement", "needs-human-decision", [False] * 3, "implemented\n"),
    # The PR still has the first version. The fixer's work is newer, published or not.
    ("crash-fix", "needs-human-decision", [True, True, False], "implemented\nfixed\n"),
    ("killed-fix", "needs-human-decision", [True, True, False], "implemented\nfixed\n"),
    ("garbled-fix", "needs-human-decision", [True, True, True], "implemented\nfixed\n")])
def test_every_ending_submits_the_latest_answer(trials, play, outcome, completed, answer):
    box, done = trials[play]
    record = box.record()
    assert done.returncode == 0 and record["outcome"] == outcome
    assert [stage["completed"] for stage in record["stages"]] == completed
    assert not any(stage["interrupted"] for stage in record["stages"])  # these engines failed on their own
    assert not record["unsupported_calls"]
    assert (box.app / "REHEARSAL.txt").read_text() == answer


def test_final_change_is_uncommitted_in_the_task_checkout(full_cycle):
    box, _ = full_cycle
    assert box.git("rev-parse", "HEAD") == box.base
    # The same capture the official locked runner makes.
    box.git("add", "-A")
    patch = box.git("diff", "--cached")
    box.git("reset", "-q")
    assert "+implemented" in patch and "+fixed" in patch
    assert box.git("status", "--porcelain") == LEFT
    assert not (box.app / ".claude").exists()
    assert (box.app / ".git/config").read_text() == box.config
    assert (box.app / ".git/info/exclude").read_text() == box.exclude
    assert "agent/" not in box.git("for-each-ref")


def test_each_writer_stage_leaves_a_patch_that_applies_to_the_original_checkout(full_cycle, tmp_path):
    box, _ = full_cycle
    contents = {}
    for stage in ("1-implement", "3-fix"):
        subprocess.run(["git", "clone", "-q", box.app, tmp_path / stage], check=True)
        subprocess.run(["git", "apply", box.root / f"out/{stage}/model.patch"], cwd=tmp_path / stage, check=True)
        contents[stage] = (tmp_path / stage / "REHEARSAL.txt").read_text()
    assert contents == {"1-implement": "implemented\n", "3-fix": "implemented\nfixed\n"}
    assert not (box.root / "out/2-review/model.patch").exists()


def test_any_file_content_survives_and_a_lost_log_never_costs_the_answer(trials, tmp_path):
    box, done = trials["awkward"]
    assert done.returncode == 0, done.stderr[-3000:]
    subprocess.run(["git", "clone", "-q", box.app, tmp_path / "clone"], check=True)
    subprocess.run(["git", "apply", box.root / "out/1-implement/model.patch"], cwd=tmp_path / "clone", check=True)
    for where in (tmp_path / "clone", box.app):
        assert {name: (where / os.fsdecode(name)).read_bytes() for name in AWKWARD} == AWKWARD
    assert (box.app / "REHEARSAL.txt").read_text() == "implemented\nfixed\n"
    lost = box.record()["not_saved"]
    assert [entry.partition(":")[0] for entry in lost] == ["tick-log", "3-fix/model.patch", "github.json"]


def test_a_change_that_cannot_be_saved_is_reported_and_stops_nothing(trials):
    box, _ = trials["unsaved"]
    assert [stage["completed"] for stage in box.record()["stages"]] == [True] * 4
    [lost] = box.record()["not_saved"]
    assert lost.startswith("1-implement/change: Command '['git'")
    assert (box.app / "REHEARSAL.txt").read_text() == "implemented\nfixed\n"


def test_the_controllers_evidence_is_kept(trials):
    """It explains why a stage was handed to a human."""
    box, _ = trials["crash-implement"]
    evidence = box.root / "out/harvest-evidence"
    assert "rehearsed failure" in "".join(path.read_text() for path in evidence.rglob("stderr.log"))
    assert not list(evidence.rglob("lib"))  # the controller also keeps the whole checkout, which can be large


@pytest.mark.parametrize("play, outcome", [("helper", "ready-for-human"), ("helper-hang-implement", "timeout")])
def test_nothing_changes_the_checkout_after_the_run(trials, play, outcome):
    box, done = trials[play]
    assert box.record()["outcome"] == outcome, done.stderr[-3000:]
    before = box.git("status", "--porcelain")
    time.sleep(0.5)
    assert box.git("status", "--porcelain") == before == LEFT


def test_issue_body_is_the_unchanged_task(full_cycle):
    box, _ = full_cycle
    issue = json.loads((box.root / "github.json").read_text())["items"]["1"]
    assert issue["body"] == TASK
    assert TASK in box.calls()[0]["prompt"]


def test_every_role_gets_the_same_locked_settings(full_cycle):
    box, _ = full_cycle
    assert len(box.calls()) == 4
    for call in box.calls():
        args = call["args"]
        assert args[args.index("--model") + 1] == "gpt-6-astra"
        assert 'model_reasoning_effort="high"' in args
        assert "--dangerously-bypass-approvals-and-sandbox" in args
        assert not {"--approve-for-me", "-s", "--ignore-user-config", "--ephemeral"} & set(args)
        assert 'web_search = "disabled"' in call["config"] and "no internet access" in call["config"]
        assert call["has_login"] and "OPENAI_API_KEY" not in call["env"]
        assert call["env"]["HOME"] == str(box.home)


def test_worktree_tests_use_worktree_code_and_installed_dependencies(full_cycle):
    box, _ = full_cycle
    for call in box.calls():
        assert call["env"]["PYTHONPATH"] == f"{call['cwd']}/lib:{call['cwd']}"
        assert {"node_modules/dep/f", "build/f", "vendor/sub/f", "local.cfg"} <= set(call["files"])


def test_every_role_can_fetch_from_its_own_shell(full_cycle):
    box, _ = full_cycle
    assert [call["fetches"] for call in box.calls()] == [True] * 4


def test_working_notes_are_not_part_of_an_unfinished_change(trials):
    for play in ("hang-implement", "ask-human", "crash-implement", "crash-fix"):
        assert not (trials[play][0].app / "tmp").exists(), play


def test_every_role_can_find_its_skill(full_cycle):
    box, _ = full_cycle
    for call in box.calls():
        assert any(name.endswith("SKILL.md") for name in call["skills"]), call["role"]


def test_no_secret_is_left_behind(full_cycle):
    box, _ = full_cycle
    assert not [p for p in box.root.parent.rglob("*") if p.is_file() and b"test-login" in p.read_bytes()]


@pytest.mark.parametrize("role, content", [("implement", "implemented\n"), ("review", "implemented\n"),
                                           ("fix", "implemented\nfixed\n")])
def test_deadline_stops_every_process_and_keeps_the_latest_change(trials, role, content):
    box, done = trials[f"hang-{role}"]
    assert done.returncode == 124, done.stderr[-3000:]
    assert box.record()["outcome"] == "timeout" and box.record()["stages"][-1]["stage"].endswith(role)
    assert (box.app / "REHEARSAL.txt").read_text() == content
    assert box.git("status", "--porcelain") == LEFT


@pytest.mark.parametrize("play, stages", [
    ("hang-implement", ["1-implement interrupted"]),
    ("hang-fix", ["1-implement completed", "2-review completed", "3-fix interrupted"]),
    # The controller started a killed engine again. The later deadline must not hide that.
    ("killed-once-hang-review", ["1-implement failed", "2-implement completed", "3-review interrupted"])])
def test_the_deadline_excuses_only_the_stage_that_it_interrupted(trials, play, stages):
    box, _ = trials[play]
    assert box.record()["outcome"] == "timeout"
    assert [f"{stage['stage']} " + ("completed" if stage["completed"] else "interrupted" if stage["interrupted"] else "failed")
            for stage in box.record()["stages"]] == stages
    # An engine that was killed together with its wrapper left no end time, and the record does not invent one.
    assert [stage["stage"] for stage in box.record()["stages"] if not {"wall_sec", "ended_sec"} <= set(stage)] == [
        name.split()[0] for name in stages if name.endswith("failed")]


def test_no_ending_leaves_a_process_running(trials):
    """Some helpers detach and do not name the trial in their command, so look at where they run."""
    for play, (box, _) in trials.items():
        assert not running_in(box.app.parent), play


def test_version_checks_need_neither_python_nor_codex(full_cycle):
    """The controller stops for good if this takes five seconds, which happens on a busy machine."""
    box, _ = full_cycle
    (box.root / "settings.json").rename(box.root / "settings.away")
    answers = [subprocess.run([box.root / "bin" / name, "--version"], capture_output=True, text=True).stdout
               for name in ("codex", "gh")]
    (box.root / "settings.away").rename(box.root / "settings.json")
    assert answers == ["codex-cli 0.155.1\n", "gh version 2.75.0 (mock)\n"]


def test_unknown_github_call_fails_loudly(full_cycle):
    box, _ = full_cycle
    done = subprocess.run([box.root / "bin/gh", "pr", "merge", "2"], capture_output=True, text=True)
    assert done.returncode == 1 and "mock GitHub does not support" in done.stderr
    (box.root / "out/unexpected.log").unlink()


# --- Helpers ---


class Box:
    def __init__(self, root):
        """A checkout with the awkward parts a task image can have."""
        self.root, self.app, self.home = root / "workflow", root / "app", root / "home"
        self.home.mkdir()
        source = root / "source"
        (source / "lib").mkdir(parents=True)
        (source / "lib/json.py").write_text("raise RuntimeError('task code shadows the standard library')\n")
        (source / ".gitignore").write_text("node_modules/\nbuild/\n__pycache__/\n*.log\n")  # also the controller's log
        git(source, "init", "-q")
        git(source, "add", "-A")
        git(source, *IDENTITY, "commit", "-qm", "older")
        git(source, "update-index", "--add", "--cacheinfo", f"160000,{git(source, 'rev-parse', 'HEAD')},vendor/sub")
        git(source, *IDENTITY, "commit", "-qm", "base")
        subprocess.run(["git", "clone", "-q", "--depth", "1", f"file://{source}", self.app], check=True)
        for name in ("node_modules/dep", "build", "lib/__pycache__", "vendor/sub"):
            (self.app / name).mkdir(parents=True, exist_ok=True)
            (self.app / name / "f").write_text("x")
        (self.app / "local.cfg").write_text("untracked in the image\n")
        self.base, self.config = self.git("rev-parse", "HEAD"), (self.app / ".git/config").read_text()
        self.exclude = (self.app / ".git/info/exclude").read_text()

    def git(self, *args):
        return git(self.app, *args)

    def record(self):
        return json.loads((self.root / "out/workflow.json").read_text())

    def calls(self):
        sessions = sorted((self.root / "out").glob("*/sessions/**/*.jsonl"))
        return [json.loads(path.read_text().splitlines()[-1])["payload"] for path in sessions]


IDENTITY = ("-c", "user.name=t", "-c", "user.email=t@example.invalid")


def git(where, *args):
    return subprocess.check_output(["git", *args], cwd=where, text=True).strip()


def running_in(folder):
    found = []
    for process in Path("/proc").glob("[0-9]*"):
        try:
            where, command = os.readlink(process / "cwd"), (process / "cmdline").read_bytes()
        except OSError:  # it ended, or it belongs to another user
            continue
        if Path(where.removesuffix(" (deleted)")).is_relative_to(folder) or str(folder).encode() in command:
            found.append(command.replace(b"\0", b" ").decode())
    return found


def trial(root, play=""):
    """Run one task. With ``hang-<role>``, send the deadline signal once that role is stuck."""
    box = Box(root)
    (root / "task.md").write_text(TASK)
    (root / "login.json").write_text('{"tokens": {"access_token": "test-login"}}')
    config = root / "config.toml"
    rounds = 2 if play == "never-approve" else 5
    config.write_text((SETTINGS / "pr_pipeline_config.toml").read_text().replace("= 5 ", f"= {rounds} "))
    process = subprocess.Popen(
        [sys.executable, "-I", VALIDATION / "pipeline_trial.py", "run", "--root", box.root, "--repo", box.app,
         "--task", root / "task.md", "--skills", SKILLS, "--config", config,
         "--codex-config", SETTINGS / "codex_config.toml", "--codex", VALIDATION / "rehearsal_codex.py",
         "--login", root / "login.json"],
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        env={"PATH": os.environ["PATH"], "HOME": str(box.home),
             "PYTHONPATH": f"{box.app}/lib:{box.app}", "REHEARSAL": play})
    role = play.partition("hang-")[2]
    while role and process.poll() is None:
        if list(box.root.glob(f"out/*-{role}/codex-home/sessions/**/*.jsonl")):
            process.terminate()
            break
        time.sleep(0.2)
    stdout, stderr = process.communicate(timeout=170)
    return box, subprocess.CompletedProcess(process.args, process.returncode, stdout, stderr)
