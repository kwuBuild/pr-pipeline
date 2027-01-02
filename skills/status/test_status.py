from __future__ import annotations

import json
import os
import re
import shutil
import stat
import subprocess
import sys
import time
from collections.abc import Iterator
from pathlib import Path
from types import ModuleType
from unittest import mock

import pytest

TICK_LIB = Path(__file__).resolve().parents[1] / "tick" / "lib"


@pytest.fixture(autouse=True)
def isolate_target_override(monkeypatch):
    monkeypatch.delenv("PIPELINE_REPO", raising=False)


@pytest.fixture
def tick_module() -> Iterator[ModuleType]:
    """Import the sibling tick skill's dispatcher, the marker's real writer.

    The status dashboard reads markers that ``tick.py`` writes, so marker
    fixtures come from the production writer rather than being hand-typed
    here — a hand-typed marker cannot drift-detect a change in what the
    dispatcher actually emits.
    """
    sys.path.insert(0, str(TICK_LIB))
    try:
        import tick  # type: ignore[import-untyped]

        yield tick
    finally:
        sys.path.remove(str(TICK_LIB))


@pytest.fixture
def live_engine() -> Iterator[tuple[int, float]]:
    """A real process standing in for a dispatched engine, with its start time.

    The progress column is now identity-verified: a marker only renders
    ``STALLED`` if its PID belongs to a process that really started when the
    marker says. The previous fixture recorded this test process's PID against
    a fabricated start time 30 minutes earlier — a marker the real classifier
    rejects, so it could assert a verdict the tick would never emit.

    Yields:
        The live child's ``(pid, start_time)`` as the OS reports them.
    """
    sys.path.insert(0, str(TICK_LIB))
    try:
        import process_control  # type: ignore[import-untyped]
    finally:
        sys.path.remove(str(TICK_LIB))

    proc = subprocess.Popen(
        [sys.executable, "-c", "import time; time.sleep(120)"],
    )
    try:
        start_time = process_control.get_process_start_time(proc.pid)
        assert start_time is not None, "cannot read the child's start time"
        yield proc.pid, start_time
    finally:
        proc.kill()
        proc.wait()


def test_status_marks_result_json_worktrees_ready(tmp_path: Path) -> None:
    repo = install_status_script(tmp_path)
    worktree_dir = repo / ".claude/worktrees/issue-487"
    worktree_dir.mkdir(parents=True)
    (worktree_dir / "dispatch.json").write_text(
        '{"pr_number":487,"stage":"implement","engine":"claude","pid":999999,"deadline":9999999999}',
        encoding="utf-8",
    )
    (worktree_dir / "result.json").write_text(
        '{"result":"IMPLEMENTATION_COMPLETE"}',
        encoding="utf-8",
    )

    result = run_status(repo)

    assert result.returncode == 0
    assert "result-ready" in in_flight_row(result.stdout, pr_number=487)


def test_status_marks_review_json_worktrees_ready(tmp_path: Path) -> None:
    """The reviewer stage's result file drives the same column."""
    repo = install_status_script(tmp_path)
    worktree_dir = repo / ".claude/worktrees/pr-487"
    worktree_dir.mkdir(parents=True)
    (worktree_dir / "dispatch.json").write_text(
        '{"pr_number":487,"stage":"review","engine":"codex","pid":999999,"deadline":9999999999}',
        encoding="utf-8",
    )
    (worktree_dir / "review.json").write_text(
        '{"verdict":"ready_for_human"}',
        encoding="utf-8",
    )

    result = run_status(repo)

    assert result.returncode == 0
    assert "result-ready" in in_flight_row(result.stdout, pr_number=487)


def test_status_renders_integer_ttl_for_dispatched_marker(
    tmp_path: Path, tick_module: ModuleType
) -> None:
    """A real dispatch marker's float deadline renders as whole minutes."""
    repo = install_status_script(tmp_path)
    marker = dispatch_real_implementer_marker(
        tick_module, repo=repo, issue_number=583
    )
    # The bug's premise: the production writer emits a float deadline.
    assert isinstance(json.loads(marker.read_text(encoding="utf-8"))["deadline"], float)

    result = run_status(repo)

    assert result.stderr == ""
    assert result.returncode == 0
    ttl = ttl_minutes(result.stdout, pr_number=583)
    full_minutes = tick_module.IMPLEMENTER_TIMEOUT // 60
    # The dashboard reads the clock after dispatch, so the last minute may
    # already have partially elapsed.
    assert ttl in (full_minutes, full_minutes - 1)


def test_status_renders_row_for_marker_with_non_numeric_deadline(
    tmp_path: Path,
) -> None:
    """A corrupt deadline still yields a row, and still no stderr noise."""
    repo = install_status_script(tmp_path)
    worktree_dir = repo / ".claude/worktrees/issue-584"
    worktree_dir.mkdir(parents=True)
    (worktree_dir / "dispatch.json").write_text(
        '{"pr_number":584,"stage":"implement","engine":"claude","pid":999999,'
        '"deadline":"whenever"}',
        encoding="utf-8",
    )

    result = run_status(repo)

    assert result.stderr == ""
    assert result.returncode == 0
    assert "PR#584" in result.stdout


def test_status_reports_working_while_the_engine_result_is_still_empty(
    tmp_path: Path, tick_module: ModuleType
) -> None:
    """A stdout-redirect result file is empty until the engine writes to it."""
    repo = install_status_script(tmp_path)
    marker = dispatch_real_implementer_marker(
        tick_module, repo=repo, issue_number=589
    )
    # The bug's premise: dispatch creates result.json as the engine's stdout
    # target, so it exists at zero bytes for the whole run.
    result_file = marker.parent / "result.json"
    assert result_file.stat().st_size == 0

    result = run_status(repo)

    assert result.returncode == 0
    assert "working" in in_flight_row(result.stdout, pr_number=589)


def test_status_flags_a_live_engine_whose_heartbeat_went_quiet(
    tmp_path: Path,
    live_engine: tuple[int, float],
) -> None:
    """The row an operator scans must say a working-looking engine is wedged.

    Every other column on this row reads healthy — the PID is alive, the
    deadline is far off, the result is pending — which is exactly the state a
    stalled engine presents. Without this column the dashboard shows nothing
    wrong until the deadline fires an hour later.
    """
    pid, start_time = live_engine
    repo = install_status_script(tmp_path)
    worktree_dir = repo / ".claude/worktrees/issue-577"
    worktree_dir.mkdir(parents=True)
    quiet = stalled_quiet_seconds()
    write_marker_with_heartbeat(
        worktree_dir, quiet_seconds=quiet, pid=pid, start_time=start_time,
    )

    result = run_status(repo)

    assert result.stderr == ""
    row = in_flight_row(result.stdout, pr_number=577)
    assert "alive" in row
    assert "STALLED" in row
    assert f"{int(quiet // 60)}m" in row


def test_status_reports_a_working_engines_heartbeat_age_without_alarm(
    tmp_path: Path,
    live_engine: tuple[int, float],
) -> None:
    """A recently-beating engine shows its quiet time, not a stall verdict."""
    pid, start_time = live_engine
    repo = install_status_script(tmp_path)
    worktree_dir = repo / ".claude/worktrees/issue-577"
    worktree_dir.mkdir(parents=True)
    write_marker_with_heartbeat(
        worktree_dir, quiet_seconds=60, pid=pid, start_time=start_time,
    )

    result = run_status(repo)

    assert result.stderr == ""
    row = in_flight_row(result.stdout, pr_number=577)
    assert "STALLED" not in row
    assert "quiet" in row


