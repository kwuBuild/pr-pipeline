"""The settings that pr-pipeline will really use in a trial.

The controller combines its shipped defaults, [defaults] and the section of the
simulated repository. This file asks the controller for the result instead of
reading the TOML file, so that a check cannot disagree with the run.
"""

from __future__ import annotations

import os
import sys
from pathlib import Path
from unittest import mock

CHECKOUT = Path(__file__).resolve().parents[2]
PIPELINE_CONFIG = Path(__file__).resolve().with_name("pr_pipeline_config.toml")
# At the end of the path, so that no module here can hide one of Harbor's.
sys.path += [str(CHECKOUT / "skills/tick/lib"), str(CHECKOUT / "validation")]
import pipeline  # noqa: E402
from github_mock import REPO  # noqa: E402


def effective(config: Path) -> pipeline.ResolvedConfig:
    """Resolve the file as the controller does. Settings that would stop the controller are an error here too."""
    with mock.patch.dict(os.environ, {"PR_PIPELINE_CONFIG": str(config.resolve())}):
        found = pipeline.resolve_config(REPO)
    if found.errors:
        raise ValueError(f"pr-pipeline refuses {config.name}: " + "; ".join(found.errors))
    return found
