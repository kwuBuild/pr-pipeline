"""Read retained local pipeline events without calling GitHub or a model."""
from __future__ import annotations

import argparse
import contextlib
import datetime as dt
import hashlib
import json
import math
import os
import re
import stat
import sys
import tempfile
import time
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any, BinaryIO

if __name__ == "__main__":
    sys.dont_write_bytecode = True
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tick" / "lib"))
from status_evidence import decode_tick_record, entry_present, summary_fields

MAX_LINE_BYTES = 1024 * 1024
POLL_SECONDS = 1
HISTORY_NOTICE = "Retained local history only; earlier or other-host events and issue/PR linkage may be unavailable."
EMPTY_NOTICE = "no retained tick logs found; history is unavailable"
STARTUP_FAILURES = {
    "startup_failed", "startup_probe_failed", "startup_config_invalid",
    "startup_labels_invalid", "startup_repo_unconfigured", "startup_target_invalid",
    "startup_target_unconfigured", "startup_revision_stale",
}
SETTING_SOURCES = (
    "cli", "repository", "defaults", "packaged", "implementer",
    "codex_config", "pipeline_fallback", "provider_default", "first_review",
)
FIXER_CONFIRMATIONS = {
    "fixer_confirmation_delayed": "Git confirmed the push. GitHub PR head confirmation is delayed.",
    "fixer_confirmation_recovered": "GitHub confirmed the published head.",
}
KINDS = {
    **{action: action for action in FIXER_CONFIRMATIONS},
    "launch": "launch", "model_resolved": "_model", "engine_result_summary": "result",
    "reviewer_skill_observation": "result", "pr_handoff": "pr_handoff",
    "review_handoff": "review_handoff", "revision_handoff": "revision_handoff",
    "revert_confirmed": "requeued", "held_result_published": "held_result_published",
    "transient_revert": "retry", "cooldown_skip": "cooldown",
    "engine_stalled": "stalled", "notify_terminal_label": "terminal",
    "mission_control_ready": "mission_control", "mission_control_failed": "mission_control",
    "loop_quiescent_stop": "stopped", "loop_target_stop": "stopped", "loop_only_stop": "stopped",
    # An escalation decision is logged before its action runs and can be
    # cancelled. It only lends its reason to the confirmed terminal label.
    "escalate": "_escalation", "kill_escalate": "_escalation",
    "kill_failed": "attention", "escalation_comment_retry": "attention",
    "corrupt_marker_escalate": "attention", "terminal_label_failed": "attention",
    "label_convergence_unverified": "attention",
    "fixer_confirmation_blocked": "attention",
    "tick_crash": "crash",
    **{action: "startup_failure" for action in STARTUP_FAILURES},
}
RECOVERIES = {"requeued", "held_result_published"}
# --milestones emits only these kinds, and ends after a loop-ending kind.
MILESTONES = {
    *FIXER_CONFIRMATIONS,
    "launch", "terminal", "held_result_published", "attention", "stalled",
    "mission_control", "stopped", "startup_failure", "crash",
}
LOOP_ENDING = {"stopped", "startup_failure", "crash"}
ATTENTION = {
    "kill_failed": "engine termination failed",
    "escalation_comment_retry": "escalation not yet published",
    "corrupt_marker_escalate": "corrupt dispatch marker",
    "terminal_label_failed": "terminal label not applied",
    "label_convergence_unverified": "terminal label not confirmed",
    "fixer_confirmation_blocked": "cannot verify the published fix",
}
ATTEMPT_EVENTS = RECOVERIES | {
    *FIXER_CONFIRMATIONS,
    "launch", "result", "pr_handoff", "review_handoff", "revision_handoff", "retry", "stalled",
}
EPISODE_ENDS = RECOVERIES | {"launch", "pr_handoff", "review_handoff", "revision_handoff", "terminal"}
NEEDS_HUMAN = "ai:needs-human-decision"
TERMINAL_LABELS = {NEEDS_HUMAN, "ai:ready-for-human", "ai:max-iterations"}
CURSOR_VERSION = 1


def clean(value: object) -> str:
    """Bound display fields and remove terminal control characters."""
    return "".join(c if c.isprintable() else " " for c in value)[:240] if isinstance(value, str) else ""


def number(value: object, maximum: float = 253402300799) -> int | float | None:
    if type(value) in (int, float) and 0 <= value <= maximum and math.isfinite(value):
        return value
    return None


def identity(value: object) -> int | None:
    return value if type(value) is int and 0 < value <= 2**63 - 1 else None


def count(value: object) -> int | None:
    """Keep absent or malformed observations unknown, including booleans."""
    return value if type(value) is int and 0 <= value <= 2**63 - 1 else None


def timestamp(value: object) -> str:
    numeric = number(value)
    return dt.datetime.fromtimestamp(numeric, dt.timezone.utc).isoformat(timespec="seconds") if numeric is not None else "unknown"