def test_status_withholds_the_stall_verdict_from_a_reused_pid(
    tmp_path: Path,
    live_engine: tuple[int, float],
) -> None:
    """A PID passing ``kill -0`` is not proof the dispatched engine is alive.

    The watcher rejects this marker outright — the recorded start time belongs
    to a process that is gone, and the number was inherited by another. A
    dashboard trusting bare liveness would render a permanent STALLED that the
    tick log never confirms, which is worse than showing nothing.
    """
    pid, _real_start = live_engine
    repo = install_status_script(tmp_path)
    worktree_dir = repo / ".claude/worktrees/issue-577"
    worktree_dir.mkdir(parents=True)
    quiet = stalled_quiet_seconds()
    write_marker_with_heartbeat(
        worktree_dir,
        quiet_seconds=quiet,
        pid=pid,
        start_time=time.time() - 60 * 60,
    )

    result = run_status(repo)

    assert result.stderr == ""
    row = in_flight_row(result.stdout, pr_number=577)
    assert "alive" in row
    assert "STALLED" not in row
    assert f"quiet-{int(quiet // 60)}m" in row


def test_status_withholds_the_stall_verdict_past_the_deadline(
    tmp_path: Path,
    live_engine: tuple[int, float],
) -> None:
    """An overdue engine classifies ``hung``, which already escalates.

    The watcher declines to report it for that reason, so a dashboard calling
    it stalled double-reports the one case the pipeline already handles.
    """
    pid, start_time = live_engine
    repo = install_status_script(tmp_path)
    worktree_dir = repo / ".claude/worktrees/issue-577"
    worktree_dir.mkdir(parents=True)
    quiet = stalled_quiet_seconds()
    write_marker_with_heartbeat(
        worktree_dir,
        quiet_seconds=quiet,
        pid=pid,
        start_time=start_time,
        time_to_deadline=-10 * 60,
    )

    result = run_status(repo)

    assert result.stderr == ""
    row = in_flight_row(result.stdout, pr_number=577)
    assert "STALLED" not in row
    assert f"quiet-{int(quiet // 60)}m" in row


def test_status_applies_the_startup_grace_to_a_missing_heartbeat(
    tmp_path: Path,
    live_engine: tuple[int, float],
) -> None:
    """No heartbeat file is not a stall: an engine may be pre-first-event."""
    pid, start_time = live_engine
    repo = install_status_script(tmp_path)
    worktree_dir = repo / ".claude/worktrees/issue-577"
    worktree_dir.mkdir(parents=True)
    write_marker_with_heartbeat(
        worktree_dir, quiet_seconds=None, pid=pid, start_time=start_time,
    )

    result = run_status(repo)

    assert result.stderr == ""
    row = in_flight_row(result.stdout, pr_number=577)
    assert "STALLED" not in row
    assert "quiet-0m" in row


@pytest.mark.parametrize("with_heartbeat", [False, True])
def test_status_reports_reviewer_output_recency(
    tmp_path: Path,
    live_engine: tuple[int, float],
    with_heartbeat: bool,
) -> None:
    """The dashboard uses the shared review-stage progress and stall verdict."""
    pid, start_time = live_engine
    repo = install_status_script(tmp_path)
    worktree_dir = repo / ".claude/worktrees/pr-577"
    worktree_dir.mkdir(parents=True)
    quiet = stalled_quiet_seconds()
    write_marker_with_heartbeat(
        worktree_dir,
        quiet_seconds=quiet if with_heartbeat else None,
        pid=pid,
        start_time=start_time,
        stage="review",
    )

    result = run_status(repo)

    assert result.stderr == ""
    expected = f"STALLED-{int(quiet // 60)}m" if with_heartbeat else "quiet-0m"
    assert progress_cell(result.stdout, pr_number=577) == expected


def test_status_marks_the_progress_column_unknown_when_the_report_fails(
    tmp_path: Path,
    live_engine: tuple[int, float],
) -> None:
    """A dashboard that cannot reach the classifier must say so, not guess.

    Rendering ``-`` would claim the engine has no progress contract, and
    rendering a stale verdict would claim one the tick never gave. Neither the
    failure nor the fallback may write to stderr, which a `watch` loop repaints
    over the dashboard every few seconds.
    """
    pid, start_time = live_engine
    repo = install_status_script(tmp_path)
    worktree_dir = repo / ".claude/worktrees/issue-577"
    worktree_dir.mkdir(parents=True)
    write_marker_with_heartbeat(
        worktree_dir,
        quiet_seconds=stalled_quiet_seconds(),
        pid=pid,
        start_time=start_time,
    )
    # The lib the dashboard shells out to is gone: an upgrade mid-render, a
    # partially-checked-out repo, or a lift-out that took only this skill.
    (repo / ".claude/skills/tick/lib/tick.py").unlink()

    result = run_status(repo)

    assert result.stderr == ""
    assert result.returncode == 0
    assert progress_cell(result.stdout, pr_number=577) == "?"


def test_status_reports_empty_section_when_no_markers_exist(tmp_path: Path) -> None:
    """An idle pipeline must say so rather than print an empty section."""
    repo = install_status_script(tmp_path)
    (repo / ".claude/worktrees").mkdir(parents=True)

    result = run_status(repo)

    assert result.returncode == 0
    assert "(none — no engines dispatched)" in result.stdout


def test_status_reads_the_main_checkout_marker_space_from_a_worktree(
    tmp_path: Path,
) -> None:
    """Run from a linked worktree, the dashboard still sees the real markers.

    ``git rev-parse --show-toplevel`` names the linked worktree, whose
    ``.claude/worktrees`` is empty — the dashboard would report an idle
    pipeline while engines are spending.
    """
    repo = install_status_script(tmp_path)
    subprocess.run(
        ["git", "commit", "--allow-empty", "-m", "root"],
        cwd=repo, check=True, capture_output=True,
        env={**os.environ,
             "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.com",
             "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@example.com"},
    )
    worktree_dir = repo / ".claude/worktrees/issue-592"
    worktree_dir.mkdir(parents=True)
    (worktree_dir / "dispatch.json").write_text(
        '{"pr_number":592,"stage":"implement","engine":"claude","pid":999999,'
        '"deadline":9999999999}',
        encoding="utf-8",
    )
    linked = tmp_path / "linked"
    subprocess.run(
        ["git", "worktree", "add", "-b", "wt", str(linked)],
        cwd=repo, check=True, capture_output=True,
    )

    result = run_status(repo, cwd=linked)

    assert result.returncode == 0
    assert "PR#592" in result.stdout


def test_status_lists_open_issues_at_every_pipeline_label(tmp_path: Path) -> None:
    """Issues are grouped by ai: label, not filtered to ai:available.

    The dashboard is the only place a markerless in-flight item becomes
    visible now that reconciliation never escalates one (issue #592). An issue
    stuck at ai:implementing is exactly what an operator needs to see, and an
    ai:available-only listing hides it.
    """
    repo = install_status_script(tmp_path)
    issues = (
        '[{"number":11,"title":"stuck in flight",'
        '"labels":[{"name":"ai:implementing"}]},'
        '{"number":12,"title":"under review",'
        '"labels":[{"name":"ai:reviewing"}]},'
        '{"number":13,"title":"waiting","labels":[{"name":"ai:available"}]}]'
    )
    result = run_status(repo, pages=[json.loads(issues)])

    assert result.returncode == 0
    assert re.search(r"ai:implementing\s+#11", result.stdout), result.stdout
    assert re.search(r"ai:reviewing\s+#12", result.stdout), result.stdout
    assert re.search(r"ai:available\s+#13", result.stdout), result.stdout


def test_status_resolves_foreign_remote_without_config(tmp_path, monkeypatch):
    monkeypatch.delenv("PIPELINE_REPO", raising=False)
    monkeypatch.setenv("GH_HOST", "other.example")
    repo = install_status_script(tmp_path, target_repo="elsewhere/project")
    result = run_status(repo)
    assert result.returncode == 0, result.stderr
    assert "elsewhere/project" in result.stdout
    calls = (repo.parent / "gh-calls").read_text().splitlines()
    assert len(calls) == 1
    assert "--hostname github.com" in calls[0]
    assert "repos/elsewhere/project/issues?" in calls[0]


