"""Authorize the pipeline to maintain one existing PR in this checkout."""

from __future__ import annotations

import argparse
import os
import re
import subprocess
import sys
from pathlib import Path

import pipeline
import publication
import tick


def adopt(number: int) -> None:
    target = pipeline.resolve_target()
    config = pipeline.resolve_config(target.repo)
    if config.errors or not config.repo_configured or not config.login:
        raise ValueError(f"Check the operator configuration for {target.repo} before adoption.")
    pipeline.validate_target_context(target, cwd=Path.cwd())
    pr = tick.gh_json("pr", "view", str(number), "--json",
                      "number,state,labels,author,headRepository,isCrossRepository,headRefName,headRefOid,baseRefName",
                      repo=target.repo)
    labels = tick._pipeline_labels(pr)
    if (labels is None or pr.get("state") != "OPEN" or type(pr.get("number")) is not int
            or pr["number"] != number or not pipeline.trusted_review_candidate(
                pr, trusted_author=config.login, trusted_repo=target.repo)):
        raise ValueError(f"Cannot verify an open, trusted PR #{number} in {target.repo}.")
    if (pipeline.IN_FLIGHT_LABELS.intersection(labels)
            or os.path.lexists(Path(tick.WT_ROOT, f"pr-{number}", "dispatch.json"))):
        raise ValueError("This PR has an active dispatch. Resolve it before adoption.")
    branch, base, head = pr.get("headRefName"), pr.get("baseRefName"), pr.get("headRefOid")
    if (not isinstance(branch, str) or not tick._valid_push_head_ref(branch)
            or not isinstance(base, str) or not base or base == branch
            or not isinstance(head, str) or not re.fullmatch("[a-f0-9]{40}", head)):
        raise ValueError("Cannot verify the PR branch, base or head.")
    publication.check_branch(tick.gh_json, target.repo, branch, head)
    publication.write(publication.owner_path(tick.WT_ROOT, number),
                      publication.ownership(target, number, branch, base, head))
    print(f"Adopted {target.repo} PR #{number} ({target.remote}/{branch} at {head}). "
          "Further pipeline revisions retain permission. An outside push requires adoption again. "
          "Labels are unchanged.")


def main() -> int:
    parser = argparse.ArgumentParser(prog="pr-pipeline adopt", description=__doc__)
    parser.add_argument("pr", metavar="pr:N")
    item = tick._parse_target(parser.parse_args().pr)
    if not item or item[0] != "pr" or item[1] < 1:
        parser.error("expected pr:N with a positive PR number")
    lock = tick.TickLock(tick.TICK_LOCK_PATH)
    try:
        os.chdir(tick.repo_root())
        if not lock.acquire():
            print("adopt: Wait for the running tick or loop to stop.", file=sys.stderr)
            return tick.LOCK_HELD_EXIT_CODE
        adopt(item[1])
    except (OSError, ValueError, subprocess.CalledProcessError) as exc:
        print(f"adopt: {exc}", file=sys.stderr)
        return 1
    finally:
        lock.release()
    return 0


if __name__ == "__main__":
    sys.exit(main())