def normalize(entry: dict[str, Any], event_id: str, repo: str) -> tuple[dict[str, Any] | None, bool]:
    """Project a decoded record and report invalid optional observations."""
    action = entry["action"]
    if action == "tick_complete":
        _, malformed = summary_fields(entry)
        return None, malformed
    kind = KINDS.get(action)
    if kind is None:
        return None, False
    details = entry.get("details", {})
    item = entry.get("pr")
    stage = clean(entry.get("stage"))
    if stage not in {"implement", "review", "fix", ""}:
        raise ValueError("malformed stage")
    # Only repository-wide events may reach every target. The common record
    # decoder checks a supplied number, but item events also require one.
    if kind in {"startup_failure", "crash", "stopped", "mission_control"}:
        entity, item = "pipeline", None
    elif item is None:
        raise ValueError("missing item identity")
    else:
        entity = "issue" if stage == "implement" else "pr"
    # Convergence also serves nonterminal handoffs. Only terminal targets
    # enter the milestone feed, and an unreadable confirmation proves neither
    # that the label landed nor that the item kept its earlier label.
    if (action == "label_convergence_unverified"
            and clean(details.get("target_label")) not in TERMINAL_LABELS):
        return None, False
    confirmed_stage = {"pr_handoff": "implement", "review_handoff": "review", "revision_handoff": "fix"}.get(kind)
    if confirmed_stage and stage != confirmed_stage:
        raise ValueError("malformed handoff identity")
    if kind in {"review_handoff", "revision_handoff", "terminal"} and not clean(details.get("label")):
        raise ValueError("malformed transition label")
    if kind == "attention" or kind in RECOVERIES:
        # A missing or null optional identity uses the stage as before.
        recorded = details.get("entity")
        if isinstance(recorded, (list, dict)):
            raise ValueError("malformed item identity")
        if recorded in ("pr", "issue"):
            entity = recorded
    if kind == "terminal":
        terminal_entity = details.get("entity")
        if not isinstance(terminal_entity, str) or terminal_entity not in {"pr", "issue"}:
            raise ValueError("malformed terminal identity")
        entity = terminal_entity
    data: dict[str, Any] = {}
    malformed = False

    def optional_text(value: object) -> str | None:
        nonlocal malformed
        if value is not None and not isinstance(value, str):
            malformed = True
        return clean(value) or None

    actor = {"implement": "implementer", "review": "reviewer", "fix": "fixer"}.get(stage, "engine")
    if kind in {"launch", "_model"}:
        data = {"model": optional_text(details.get("model")), "effort": optional_text(details.get("effort"))}
        for field in ("model_source", "effort_source"):
            if details.get(field) in SETTING_SOURCES:
                data[field] = details[field]
        if stage == "review" and type(details.get("delegation_allowed")) is bool:
            data["delegation_allowed"] = details["delegation_allowed"]
            if details.get("workspace") in ("disposable", "read-only", "automatic-approval"):
                data["workspace"] = details["workspace"]
            if details.get("review_reason") in (
                "standard", "first_ai_review", "trusted_review", "prior_or_uncertain_launch",
                "explicit_effort", "unsupported_model", "read-only", "automatic-approval",
            ):
                data["review_reason"] = details["review_reason"]
        message = f"{actor} launched" if kind == "launch" else "model resolved"
    elif kind in FIXER_CONFIRMATIONS:
        if stage != "fix":
            raise ValueError("malformed fixer confirmation identity")
        message = FIXER_CONFIRMATIONS[kind]
    elif kind == "result":
        usage = details.get("usage")
        if not isinstance(usage, dict):
            malformed = usage is not None
            usage = {}
        cost = usage.get("reported_cost")
        reported_cost = None
        if isinstance(cost, dict) and cost.get("unit") == "USD" and number(cost.get("amount"), 1e12) is not None:
            reported_cost = {"amount": cost["amount"], "unit": "USD"}
        data = {"reported_cost": reported_cost, "duration_ms": number(details.get("duration_ms"), 2**63 - 1),
                "usage_status": optional_text(usage.get("status")) or "unavailable",
                "proposed_action": optional_text(details.get("harvest_action"))}
        for key in ("input_tokens", "cached_input_tokens", "output_tokens"):
            data[key] = count(usage.get(key))
            malformed |= usage.get(key) is not None and data[key] is None
        malformed |= cost is not None and reported_cost is None
        if stage == "review" and "observed_subagents" in details:
            seen = count(details["observed_subagents"])
            data["observed_subagents"] = seen
            malformed |= details["observed_subagents"] is not None and seen is None
            data["subagent_usage"] = "unknown"
        message = f"{actor} result reported"
    elif kind == "pr_handoff":
        issue, pr = identity(details.get("issue_number")), identity(details.get("pr_number"))
        if issue != item or issue is None or pr is None or type(details.get("created")) is not bool:
            raise ValueError("malformed PR linkage")
        data = {"issue_number": issue, "pr_number": pr, "created": details["created"]}
        verb = "opened" if data["created"] else "linked"
        message = f"PR #{pr} {verb}; implementation handoff confirmed"
    elif kind in {"review_handoff", "revision_handoff"}:
        data = {"label": clean(details.get("label")), "outcome": optional_text(details.get("outcome")),
                "head_sha": optional_text(details.get("head_sha"))}
        if kind == "review_handoff":
            data.update(rounds=count(details.get("rounds")),
                        max_iterations=count(details.get("max_iterations")))
            findings = details.get("finding_counts")
            severities = ("blocker", "major", "minor")
            data["finding_counts"] = (
                {severity: findings[severity] for severity in severities}
                if isinstance(findings, dict)
                and all(count(findings.get(severity)) is not None for severity in severities)
                else None
            )
        message = f"{'review' if kind == 'review_handoff' else 'revision'} handoff confirmed: {data['label']}"
    elif kind == "requeued":
        data = {"reason": optional_text(entry.get("reason")),
                "from_label": optional_text(details.get("from_label")),
                "to_label": optional_text(details.get("to_label"))}
        message = "requeued"
        if data["to_label"]:
            message += f" to {data['to_label']}"
        if data["reason"]:
            message += f": {data['reason']}"
    elif kind == "held_result_published":
        data = {"outcome": optional_text(details.get("outcome"))}
        message = "held result published"
        if data["outcome"]:
            message += f": {data['outcome']}"
    elif kind in {"retry", "cooldown"}:
        data = {"domain": optional_text(details.get("domain")),
                "failure_class": optional_text(details.get("failure_class")),
                "cooldown_until": number(details.get("cooldown_until"))}
        message = "retry queued" if kind == "retry" else "dispatch waiting on cooldown"
        if data["failure_class"]:
            message += f": {data['failure_class']}"
        message += f"; retry after {timestamp(data['cooldown_until'])}"
    elif kind == "stalled":
        data = {"progress_age_seconds": number(details.get("progress_age_seconds")),
                "seconds_to_deadline": number(details.get("seconds_to_deadline"))}
        message = f"{actor} stalled"
        if data["progress_age_seconds"] is not None:
            message += f": no output for {data['progress_age_seconds']:g}s"
        if data["seconds_to_deadline"] is not None:
            message += f"; {data['seconds_to_deadline']:g}s to deadline"
    elif kind == "terminal":
        # The reader sets the reason from the same tick's escalation decision.
        data = {"label": clean(details.get("label")), "reason": None}
        if data["label"] == "ai:max-iterations":
            data.update(rounds=count(details.get("rounds")),
                        max_iterations=count(details.get("max_iterations")))
        message = f"terminal label: {data['label']}"
    elif kind == "attention":
        data = {"reason": clean(entry.get("reason")), "source_action": action}
        if action == "label_convergence_unverified":
            # Include the target in both the message and the episode signature.
            data["reason"] = clean(f"{details['target_label']}: {data['reason']}")
        message = f"needs attention: {ATTENTION[action]}"
        if data["reason"]:
            message += f": {data['reason']}"
    elif kind == "mission_control":
        data = {"url": optional_text(details.get("url")), "reason": clean(entry.get("reason"))}
        message = (f"Mission Control: {data['url']}" if data["url"]
                   else f"Mission Control did not start: {data['reason'] or 'unknown reason'}")
    elif kind == "_escalation":
        data = {"reason": clean(entry.get("reason"))}
        message = ""
    else:
        data = {"reason": clean(entry.get("reason")), "source_action": action}
        message = {"stopped": "loop stopped", "startup_failure": "startup failed", "crash": "tick crashed"}[kind]
        if data["reason"]:
            message += f": {data['reason']}"
    # Missing or explicitly null observations are normal in older logs.
    # A supplied value that failed projection still makes history incomplete.
    malformed |= any(data[key] is None and details.get(key) is not None for key in (
        "duration_ms", "rounds", "max_iterations", "finding_counts", "cooldown_until",
        "progress_age_seconds", "seconds_to_deadline",
    ) if key in data)
    dispatch_id = clean(entry.get("dispatch_id")) or None
    if kind in RECOVERIES and dispatch_id == "unknown":
        dispatch_id = None  # _read_dispatch_id's archive fallback is not an attempt ID.
    event = {"schema_version": 1, "id": event_id, "repo": repo, "ts": entry["ts"],
             "event": kind, "entity": entity, "number": item, "stage": stage,
             "engine": clean(entry.get("engine")) or None,
             "dispatch_id": dispatch_id,
             "details": data, "message": message}
    return event, malformed