def test_status_rejects_mismatched_override_before_interpreter_or_github(tmp_path, monkeypatch):
    repo = install_status_script(tmp_path, target_repo="elsewhere/project")
    monkeypatch.setenv("PIPELINE_REPO", "wrong/project")
    # Reaching either executable makes the ordering failure unambiguous.
    resolver = repo / ".claude/skills/tick/resolve-python.sh"
    resolver.write_text('echo INTERPRETER_CALLED >&2\nexit 42\n')
    result = run_status(repo)
    assert result.returncode == 2
    assert "upstream" in result.stderr
    assert "INTERPRETER_CALLED" not in result.stderr
    assert not (repo.parent / "gh-calls").exists()


def test_status_identifies_parked_issues_and_prs_across_all_pages(tmp_path):
    repo = install_status_script(tmp_path)
    pages = [
        [status_item(i, "unlabelled", []) for i in range(1, 101)],
        [status_item(101, "parked issue", ["bug", "ai:parked"]),
         status_item(102, "parked PR", ["ai:legacy", "ai:pause"], pr=True),
         status_item(103, "still queued", ["ai:available", "ai:legacy"]),
         status_item(104, "known hold", ["ai:needs-human-decision"], pr=True),
         status_item(105, "removed hold", ["ai:blocked"])],
    ]

    result = run_status(repo, pages=pages)

    assert result.returncode == 0, result.stderr
    assert "PARKED ITEMS" in result.stdout
    parked = result.stdout.split("PARKED ITEMS", 1)[1].split("LAST TICK", 1)[0]
    assert re.search(r"issue\s+#101\s+ai:parked", parked), parked
    assert re.search(r"PR\s+#102\s+ai:legacy, ai:pause", parked), parked
    assert re.search(r"issue\s+#105\s+ai:blocked", parked), parked
    assert "#103" not in parked and "#104" not in parked
    assert "no dispatch query selects" in parked
    calls = [call for call in (repo.parent / "gh-calls").read_text().splitlines()
             if " graphql " not in call]
    assert len(calls) == 1
    assert "--paginate" in calls[0] and "--slurp" in calls[0]
    assert "state=open" in calls[0]


def test_status_shows_planning_items_in_their_own_group(tmp_path):
    """Planning labels are vocabulary: listed as planning, never as parked.

    An interrupted approval (``ai:planned`` + ``ai:available``) keeps its
    pickup label row in the pipeline state, and its planning row shows both
    labels, so the operator sees the conflict.
    """
    repo = install_status_script(tmp_path)
    pages = [
        [status_item(i, "unlabelled", []) for i in range(1, 101)],
        [status_item(201, "approved", ["ai:planned"]),
         status_item(202, "draft", ["ai:proposed", "backlog"]),
         status_item(203, "goal", ["ai:goal"]),
         status_item(204, "half approved", ["ai:planned", "ai:available"]),
         status_item(205, "planning PR", ["ai:revised", "ai:planned"], pr=True),
         status_item(206, "queued", ["ai:available"]),
         status_item(207, "parked", ["ai:parked"])],
    ]

    result = run_status(repo, pages=pages)

    assert result.returncode == 0, result.stderr
    planning = section(result.stdout, "PLANNING ITEMS", "PARKED ITEMS")
    assert re.search(r"issue\s+#201\s+ai:planned\s+approved", planning), planning
    assert re.search(r"issue\s+#202\s+ai:proposed\s+draft", planning), planning
    assert re.search(r"issue\s+#203\s+ai:goal\s+goal", planning), planning
    assert re.search(r"issue\s+#204\s+ai:available, ai:planned\s", planning), planning
    assert re.search(r"PR\s+#205\s+ai:planned, ai:revised\s", planning), planning
    assert "#206" not in planning and "#207" not in planning
    assert "never dispatches" in planning
    parked = section(result.stdout, "PARKED ITEMS", "LAST TICK")
    assert re.search(r"issue\s+#207\s+ai:parked", parked), parked
    assert not re.search(r"#20[1-6]\b", parked), parked
    state = section(result.stdout, "PIPELINE STATE (open PRs", "PLANNING ITEMS")
    assert re.search(r"ai:available\s+#204", state), state
    assert re.search(r"ai:available\s+#206", state), state
    assert re.search(r"ai:revised\s+#205", state), state
    assert not re.search(r"ai:(goal|proposed|planned)\s", state), state


def test_status_keeps_planning_labels_in_raw_rows_when_python_is_unavailable(tmp_path):
    """Without the vocabulary the planning labels stay visible as raw rows."""
    repo = install_status_script(tmp_path)
    resolver = repo / ".claude/skills/tick/resolve-python.sh"
    resolver.write_text(
        "pr_pipeline_resolve_python() { return 1; }\n"
        "pr_pipeline_python_requirement_error() { echo 'Python unavailable' >&2; }\n"
    )

    result = run_status(repo, pages=[[status_item(201, "approved", ["ai:planned"])]])

    state = section(result.stdout, "PIPELINE STATE (open PRs", "PLANNING ITEMS")
    assert re.search(r"ai:planned\s+#201", state), state
    planning = section(result.stdout, "PLANNING ITEMS", "PARKED ITEMS")
    assert "unavailable" in planning and "Python" in planning
    assert "(none)" not in planning


@pytest.mark.parametrize("failure", ["api", "malformed"])
def test_status_reports_unavailable_items_instead_of_false_empty(tmp_path, failure):
    repo = install_status_script(tmp_path)

    result = run_status(repo, pages={"message": "bad shape"}, failure=failure)

    assert "PARKED ITEMS" in result.stdout
    parked = result.stdout.split("PARKED ITEMS", 1)[1].split("LAST TICK", 1)[0]
    assert "unavailable" in parked
    assert "(none)" not in parked
    assert "GitHub" in result.stderr
    handoffs = handed_off_section(result.stdout)
    assert "unavailable" in handoffs
    assert "(none)" not in handoffs
    assert graphql_requests(repo) == []


def test_status_shows_a_handed_off_issue_at_its_closing_pr_label(tmp_path):
    """An unlabeled issue whose PR carries the stage is not lost from view."""
    repo = install_status_script(tmp_path)
    pages = [[
        status_item(116, "Add JSON status snapshots", ["enhancement"]),
        status_item(183, "Snapshot PR", ["ai:ready-for-human"], pr=True),
        status_item(117, "Unlabeled PR handoff", []),
        status_item(184, "PR without a workflow label", ["documentation"], pr=True),
    ]]
    linkage = {116: [closing_pr(183)], 117: [closing_pr(184)]}

    result = run_status(repo, pages=pages, linkage=linkage)

    assert result.returncode == 0, result.stderr
    section = handed_off_section(result.stdout)
    assert re.search(
        r"#116\s+→ PR #183 ai:ready-for-human\s+Add JSON status snapshots", section,
    ), section
    assert re.search(r"#117\s+→ PR #184 no ai: label\s+Unlabeled PR handoff", section), section
    assert "ambiguous" not in section


def test_status_marks_an_issue_with_two_open_closing_prs_ambiguous(tmp_path):
    repo = install_status_script(tmp_path)
    pages = [[
        status_item(120, "Two competing PRs", []),
        status_item(190, "First attempt", ["ai:reviewing"], pr=True),
        status_item(191, "Second attempt", [], pr=True),
    ]]
    linkage = {120: [closing_pr(190), closing_pr(191), closing_pr(150, state="MERGED")]}

    result = run_status(repo, pages=pages, linkage=linkage)

    assert result.returncode == 0, result.stderr
    section = handed_off_section(result.stdout)
    row = next(line for line in section.splitlines() if "#120" in line)
    assert re.search(
        r"#120\s+→ ambiguous: PR #190 ai:reviewing, PR #191 no ai: label\s+Two competing PRs",
        row,
    ), row
    assert "#150" not in row


