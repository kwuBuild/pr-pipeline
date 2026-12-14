"""Shared read-only checks for local status evidence."""
from __future__ import annotations

import json
import math
import os
from typing import Any


def entry_present(path: str | os.PathLike[str]) -> bool | None:
    """Check a failed lookup without following a possibly dangling link."""
    try:
        os.lstat(path)
    except (FileNotFoundError, NotADirectoryError):
        return False
    except OSError:
        return None
    return True


def decode_tick_record(line: bytes) -> tuple[dict[str, Any], bool]:
    """Reject ambiguous records. Flag invalid numbers even in unprojected fields.

    Keep non-finite values visible to the field validators. For example, an
    invalid cost becomes null without hiding the rest of a result event.
    """
    malformed = False

    def unique(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
        result = dict(pairs)
        if len(result) != len(pairs):
            raise ValueError("duplicate tick record field")
        return result

    def numeric(token: str) -> float:
        nonlocal malformed
        value = float(token)
        if not math.isfinite(value):
            malformed = True
        return value

    entry = json.loads(line.decode("utf-8"), object_pairs_hook=unique,
                       parse_float=numeric, parse_constant=numeric)
    if not isinstance(entry, dict):
        raise ValueError("expected a tick record")
    ts, action, item = entry.get("ts"), entry.get("action"), entry.get("pr")
    if (type(ts) not in (int, float) or not 0 <= ts <= 253402300799
            or not isinstance(action, str) or not action.strip()
            or not isinstance(entry.get("details", {}), dict)
            or entry.get("stage", "") not in ("", "all", "implement", "review", "fix")
            or (item is not None and (type(item) is not int or not 0 < item <= 2**63 - 1))):
        raise ValueError("malformed tick record")
    if any(entry.get(key) is not None and not isinstance(entry[key], str)
           for key in ("phase", "reason", "engine", "dispatch_id")):
        malformed = True
    return entry, malformed