@dataclass
class Cursor:
    identity: tuple[int, int]
    generation: int = 0  # Distinguishes record IDs even on healthy inode reuse.
    offset: int = 0
    dropping: bool = False
    partial: bool = False
    modified: tuple[int, int] | None = None
    digest: Any = field(default_factory=hashlib.sha256)
    events: list[dict[str, Any]] = field(default_factory=list)
    oldest_at: int | float | None = None
    incomplete: bool = False
    # From a milestone cursor: records before ``delivered`` were already
    # reported, except those at the ``undelivered`` offsets.
    delivered: int = 0
    undelivered: frozenset[int] = frozenset()
    expected: bytes | None = None  # Prefix digest from disk, before the first scan.

    def matches_prefix(self, stream: BinaryIO, size: int, *, unchanged: bool) -> bool:
        """Check the bytes already read, including after truncate-and-regrow."""
        if size < self.offset:
            return False
        if unchanged:
            return True
        digest = hashlib.sha256()
        remaining = self.offset
        while remaining:
            chunk = stream.read(min(remaining, 65536))
            if not chunk:
                return False
            digest.update(chunk)
            remaining -= len(chunk)
        expected = self.expected if self.expected is not None else self.digest.digest()
        return digest.digest() == expected


class EventReader:
    """Incrementally read complete lines; retain only the current log window."""

    def __init__(self, log_dir: Path, repo: str, target: tuple[str, int] | None = None,
                 *, snapshots: bool = False):
        self.log_dir, self.repo, self.target = log_dir, repo, target
        self.snapshots = snapshots
        self.files: dict[Path, Cursor] = {}
        self.consumed: set[str] = set()
        self.warnings: dict[str, str | None] = {}
        self.notices: list[str] | None = None
        self.absent = False
        self.reading_log: str | None = None
        self.vanished: list[str] = []
        self.last_successful_poll_at: float | None = None
        # Older version 1 milestone cursors stored identities without log names.
        self.unnamed: dict[tuple[int, int], Cursor] = {}

    def warn(self, text: str) -> None:
        if text not in self.warnings:
            if self.notices is None:
                print(f"events: {text}", file=sys.stderr, flush=True)
            else:
                self.notices.append(text)
            self.warnings[text] = self.reading_log

    def report_health(self, error: OSError | None = None, *, snapshot_size: int | None = None) -> None:
        """Keep JSON stdout exclusively for version 1 domain events."""
        now = time.time()
        failure = None
        if error is None:
            self.last_successful_poll_at = now
        else:
            failure = {"source_log": self.reading_log, "error": type(error.__cause__ or error).__name__}
            self.warn("history unavailable: cannot read retained tick logs")
        pending = sorted(p.name for p, c in self.files.items() if not c.offset or c.partial or c.dropping)
        incomplete = sorted(self.vanished + [p.name for p, c in self.files.items() if c.incomplete])
        oldest = min((c.oldest_at for c in self.files.values() if c.oldest_at is not None),
                     default=None)
        if failure:
            # No consistent retained window for this poll. Keep cursors for retry.
            status, oldest, pending, incomplete = "unreadable", None, [], []
        elif incomplete:
            status = "degraded"
        elif pending:
            status = "pending"
        elif oldest is None:
            status = "absent" if self.absent else "empty"
        else:
            status = "ok"
        print(json.dumps({
            "schema_version": 1, "record_type": "reader_health", "repo": self.repo,
            "status": status, "observed_at": now,
            "last_successful_poll_at": self.last_successful_poll_at,
            "history_complete": status == "ok", "oldest_retained_at": oldest,
            "incomplete_logs": incomplete, "pending_logs": pending,
            "read_failure": failure, "notices": self.notices,
            **({"snapshot_size": snapshot_size} if snapshot_size is not None else {}),
        }, allow_nan=False), file=sys.stderr, flush=True)
        self.notices = []

    def read(self, path: Path, known: dict[tuple[int, int], Cursor],
             delivered: set[str]) -> Cursor | None:
        """Stage this file without advancing the last successful poll."""
        try:
            try:
                opened = path.open("rb")
            except FileNotFoundError:
                if entry_present(path) is not False:
                    raise  # An unresolved link or failed lookup cannot prove pruning.
                self.vanished.append(path.name)
                return None
            with opened as stream:
                stat = os.fstat(stream.fileno())
                file_identity = (stat.st_dev, stat.st_ino)
                modified = (stat.st_mtime_ns, stat.st_ctime_ns)
                previous = self.files.get(path)
                # Follow renames only when the consumed prefix still matches.
                # Unchanged files at the same path need no rehash or parse.
                cursor = known.get(file_identity, previous)
                if cursor is None:
                    cursor = Cursor(file_identity)
                elif cursor.identity != file_identity or not cursor.matches_prefix(
                    stream, stat.st_size, unchanged=cursor is previous and cursor.modified == modified
                ):
                    # Distinguish new records at reused offsets. Only the full
                    # scan can tell whether a retained log was lost.
                    cursor = Cursor(file_identity, cursor.generation + 1)
                elif cursor.expected is not None:
                    # Rebuild linkage, models and attention episodes from the
                    # whole file, preserving delivery up to the saved offset.
                    cursor = Cursor(file_identity, cursor.generation, incomplete=cursor.incomplete,
                                    delivered=cursor.offset, undelivered=cursor.undelivered)
                elif cursor.modified == modified and stat.st_size == cursor.offset:
                    return cursor
                else:
                    # Only the list and hash mutate while scanning. The joins
                    # that enrich events run after every file has succeeded.
                    cursor = replace(cursor, digest=cursor.digest.copy(), events=cursor.events.copy())
                cursor.modified = modified
                stream.seek(cursor.offset)
                cursor.partial = False
                while True:
                    offset = stream.tell()
                    line = stream.readline(MAX_LINE_BYTES + 1)
                    if not line:
                        break
                    if len(line) > MAX_LINE_BYTES:
                        cursor.incomplete = True
                        self.warn(f"oversized record skipped in {path.name}")
                        cursor.dropping = not line.endswith(b"\n")
                        cursor.offset = stream.tell()
                        cursor.digest.update(line)
                        continue
                    if cursor.dropping:
                        cursor.dropping = not line.endswith(b"\n")
                        cursor.offset = stream.tell()
                        cursor.digest.update(line)
                        continue
                    if not line.endswith(b"\n"):
                        cursor.partial = True
                        break  # Leave the offset at the start until a newline arrives.
                    cursor.offset = stream.tell()
                    cursor.digest.update(line)
                    event_id = f"{stat.st_dev}:{stat.st_ino}:{cursor.generation}:{offset}"
                    try:
                        entry, malformed = decode_tick_record(line)
                        event, bad_fields = normalize(entry, event_id, self.repo)
                    except (ValueError, UnicodeError, RecursionError, OverflowError):
                        cursor.incomplete = True
                        self.warn(f"malformed record skipped in {path.name}; history is incomplete")
                        continue
                    cursor.incomplete |= malformed or bad_fields
                    # Include internal records and records outside the target filter.
                    if cursor.oldest_at is None or entry["ts"] < cursor.oldest_at:
                        cursor.oldest_at = entry["ts"]
                    if event is not None:
                        if offset < cursor.delivered and offset not in cursor.undelivered:
                            delivered.add(event_id)
                        cursor.events.append(event)
                return cursor
        except OSError as exc:
            raise OSError(f"cannot read {path.name}: {exc.strerror}") from exc

    def _log_paths(self) -> list[Path]:
        self.reading_log = None
        self.absent = False
        try:
            return sorted(p for p in self.log_dir.iterdir()
                          if p.name.startswith("tick-") and p.suffix == ".jsonl")
        except FileNotFoundError:
            if entry_present(self.log_dir) is not False:
                raise
            self.absent = True
            return []

    def _same_window(self, scanned: dict[Path, Cursor]) -> bool:
        """Before retiring identities, check for a rename during discovery."""
        if self._log_paths() != list(scanned):
            return False
        # A rename can also replace a name already visited in this scan.
        for path, cursor in scanned.items():
            self.reading_log = path.name
            stat = path.stat()
            if (stat.st_dev, stat.st_ino) != cursor.identity:
                return False
        self.reading_log = None
        return True

    def _scan(self, known: dict[tuple[int, int], Cursor]) -> tuple[dict[Path, Cursor], set[str]]:
        self.vanished.clear()
        paths = self._log_paths()
        retained = {path.name for path in paths}
        self.warnings = {text: name for text, name in self.warnings.items()
                         if name is None or name in retained}
        if not paths:
            self.warn(EMPTY_NOTICE)
        elif self.notices and EMPTY_NOTICE in self.notices:
            # A quiet wait can start before the very first tick creates a log.
            self.notices.remove(EMPTY_NOTICE)
            self.warnings.pop(EMPTY_NOTICE, None)
        scanned = {}
        delivered: set[str] = set()
        for path in paths:
            self.reading_log = path.name
            cursor = self.read(path, known, delivered)
            if cursor is not None:
                scanned[path] = known[cursor.identity] = cursor
        self.reading_log = None
        return scanned, delivered

    def poll(self) -> list[dict[str, Any]]:
        # Keep the old inode map until a scan can account for each identity.
        # A replacement opened after enumeration may have moved its predecessor
        # to a name we have not seen yet. Retry once before reporting churn.
        previous = self.unnamed | {c.identity: c for c in self.files.values()}
        for _ in range(2):
            scanned, delivered = self._scan(previous.copy())
            retained = {c.identity: c.generation for c in scanned.values()}
            retiring = {identity for identity, old in previous.items()
                        if retained.get(identity) != old.generation}
            if not retiring or self._same_window(scanned):
                break
        else:
            raise BlockingIOError("retained tick logs changed during scan")
        # A rename can preserve the incoming log and displace a different one.
        # Warn only if the previous contents at this name did not survive
        # anywhere in the window. Legacy cursors can only match by identity.
        for path, cursor in scanned.items():
            old = self.files.get(path) or self.unnamed.get(cursor.identity)
            if old and old.identity in retiring:
                self.reading_log = path.name
                self.warn(f"{path.name} was replaced or truncated; history may be incomplete")
                scanned[path] = replace(cursor, incomplete=True)
        self.reading_log = None
        # An I/O failure above leaves the entire previous window available
        # for retry, even when a replacement preceded its renamed predecessor.
        self.files = scanned
        self.consumed.update(delivered)
        # A restored position whose file is gone has nothing left to read.
        self.unnamed.clear()
        # Timestamps have second precision. Break ties by file and numeric
        # record position, never by the decimal offset embedded in an opaque ID.
        ordered = [(event["ts"], path.name, index, event)
                   for path, cursor in self.files.items()
                   for index, event in enumerate(cursor.events)]
        events = [item[3] for item in sorted(ordered, key=lambda item: item[:3])]
        routes = {(e["entity"], e["number"], e["stage"], e["dispatch_id"]): e["details"]
                  for e in events if e["event"] == "_model" and e["dispatch_id"]}
        for event in events:
            if event["event"] == "launch" and event["dispatch_id"]:
                route = routes.get((event["entity"], event["number"], event["stage"], event["dispatch_id"]), {})
                for key in ("model", "effort"):
                    if event["details"][key] is None:
                        event["details"][key] = route.get(key)
        events = [event for event in events if event["event"] != "_model"]
        self.consumed.intersection_update(e["id"] for e in events)
        linked = {e["details"]["pr_number"] for e in events if e["event"] == "pr_handoff"
                  and self.target == ("issue", e["details"]["issue_number"])}
        last: dict[tuple[str, int | None, str], str] = {}
        attempts: set[tuple[tuple[str, int | None, str], str]] = set()
        # Derived from the whole retained window on every scan, so a resumed
        # or newly marked reader reaches the same state as one that never stopped.
        intents: dict[tuple[str, int | None], str] = {}
        episodes: dict[int | None, set[str]] = {}
        output = []
        for event in events:
            scope = (event["entity"], event["number"], event["stage"])
            signature = json.dumps([event["event"], event["dispatch_id"], event["engine"], event["details"]], sort_keys=True)
            # Only cooldowns represent state that can persist across ticks.
            # Failures, stops, and observations without a dispatch identity
            # are separate occurrences, even when their details are equal.
            duplicate = event["event"] == "cooldown" and last.get(scope) == signature
            last[scope] = signature
            if event["dispatch_id"] and event["event"] in ATTEMPT_EVENTS:
                # A harvest retry can repeat its result and confirmation. A
                # rediscovered PR is the same handoff, even if created is false.
                # Each recovery kind settles a dispatch once, even when a
                # retained copy lacks optional observations.
                data = {} if event["event"] in RECOVERIES else dict(event["details"])
                if event["event"] == "pr_handoff":
                    data.pop("created", None)
                attempt = (scope, json.dumps([event["event"], event["dispatch_id"], data], sort_keys=True))
                duplicate = duplicate or attempt in attempts
                attempts.add(attempt)
            tick = event["id"].rsplit(":", 1)[0]  # One log file is one tick.
            if event["event"] == "_escalation":
                intents[(tick, event["number"])] = event["details"]["reason"]
                continue
            if event["event"] == "terminal" and event["details"]["label"] == NEEDS_HUMAN:
                reason = intents.pop((tick, event["number"]), None)
                if reason and event["details"]["reason"] is None:
                    event["details"]["reason"] = reason
                    event["message"] += f"; escalated: {reason}"
            # A replay of an earlier confirmation cannot resolve a later failure.
            if not duplicate and event["event"] in EPISODE_ENDS:
                episodes.pop(event["number"], None)
            if event["event"] == "attention":
                # A failed action repeats each tick until it succeeds or a
                # person intervenes; report the unchanged episode once.
                episode = json.dumps([event["stage"], event["dispatch_id"], event["details"]])
                active = episodes.setdefault(event["number"], set())
                duplicate = duplicate or episode in active
                active.add(episode)
            selected = (self.target is None or event["entity"] == "pipeline"
                        or self.target == (event["entity"], event["number"])
                        or (event["entity"] == "pr" and event["number"] in linked))
            if selected:
                if (self.snapshots or event["id"] not in self.consumed) and not duplicate:
                    output.append(event)
                self.consumed.add(event["id"])
        return output

    def save(self, path: Path) -> None:
        """Persist delivered positions; replace the file atomically.

        Each file records the offset read so far, a digest of the bytes before
        it, and the offsets of records before it that were not reported, such
        as a PR record that an issue filter can select after later linkage.
        """
        files = []
        for log, c in self.files.items():
            undelivered = sorted(int(e["id"].rsplit(":", 1)[1]) for e in c.events
                                 if e["id"] not in self.consumed and not e["event"].startswith("_"))
            files.append({"name": log.name, "incomplete": c.incomplete,
                          "dev": c.identity[0], "ino": c.identity[1], "generation": c.generation,
                          "offset": c.offset, "digest": c.digest.digest().hex(),
                          "undelivered": undelivered})
        state = {"version": CURSOR_VERSION, "repo": self.repo, "files": files}
        fd, temporary = tempfile.mkstemp(prefix=".milestones-", dir=path.parent)
        try:
            with os.fdopen(fd, "w") as stream:
                json.dump(state, stream)
            os.replace(temporary, path)
        except BaseException:
            with contextlib.suppress(OSError):
                os.unlink(temporary)
            raise

    def load(self, path: Path) -> None:
        """Restore a saved cursor; raise ValueError when it cannot be used."""
        try:
            state = json.loads(path.read_text())
            if (not isinstance(state, dict) or state.get("version") != CURSOR_VERSION
                    or state.get("repo") != self.repo):
                raise ValueError("written for another repository or version")
            for item in state["files"]:
                file_identity = (item["dev"], item["ino"])
                values = (*file_identity, item["generation"], item["offset"], *item["undelivered"])
                if not all(type(v) is int and v >= 0 for v in values):
                    raise ValueError("malformed position")
                incomplete = item.get("incomplete", bool(item["generation"]))
                if type(incomplete) is not bool:
                    raise ValueError("malformed log health")
                cursor = Cursor(
                    file_identity, item["generation"], offset=item["offset"], incomplete=incomplete,
                    undelivered=frozenset(item["undelivered"]), expected=bytes.fromhex(item["digest"]))
                if "name" not in item:
                    self.unnamed[file_identity] = cursor
                    continue
                name = item["name"]
                if (not isinstance(name, str) or Path(name).name != name
                        or not name.startswith("tick-") or not name.endswith(".jsonl")):
                    raise ValueError("malformed log name")
                self.files[self.log_dir / name] = cursor
        except (OSError, UnicodeError, KeyError, TypeError, ValueError) as exc:
            raise ValueError(f"cannot read milestone cursor {path}: {exc}") from exc