def test_status_leaves_backlog_and_labeled_issues_out_of_the_handoff_section(tmp_path):
    """Only an unlabeled issue with an open closing PR has handed off.

    An unlabeled issue whose only closing PRs are closed or merged is
    backlog, and an issue with any ai: label keeps its ordinary row even when
    a PR closes it. Neither labeled issues nor PRs are linkage candidates.
    """
    repo = install_status_script(tmp_path)
    pages = [[
        status_item(130, "Backlog idea", []),
        status_item(131, "Abandoned attempt", ["bug"]),
        status_item(13, "still queued", ["ai:available"]),
        status_item(14, "parked", ["ai:parked"]),
        status_item(199, "Closes 13", ["ai:reviewing"], pr=True),
    ]]
    linkage = {
        131: [closing_pr(160, state="CLOSED"), closing_pr(161, state="MERGED")],
        13: [closing_pr(199)],
        14: [closing_pr(199)],
    }

    result = run_status(repo, pages=pages, linkage=linkage)

    assert result.returncode == 0, result.stderr
    section = handed_off_section(result.stdout)
    assert "(none)" in section
    for number in ("#130", "#131", "#13 ", "#14 ", "#199"):
        assert number not in section, section
    assert re.search(r"ai:available\s+#13\s+still queued", result.stdout), result.stdout
    assert re.search(r"ai:reviewing\s+#199\s+Closes 13", result.stdout), result.stdout
    queries = linkage_queries(repo)
    assert len(queries) == 1
    requested = sorted(int(n) for n in re.findall(r"issue\(number: (\d+)\)", queries[0]))
    assert requested == [130, 131]
    assert label_reads(repo) == []


def test_status_reads_the_labels_of_closing_prs_outside_the_open_item_read(tmp_path):
    """A PR in another repository, or opened after the open-item read, shows its label.

    The open-item read has no labels for these PRs. The dashboard reads them
    by PR node ID in one batched GraphQL request, instead of leaving the label
    out. A PR that the open-item read listed keeps the label from that read.
    """
    repo = install_status_script(tmp_path)
    pages = [[
        status_item(140, "Fixed from a fork", []),
        status_item(141, "PR opened mid-render", []),
        status_item(142, "Fixed elsewhere", []),
        status_item(143, "Ordinary handoff", []),
        status_item(183, "Snapshot PR", ["ai:ready-for-human"], pr=True),
    ]]
    linkage = {
        140: [closing_pr(5, repository="Other-Owner_emu/other.repo-1",
                         labels=["bug", "ai:reviewing"])],
        141: [closing_pr(210, labels=["ai:implemented"])],
        142: [closing_pr(6, repository="other-owner/plain", labels=["enhancement"])],
        143: [closing_pr(183)],
    }

    result = run_status(repo, pages=pages, linkage=linkage)

    assert result.returncode == 0, result.stderr
    section = handed_off_section(result.stdout)
    assert re.search(
        r"#140\s+→ PR Other-Owner_emu/other.repo-1#5 ai:reviewing\s+Fixed from a fork", section,
    ), section
    assert re.search(r"#141\s+→ PR #210 ai:implemented\s+PR opened mid-render", section), section
    assert re.search(r"#142\s+→ PR other-owner/plain#6 no ai: label\s+Fixed elsewhere", section), section
    assert re.search(r"#143\s+→ PR #183 ai:ready-for-human\s+Ordinary handoff", section), section
    assert "not read" not in section and "other repository" not in section
    reads = label_reads(repo)
    assert len(reads) == 1
    assert sorted(reads[0]) == sorted(
        closing_pr(number, repository=repository)["id"]
        for number, repository in ((5, "Other-Owner_emu/other.repo-1"), (210, None),
                                   (6, "other-owner/plain"))
    )


def test_status_reads_closing_pr_linkage_and_labels_in_batches_not_per_issue(tmp_path):
    repo = install_status_script(tmp_path)
    pages = [
        [status_item(i, f"backlog {i}", []) for i in range(1, 101)],
        [status_item(i, f"backlog {i}", []) for i in range(101, 151)],
    ]
    linkage = {
        i: [closing_pr(1000 + i, labels=["ai:implemented"] if i == 150 else [])]
        for i in range(1, 151)
    }

    result = run_status(repo, pages=pages, linkage=linkage)

    assert result.returncode == 0, result.stderr
    queries = linkage_queries(repo)
    assert len(queries) == 2
    requested = [int(n) for q in queries for n in re.findall(r"issue\(number: (\d+)\)", q)]
    assert sorted(requested) == list(range(1, 151))
    reads = label_reads(repo)
    assert len(reads) == 2
    assert all(len(ids) <= 100 for ids in reads)
    assert sorted(node_id for ids in reads for node_id in ids) == sorted(
        closing_pr(1000 + i)["id"] for i in range(1, 151))
    section = handed_off_section(result.stdout)
    assert re.search(r"#150\s+→ PR #1150 ai:implemented", section), section
    assert re.search(r"#1\s+→ PR #1001 no ai: label", section), section


@pytest.mark.parametrize(
    "mode",
    ["api", "graphql-errors", "not-json", "missing-alias", "wrong-number",
     "truncated", "bad-node", "bad-state", "bad-id"],
)
def test_status_reports_unavailable_handoffs_when_the_linkage_read_fails(tmp_path, mode):
    repo = install_status_script(tmp_path)
    pages = [[
        status_item(116, "Handed off", []),
        status_item(183, "Snapshot PR", ["ai:ready-for-human"], pr=True),
        status_item(101, "parked issue", ["ai:parked"]),
    ]]

    result = run_status(
        repo, pages=pages, linkage={116: [closing_pr(183)]}, linkage_mode=mode,
    )

    assert result.returncode == 0
    section = handed_off_section(result.stdout)
    assert "unavailable" in section, section
    assert "(none)" not in section
    assert "#116" not in section
    assert "closing-PR linkage" in result.stderr
    assert re.search(r"ai:ready-for-human\s+#183", result.stdout), result.stdout
    parked = result.stdout.split("PARKED ITEMS", 1)[1].split("LAST TICK", 1)[0]
    assert re.search(r"issue\s+#101\s+ai:parked", parked), parked
    assert "LAST TICK AUDIT LOG" in result.stdout


@pytest.mark.parametrize(
    "repository",
    ["bad\towner/r", "owner/r\n", "owner/re po", "-owner/r", "owner/..", "owner/.",
     "own:er/r", "owner", "a/b/c"],
)
def test_status_reports_unavailable_handoffs_for_a_malformed_repository_name(tmp_path, repository):
    """A repository name outside GitHub's grammar cannot reach a tab-delimited row."""
    repo = install_status_script(tmp_path)
    pages = [[
        status_item(140, "Malformed reference", []),
        status_item(101, "parked issue", ["ai:parked"]),
    ]]

    result = run_status(
        repo, pages=pages,
        linkage={140: [closing_pr(5, repository=repository, labels=["ai:reviewing"])]},
    )

    assert result.returncode == 0
    section = handed_off_section(result.stdout)
    assert "unavailable" in section, section
    assert "(none)" not in section
    assert "#140" not in section and "Malformed reference" not in section
    assert "closing-PR linkage" in result.stderr
    assert label_reads(repo) == []
    parked = result.stdout.split("PARKED ITEMS", 1)[1].split("LAST TICK", 1)[0]
    assert re.search(r"issue\s+#101\s+ai:parked", parked), parked


@pytest.mark.parametrize(
    "mode",
    ["api", "graphql-errors", "not-json", "null-node", "not-a-pr", "wrong-id",
     "wrong-number", "missing-node", "truncated", "bad-label", "tab-label",
     "newline-label", "delete-label"],
)
def test_status_reports_unavailable_handoffs_when_the_closing_pr_label_read_fails(tmp_path, mode):
    repo = install_status_script(tmp_path)
    pages = [[
        status_item(140, "Fixed from a fork", []),
        status_item(116, "Handed off here", []),
        status_item(183, "Snapshot PR", ["ai:ready-for-human"], pr=True),
        status_item(101, "parked issue", ["ai:parked"]),
    ]]
    linkage = {
        140: [closing_pr(5, repository="other-owner/other-repo", labels=["ai:reviewing"])],
        116: [closing_pr(183)],
    }

    result = run_status(repo, pages=pages, linkage=linkage, label_mode=mode)

    assert result.returncode == 0
    section = handed_off_section(result.stdout)
    assert "unavailable" in section, section
    assert "(none)" not in section
    assert "#140" not in section and "#116" not in section
    assert "closing-PR label" in result.stderr
    assert len(label_reads(repo)) == 1
    assert re.search(r"ai:ready-for-human\s+#183", result.stdout), result.stdout
    parked = result.stdout.split("PARKED ITEMS", 1)[1].split("LAST TICK", 1)[0]
    assert re.search(r"issue\s+#101\s+ai:parked", parked), parked
    assert "LAST TICK AUDIT LOG" in result.stdout


