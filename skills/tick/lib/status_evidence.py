"""Shared read-only checks for local status evidence."""
from __future__ import annotations

import json
import math
import os
import stat
from collections.abc import Callable
from typing import Any


def regular_opener(path: str, flags: int) -> int:
    """Open controller evidence without waiting for a pipe writer.

    A path can change after discovery. Check the opened descriptor
    before giving it to the file object. Match the usual file creation mode.
    """
    fd = os.open(path, flags | os.O_NONBLOCK | os.O_NOCTTY, 0o666)
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise OSError(f"expected a regular file: {path}")
        return fd
    except BaseException:
        os.close(fd)
        raise


def timestamp(value: object) -> bool:
    """Absolute Unix seconds from the epoch through the last fraction of 9999 UTC."""
    return type(value) in (float, int) and 0 <= value < 253402300800


def entry_present(path: str | os.PathLike[str]) -> bool | None:
    """Check a failed lookup without following a possibly dangling link."""
    try:
        os.lstat(path)
    except (FileNotFoundError, NotADirectoryError):
        return False
    except OSError:
        return None
    return True


def is_symlink(path: str | os.PathLike[str]) -> bool:
    """Return whether ``path`` is a symlink. Raise when the check fails.

    Use this, not ``Path.is_symlink()``, to guard a read or a write. From
    Python 3.14 that method returns False for any OS error, so a path that
    cannot be checked passes the guard. A missing path is not a symlink.
    """
    try:
        mode = os.lstat(path).st_mode
    except (FileNotFoundError, NotADirectoryError):
        return False
    return stat.S_ISLNK(mode)


def _decode_evidence(raw: str) -> tuple[Any, bool]:
    """Reject duplicate keys and flag non-finite numbers at any depth."""
    malformed = False

    def fields(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
        result = dict(pairs)
        if len(result) != len(pairs):
            raise ValueError("duplicate evidence field")
        return result

    def numeric(token: str) -> float:
        nonlocal malformed
        value = float(token)
        if not math.isfinite(value):
            malformed = True
        return value

    value = json.loads(raw, object_pairs_hook=fields, parse_float=numeric, parse_constant=numeric)
    return value, malformed


def decode_artifact(raw: str) -> Any:
    """Require unambiguous JSON before using an artifact as evidence."""
    value, malformed = _decode_evidence(raw)
    if malformed:
        raise ValueError("non-finite evidence field")
    return value


def observe_envelope(raw: str) -> tuple[Any, bool]:
    """Give the classifier its ordinary decode and check the same bytes independently.

    Extra decoder hooks can raise even when the ordinary decoder succeeds.
    Only an exception from the first parse can prevent a harvest verdict.
    """
    envelope = json.loads(raw)
    try:
        decode_artifact(raw)
    except (ValueError, RecursionError, OverflowError):
        return envelope, True
    return envelope, False


def decode_tick_record(line: bytes) -> tuple[dict[str, Any], bool]:
    """Keep invalid numeric observations visible to the field validators.

    For example, an invalid cost becomes null without hiding a result event.
    """
    entry, malformed = _decode_evidence(line.decode("utf-8"))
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


_ACTION_COUNTS = ("launched", "harvested", "skipped", "escalated", "reverted")


def summary_fields(summary: dict[str, object]) -> tuple[dict[str, dict[str, object]], bool]:
    """Project usable tick_complete fields and check the whole summary for both readers."""
    malformed = False

    def project(source: object, rules: dict[str, Callable[[object], bool]]) -> dict[str, object]:
        nonlocal malformed
        if not isinstance(source, dict):
            malformed = True
            source = {}
        result = {}
        for key, valid in rules.items():
            value = source.get(key)
            if key in source and not valid(value):
                value, malformed = None, True
            result[key] = value
        return result

    def count(value: object) -> bool:
        return type(value) is int and 0 <= value <= 2**63 - 1

    def occupancy(value: object) -> bool:
        return value == "unknown" or (isinstance(value, str) and value.isascii() and value.isdecimal())

    def flag(value: object) -> bool:
        return value in ("true", "false", "unknown")

    details = summary.get("details", {})
    if not isinstance(details, dict):
        details, malformed = {}, True
    fields = {
        "tick_state": project(details.get("tick_state", {}), {
            "status": lambda v: v in ("ok", "FAILED", "PARTIAL"),
            "in_flight": occupancy, "queue": flag, "quiescent": flag, "held": occupancy,
        }),
        "cadence": project(details.get("cadence", {}), {
            "next_wake_seconds": count, "stop": lambda v: type(v) is bool,
            "reason": lambda v: isinstance(v, str),
        }),
        "action_counts": project(details, {key: count for key in _ACTION_COUNTS}),
    }
    # Check derive_tick_state without filling in omitted legacy observations.
    # An explicit unknown takes precedence even when the other input is busy.
    state = fields["tick_state"]
    in_flight, queue, quiescent = state["in_flight"], state["queue"], state["quiescent"]
    # Compare decimal strings without converting unbounded counts to int.
    occupied = isinstance(in_flight, str) and bool(in_flight.strip("0"))
    if fields["cadence"]["stop"] is True:
        # compute_next_wake retries unknown inputs. No stop allows queued
        # work, even if only zero occupancy and false quiescence reveal it.
        malformed |= "unknown" in (in_flight, queue, quiescent) or queue == "true"
        if quiescent == "false" and in_flight is not None and not occupied:
            malformed = True
        # A terminal target can stop with unrelated workers only at zero
        # seconds. A missing legacy interval still permits that decision.
        interval = fields["cadence"]["next_wake_seconds"]
        if isinstance(interval, int) and interval > 0:
            malformed |= occupied or quiescent == "false"
    if quiescent is not None:
        if "unknown" in (in_flight, queue):
            malformed |= quiescent != "unknown"
        else:
            busy = queue == "true" or occupied
            if in_flight is not None and queue is not None:
                malformed |= quiescent != ("false" if busy else "true")
            elif busy:
                malformed |= quiescent == "true"

    # _log_tick_summary counts distinct actions within the same log. The
    # total can also include actions that have no counter in the snapshot.
    if "total_entries" in details:
        total = details["total_entries"]
        observed = sum(n for n in fields["action_counts"].values() if type(n) is int)
        if not count(total) or total < observed:
            malformed = True
    if "reconcile_ok" in details:
        reconciled = details["reconcile_ok"]
        # A failed reconciliation ends the tick before dispatch.
        if type(reconciled) is not bool or (
            not reconciled and fields["tick_state"]["status"] in ("ok", "PARTIAL")
        ):
            malformed = True
    return fields, malformed