def render(event: dict[str, Any]) -> str:
    item = f"{event['entity']} #{event['number']}" if event["number"] else "pipeline"
    extras = []
    if event["engine"]:
        extras.append(event["engine"])
    data = event["details"]
    for field in ("model", "effort"):
        source = data.get(field + "_source")
        if source == "provider_default":
            extras.append(f"{field} provider default (may change)")
        elif value := data.get(field):
            extras.append(f"{field} {value} ({source})" if source else value)
    if (event["event"] == "terminal" and data.get("rounds") is not None
            and data.get("max_iterations") is not None):
        extras.append(f"round {data['rounds']}/{data['max_iterations']}")
    if "delegation_allowed" in data:
        extras.append("delegation allowed" if data["delegation_allowed"] else "standard permissions")
        extras.extend(data[key] for key in ("workspace", "review_reason") if key in data)
    if event["event"] == "result":
        if "observed_subagents" in data:
            seen = data["observed_subagents"]
            extras.append(f"subagents observed {seen if seen is not None else 'unknown'}")
            extras.append("subagent usage unknown")
        if data["usage_status"] != "complete":
            extras.append(f"usage {data['usage_status']}")
        cost, duration = data["reported_cost"], data["duration_ms"]
        extras.append(f"reported cost {cost['amount']:g} USD" if cost is not None else "cost unknown")
        extras.append(f"duration {duration / 1000:g}s" if duration is not None else "duration unknown")
        for key, label in (("input_tokens", "input"), ("cached_input_tokens", "cached input"), ("output_tokens", "output")):
            if data[key] is not None:
                extras.append(f"{label} tokens {data[key]}")
    suffix = f" ({'; '.join(extras)})" if extras else ""
    return f"{timestamp(event['ts'])} {item} {event['message']}{suffix}"