@pytest.mark.skipif(
    sys.platform != "darwin" or not Path("/usr/bin/sandbox-exec").exists()
    or not Path("/bin/bash").exists(),
    reason="needs macOS sandbox-exec and the system bash",
)
def test_status_reads_handoffs_when_bash_cannot_create_a_here_document_file(tmp_path):
    """No temporary-file failure can turn the section into a false "(none)".

    The macOS system bash (3.2) writes each here-string to a temporary file in
    the first writable system temporary directory, or in the working directory
    when none is writable. This sandbox denies writes outside ``tmp_path``, and
    the dashboard runs from a read-only subdirectory, so any here-string in the
    dashboard's own process fails. The target resolver changes to the writable
    repository root first, so it still resolves. A batch loop fed by a
    here-string then read no linkage and printed "(none)".
    """
    repo = install_status_script(tmp_path)
    pages = [[
        status_item(116, "Handed off", []),
        status_item(183, "Snapshot PR", ["ai:ready-for-human"], pr=True),
        status_item(140, "Fixed from a fork", []),
    ]]
    linkage = {
        116: [closing_pr(183)],
        140: [closing_pr(5, repository="other-owner/other-repo", labels=["ai:reviewing"])],
    }
    install_gh_stub(repo, pages=pages, linkage=linkage)
    writable = tmp_path.resolve()
    profile = (
        "(version 1)(allow default)(deny file-write*)"
        f'(allow file-write* (subpath "{writable}") (regex #"^/dev/"))'
    )
    sandbox = ["/usr/bin/sandbox-exec", "-p", profile]
    read_only = repo / "read-only"
    read_only.mkdir()
    read_only.chmod(0o555)
    try:
        if subprocess.run([*sandbox, "/usr/bin/true"], capture_output=True).returncode != 0:
            pytest.skip("sandbox-exec cannot apply a profile in this environment")
        probe = subprocess.run(
            [*sandbox, "/bin/bash", "-c", "cat <<< probe"],
            cwd=read_only, capture_output=True, text=True,
        )
        if "cannot create temp file" not in probe.stderr:
            pytest.skip("this bash writes no temporary file for a here-string")
        result = subprocess.run(
            [*sandbox, "/bin/bash", str(repo / ".claude/skills/status/status.sh")],
            cwd=read_only, env=gh_stub_env(repo), capture_output=True, text=True,
        )
    finally:
        read_only.chmod(0o755)

    assert result.returncode == 0, result.stderr
    section = handed_off_section(result.stdout)
    assert "(none)" not in section, section
    assert re.search(r"#116\s+→ PR #183 ai:ready-for-human", section), section
    assert re.search(r"#140\s+→ PR other-owner/other-repo#5 ai:reviewing", section), section
    assert "cannot create temp file" not in result.stderr, result.stderr


def test_status_makes_no_github_write_while_reading_handoffs(tmp_path):
    """Every gh call the dashboard makes is one of its three read shapes.

    The stub refuses and records any other invocation, so a label edit, a
    REST write, or a GraphQL mutation anywhere in the render fails this test.
    The guard is exercised directly first so that silence proves something.
    """
    repo = install_status_script(tmp_path)
    pages = [[
        status_item(116, "Handed off", []),
        status_item(183, "Snapshot PR", ["ai:ready-for-human"], pr=True),
        status_item(140, "Fixed from a fork", []),
    ]]
    linkage = {
        116: [closing_pr(183)],
        140: [closing_pr(5, repository="other-owner/other-repo", labels=["ai:reviewing"])],
    }
    stub = install_gh_stub(repo, pages=pages, linkage=linkage)
    writes = repo.parent / "gh-writes"
    mutation_body = json.dumps({
        "query": "mutation($ids: [ID!]!) { addLabelsToLabelable(input: {}) { clientMutationId } }",
        "variables": {"ids": ["PR_x"]},
    })
    for argv, stdin in (
        (["issue", "edit", "116", "--add-label", "ai:reviewing"], ""),
        (["pr", "edit", "183", "--remove-label", "ai:ready-for-human"], ""),
        (["api", "--hostname", "github.com", "-X", "PATCH", "repos/o/r/issues/116"], ""),
        (["api", "--hostname", "github.com", "repos/o/r/issues?state=open",
          "--method", "POST"], ""),
        (["api", "--hostname", "github.com", "graphql", "-f", "owner=o", "-f", "name=r",
          "-f", "query=mutation { addLabelsToLabelable(input: {}) { clientMutationId } }"], ""),
        (["api", "--hostname", "github.com", "graphql", "--input", "-"], mutation_body),
    ):
        guarded = subprocess.run(
            [str(stub), *argv], env=gh_stub_env(repo), input=stdin,
            capture_output=True, text=True,
        )
        assert guarded.returncode != 0, argv
    assert len(writes.read_text().splitlines()) == 6
    writes.unlink()
    (repo.parent / "gh-calls").unlink()

    result = run_status(repo, pages=pages, linkage=linkage)

    assert result.returncode == 0, result.stderr
    section = handed_off_section(result.stdout)
    assert re.search(r"#116\s+→ PR #183 ai:ready-for-human", section), section
    assert re.search(r"#140\s+→ PR other-owner/other-repo#5 ai:reviewing", section), section
    assert not writes.exists(), writes.read_text()
    calls = (repo.parent / "gh-calls").read_text().splitlines()
    assert len(calls) == 3
    assert len(linkage_queries(repo)) == 1
    assert len(label_reads(repo)) == 1


def test_status_keeps_raw_labels_when_python_cannot_classify_parked_items(tmp_path):
    repo = install_status_script(tmp_path)
    resolver = repo / ".claude/skills/tick/resolve-python.sh"
    resolver.write_text(
        "pr_pipeline_resolve_python() { return 1; }\n"
        "pr_pipeline_python_requirement_error() { echo 'Python unavailable' >&2; }\n"
    )

    result = run_status(repo, pages=[[status_item(101, "parked issue", ["ai:parked"])]])

    assert re.search(r"ai:parked\s+#101", result.stdout), result.stdout
    assert "PARKED ITEMS" in result.stdout
    parked = result.stdout.split("PARKED ITEMS", 1)[1].split("LAST TICK", 1)[0]
    assert "unavailable" in parked and "Python" in parked


def test_status_reports_unavailable_when_vocabulary_output_is_invalid(tmp_path):
    repo = install_status_script(tmp_path)
    (repo / ".claude/skills/tick/lib/labels.py").write_text('print("invalid json")\n')

    result = run_status(repo, pages=[[status_item(101, "parked issue", ["ai:parked"])]])

    parked = result.stdout.split("PARKED ITEMS", 1)[1].split("LAST TICK", 1)[0]
    assert "unavailable" in parked
    assert "(none)" not in parked


def test_shipped_jq_programs_bind_no_jq_keyword_as_a_variable() -> None:
    """A keyword variable compiles under jq 1.7 and fails the program under 1.6.

    jq 1.6 still ships with Ubuntu 22.04 and with Anaconda, while CI's runner
    has 1.7, so running the scripts in CI cannot catch this. A failed program
    only prints a compile error in place of its section, and the dashboard
    still exits 0, so on a 1.6 host a full queue reads as empty.
    """
    repo_root = Path(__file__).resolve().parents[2]
    scripts = subprocess.run(
        ["git", "-C", str(repo_root), "ls-files", "skills/*/*.sh"],
        capture_output=True, text=True, check=True,
    ).stdout.splitlines()
    keyword_variable = re.compile(r"\$(" + "|".join(JQ_KEYWORDS) + r")\b")

    violations = [
        f"{script}:{line_no}: {line.strip()}"
        for script in scripts
        if "jq" in (text := (repo_root / script).read_text())
        for line_no, line in enumerate(text.splitlines(), start=1)
        if keyword_variable.search(line)
    ]

    assert violations == []


