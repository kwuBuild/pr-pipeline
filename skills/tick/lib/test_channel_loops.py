"""A verified update changes the next loop, never the one that is running."""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
from pathlib import Path

import pytest

from test_only_smoke import calls, items, log_entries, only_repo, write_items  # noqa: F401
from test_smoke_loop import cadence_lines, wait_for, write_peer

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from test_channels import World, executable, git, template  # noqa: E402, F401


@pytest.fixture
def edge(template, tmp_path, only_repo):  # noqa: F811
    """The loop smoke repository, driven by a launcher that selected edge."""
    repo, loop_env = only_repo
    channel_root = tmp_path / "channel"
    channel_root.mkdir()
    world = World(template, channel_root)
    world.config.write_text(Path(loop_env["PR_PIPELINE_CONFIG"]).read_text())
    shims = Path(loop_env["PATH"].split(os.pathsep)[0])
    # Channel reads go to the upstream shims; everything else is the loop's.
    for name, pattern, upstream in (
        ("gh", "*repos/kwuBuild/pr-pipeline/*", world.bin / "gh"),
        ("git", "*channels/revisions/.staging-*", loop_env["LOOP_TEST_GIT"]),
    ):
        (shims / name).rename(shims / f"loop-{name}")
        executable(shims / name, f'#!/bin/bash\ncase "$*" in {pattern}) exec "{upstream}" "$@" ;; esac\n'
                                 f'exec "{shims}/loop-{name}" "$@"\n')
    # The dashboard's own queue read is outside the loop shim's contract.
    loop_gh = (shims / "gh").read_text().replace("esac\n", 'esac\n[[ "$*" == *"issues?state=open"* ]] '
                                                 "&& { echo '[[]]'; exit 0; }\n", 1)
    executable(shims / "gh", loop_gh)
    executable(shims / "claude-loop", (shims / "claude").read_text())
    executable(shims / "claude", f'#!/bin/bash\n[[ "$1" == plugin ]] && exec "{world.bin}/claude" "$@"\n'
                                 f'exec "{shims}/claude-loop" "$@"\n')
    world.env = {**{key: value for key, value in world.env.items() if key.startswith("G")},
                 **loop_env, "HOME": str(world.home), "PR_PIPELINE_PYTHON": sys.executable}
    del world.env["PR_PIPELINE_CONFIG"]
    world.first = repo
    return world


def test_running_loop_and_its_helpers_keep_their_revision_while_the_next_loop_updates(edge):
    repo = edge.first
    write_items(repo, {"issue:5": ["ai:available"], "issue:6": ["ai:available"], "issue:8": ["ai:available"]})
    record = repo / ".claude/worktrees/.tick-state/loop.json"
    first = edge.head()
    used = edge.pipeline("channel", "use", "edge")
    assert used.returncode == 0, used.stderr
    config = edge.config.read_bytes()

    # The next revision cannot serve this loop's requests, so a helper that
    # follows the channel instead of the loop fails here.
    module = edge.upstream / "skills/tick/lib/tick.py"
    working = module.read_text()
    module.write_text(working.replace("def _cmd_enqueue(argv: list[str]) -> int:\n",
                                      'def _cmd_enqueue(argv: list[str]) -> int:\n    raise SystemExit("later")\n'))
    with loop(edge, "#5") as (proc, stderr):
        wait_for(lambda: cadence_lines(stderr), proc, stderr, 60)
        assert json.loads(record.read_text())["revision"] == first
        second = edge.publish("second")
        updated = edge.pipeline("update")
        assert updated.returncode == 0, updated.stderr
        shown = edge.version()
        assert (shown["revision"], shown["loop_revision"]) == (second, first)

        dashboard = edge.pipeline("status").stdout
        assert f"revision {first} · new loops use edge {second}" in dashboard
        # The helpers need the loop's copy, not the one that a new loop would use.
        selected = edge.store / "revisions" / second
        selected.rename(edge.root / "moved")
        added = edge.pipeline("enqueue", "#6")
        assert added.returncode == 0, added.stderr
        assert "#6 added to the running loop" in added.stdout
        assert '"event": "launch"' in edge.pipeline("events", "--json").stdout
        assert edge.pipeline("monitor", "--help").returncode == 0
        dashboard = edge.pipeline("status").stdout
        assert re.search(rf"REVISION: .*{first}.*cannot run.*{second} is missing", dashboard), dashboard
        (edge.root / "moved").rename(selected)
        assert json.loads(record.read_text())["revision"] == first

        (repo / "engine-exit").touch()
        assert proc.wait(timeout=90) == 0, stderr.read_text()
    assert engine_roots(repo) == [str(edge.store / "revisions" / first)] * 2
    assert items(repo)["issue:8"] == ["ai:available"], "the queue is not part of an update"

    module.write_text(working)
    third = edge.publish("third")
    (repo / "engine-exit").unlink()
    with loop(edge, "#8") as (proc, stderr):
        wait_for(lambda: cadence_lines(stderr), proc, stderr, 60)
        assert f"activated edge revision {third}" in stderr.read_text()
        assert json.loads(record.read_text())["revision"] == third
        (repo / "engine-exit").touch()
        assert proc.wait(timeout=90) == 0, stderr.read_text()
    assert engine_roots(repo)[2:] == [str(edge.store / "revisions" / third)]
    assert edge.config.read_bytes() == config
    assert not (repo / "unexpected").exists(), (repo / "unexpected").read_text()