def parse_target(raw: str) -> tuple[str, int]:
    match = re.fullmatch(r"(#|pr:)([1-9][0-9]{0,18})", raw)
    if match and identity(int(match[2])):
        return ("issue" if match[1] == "#" else "pr", int(match[2]))
    raise argparse.ArgumentTypeError("target must be '#N' or pr:N with a positive number")


def loop_exited(path: Path, cursor: Path) -> bool:
    """The caller publishes a separate regular file after its loop exits."""
    try:
        marker = path.lstat()
    except FileNotFoundError:
        if path.parent.is_dir():
            return False
        raise
    if not stat.S_ISREG(marker.st_mode) or os.path.samestat(marker, cursor.stat()):
        raise ValueError("expected a regular file distinct from the cursor")
    return True


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repo", required=True, help=argparse.SUPPRESS)
    parser.add_argument("--log-dir", type=Path, required=True, help=argparse.SUPPRESS)
    parser.add_argument("--json", action="store_true", help="emit versioned JSON lines")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--follow", action="store_true", help="replay retained history, then follow new records")
    parser.add_argument("--snapshots", action="store_true",
                        help="with --json --follow, replace the retained window on change")
    mode.add_argument("--wait", type=Path, metavar="EXIT_FILE",
                      help="with --milestones, return the next batch or finish when EXIT_FILE appears")
    parser.add_argument("--mark", action="store_true",
                        help="record the current end of the retained logs in a new milestone "
                             "cursor file, print its path, and exit")
    parser.add_argument("--milestones", action="store_true",
                        help="emit only milestone events written after --cursor, advance it, and "
                             "exit after a loop stop, startup failure, or crash")
    parser.add_argument("--cursor", type=Path, help="milestone cursor file printed by --mark")
    parser.add_argument("target", nargs="?", type=parse_target, help="'#N' (issue and known linked PRs) or pr:N")
    args = parser.parse_args()
    if args.snapshots and (not args.json or not args.follow or args.milestones):
        parser.error("--snapshots requires --json --follow without milestones")
    if args.mark and (args.milestones or args.follow or args.wait or args.cursor or args.json or args.target):
        parser.error("--mark takes no other option")
    if args.wait and not args.milestones:
        parser.error("--wait requires --milestones")
    if args.milestones and args.cursor is None:
        parser.error("--milestones requires --cursor (create one with --mark)")
    if args.cursor is not None and not args.milestones:
        parser.error("--cursor requires --milestones")
    reader = EventReader(args.log_dir, args.repo, args.target, snapshots=args.snapshots)
    if args.mark:
        # The position is fixed before the caller starts the loop, so the
        # watch reports every milestone that loop writes, however late it starts.
        try:
            reader.poll()
            fd, name = tempfile.mkstemp(prefix="pr-pipeline-milestones-", suffix=".json")
            os.close(fd)
            reader.save(Path(name))
        except OSError as exc:
            print(f"events: cannot record milestone cursor: {exc}", file=sys.stderr)
            return 1
        print(name)
        return 0
    if args.milestones:
        try:
            reader.load(args.cursor)
        except ValueError as exc:
            print(f"events: {exc}", file=sys.stderr)
            return 2
    if args.json or args.wait:
        reader.notices = [HISTORY_NOTICE]
    else:
        print(HISTORY_NOTICE, file=sys.stderr, flush=True)
    previous_files = None
    try:
        while True:
            # Observe completion before scanning so the last write cannot land
            # between an empty poll and a decision to return.
            try:
                waiting = args.wait is not None and not loop_exited(args.wait, args.cursor)
            except (OSError, ValueError) as exc:
                parser.error(f"cannot check exit file {args.wait}: {exc}")
            try:
                batch = reader.poll()
            except OSError as exc:
                if not args.json:
                    raise
                reader.report_health(exc)
                if not args.follow:
                    return 1
                time.sleep(POLL_SECONDS)
                continue
            if waiting and not any(event["event"] in MILESTONES for event in batch):
                reader.last_successful_poll_at = time.time()
                time.sleep(POLL_SECONDS)
                continue
            if args.json:
                if not args.follow and any(c.partial or c.dropping for c in reader.files.values()):
                    reader.warn("partial final record omitted; use --follow to wait for completion")
                size = None
                if args.snapshots:
                    # A successful scan replaces changed cursors. Even a
                    # deletion with no new stdout can change the projection.
                    if reader.files != previous_files:
                        size = len(batch)
                        previous_files = reader.files
                    else:
                        batch = []
                reader.report_health(snapshot_size=size)
            elif args.wait:
                for notice in reader.notices:
                    print(notice, file=sys.stderr, flush=True)
            for index, event in enumerate(batch):
                if args.milestones and event["event"] not in MILESTONES:
                    continue
                print(json.dumps(event, allow_nan=False) if args.json else render(event), flush=True)
                if args.milestones and event["event"] in LOOP_ENDING:
                    # Records after the stop stay unreported for the next reader.
                    reader.consumed.difference_update(e["id"] for e in batch[index + 1:])
                    reader.save(args.cursor)
                    return 0
            if args.milestones:
                # Saved after printing: a watch stopped in between repeats
                # milestones on re-arm rather than losing them.
                reader.save(args.cursor)
            if not args.follow:
                if not args.json and any(cursor.partial or cursor.dropping for cursor in reader.files.values()):
                    print("events: partial final record omitted; use --follow to wait for completion", file=sys.stderr)
                return 0
            time.sleep(POLL_SECONDS)
    except OSError as exc:
        print(f"events: history unavailable: {exc}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        return 0


if __name__ == "__main__":
    raise SystemExit(main())