def test_status_displays_requests_and_evidence_without_claiming_compliance(tmp_path, tick_module):
    repo = install_status_script(tmp_path)
    log = tick_module.TickLog.open(str(repo / ".claude/worktrees/.tick-log"))
    log.log(
        pr=7, phase="harvest", stage="implement", action="engine_result_summary",
        reason="fixture", engine="claude", dispatch_id="fixture-7",
        details={"skills_used": [], "skill_usage_status": "active"},
    )
    tick_module._log_skill_context(
        tick_log=log, number=7, stage="implement", engine="claude", dispatch_id="fixture-7",
    )
    result = run_status(repo)
    assert result.returncode == 0, result.stderr
    assert "requested: definition-of-done" in result.stdout
    assert "no observation; use unknown" in result.stdout


@pytest.mark.parametrize('present', [False, True])
def test_status_separates_loop_record_from_tick_log_evidence(tmp_path, tick_module, live_engine, present):
    repo = install_status_script(tmp_path)
    root = repo / ".claude/worktrees"
    path = root / ".tick-state/loop.json"
    if present:
        pid, start = live_engine
        path.parent.mkdir(parents=True)
        path.write_text(json.dumps({
            "schema_version": 1, "invocation_id": "status-test", "pid": pid,
            "process_start_time": start, "recorded_at": time.time(),
            "host": tick_module.platform.node(),
            "scope": {"mode": "target", "targets": ["#117"]},
        }))
    before = {str(p): p.read_bytes() for p in root.rglob('*') if p.is_file()}
    result = run_status(repo)
    assert result.returncode == 0, result.stderr
    assert "LOOP PROCESS: " + ("running" if present else "unavailable") in result.stdout
    assert "record_present=" + ("true" if present else "false") in result.stdout
    assert "DISPATCH SCOPE:" in result.stdout
    assert "LAST TICK AUDIT LOG" in result.stdout
    after = {str(p): p.read_bytes() for p in root.rglob('*') if p.is_file()}
    assert after == before


def test_status_reports_a_killed_unreaped_loop_as_not_running(tmp_path, tick_module):
    """A zombie keeps its PID and start time, but it cannot run ticks."""
    process_control = tick_module.process_control
    repo = install_status_script(tmp_path)
    path = repo / ".claude/worktrees/.tick-state/loop.json"
    proc = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(120)"])
    try:
        start = process_control.get_process_start_time(proc.pid)
        assert start is not None, "cannot read the child's start time"
        path.parent.mkdir(parents=True)
        path.write_text(json.dumps({
            "schema_version": 1, "invocation_id": "zombie-test", "pid": proc.pid,
            "process_start_time": start, "recorded_at": time.time(),
            "host": tick_module.platform.node(),
            "scope": {"mode": "full", "targets": []},
        }))
        before = path.read_bytes()
        proc.kill()
        deadline = time.monotonic() + 10  # Popen.poll() would reap the zombie.
        while not (process_control.get_process_state(proc.pid) or "").startswith("Z"):
            assert time.monotonic() < deadline, "killed child never became a zombie"
            time.sleep(0.05)
        result = run_status(repo)
        assert result.returncode == 0, result.stderr
        assert "LOOP PROCESS: not_running · record_present=true · process_zombie" in result.stdout
        assert "source=readable/zombie" in result.stdout
        assert path.read_bytes() == before
    finally:
        proc.kill()
        proc.wait(timeout=10)


# --- Helpers ---


# Reserved words of the jq 1.6 lexer. jq 1.7 accepts them as `$name` bindings;
# 1.6 rejects the whole program with "unexpected <word>, expecting IDENT".
JQ_KEYWORDS = (
    "__loc__", "and", "as", "catch", "def", "elif", "else", "end", "foreach",
    "if", "import", "include", "label", "module", "or", "reduce", "then", "try",
)


def test_status_shows_the_dispatch_scope_banner_from_tick_log_evidence(tmp_path):
    repo = install_status_script(tmp_path)
    log_dir = repo / ".claude/worktrees/.tick-log"
    log_dir.mkdir(parents=True)
    now = time.time()
    (log_dir / "tick-20260101T000000-000001.jsonl").write_text("".join(json.dumps(entry) + "\n" for entry in [
        {"ts": now - 10, "pr": None, "phase": "dispatch", "stage": "all",
         "action": "only_scope_resolved", "reason": "--only #5,pr:7",
         "details": {"only": ["#5", "pr:7"], "scope": ["#5", "pr:9", "pr:7"]}},
        {"ts": now - 5, "pr": None, "phase": "summary", "stage": "",
         "action": "tick_complete", "reason": "",
         "details": {"cadence": {"next_wake_seconds": 270, "stop": False, "reason": "x"}}},
    ]))

    result = run_status(repo)

    assert result.returncode == 0, result.stderr
    banner = [line for line in result.stdout.splitlines() if line.startswith("DISPATCH SCOPE")]
    assert len(banner) == 1, result.stdout
    assert "--only #5,pr:7 (dispatch scope #5,pr:9,pr:7)" in banner[0]
    assert "log evidence active" in banner[0]
    assert result.stdout.index("DISPATCH SCOPE") < result.stdout.index("IN-FLIGHT ENGINES")


def test_status_scope_banner_reports_missing_evidence(tmp_path):
    repo = install_status_script(tmp_path)

    result = run_status(repo)

    assert result.returncode == 0, result.stderr
    assert "DISPATCH SCOPE: no tick evidence" in result.stdout


def stalled_quiet_seconds() -> float:
    """Seconds of heartbeat silence that must render ``STALLED``.

    Read from the tick lib's own threshold rather than hardcoded. That
    threshold has to keep real margin over the longest legitimate silence (a
    maxed-out tool call), so its value moves — and a fixed "20 minutes" would
    quietly slide to the working side of the boundary when it did, leaving
    these rows green while proving nothing about the stalled verdict.
    """
    sys.path.insert(0, str(TICK_LIB))
    try:
        import tick  # type: ignore[import-untyped]

        return tick.ENGINE_STALL_SECONDS + 5 * 60
    finally:
        sys.path.remove(str(TICK_LIB))


def write_stub(path: Path, content: str) -> None:
    path.write_text(content, encoding="utf-8")
    path.chmod(path.stat().st_mode | stat.S_IXUSR)


def install_status_script(tmp_path: Path, *, target_repo="test-owner/test-repo") -> Path:
    """Create a git repo holding the dashboard and the tick lib it calls.

    The lib is copied rather than stubbed because the progress column is
    rendered from ``tick.py engine-progress``: the dashboard's verdict is only
    trustworthy if these tests exercise the same classifier the watcher uses.
    The interpreter resolver comes along for the same reason — it is the tick
    skill's file, sourced across the skill boundary, so an install that dropped
    it would break the dashboard here rather than on an operator's box.
    """
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init"], cwd=repo, check=True, capture_output=True)
    subprocess.run(["git", "remote", "add", "upstream", f"https://github.com/{target_repo}"],
                   cwd=repo, check=True)
    script_dst = repo / ".claude/skills/status/status.sh"
    script_dst.parent.mkdir(parents=True)
    shutil.copy(Path(__file__).with_name("status.sh"), script_dst)
    tick_dst = repo / ".claude/skills/tick"
    tick_dst.mkdir(parents=True)
    shutil.copy(TICK_LIB.parent / "resolve-python.sh", tick_dst / "resolve-python.sh")
    shutil.copy(TICK_LIB.parent / "resolve-target.sh", tick_dst / "resolve-target.sh")
    lib_dst = tick_dst / "lib"
    lib_dst.mkdir(parents=True)
    shutil.copy(TICK_LIB / "label_store.sh", lib_dst)
    for name in os.listdir(TICK_LIB):
        if name.endswith(".py") and not name.startswith("test_"):
            shutil.copy(TICK_LIB / name, lib_dst / name)
    return repo