def test_a_failed_target_lookup_launches_no_engine(edge):
    """Another lookup can succeed a moment later. The first one must not choose edge."""
    repo = edge.first
    write_items(repo, {"issue:5": ["ai:available"]})
    assert edge.pipeline("channel", "use", "edge").returncode == 0
    assert edge.pipeline("channel", "use", "stable", "--repo", "example/loop").returncode == 0
    shim = Path(edge.env["PATH"].split(os.pathsep)[0]) / "git"
    working = shim.read_text()
    executable(shim, working.replace("#!/bin/bash\n", '#!/bin/bash\nif [[ "$*" == remote && ! -e '
                                     f'"{edge.root}/failed" ]]; then touch "{edge.root}/failed"; exit 1; fi\n'))
    refused = edge.pipeline("tick", "--only", "#5")
    assert (edge.root / "failed").exists() and refused.returncode == 3, refused
    assert items(repo)["issue:5"] == ["ai:available"]
    assert not list(repo.glob(".claude/worktrees/*/dispatch.json")) and engine_roots(repo) == []

    # Without its own choice, the same repository starts on the default.
    assert edge.pipeline("channel", "unset", "--repo", "example/loop").returncode == 0
    started = edge.pipeline("tick", "--only", "#5")
    assert started.returncode == 0, started.stderr
    assert items(repo)["issue:5"] == ["ai:implementing"]
    assert engine_roots(repo) == [str(edge.store / "revisions" / edge.head())]


def test_a_target_cannot_name_the_code_that_its_helpers_run(edge):
    """The loop record is target state. An unknown revision must select nothing."""
    assert edge.pipeline("channel", "use", "edge").returncode == 0
    planted = edge.store / "revisions" / ("e" * 40)
    (planted / "skills/tick/lib").mkdir(parents=True)
    (planted / "skills/tick/lib/tick.py").write_text("print('{\"state\": \"running\"}')\n")
    record = edge.first / ".claude/worktrees/.tick-state/loop.json"
    record.parent.mkdir(parents=True)
    for revision in ("e" * 40, f"../../{'e' * 40}", 7, None):
        record.write_text(json.dumps({"revision": revision}))
        assert edge.version()["loop_revision"] is None
        assert "REVISION: edge" in edge.pipeline("status").stdout


@pytest.mark.parametrize("problem", ["malformed", "unreadable"])
def test_failed_selection_read_stops_before_a_later_repair(edge, problem):
    repo = edge.first
    write_items(repo, {"issue:5": ["ai:available"]})
    assert edge.pipeline("channel", "use", "stable", "--repo", "example/loop").returncode == 0
    good = edge.root / "good"
    edge.config.rename(good)
    if problem == "malformed":
        edge.config.write_text("[")
    else:
        edge.config.mkdir()  # A read error even as root.
    shim = Path(edge.env["PATH"].split(os.pathsep)[0]) / "codex"
    executable(shim, f"""#!/bin/bash
if [[ -f "{good}" ]]; then
  if [[ -d "{edge.config}" ]]; then rmdir "{edge.config}"; fi
  mv "{good}" "{edge.config}"
fi
echo 'codex-cli 0.180.0'
""")
    refused = edge.run(["bash", edge.plugin / "skills/tick/tick.sh", "--only", "#5"])
    assert refused.returncode == 3 and "tick-state: status=FAILED" in refused.stderr, refused
    assert [row["action"] for row in log_entries(repo)] == [
        "tick_scope_requested", "startup_config_invalid", "tick_complete"]
    assert good.exists() and items(repo)["issue:5"] == ["ai:available"]
    assert not list(repo.glob(".claude/worktrees/*/dispatch.json")) and engine_roots(repo) == []


@pytest.mark.parametrize("flags", [[], ["--loop"]])
def test_dispatch_must_use_the_target_checked_before_startup(edge, flags):
    repo = edge.first
    edge.env.pop("PIPELINE_REPO")
    write_items(repo, {"issue:5": ["ai:available"]})
    edge.config.write_text(edge.config.read_text() + '\n[repos."example/original"]\nbase_ref="main"\n')
    git(repo, "remote", "set-url", "origin", "https://github.com/example/original.git")
    assert edge.pipeline("channel", "use", "edge").returncode == 0
    assert edge.pipeline("channel", "use", "stable", "--repo", "example/loop").returncode == 0
    shim = Path(edge.env["PATH"].split(os.pathsep)[0]) / "codex"
    executable(shim, """#!/bin/bash
"$LOOP_TEST_GIT" remote set-url origin https://github.com/example/loop.git
echo 'codex-cli 0.180.0'
""")
    (repo / "engine-exit").touch()
    refused = edge.pipeline("tick", *flags, "--only", "#5")
    assert edge.version()["channel"] == "stable"
    assert refused.returncode == 3 and "target" in refused.stderr and "example/original" in refused.stderr, refused
    assert items(repo)["issue:5"] == ["ai:available"]
    assert not list(repo.glob(".claude/worktrees/*/dispatch.json")) and engine_roots(repo) == []


# --- Helpers ---


class loop:
    def __init__(self, world, scope: str) -> None:
        self.world, self.scope = world, scope
        self.stderr = world.first / f"loop-{scope.strip('#')}.stderr"

    def __enter__(self):
        with self.stderr.open("w") as log:
            self.proc = subprocess.Popen(
                [self.world.launcher, "tick", "--loop", "--only", self.scope],
                cwd=self.world.first, env=self.world.env, stdout=log, stderr=log)
        return self.proc, self.stderr

    def __exit__(self, *_):
        (self.world.first / "engine-exit").touch()
        if self.proc.poll() is None:
            self.proc.kill()
            self.proc.wait()


def engine_roots(repo: Path) -> list[str]:
    """The install whose skills each launched implementer loaded."""
    return [call[call.index("--plugin-dir") + 1] for call in calls(repo)
            if call[0] == "claude" and "--plugin-dir" in call]
