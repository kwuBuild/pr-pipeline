"""The longer limit must cover the longest run that the pipeline's own settings allow."""

import subprocess
import sys
from pathlib import Path

import pytest

GLUE = Path(__file__).resolve().parents[1]
SHIPPED = (GLUE / "pr_pipeline_config.toml").read_text()
HOUR = 3600


def test_shipped_settings_need_ten_stages_of_an_hour():
    # One implementation, five reviews and the four fixes between them.
    assert 10 * HOUR < agent_seconds() < 10.5 * HOUR


def test_changed_settings_change_the_limit(tmp_path):
    config = tmp_path / "config.toml"
    config.write_text(SHIPPED.replace("[defaults]", "[defaults]\nimplementer_timeout_seconds = 7200\n"
                                      "review_timeout_seconds = 2400\nfixer_timeout_seconds = 2700")
                      .replace("max_iterations = 5", "max_iterations = 2"))
    needed = 7200 + 2 * 2400 + 2700
    assert needed < agent_seconds("--config", config) < needed + 900


@pytest.mark.parametrize("line, stages", [
    ("max_iterations = 7", 14), ("review_timeout_seconds = 7200", 15), ("fixer_timeout_seconds = 7200", 14),
    ("implementer_timeout_seconds = 7200", 11), ("max_iterations = 5", 10)])
def test_the_simulated_repositorys_own_settings_win(tmp_path, line, stages):
    """The controller prefers this section to [defaults], so the limit must too."""
    config = tmp_path / "config.toml"
    config.write_text(SHIPPED + line + "\n")  # the file ends with [repos."bench/task"]
    assert stages * HOUR < agent_seconds("--config", config) < (stages + 0.5) * HOUR


def test_longer_waits_of_the_controller_are_covered(tmp_path):
    config = tmp_path / "config.toml"
    config.write_text(SHIPPED.replace("loop_max_poll_seconds = 60", "loop_max_poll_seconds = 1800"))
    assert agent_seconds("--config", config) > 10 * HOUR + 10 * 1800


@pytest.mark.parametrize("line", ["max_iterations = 0", 'review_timeout_seconds = "1h"'])
def test_settings_that_the_controller_refuses_have_no_limit(tmp_path, line):
    config = tmp_path / "config.toml"
    config.write_text(SHIPPED + line + "\n")
    done = subprocess.run([sys.executable, GLUE / "full_limit.py", "--config", config], capture_output=True, text=True)
    assert done.returncode and not done.stdout and line.split()[0] in done.stderr


# --- Helpers ---


def agent_seconds(*args):
    """What the agent gets inside the container for the printed multiplier."""
    done = subprocess.run([sys.executable, GLUE / "full_limit.py", *args], check=True, capture_output=True, text=True)
    return float(done.stdout) * 3000 - 60