def dispatch_real_implementer_marker(
    tick: ModuleType, *, repo: Path, issue_number: int
) -> Path:
    """Emit one ``dispatch.json`` through ``tick.py``'s real dispatch path.

    Only the boundaries the dashboard does not depend on are stubbed: git
    (no real worktree to create), the engine subprocess and its start-time
    read, live issue pickup and the label write. Marker construction,
    deadline math and the atomic write are the production code.
    """
    wt_root = repo / ".claude/worktrees"
    wt_dir = wt_root / f"issue-{issue_number}"

    def fake_git(*args: str) -> str:
        if "worktree" in args and "add" in args:
            wt_dir.mkdir(parents=True, exist_ok=True)
            return ""
        if args == ("rev-parse", "--show-toplevel"):
            return str(repo)
        return "0" * 40

    proc = mock.MagicMock()
    proc.pid = 999999
    with (
        mock.patch.object(tick, "WT_ROOT", str(wt_root)),
        mock.patch.object(tick, "TARGET_REMOTE", "upstream"),
        mock.patch.object(tick, "TRUSTED_HEAD_REPO", "test-owner/test-repo"),
        mock.patch.object(tick, "gh_json", return_value={
            "defaultBranchRef": {"name": "main"},
        }),
        mock.patch.object(tick, "_issue_pickup", return_value=tick.Pickup(True)) as pickup,
        mock.patch.object(tick, "git", side_effect=fake_git),
        mock.patch.object(tick.pipeline, "validate_target_context"),
        mock.patch.object(tick, "relabel"),
        mock.patch("subprocess.Popen", return_value=proc),
        mock.patch.object(
            tick.process_control, "get_process_start_time", return_value=None,
        ),
    ):
        tick._dispatch_one_implementer(  # type: ignore[attr-defined]
            issue_number=issue_number,
            issue_title="status dashboard marker fixture",
            tick_log=None,
        )
    pickup.assert_called_once_with(issue_number)
    return wt_dir / "dispatch.json"


def write_marker_with_heartbeat(
    worktree_dir: Path,
    *,
    quiet_seconds: float | None,
    pid: int,
    start_time: float,
    stage: str = "implement",
    pr_number: int = 577,
    time_to_deadline: float = 25 * 60,
) -> None:
    """Write an engine marker whose progress evidence is aged on purpose.

    ``quiet_seconds`` backdates the heartbeat mtime, or omits the heartbeat
    file entirely when ``None``. ``pid``/``start_time`` are what the shared
    classifier verifies against the live process table, so callers pass a real
    process to get a proven-live row and a mismatched pair to get the
    reused-PID case.
    """
    now = time.time()
    (worktree_dir / "dispatch.json").write_text(
        json.dumps({
            "pr_number": pr_number,
            "stage": stage,
            "engine": "claude",
            "pid": pid,
            "start_time": start_time,
            "deadline": now + time_to_deadline,
        }),
        encoding="utf-8",
    )
    (worktree_dir / "result.json").write_text("", encoding="utf-8")
    if quiet_seconds is not None:
        heartbeat = worktree_dir / "heartbeat"
        heartbeat.write_text("", encoding="utf-8")
        os.utime(heartbeat, (now - quiet_seconds, now - quiet_seconds))


def run_status(
    repo: Path, *, cwd: Path | None = None, pages=None, failure=None,
    linkage=None, linkage_mode=None, label_mode=None,
) -> subprocess.CompletedProcess[str]:
    """Run the dashboard with paginated ``gh`` responses and real Python.

    ``gh`` returns the supplied pages, or an empty repository by default.
    The classifier is *not* stubbed out — the progress column's whole contract
    is that it renders what the real ``tick.py`` reports, so a stub would prove
    only that bash can print a literal. ``PR_PIPELINE_PYTHON`` pins resolution
    to the interpreter running these tests, which is known to satisfy the 3.11+
    floor where the ambient ``python3`` is not; the resolver and the marker
    classification underneath are both production code.

    ``cwd`` defaults to ``repo``; pass a linked worktree to exercise the
    marker-root anchoring. ``linkage`` maps an issue number to the closing
    PRs the GraphQL read reports (see :func:`closing_pr`); ``linkage_mode``
    and ``label_mode`` select one of the stub's failed or malformed linkage
    or closing-PR label responses.
    """
    install_gh_stub(
        repo, pages=pages, failure=failure, linkage=linkage,
        linkage_mode=linkage_mode, label_mode=label_mode,
    )
    return subprocess.run(
        ["bash", str(repo / ".claude/skills/status/status.sh")],
        cwd=cwd or repo,
        env=gh_stub_env(repo),
        check=False,
        capture_output=True,
        text=True,
    )


def install_gh_stub(
    repo: Path, *, pages=None, failure=None, linkage=None, linkage_mode=None, label_mode=None,
) -> Path:
    """Write the read-only ``gh`` stub and the payloads it serves."""
    stub_bin = repo.parent / "bin"
    stub_bin.mkdir(exist_ok=True)
    stub = stub_bin / "gh"
    write_stub(stub, f"#!{sys.executable}\n{GH_STUB}")
    (repo.parent / "gh-payload.json").write_text(
        json.dumps(pages if pages is not None else [[]]))
    (repo.parent / "gh-linkage.json").write_text(
        json.dumps({str(number): prs for number, prs in (linkage or {}).items()}))
    (repo.parent / "gh-mode.json").write_text(
        json.dumps({"failure": failure, "linkage": linkage_mode, "labels": label_mode}))
    return stub


def gh_stub_env(repo: Path) -> dict[str, str]:
    env = os.environ.copy()
    env["PATH"] = f"{repo.parent / 'bin'}:{env['PATH']}"
    env["PR_PIPELINE_PYTHON"] = sys.executable
    env["STATUS_GH_LOG"] = str(repo.parent / "gh-calls")
    env["STATUS_GH_WRITES"] = str(repo.parent / "gh-writes")
    env["STATUS_GH_PAYLOAD"] = str(repo.parent / "gh-payload.json")
    env["STATUS_GH_LINKAGE"] = str(repo.parent / "gh-linkage.json")
    env["STATUS_GH_MODE"] = str(repo.parent / "gh-mode.json")
    return env


def closing_pr(
    number: int, *, state: str = "OPEN", repository: str | None = None, labels=None,
) -> dict:
    """One closing-PR reference; ``repository`` defaults to the target repo.

    ``labels`` are the PR's label names as the GraphQL label read reports
    them. The dashboard asks for them only when the open-item read did not
    list the PR. The node ID is unique for each repository and number.
    """
    return {"id": f"PR_node_{repository or 'target'}_{number}", "number": number,
            "state": state, "repository": repository, "labels": labels or []}


def handed_off_section(stdout: str) -> str:
    return section(stdout, "HANDED-OFF ISSUES", "PLANNING ITEMS")


def graphql_requests(repo: Path) -> list[dict]:
    """Every GraphQL request the dashboard made, as query and variables, in call order."""
    requests_log = repo.parent / "gh-queries"
    if not requests_log.exists():
        return []
    return [json.loads(line) for line in requests_log.read_text().splitlines()]


def linkage_queries(repo: Path) -> list[str]:
    """The query text of every closing-PR linkage read, in call order."""
    return [request["query"] for request in graphql_requests(repo)
            if "closedByPullRequestsReferences" in request["query"]]


def label_reads(repo: Path) -> list[list[str]]:
    """The PR node IDs of every closing-PR label read, in call order."""
    return [request["variables"]["ids"] for request in graphql_requests(repo)
            if "nodes(ids:" in request["query"]]


