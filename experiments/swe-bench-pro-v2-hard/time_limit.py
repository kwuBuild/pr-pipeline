"""The time limit of a trial. The agents apply it and the ledger checks it, so both use this file."""

import math

OFFICIAL_SEC = 3000  # Harbor's limit for every task
CAPTURE_SEC = 60  # LockedCodex keeps this part for the patch capture
OFFICIAL_AGENT_SEC = OFFICIAL_SEC - CAPTURE_SEC


def multiplier(settings: dict) -> float:
    """Harbor's factor for the agent's time, from its record of the trial's settings."""
    factor = settings.get("agent_timeout_multiplier")
    return settings.get("timeout_multiplier", 1) if factor is None else factor


def own_limit(settings: dict, official: float = OFFICIAL_SEC) -> int:
    """The seconds that the agents of this folder give a trial. The official runner knows no multiplier."""
    return int(official * multiplier(settings)) - CAPTURE_SEC


def harbor_limit(settings: dict) -> float:
    """The seconds after which Harbor itself stops any agent, as Harbor 0.22 calculates them."""
    agent = settings.get("agent") or {}
    return min(agent.get("override_timeout_sec") or OFFICIAL_SEC, agent.get("max_timeout_sec") or math.inf) * multiplier(settings)
