#!/usr/bin/env python3
"""Print the --agent-timeout-multiplier that covers the longest run pr-pipeline allows.

The pipeline limits each stage and the number of review rounds. Its longest run
is one implementation, a review in every round, and a fix between two rounds.
The values are those that the controller itself resolves for the trial's settings.
A stage that is started again after a crash is not included. Standard library only.
"""

import argparse
import math
import sys
from pathlib import Path

from pipeline_settings import PIPELINE_CONFIG, effective
from time_limit import CAPTURE_SEC, OFFICIAL_SEC


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--config", type=Path, default=PIPELINE_CONFIG)
    try:
        settings = effective(parser.parse_args().config)
    except ValueError as error:
        sys.exit(str(error))

    rounds = settings.max_iterations
    wait = max(settings.loop_short_poll_seconds, settings.loop_max_poll_seconds)  # possible before each stage
    longest = (settings.implementer_timeout_seconds + rounds * settings.review_timeout_seconds
               + (rounds - 1) * settings.fixer_timeout_seconds + 2 * rounds * wait)
    print(math.ceil((longest + CAPTURE_SEC) / OFFICIAL_SEC * 10) / 10)


if __name__ == "__main__":
    main()