# A ``gh`` that serves exactly the dashboard's three reads: the paginated REST
# open-item read, the GraphQL closing-PR linkage read, and the GraphQL
# closing-PR label read. Any other invocation — a label edit, a REST write, a
# GraphQL mutation, or an unknown shape — is recorded in STATUS_GH_WRITES and
# fails, so a write anywhere is visible.
GH_STUB = r"""
import json, os, re, sys

args = sys.argv[1:]
with open(os.environ["STATUS_GH_LOG"], "a") as log:
    log.write(" ".join(args) + "\n")


def refuse(reason):
    with open(os.environ["STATUS_GH_WRITES"], "a") as writes:
        writes.write(f"{reason}: {' '.join(args)}\n")
    print(f"gh stub refused a non-read call ({reason})", file=sys.stderr)
    sys.exit(1)


def raw_fields(rest):
    fields = {}
    while rest:
        if len(rest) < 2 or rest[0] != "-f" or "=" not in rest[1]:
            return None
        key, _, value = rest[1].partition("=")
        fields[key] = value
        rest = rest[2:]
    return fields


def graphql_body(rest):
    # The label read sends its whole request body on stdin.
    if rest != ["--input", "-"]:
        return None
    try:
        body = json.load(sys.stdin)
    except ValueError:
        refuse("unreadable graphql body")
    if (not isinstance(body, dict) or set(body) != {"query", "variables"}
            or not isinstance(body["variables"], dict) or set(body["variables"]) != {"ids"}):
        refuse("unexpected graphql body")
    return body


if args[:3] != ["api", "--hostname", "github.com"] or len(args) < 4:
    refuse("not a pinned gh api call")
endpoint, rest = args[3], args[4:]
with open(os.environ["STATUS_GH_MODE"]) as handle:
    mode = json.load(handle)

if endpoint == "graphql":
    body = graphql_body(rest)
    if body is None:
        fields = raw_fields(rest)
        if fields is None or set(fields) != {"owner", "name", "query"}:
            refuse("unexpected graphql arguments")
        body = {"query": fields["query"],
                "variables": {"owner": fields["owner"], "name": fields["name"]}}
    query = body["query"]
    if not isinstance(query, str) or not re.match(r"\s*query\b", query) or "mutation" in query:
        refuse("graphql mutation")
    with open(os.environ["STATUS_GH_LOG"].replace("gh-calls", "gh-queries"), "a") as log:
        log.write(json.dumps(body) + "\n")
elif not (endpoint.startswith("repos/") and "/issues?" in endpoint
          and rest == ["--paginate", "--slurp"]):
    refuse("unexpected or mutating api call")

if mode["failure"] == "api":
    print("GitHub unavailable", file=sys.stderr)
    sys.exit(1)
if endpoint != "graphql":
    with open(os.environ["STATUS_GH_PAYLOAD"]) as handle:
        sys.stdout.write(handle.read())
    sys.exit(0)

with open(os.environ["STATUS_GH_LINKAGE"]) as handle:
    linkage = json.load(handle)
read_mode = mode["labels"] if "nodes(ids:" in query else mode["linkage"]
if read_mode == "api":
    print("GraphQL unavailable", file=sys.stderr)
    sys.exit(1)
if read_mode == "not-json":
    print("<html>bad gateway</html>")
    sys.exit(0)
if read_mode == "graphql-errors":
    print(json.dumps({"data": None, "errors": [{"message": "Something went wrong"}]}))
    sys.exit(1)

if "nodes(ids:" in query:
    # Closing-PR label read: one node per requested ID, in request order.
    known = {pr["id"]: pr for prs in linkage.values() for pr in prs}
    nodes = [{"id": node_id, "number": known[node_id]["number"], "labels": {
                 "pageInfo": {"hasNextPage": False},
                 "nodes": [{"name": name} for name in known[node_id]["labels"]]}}
             for node_id in body["variables"]["ids"]]
    if read_mode == "null-node":
        nodes[0] = None
    elif read_mode == "not-a-pr":
        nodes[0] = {}
    elif read_mode == "wrong-id":
        nodes[0]["id"] = "PR_node_someone_else"
    elif read_mode == "wrong-number":
        nodes[0]["number"] += 1
    elif read_mode == "missing-node":
        nodes.pop()
    elif read_mode == "truncated":
        nodes[0]["labels"]["pageInfo"]["hasNextPage"] = True
    elif read_mode == "bad-label":
        nodes[0]["labels"]["nodes"].append({"name": 5})
    elif read_mode == "tab-label":
        nodes[0]["labels"]["nodes"].append({"name": "ai:review\tother"})
    elif read_mode == "newline-label":
        nodes[0]["labels"]["nodes"].append({"name": "ai:review\n"})
    elif read_mode == "delete-label":
        nodes[0]["labels"]["nodes"].append({"name": "ai:review\x7f"})
    print(json.dumps({"data": {"nodes": nodes}}))
    sys.exit(0)

default_repository = f"{fields['owner']}/{fields['name']}"
repository = {}
for alias, number in re.findall(r"(\w+)\s*:\s*issue\(number:\s*(\d+)\)", query):
    nodes = [{"id": pr["id"], "number": pr["number"], "state": pr["state"],
              "repository": {"nameWithOwner": pr["repository"] or default_repository}}
             for pr in linkage.get(number, [])]
    repository[alias] = {"number": int(number), "closedByPullRequestsReferences": {
        "pageInfo": {"hasNextPage": False}, "nodes": nodes}}

first = next(iter(repository))
if read_mode == "missing-alias":
    del repository[first]
elif read_mode == "wrong-number":
    repository[first]["number"] += 1
elif read_mode == "truncated":
    repository[first]["closedByPullRequestsReferences"]["pageInfo"]["hasNextPage"] = True
elif read_mode == "bad-node":
    repository[first]["closedByPullRequestsReferences"]["nodes"].append({"number": "183"})
elif read_mode == "bad-state":
    repository[first]["closedByPullRequestsReferences"]["nodes"].append(
        {"id": "PR_node_draft", "number": 9, "state": "DRAFT",
         "repository": {"nameWithOwner": default_repository}})
elif read_mode == "bad-id":
    repository[first]["closedByPullRequestsReferences"]["nodes"].append(
        {"id": "", "number": 9, "state": "OPEN",
         "repository": {"nameWithOwner": default_repository}})
print(json.dumps({"data": {"repository": repository}}))
"""


def section(stdout: str, start: str, end: str) -> str:
    """Return the dashboard text from the ``start`` heading to the ``end`` one."""
    assert start in stdout, stdout
    return stdout.split(start, 1)[1].split(end, 1)[0]


def status_item(number, title, labels, *, pr=False):
    item = {"number": number, "title": title, "labels": [{"name": name} for name in labels]}
    if pr:
        item["pull_request"] = {"url": f"https://api.github.com/repos/o/r/pulls/{number}"}
    return item


def in_flight_row(stdout: str, *, pr_number: int) -> str:
    """Return the one IN-FLIGHT ENGINES row belonging to ``pr_number``."""
    row = re.search(rf"^\s+PR#{pr_number}\b.*$", stdout, re.MULTILINE)
    assert row is not None, f"no in-flight row for PR#{pr_number} in:\n{stdout}"
    return row.group(0)


def progress_cell(stdout: str, *, pr_number: int) -> str:
    """Extract the progress column from one in-flight row.

    Read positionally rather than by substring search. ``-`` (no progress
    contract) and ``?`` (the verdict could not be produced) are different
    claims that the column documents separately, and a row already contains a
    ``-`` in its ``m-to-deadline`` field — so a substring assertion cannot
    tell the two states apart, nor either of them from a missing column.
    """
    row = in_flight_row(stdout, pr_number=pr_number)
    fields = row.split()
    assert len(fields) == 8, f"unexpected in-flight row shape: {row}"
    return fields[6]


def ttl_minutes(stdout: str, *, pr_number: int) -> int:
    """Extract the ``m-to-deadline`` column from one in-flight row."""
    row = in_flight_row(stdout, pr_number=pr_number)
    ttl = re.search(r"(-?\d+)m-to-deadline", row)
    assert ttl is not None, f"no deadline column in row: {row}"
    return int(ttl.group(1))
