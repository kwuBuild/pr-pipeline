"""Read-only, loopback-only Mission Control for the calling repository."""
from __future__ import annotations

import argparse
from collections import deque
import errno
import fcntl
from functools import partial
import hashlib
import http.client
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import platform
import re
import selectors
import signal
import socket
from socketserver import TCPServer
import subprocess
import sys
import tempfile
import threading
import time

HERE = Path(__file__).resolve().parent
TICK = HERE.parent / "tick"
LIB = TICK / "lib"
INSTALL = TICK.parents[1]
if __name__ == "__main__":
    sys.dont_write_bytecode = True
sys.path.insert(0, str(LIB))
from pipeline import (
    ENTITY_PICKUP_LABELS, ENTITY_STAGE_LABELS, LABEL_AVAILABLE, LABEL_MAX_ITERATIONS, LABEL_NEEDS_HUMAN,
    LABEL_READY_FOR_HUMAN, LABEL_REVISED, PLANNING_LABELS, STAGE_IN_FLIGHT_LABELS, STAGE_PICKUP_LABELS,
    WORKFLOW_LABELS, LABEL_GOAL, LABEL_PLANNED, LABEL_PROPOSED, LABEL_IMPLEMENTING,
    dependency_verdict, github_item_identity, resolve_pickup_label_actor)
from status_evidence import decode_artifact, is_symlink, timestamp

PY = [sys.executable, "-B"]
READ_ERRORS = (OSError, ValueError, TypeError, KeyError, IndexError, AttributeError,
               OverflowError, RecursionError, subprocess.SubprocessError)


# Keep each individual local read below the 15-second stale threshold.
# A slow poll never overlaps its successor.
LOCAL_DEADLINE = 12
UPDATE_INTERVAL = 180
GITHUB_MAX_AGE = 180
# A background monitor has no terminal to close. It exits this long after the
# last page view or the end of the recorded loop, whichever is later.
IDLE_EXIT = 3600
DEFAULT_PORT = 8765
BACKGROUND_PORTS = 10
BACKGROUND_START_DEADLINE = 10
OPERATOR_SOURCE = "Operator configuration"


def command(args, timeout=LOCAL_DEADLINE, *, stop=None):
    """Bound even a wrapper whose descendants hold the pipes open."""
    if stop and stop.is_set():
        raise InterruptedError
    deadline = time.monotonic() + timeout
    with subprocess.Popen(args, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                          stdin=subprocess.DEVNULL, start_new_session=True) as proc:
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0 or (stop and stop.is_set()):
                os.killpg(proc.pid, signal.SIGKILL)
                raise subprocess.TimeoutExpired(args, timeout)
            try:
                out, err = proc.communicate(timeout=min(remaining, 0.25))
                break
            except subprocess.TimeoutExpired:
                continue
        if proc.returncode:
            raise subprocess.CalledProcessError(proc.returncode, args, output=out, stderr=err)
        return out.decode()


def require(condition):
    if not condition:
        raise ValueError("Invalid observation")


def failure(exc):
    if isinstance(exc, subprocess.CalledProcessError):
        return exc.stderr.decode(errors="replace").strip()
    return type(exc).__name__


def version(data):
    require(type(data["schema_version"]) is int and data["schema_version"] == 1)


def snapshot(data):
    version(data)
    require(timestamp(data["observed_at"]))
    health = data["source_health"]
    require(health["status"] in ("ok", "absent", "empty", "degraded", "pending", "unreadable"))
    require(health.get("error") is None or isinstance(health["error"], str))
    json.dumps(data, allow_nan=False)
    return data


def validate_scope(scope, *, recorded):
    require(isinstance(scope, dict))
    require(scope.get("mode") in (None, "full", "target", "only"))
    # A damaged tick can retain a partial selection. GitHub expansion
    # needs a list of targets when a loop record supplies the scope.
    fields = ("targets",) if recorded else ("targets", "items")
    if not recorded:
        require(scope.get("resolution") is None or isinstance(scope["resolution"], str))
    for field in fields:
        tokens = scope.get(field, [])
        if recorded or tokens is not None:
            require(isinstance(tokens, list) and all(isinstance(t, str) for t in tokens))


def validate_health(health, fields):
    require(isinstance(health, dict) and all(isinstance(health.get(key), str) for key in fields))


def validate_loop(value):
    version(value)
    require(value["state"] in ("running", "not_running", "unknown", "unavailable"))
    validate_health(value["source_health"], ("record", "process"))
    require(isinstance(value["reason"], str))
    require(value["record_present"] is None or type(value["record_present"]) is bool)
    if value["state"] != "unavailable":
        require(value["record_present"] is True)
    record = value.get("record")
    if record is not None:
        require(isinstance(record, dict))
        validate_scope(record.get("scope"), recorded=True)


def engine_snapshot(data):
    require(isinstance(data["engines"], list))
    for row in data["engines"]:
        require(isinstance(row, dict) and isinstance(row.get("name"), str))
        validate_health(row.get("source_health"), ("marker", "marker_mtime", "heartbeat", "completion", "result"))
        require(isinstance(row.get("label"), str))
        for key in ("classification", "identity", "stage", "engine", "dispatch_id", "progress_source"):
            require(row.get(key) is None or isinstance(row[key], str))
        for key in ("observed_at", "marker_mtime", "start_time", "deadline", "progress_at"):
            require(row.get(key) is None or timestamp(row[key]))
        for key in ("progress_age_seconds", "effective_threshold_seconds"):
            require(row.get(key) is None or type(row[key]) in (int, float))
    validate_loop(data["loop_process"])
    return data


def tick_snapshot(data):
    require(isinstance(data["tick_state"], dict) and data["evidence_state"] in
            (None, "active", "ended", "STALE"))
    require(data["tick_state"].get("status") in (None, "ok", "FAILED", "PARTIAL"))
    require(isinstance(data["coverage"], dict) and type(data["coverage"].get("complete")) is bool)
    if data.get("scope") is not None:
        validate_scope(data["scope"], recorded=False)
    for key in ("loop_stop", "cadence"):
        stop = data.get(key)
        if stop is not None:
            require(isinstance(stop, dict) and (stop.get("reason") is None or isinstance(stop["reason"], str)))
    for key in ("tick_started_at", "tick_completed_at", "next_wake_at", "last_completed_tick_at",
                "last_successful_tick_completion_at"):
        require(data.get(key) is None or timestamp(data[key]))
    for key in ("source_log", "completion_source_log"):
        require(data.get(key) is None or isinstance(data[key], str))
    health = data["source_health"]
    if health["status"] == "degraded":
        require("source_log" in data)
        for field, kind in (("unreadable_logs", dict), ("malformed_records", dict), ("pending_logs", list)):
            require(isinstance(health[field], kind) and all(isinstance(name, str) for name in health[field]))
    return data


class SnapshotReader:
    """One worker owns the pipes and makes at most one outstanding request."""

    def __init__(self, stop, args, validate):
        self.stop = stop
        self.args = [*PY, *args, "--json-lines"]
        self.validate = validate
        self.proc = None

    def read(self):
        try:
            return self.decode(self.request())
        except READ_ERRORS:
            self.close()
            raise

    def decode(self, reply):
        return self.validate(snapshot(json.loads(reply)))

    def spawn(self, *, new_session):
        return subprocess.Popen(self.args, bufsize=0, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                stderr=subprocess.DEVNULL, start_new_session=new_session)

    def probe(self):
        # Stay in the launcher's process group so its deadline covers both
        # requests, shutdown and any descendants. EOF must not flush a reply.
        deadline = time.monotonic() + LOCAL_DEADLINE
        with self.spawn(new_session=False) as proc:
            for _ in range(2):
                self.decode(self.exchange(proc, deadline))
            extra, _ = proc.communicate()
            require(not extra and proc.returncode == 0)

    def request(self):
        deadline = time.monotonic() + LOCAL_DEADLINE
        if self.proc is None:
            self.proc = self.spawn(new_session=True)
        return self.exchange(self.proc, deadline)

    def exchange(self, proc, deadline):
        proc.stdin.write(b"\n")
        # A partial line can stall just as easily as a silent child. Never
        # block on readline, and include startup in the request deadline.
        reply = bytearray()
        with selectors.DefaultSelector() as selector:
            selector.register(proc.stdout, selectors.EVENT_READ)
            while not self.stop.is_set():
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise subprocess.TimeoutExpired(self.args, LOCAL_DEADLINE)
                if selector.select(min(remaining, 0.1)):
                    chunk = os.read(proc.stdout.fileno(), 65536)
                    if not chunk:
                        raise BrokenPipeError
                    reply.extend(chunk)
                    if b"\n" in chunk:
                        require(reply.count(b"\n") == 1 and reply.endswith(b"\n"))
                        return reply
        raise InterruptedError

    def close(self):
        proc, self.proc = self.proc, None
        if proc is not None:
            # A dead leader may still have descendants holding the pipes.
            with proc:
                try:
                    os.killpg(proc.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass


def snapshot_readers(stop, root):
    return {
        "Engines": SnapshotReader(stop, [LIB / "tick.py", "engine-progress", "--wt-root", root],
                                  engine_snapshot),
        "Tick": SnapshotReader(stop, [LIB / "pipeline.py", "dispatch-scope", "--log-dir",
                                      root / ".tick-log"], tick_snapshot),
    }


def observations(root):
    """Do not use read_active: it deletes expired provider records."""
    counters, cooldowns, errors = {}, [], []
    try:
        paths = list(root.iterdir())
    except FileNotFoundError:
        if is_symlink(root):
            raise
        paths = []
    for path in sorted(paths):
        match = re.fullmatch(r"(issue-)?([1-9]\d*)-attempts", path.name)
        if not match:
            continue
        key = ("issue-" if match[1] else "pr-") + match[2]
        try:
            require(path.is_file() and not is_symlink(path))
            text = path.read_text().strip()
            require(re.fullmatch(r"[0-9]+", text))
            counters[key] = int(text)
        except READ_ERRORS:
            counters[key] = None
            errors.append(path.name)
    for domain in ("claude", "claude-ds", "codex"):
        path = root / ".engine-cooldowns" / (domain + ".json")
        try:
            require(not is_symlink(path.parent))
            path.lstat()
            require(path.is_file() and not is_symlink(path))
            data = json.loads(path.read_bytes())
            require(set(data) == {"domain", "reason", "until"} and data["domain"] == domain
                    and timestamp(data["until"]) and isinstance(data["reason"], str) and data["reason"])
            cooldowns.append(dict(data, recorded_at=path.stat().st_mtime))
        except FileNotFoundError:
            continue
        except READ_ERRORS:
            errors.append(path.name)
    return dict(counters=counters, cooldowns=cooldowns, errors=errors)


def open_items(repo, run):
    pages = json.loads(run(["gh", "api", f"repos/{repo}/issues?state=open&per_page=100",
                                "--paginate", "--slurp"], timeout=25))
    require(isinstance(pages, list) and pages and all(isinstance(page, list) for page in pages))
    return [item for page in pages for item in page]


# pipeline.py owns the label names. The monitor owns the station names and order.
HOLD = LABEL_NEEDS_HUMAN
STATIONS = {
    "Queued": list(STAGE_PICKUP_LABELS["implement"]),
    "Implementing": [STAGE_IN_FLIGHT_LABELS["implement"]],
    "Awaiting review": list(STAGE_PICKUP_LABELS["review"]),
    "Reviewing": [STAGE_IN_FLIGHT_LABELS["review"]],
    "Ready for you": [LABEL_READY_FOR_HUMAN],
    "Needs decision": [HOLD],
    "Fixing": [STAGE_IN_FLIGHT_LABELS["fix"]],
    "Waiting for fixer": list(STAGE_PICKUP_LABELS["fix"]),
    "Round limit": [LABEL_MAX_ITERATIONS],
}
PLANNING = PLANNING_LABELS
IMPLEMENT = ENTITY_STAGE_LABELS["issue"]
PICKUPS = {"Queued", "Awaiting review", "Waiting for fixer"}
IN_FLIGHT = {"Implementing": "Queued", "Fixing": "Waiting for fixer", "Reviewing": "Awaiting review"}
YOUR_TURN = {"Needs decision", "Ready for you", "Round limit", "Unsupported workflow label",
             "Conflicting labels", "Parked"}
WORKFLOW = {label for labels in STATIONS.values() for label in labels}
# The labels that monitor.html gives a meaning of its own.
PAGE_LABELS = dict(available=LABEL_AVAILABLE, revised=LABEL_REVISED, hold=HOLD,
                   round_limit=LABEL_MAX_ITERATIONS, planning=sorted(PLANNING),
                   pickup=sorted(frozenset().union(*ENTITY_PICKUP_LABELS.values())))


def stage(item, operator, vocabulary=None):
    if item.get("disputed"):
        return "Unknown"
    labels = set(item["labels"])
    workflow = labels & WORKFLOW
    planning = labels & PLANNING
    issue = item["kind"] == "issue"
    if HOLD in labels:
        return "Needs decision"
    if (issue and workflow - IMPLEMENT) or (not issue and (planning or workflow & IMPLEMENT)):
        return "Unsupported workflow label"
    if len(workflow) > 1:
        for active, pickup in IN_FLIGHT.items():
            if len(workflow) == 2 and workflow.intersection(STATIONS[active]) and (
                    workflow.intersection(STATIONS[pickup])):
                return active
        return "Conflicting labels"
    if LABEL_AVAILABLE in workflow:
        if planning or item["children"] or item["closing"]:
            return "Conflicting labels"
        if item.get("approved") is False:
            return "Conflicting labels"
        if not (item.get("approved") and operator) or item["children"] is None or item["closing"] is None:
            return "Unknown"
        return "Queued"
    for name, candidates in STATIONS.items():
        if workflow.intersection(candidates):
            return name
    if issue:
        if planning or item["children"]:
            return "Planning"
        if item["children"] is None and labels:
            return "Unknown"
    if not labels:
        return None
    # A label missing from the station map may still be known to the install.
    return "Parked" if vocabulary and labels.isdisjoint(vocabulary) else "Unknown"


def pr_state(pr):
    name = pr["stage"]
    if name == "Unknown":
        return "Unavailable"
    if not name:
        return "No plan"
    return ("Needs you: " if name in YOUR_TURN else "In pipeline: ") + name


def issue_state(item, operator, items):
    """Planning §2.4 in precedence order. None excludes a dropped issue."""
    if item["state"] == "CLOSED":
        return "Done" if item["reason"] == "COMPLETED" else None
    outside = "Backlog" if "backlog" in item["labels"] else "No plan"
    if item["author"] != operator:
        return outside
    labels = {label for label in item["labels"] if label.startswith("ai:")}
    prs = item["prs"]
    check = "Needs you: check labels"
    if HOLD in labels:
        return "Needs you: needs decision"
    if labels & ENTITY_STAGE_LABELS["pr"]:
        return check
    if not labels:
        if prs is None:
            return "Unavailable"
        if len(prs) > 1:
            return "Needs you: multiple PRs"
        return pr_state(items[prs[0]]) if prs and items[prs[0]]["stage"] else outside
    if LABEL_IMPLEMENTING in labels:
        return "In pipeline"
    if LABEL_AVAILABLE in labels:
        if labels & PLANNING:
            return check
        if item.get("approved") is None:
            return "Unavailable"
        if not item["approved"]:
            return check
    if prs is None:
        return "Unavailable"
    if prs:
        return check
    if LABEL_PROPOSED in labels:
        return "Proposal"
    if labels & {LABEL_AVAILABLE, LABEL_PLANNED}:
        return {"unknown": "Readiness unknown", "waiting": "Blocked",
                "unresolvable": "Needs you: not sure",
                "ready": "Needs you: ready to start" if LABEL_PLANNED in labels
                         else "In pipeline: queued"}[item["verdict"]]
    return "Needs you: " + ", ".join(sorted(labels))


def goal_state(labels, children):
    """Attention and board section. Dropped children still establish a nonempty Goal."""
    proposal = LABEL_PROPOSED in labels
    if children is None:
        return "Unavailable", "Proposals" if proposal else "Active"
    attention = "None"
    if HOLD in labels:
        attention = "Needs you"
    elif ENTITY_STAGE_LABELS["pr"].intersection(labels) or (
            LABEL_AVAILABLE in labels and LABEL_IMPLEMENTING not in labels):
        attention = "Needs you: check labels"
    elif LABEL_AVAILABLE not in labels and children and all(s in ("Done", None) for s in children):
        attention = "Complete"

    if attention.startswith("Needs you") or any(
            s and s.startswith(("Blocked", "In pipeline", "Needs you")) for s in children):
        section = "Active"
    elif proposal or "Proposal" in children:
        section = "Proposals"
    elif attention == "Complete":
        section = "Complete"
    else:
        section = "Not started"
    return attention, section


# Keep the issue-side links separate from retained handoffs and PR-side references.
CLOSING = "closedByPullRequestsReferences"
IDENTITY = "number title state repository { nameWithOwner }"
LABEL_FIELDS = "labels(first:100) { totalCount nodes { name } pageInfo { hasNextPage endCursor } }"
PLAN_FIELDS = {
    "subIssues": IDENTITY + " stateReason subIssuesSummary { total } author { login } " + LABEL_FIELDS,
    CLOSING: IDENTITY + " author { login } " + LABEL_FIELDS,
    "timelineItems": "__typename ... on LabeledEvent { id createdAt actor { __typename login } label { name } }",
    "blockedBy": IDENTITY + " stateReason",
    "labels": "name",
}


def plan_query(batch):
    """Alias repositories so that a page can include children from other repositories."""
    fields = []
    for i, (item, pending) in enumerate(batch):
        owner, name = item["repo"].split("/")
        entity = "issue" if item["kind"] == "issue" else "pullRequest"
        selections = [IDENTITY]
        for field, cursor in pending.items():
            args = "first:100" + (",after:" + json.dumps(cursor) if cursor else "")
            if field == "timelineItems":
                args += ",itemTypes:[LABELED_EVENT]"
            elif field == CLOSING:
                args += ",includeClosedPrs:false"
            elif field == "blockedBy":
                selections.append("issueDependenciesSummary { totalBlockedBy }")
            count = "filteredCount" if field == "timelineItems" else "totalCount"
            selections.append(f"{field}({args}) {{ {count} pageInfo {{ hasNextPage endCursor }} "
                              f"nodes {{ {PLAN_FIELDS[field]} }} }}")
        fields.append(f'r{i}:repository(owner:{json.dumps(owner)},name:{json.dumps(name)}) '
                      f'{{ {entity}(number:{item["number"]}) {{ {" ".join(selections)} }} }}')
    return "query Goals { " + " ".join(fields) + " }"


def plan_pages(requests, run):
    """Advance each connection independently. Keep the original pages for dispatch's classifier."""
    pages, seen = {}, set()
    while requests:
        batch = requests[:20]
        try:
            try:
                reply = json.loads(run(["gh", "api", "graphql", "-f", "query=" + plan_query(batch)], timeout=25))
            except subprocess.CalledProcessError as exc:
                reply = json.loads(exc.stdout or "null")
                require(reply.get("errors"))
            errors = reply.get("errors", [])
            require(isinstance(errors, list) and all(isinstance(e["path"], list) and e["path"] for e in errors))
        except READ_ERRORS:
            reply, errors = {}, []
        for i, (item, pending) in enumerate(batch):
            alias = f"r{i}"
            entity = "issue" if item["kind"] == "issue" else "pullRequest"
            for field in list(pending):
                key = item["key"], field
                history = pages.setdefault(key, [])
                try:
                    failures = [dict(e, path=["repository", *e["path"][1:]]) for e in errors
                                if e["path"][0] == alias and
                                (len(e["path"]) < 3 or e["path"][2] == field)]
                    source = reply["data"][alias]
                    history.append(dict(data=dict(repository=source), errors=failures))
                    if failures:
                        del pending[field]
                        continue
                    node = source[entity]
                    require(plan_key(node) == item["key"] and node["state"] == item["state"])
                    connection = node[field]
                    info = connection["pageInfo"]
                    if info["hasNextPage"] is False:
                        del pending[field]
                        continue
                    cursor = info["endCursor"]
                    require(info["hasNextPage"] is True and connection["nodes"] and
                            isinstance(cursor, str) and cursor and (key, cursor) not in seen)
                    seen.add((key, cursor))
                    pending[field] = cursor
                except READ_ERRORS:
                    history.append({})
                    del pending[field]
        requests = [pair for pair in requests if pair[1]]
    return pages


def plan_key(node):
    repo, number = github_item_identity(node)
    return f"{repo}#{number}"


def connection_nodes(pages, field, entity="issue"):
    require(all(not page["errors"] for page in pages))
    return counted_nodes([page["data"]["repository"][entity][field] for page in pages], field)


def counted_nodes(connections, field):
    result = []
    total = None
    for connection in connections:
        nodes = connection["nodes"]
        require(isinstance(nodes, list))
        if field == "timelineItems":
            count = connection["filteredCount"]
            require(type(count) is int)
            count += len(result)  # GitHub filters the remaining events after this cursor.
        else:
            count = connection["totalCount"]
        require(type(count) is int and (total is None or count == total))
        total = count
        result.extend(nodes)
    require(connections and len(result) == total)
    return result


def plan_ref(node):
    require(node["state"] in ("OPEN", "CLOSED") and isinstance(node["title"], str))
    return dict(key=plan_key(node), repo=node["repository"]["nameWithOwner"],
                number=node["number"], title=node["title"], state=node["state"])


def issue_reason(node):
    reason = node["stateReason"]
    if node["state"] == "CLOSED":
        require(reason in ("COMPLETED", "NOT_PLANNED", "DUPLICATE"))
    else:
        require(reason in (None, "REOPENED"))
    return reason


def plan_item(node, kind, run, operator):
    item = dict(plan_ref(node), kind=kind, actor=None, prs=[], related=[], edges=[], unreadable=[],
                edges_complete=True, verdict=None, children=[], goal=False)
    author = node["author"]["login"]
    require(isinstance(author, str) and author)
    item["author"] = author
    labels = node["labels"]
    if labels["pageInfo"]["hasNextPage"] is True:
        # A nested connection needs its own cursor. Re-read from the start on
        # the child, where subsequent pages no longer repeat the parent list.
        history = plan_pages([(item, {"labels": None})], run)
        entity = "issue" if kind == "issue" else "pullRequest"
        names = connection_nodes(history[item["key"], "labels"], "labels", entity)
    else:
        require(labels["pageInfo"]["hasNextPage"] is False)
        names = labels["nodes"]
    item["labels"] = [v["name"] for v in names]
    require(all(isinstance(v, str) and v for v in item["labels"]) and type(labels["totalCount"]) is int
            and len(set(item["labels"])) == len(names) == labels["totalCount"])
    if kind == "issue":
        total = node["subIssuesSummary"]["total"]
        require(type(total) is int and total >= 0)
        item.update(reason=issue_reason(node), child_count=total,
                    goal=author == operator and node["state"] == "OPEN"
                    and (total > 0 or LABEL_GOAL in item["labels"]))
    else:
        require(item["state"] == "OPEN")
    return item


def listed_plan_item(repo, value, kind, operator, total=0):
    labels = value["labels"]
    reason = value.get("state_reason")
    node = dict(value, repository=dict(nameWithOwner=repo), author=value["user"],
                state="OPEN", stateReason=reason.upper() if reason is not None else None,
                subIssuesSummary=dict(total=total),
                labels=dict(nodes=labels, totalCount=len(labels), pageInfo=dict(hasNextPage=False)))
    return plan_item(node, kind, None, operator)


def plan_candidates(repo, raw, operator):
    items = {}
    for value in raw:
        kind = "pr" if "pull_request" in value else "issue"
        labels = value["labels"]
        total = value["sub_issues_summary"]["total"] if kind == "issue" else 0
        require(type(total) is int and total >= 0)
        names = [v["name"] for v in labels]
        if not (total or any(v.startswith("ai:") for v in names) or "backlog" in names):
            continue
        if value["user"]["login"] != operator and (
                kind == "pr" or "backlog" not in names or total or LABEL_GOAL in names):
            continue
        if kind == "pr" and not any(v.startswith("ai:") for v in names):
            continue
        item = listed_plan_item(repo, value, kind, operator, total)
        items[item["key"]] = item
    return items


def observed_nodes(pages, field, parent):
    """Include partial evidence. Only connection_nodes can establish completeness."""
    for page in pages:
        try:
            issue = page["data"]["repository"]["issue"]
            require(plan_key(issue) == parent["key"] and issue["state"] == parent["state"])
            nodes = issue[field]["nodes"]
            require(isinstance(nodes, list))
        except READ_ERRORS:
            continue
        yield from nodes


def plan_links(item, field, pages, items, run, operator):
    kind = "pr" if field == CLOSING else "issue"
    # Even a short connection can contradict several earlier observations.
    # Inspect each readable node before deciding whether to publish the links.
    links = {}
    for node in observed_nodes(pages, field, item):
        try:
            linked = plan_item(node, kind, run, operator)
        except READ_ERRORS:
            try:
                item["unreadable"].append(plan_key(node))
            except READ_ERRORS:
                pass  # The unreadable node may also lack an identity.
            continue
        key = linked["key"]
        # A partial page can establish a task without proving the full list.
        previous = items.setdefault(key, linked)
        if any(previous.get(k) != linked.get(k) for k in
               ("kind", "state", "reason", "author", "child_count")):
            previous["disputed"] = True
            continue
        if set(previous["labels"]) != set(linked["labels"]):
            previous["disputed"] = True
        links[key] = previous
    if kind == "pr":
        for linked in links.values():
            linked["related"].append(item["key"])
    try:
        require(len(links) == len(connection_nodes(pages, field)))
        if field == "subIssues":
            require(len(links) == item["child_count"])
    except READ_ERRORS:
        item["partial_prs" if kind == "pr" else "partial_children"] = list(links)
        raise
    return list(links)


def read_edges(item, pages):
    verdict = item["verdict"] = dependency_verdict(pages)
    item["edges_complete"] = verdict in ("ready", "waiting")
    for page in pages:
        try:
            nodes = page["data"]["repository"]["issue"]["blockedBy"]["nodes"]
            require(isinstance(nodes, list))
        except READ_ERRORS:
            item["edges_complete"] = False
            continue
        for node in nodes:
            try:
                ref = plan_ref(node)
                reason = issue_reason(node)
                if ref["state"] == "OPEN" or reason == "COMPLETED":
                    item["edges"].append(dict(ref, reason=reason))
            except READ_ERRORS:
                item["edges_complete"] = False
                try:
                    item["unreadable"].append(plan_key(node))
                except READ_ERRORS:
                    pass  # GitHub can omit the identity as well as the blocker.


def record_approval(item, events, operator):
    require(all(event["__typename"] == "LabeledEvent" and isinstance(event["id"], str)
                and event["id"] for event in events)
            and len({event["id"] for event in events}) == len(events))
    # Keep attribution when configuration is unavailable. The resolver needs
    # a nonempty comparison login, but no decision is possible in that case.
    decision = resolve_pickup_label_actor(events, label=LABEL_AVAILABLE,
                                          operator_login=operator or "<unavailable>")
    require(not decision.unreadable)
    item["actor"] = decision.actor or ("deleted account" if any(
        event["label"]["name"] == LABEL_AVAILABLE for event in events) else "no label event")
    item["approved"] = decision.allowed if operator else None


def read_plan(repo, raw, operator, run, errors):
    items = plan_candidates(repo, raw, operator)
    visited = set()
    incomplete = False
    while True:
        pending = []
        for key, item in items.items():
            if key in visited or item["kind"] == "pr":
                continue
            visited.add(key)
            if item["state"] == "CLOSED" and item["reason"] != "COMPLETED":
                continue
            fields = ["blockedBy"]
            if item["state"] == "OPEN":
                fields.append(CLOSING)
                if LABEL_AVAILABLE in item["labels"]:
                    fields.append("timelineItems")
                if item["goal"]:
                    fields.append("subIssues")
            pending.append((item, dict.fromkeys(fields)))
        if not pending:
            break
        for (key, field), pages in plan_pages(pending, run).items():
            item = items[key]
            if field == "blockedBy":
                read_edges(item, pages)
                if not item["edges_complete"]:
                    errors.append(f"{key} · blockers")
                continue
            try:
                if field == "timelineItems":
                    record_approval(item, connection_nodes(pages, field), operator)
                else:
                    links = plan_links(item, field, pages, items, run, operator)
                    item["children" if field == "subIssues" else "prs"] = links
            except READ_ERRORS:
                errors.append(f"{key} · {field}")
                if field != "timelineItems":
                    item["children" if field == "subIssues" else "prs"] = None
                    incomplete = True
    for key, item in items.items():
        if item.get("disputed"):
            errors.append(f"{key} · inconsistent reads")
            incomplete = True
    return items, incomplete


def reconcile_closing(repo, raw, tasks, shown, nodes, errors):
    """A later positive link contradicts an earlier complete list that omits it."""
    listed = {v["number"]: v for v in raw if "pull_request" in v}
    incomplete = False
    for task in tasks.values():
        if task["kind"] != "pr":
            continue
        key = f'{repo.casefold()}#{task["number"]}'
        for number in task["issues"] or []:
            issue = shown.get(number)
            if not issue or key in (issue["prs"] or issue.get("partial_prs", [])):
                continue
            if issue["prs"] is not None:
                issue["partial_prs"], issue["prs"] = issue["prs"], None
                errors.append(f'{issue["key"]} · closing PRs disagree')
                incomplete = True
            if key not in nodes:
                # A linked PR need not qualify as a standalone plan candidate.
                try:
                    nodes[key] = listed_plan_item(repo, listed[task["number"]], "pr", None)
                except READ_ERRORS:
                    issue["unreadable"].append(key)
                    continue
            issue.setdefault("partial_prs", []).append(key)
            nodes[key]["related"].append(issue["key"])
    return incomplete


def group_plan(items, operator, incomplete):
    """Count issues for progress, but use one token for each shared closing PR."""
    for item in items.values():
        if item.get("disputed"):
            item.update(labels=[], actor=None, approved=None, verdict=None,
                        status="Unavailable", stage="Unknown")
            if item["goal"]:
                item.update(children=None, section="Active", proposal=False)
            continue
        if item["kind"] == "pr":
            item["stage"] = stage(dict(item, labels=[v for v in item["labels"] if v.startswith("ai:")]),
                                  operator, WORKFLOW_LABELS)
            item["status"] = pr_state(item)
    for item in items.values():
        if item["kind"] == "issue" and not item["goal"] and not item.get("disputed"):
            item["status"] = issue_state(item, operator, items)

    def classify(goal, path):
        if "status" in goal:
            return goal["status"]
        require(goal["key"] not in path)
        children = goal["children"]
        states = None if children is None else [
            classify(items[k], path | {goal["key"]}) for k in children]
        goal["status"], goal["section"] = goal_state(goal["labels"], states)
        goal["proposal"] = LABEL_PROPOSED in goal["labels"]
        return goal["status"]

    goals = [item for item in items.values() if item["goal"]]
    for goal in goals:
        classify(goal, set())
    items = {k: v for k, v in items.items() if v["status"] is not None}
    members = set()
    for goal in goals:
        if goal["children"] is not None:
            goal["children"] = [k for k in goal["children"] if k in items]
            members.update(goal["children"])
    # Goal attention and issue state do not replace the item's own Pipeline
    # stage. Use the original count, even when all children were dropped.
    for item in items.values():
        if item["kind"] != "issue" or item["state"] != "OPEN" or item["status"] in ("No plan", "Backlog"):
            continue
        labels = [v for v in item["labels"] if v.startswith("ai:")]
        name = stage(dict(item, labels=labels, children=item["child_count"], closing=item["prs"]),
                     operator, WORKFLOW_LABELS)
        if name == "Queued" and item["status"] != "In pipeline: queued":
            continue
        if name and name != "Planning":
            item["stage"] = name
    order = ("Active", "Proposals", "Complete", "Not started")
    rows = []
    for goal in sorted(goals, key=lambda g: order.index(g["section"])) + [None]:
        key = goal["key"] if goal else ""
        children = goal["children"] if goal else [
            k for k, v in items.items() if not v["goal"] and not v["related"] and k not in members]
        if not goal and incomplete:
            children = None  # Unknown membership cannot establish standalone work.
        cells = {}

        def place(k):
            status = items[k]["status"]
            column = status.split(":")[0]
            if column in ("No plan", "Backlog", "None", "Complete"):
                return
            if column == "Proposal":
                column = "Proposals"
            cell = cells.setdefault(column, [])
            if k not in cell:
                cell.append(k)

        if goal:
            place(key)
            for pr in goal["prs"] or []:
                place(pr)
        for k in children or []:
            child = items[k]
            prs = child["prs"] or []
            for pr in prs:
                place(pr)
            # Only a child represented by its single PR needs no token of its own.
            if len(prs) != 1 or child["status"] != items[prs[0]]["status"]:
                place(k)
        rows.append(dict(key=key, section=goal["section"] if goal else "No goal",
                         members=children, cells=cells,
                         total=len(children) if children is not None else None,
                         done=sum(items[k]["status"] == "Done" for k in children) if children is not None else None))
    return dict(items=items, rows=rows, incomplete=incomplete)


def task_item(kind, number, title, labels, children):
    return dict(number=number, kind=kind, title=title,
                labels=[name for name in labels if name.startswith("ai:")], children=children,
                actor=None, closing=None, issues=[])


def github_item(raw):
    number = raw["number"]
    require(type(number) is int and number > 0 and isinstance(raw["title"], str))
    kind = "pr" if "pull_request" in raw else "issue"
    children = (raw.get("sub_issues_summary") or {}).get("total")
    if type(children) is not int or children < 0:
        children = None
    require(isinstance(raw["labels"], list))
    return task_item(kind, number, raw["title"], (v["name"] for v in raw["labels"]), children)


def relationships(repo, items, targets, run, operator):
    """Batch independent connections and advance each cursor separately."""
    owner, name = repo.split("/")
    pending = {}
    refs = "number state repository { nameWithOwner }"
    for item in items.values():
        n = item["number"]
        if item["kind"] == "pr":
            pending[f"p{n}"] = {"closingIssuesReferences": refs}
        elif LABEL_AVAILABLE in item["labels"]:
            pending[f"i{n}"] = {"closedByPullRequestsReferences": refs,
                               "timelineItems": PLAN_FIELDS["timelineItems"]}
    for n in targets:
        pending.setdefault(f"i{n}", {"closedByPullRequestsReferences": refs})
    pages, cursors = {}, {}
    while pending:
        batch = list(pending)[:20]
        fields = []
        for alias in batch:
            entity = "issue" if alias[0] == "i" else "pullRequest"
            parts = []
            for field, selection in pending[alias].items():
                cursor = cursors.get((alias, field))
                args = "first:100" + (",after:" + json.dumps(cursor) if cursor else "")
                count = ""
                if field == "timelineItems":
                    args += ",itemTypes:[LABELED_EVENT]"
                    count = "filteredCount "
                parts.append(f"{field}({args}) {{ {count}nodes {{ {selection} }} pageInfo {{ hasNextPage endCursor }} }}")
            fields.append(f"{alias}:{entity}(number:{alias[1:]}) {{ {' '.join(parts)} }}")
        query = ('query { repository(owner:' + json.dumps(owner) + ',name:' + json.dumps(name)
                 + ') { ' + ' '.join(fields) + ' } }')
        result = json.loads(run(["gh", "api", "graphql", "-f", "query=" + query], timeout=25))
        require(not result.get("errors"))
        for alias in batch:
            node = result["data"]["repository"][alias]
            for field in list(pending[alias]):
                connection = node[field]
                require(isinstance(connection["nodes"], list))
                pages.setdefault((alias, field), []).append(connection)
                info = connection["pageInfo"]
                if info["hasNextPage"] is False:
                    del pending[alias][field]
                else:
                    cursor = info["endCursor"]
                    require(info["hasNextPage"] is True and cursor and cursor != cursors.get((alias, field)))
                    cursors[alias, field] = cursor
            if not pending[alias]:
                del pending[alias]
    expansion = {}
    for (alias, field), connections in pages.items():
        n = int(alias[1:])
        if field == "timelineItems":
            record_approval(items[f"issue-{n}"], counted_nodes(connections, field), operator)
            continue
        nodes = [node for connection in connections for node in connection["nodes"]]
        links = []
        for node in nodes:
            remote, number = node["repository"]["nameWithOwner"], node["number"]
            require(isinstance(remote, str) and remote and type(number) is int and number > 0)
            require(node["state"] in ("OPEN", "CLOSED", "MERGED"))
            if field == "closingIssuesReferences":
                if remote.casefold() == repo.casefold():
                    items[f"pr-{n}"]["issues"].append(number)
            elif node["state"] == "OPEN":
                links.append((remote, number))
        if field == "closedByPullRequestsReferences":
            expansion[f"#{n}"] = links
            if f"issue-{n}" in items:
                items[f"issue-{n}"]["closing"] = links
    return expansion


def operator_login(repo, run):
    # Use this invocation's operator for plan scope and issue label actors.
    # This cannot establish the configuration of a running loop.
    data = json.loads(run([*PY, LIB / "tick.py", "config", "--json"]))
    version(data)
    require(data["context"]["kind"] == "standalone_default_invocation" and data["target"]["repo"] == repo)
    login = data["config"]["operator_login"]
    require(isinstance(login, str))
    return login or None


def github(collector):
    raw = open_items(collector.repo, collector.run)
    # Labels and their enrichment form one snapshot. Date it by the oldest
    # read, and share its remaining lifetime across all follow-up commands.
    labels_at = time.time()
    deadline = time.monotonic() + GITHUB_MAX_AGE

    def enrich(args, timeout=LOCAL_DEADLINE):
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise subprocess.TimeoutExpired(args, GITHUB_MAX_AGE)
        return collector.run(args, timeout=min(timeout, remaining))

    items = {}
    for value in raw:
        item = github_item(value)
        key = f'{item["kind"]}-{item["number"]}'
        require(key not in items)
        items[key] = item
    # The first REST response can arrive before engine-progress. Only this
    # GitHub worker waits for the bounded scan, never the other way round.
    collector.first_scan.wait(LOCAL_DEADLINE + 1)
    with collector.lock:
        loop = process_evidence(collector.values.get("Engines", {}).get("loop_process"))
    scope = (loop.get("record") or {}).get("scope") or {}
    targets = [int(s[1:]) for s in scope.get("targets", []) if re.fullmatch(r"#[1-9]\d*", s)]
    errors = []
    operator = operator_error = None
    # Goal scope needs an operator even when there are no available labels.
    needs_operator = bool(raw)
    if needs_operator:
        try:
            operator = operator_login(collector.repo, enrich)
        except READ_ERRORS as exc:
            operator = os.environ.get("PIPELINE_TRUSTED_AUTHOR", "").strip() or None
            if not operator:
                operator_error = type(exc).__name__
    plan = nodes = None
    if not raw or operator:
        try:
            nodes, incomplete = read_plan(collector.repo, raw, operator, enrich, errors)
        except READ_ERRORS:
            errors.append("Goal scope")
    # A child can acquire labels or a PR can open after the REST read. Merge
    # validated local observations before requesting reverse links for PRs.
    shown = {}
    for node in (nodes or {}).values():
        if node["state"] != "OPEN" or node["repo"].casefold() != collector.repo.casefold():
            continue
        kind, number = node["kind"], node["number"]
        task = task_item(kind, number, node["title"], node["labels"], node.get("child_count"))
        if node.get("disputed"):
            task.update(disputed=True, labels=[])
        items[f"{kind}-{number}"] = task
        if kind == "issue":
            shown[number] = node
    other = {key: item for key, item in items.items()
             if item["kind"] == "pr" or item["number"] not in shown}
    targets = [n for n in targets if n not in shown]
    try:
        expansion = relationships(collector.repo, other, targets, enrich, operator)
    except READ_ERRORS as exc:
        # Keep independent REST stages. Missing relationships cannot establish
        # an absence of closing PRs or expand the retained loop scope.
        expansion = {}
        errors.append("GitHub rate limit" if isinstance(exc, subprocess.CalledProcessError)
                      and b"rate limit" in exc.stderr.lower() else type(exc).__name__)
        for item in items.values():
            item.update(issues=None, closing=None, actor=None, approved=None)
    # Classify only after reconciling both directions of the closing links.
    if nodes is not None:
        incomplete = reconcile_closing(collector.repo, raw, items, shown, nodes, errors) or incomplete
        try:
            plan = group_plan(nodes, operator, incomplete)
        except READ_ERRORS:
            errors.append("Goal scope")
            shown.clear()
    # Use one issue-side read for both projections, including failed reads.
    for number, node in shown.items():
        local = items[f"issue-{number}"]
        prs = node["prs"]
        local["actor"] = node["actor"]
        local["approved"] = node.get("approved")
        if prs is not None:
            linked = [plan["items"][key] for key in prs]
            local["closing"] = [(pr["repo"], pr["number"]) for pr in linked]
            expansion[f"#{number}"] = local["closing"]
    return dict(plan=plan, items=items, expansion=expansion, operator=operator, errors=errors,
                labels_at=labels_at,
                needs_operator=needs_operator, operator_error=operator_error)


class Collector:
    """One writer per source. Never hold the cache lock while collecting."""

    def __init__(self, stop):
        self.stop = stop
        self.run = partial(command, stop=stop)
        self.lock = threading.Lock()
        self.workers = []
        self.helpers = {}
        self.first_scan = threading.Event()
        self.values = {}
        self.sources = {}
        self.host = platform.node()

    def resolve(self):
        self.repo = self.run(["bash", TICK / "resolve-target.sh"]).splitlines()[0]
        common = self.run(["git", "rev-parse", "--git-common-dir"]).strip()
        self.common = Path(common).resolve()
        self.root = self.common.parent / ".claude/worktrees"

    def identity(self):
        if hasattr(self, "target_error"):
            return {}
        return dict(root=str(self.root), repo=self.repo, host=self.host)

    def start(self, github_after=0):
        self.github_after = github_after
        try:
            self.resolve()
        except READ_ERRORS as exc:
            self.target_error = failure(exc)
            return
        self.helpers = snapshot_readers(self.stop, self.root)
        for name, helper in self.helpers.items():
            self.poll(name, helper.read)
        self.poll("Records", lambda: observations(self.root))
        self.poll("Vocabulary", self.vocabulary)
        self.poll("GitHub", lambda: github(self), 60, not_before=github_after)
        self.history = History(self.repo)
        self.follower = None
        self.worker(lambda: follow(self))

    def vocabulary(self):
        labels = json.loads(self.run([*PY, LIB / "labels.py", "vocabulary"]))
        require(isinstance(labels, list) and labels and all(isinstance(l, str) for l in labels))
        return labels

    def worker(self, target):
        thread = threading.Thread(target=target, daemon=True)
        self.workers.append(thread)
        thread.start()

    def record_operator_health(self, value):
        """Publish with the labels under the same lock, without triggering GitHub backoff."""
        if not value["needs_operator"]:
            self.sources.pop(OPERATOR_SOURCE, None)
            return
        source = self.sources.setdefault(OPERATOR_SOURCE, dict(at=None))
        if value["operator_error"]:
            source.update(status="failed", error=value["operator_error"])
        else:
            source.update(status="ok", error=None, at=value["labels_at"])

    def poll(self, name, read, interval=5, *, not_before=0):
        self.sources[name] = dict(at=None, status="loading", error=None)

        def work():
            if not_before:
                self.stop.wait(max(0, not_before - time.monotonic()))
            delay = interval
            retry = 1
            while not self.stop.is_set():
                started = time.monotonic()
                if name == "GitHub":
                    # Preserve the minimum interval even if exec interrupts the read.
                    self.github_after = started + interval
                try:
                    value = read()
                    retry = 1
                    health = value.get("source_health", {}) if isinstance(value, dict) else {}
                    status = health.get("status", "ok")
                    if isinstance(value, dict) and value.get("errors"):
                        status = "degraded"
                    with self.lock:
                        if status == "unreadable":
                            self.sources[name].update(error=health.get("error") or status, status="failed",
                                                      observed=time.time())
                        else:
                            at = value["labels_at"] if name == "GitHub" else time.time()
                            self.sources[name].update(status=status, error=None, at=at)
                            if name == "GitHub":
                                self.record_operator_health(value)
                        self.values[name] = value
                    if name == "Vocabulary":
                        return  # Immutable for the lifetime of this install.
                    delay = min(delay * 2, 900) if name == "GitHub" and value["errors"] else interval
                except READ_ERRORS as exc:
                    error = type(exc).__name__
                    if name == "GitHub":
                        delay = min(delay * 2, 900)
                        if isinstance(exc, subprocess.CalledProcessError) and b"rate limit" in exc.stderr.lower():
                            error = "GitHub rate limit"
                    with self.lock:
                        self.sources[name].update(status="failed", error=error, observed=None)
                    if name in self.helpers:
                        delay = retry
                        retry = min(30, retry * 2)
                        started = time.monotonic()
                finally:
                    if name == "Engines":
                        self.first_scan.set()
                elapsed = time.monotonic() - started
                if name == "GitHub" and not self.stop.is_set():
                    self.github_after = time.monotonic() + delay
                self.stop.wait(delay if name == "GitHub" else max(0, delay - elapsed))

        self.worker(work)

    def state(self):
        if hasattr(self, "target_error"):
            return dict(target_error=self.target_error)
        with self.lock:
            sources = {key: value.copy() for key, value in self.sources.items()}
            values = self.values.copy()
            events = sorted(self.history.events, key=lambda e: e["ts"])
            superseded = list(self.history.superseded.values())
            sources["Events"] = self.history.source(time.time())
            reader, incomplete = self.history.reader, self.history.incomplete
        now = time.time()
        for name, info in sources.items():
            if name == "Vocabulary":
                continue
            limit = GITHUB_MAX_AGE if name in ("GitHub", OPERATOR_SOURCE) else 15
            if info["at"] is not None and now - info["at"] > limit:
                info["stale"] = True

        def current(name):
            info = sources[name]
            return None if info.get("stale") or info["error"] else values.get(name)

        engines = current("Engines") or {}
        observation = engines
        observed = sources["Engines"].get("observed")
        if observed and now - observed <= 15:
            observation = values["Engines"]
        state = dict(repo=self.repo, host=self.host, now=now, sources=sources,
                    events=events, superseded=superseded, reader=reader, incomplete=incomplete,
                    engines=engines.get("engines"), loop=observation.get("loop_process"),
                    tick=current("Tick"), records=current("Records"), vocabulary=current("Vocabulary"),
                    items=(values.get("GitHub") or {}).get("items"),
                    operator=(values.get("GitHub") or {}).get("operator"), stations=STATIONS,
                    labels=PAGE_LABELS)
        state["relationship_errors"] = (values.get("GitHub") or {}).get("errors", [])
        state["root"] = str(self.root)
        state["python"] = platform.python_version()
        return project(state, current("GitHub"))

    def loop_running(self):
        """Report a loop only from a current scan, so a failed reader cannot keep the page open."""
        with self.lock:
            source = self.sources.get("Engines", {})
            loop = (self.values.get("Engines") or {}).get("loop_process") or {}
            at = max(source.get("at") or 0, source.get("observed") or 0)
        return loop.get("state") == "running" and time.time() - at <= 15

    def close(self):
        self.stop.set()
        self.first_scan.set()
        deadline = time.monotonic() + 2
        for thread in reversed(self.workers):
            thread.join(timeout=max(0, deadline - time.monotonic()))
        for helper in self.helpers.values():
            helper.close()


FOLLOW = ["bash", TICK / "pr-pipeline.sh", "events", "--json", "--follow", "--snapshots"]
RECOVERIES = {"launch", "pr_handoff", "review_handoff", "revision_handoff", "terminal",
              "requeued", "held_result_published"}
TERMINAL_LABELS = {HOLD, LABEL_MAX_ITERATIONS, LABEL_READY_FOR_HUMAN}
PICKUP_BY_STAGE = {name: (active, set(STAGE_PICKUP_LABELS[name]))
                   for name, active in STAGE_IN_FLIGHT_LABELS.items()}


def validate_recovery(event):
    """Only item-specific confirmation can end an attention episode."""
    kind, stage, entity = event["event"], event["stage"], event["entity"]
    details = event["details"]
    require(entity in ("issue", "pr"))
    if kind == "terminal":
        # A terminal notification can have an explicit item and no stage.
        require(details["label"] in TERMINAL_LABELS)
        require(entity == "pr" or details["label"] == HOLD)
        if not stage:
            return
    require(stage in PICKUP_BY_STAGE and entity == ("issue" if stage == "implement" else "pr"))
    if kind == "pr_handoff":
        require(stage == "implement" and type(details["issue_number"]) is int
                and details["issue_number"] == event["number"] and type(details["pr_number"]) is int
                and details["pr_number"] > 0 and type(details["created"]) is bool)
    elif kind == "review_handoff":
        # A discarded review can restore either review pickup label.
        require(stage == "review" and details["label"] in
                TERMINAL_LABELS | PICKUP_BY_STAGE["review"][1] | PICKUP_BY_STAGE["fix"][1])
    elif kind == "revision_handoff":
        require(stage == "fix" and details["label"] == LABEL_REVISED)
    elif kind == "requeued":
        active, pickups = PICKUP_BY_STAGE[stage]
        require(details["from_label"] == active and details["to_label"] in pickups)
    elif kind == "held_result_published":
        require(isinstance(details["outcome"], str) and details["outcome"].strip())


class History:
    """The reader has two independent streams. Only stdout has event IDs."""

    def __init__(self, repo):
        self.repo = repo
        self.reader = None
        self.error = None
        self.incomplete = False
        self.latest = {}
        self.superseded = {}
        self.generation = 0

    @property
    def events(self):
        return list(self.latest.values())

    def source(self, now):
        data = self.reader or {}
        at = data.get("last_successful_poll_at")
        failure = data.get("read_failure") or {}
        error = self.error or failure.get("error")
        return dict(at=at, stale=at is not None and now - at > 15,
                    status="failed" if error else data.get("status", "replaying"), error=error)

    def line(self, line, stderr=False, *, previous=None):
        try:
            data = decode_artifact(line)
            version(data)
            require(data["repo"] == self.repo)
            if stderr:
                require(data["record_type"] == "reader_health" and timestamp(data["observed_at"]))
                require(data["status"] in ("ok", "absent", "pending", "unreadable", "empty", "degraded"))
                require(type(data["history_complete"]) is bool)
                oldest = data["oldest_retained_at"]
                require(oldest is None or timestamp(oldest))
                if "snapshot_size" in data:
                    require(type(data["snapshot_size"]) is int and data["snapshot_size"] >= 0
                            and data["status"] != "unreadable")
                if data["status"] == "unreadable":
                    require(isinstance(data["read_failure"]["error"], str))
                    poll = data["last_successful_poll_at"]
                    require(poll is None or timestamp(poll))
                else:
                    require(data["read_failure"] is None and timestamp(data["last_successful_poll_at"]))
                self.reader, self.error = data, None
            else:
                require(all(isinstance(data[k], str) for k in ("id", "event", "message", "stage")))
                require(data["id"] and data["event"] and timestamp(data["ts"])
                        and isinstance(data["details"], dict))
                number = data["number"]
                require((data["entity"] == "pipeline" and number is None) or
                        (data["entity"] in ("issue", "pr") and type(number) is int and 0 < number < 2**63))
                require(all(data.get(field) is None or isinstance(data[field], str)
                            for field in ("engine", "dispatch_id")))
                details = data["details"]
                if data["event"] == "attention":
                    require(data["entity"] in ("issue", "pr") and isinstance(details["reason"], str))
                if data["event"] in RECOVERIES:
                    validate_recovery(data)
                self.add(data, previous)
        except READ_ERRORS:
            if stderr:
                self.error = "Invalid reader health"
            else:
                self.incomplete = True

    def add(self, data, previous):
        key = data["id"]
        old = self.latest.get(key)
        if old is None and previous:
            old = previous.latest.get(key)
            if key in previous.superseded:
                self.superseded[key] = previous.superseded[key]
                self.incomplete = True
        if old:
            candidate = dict(data, generation=old["generation"])
            if old == candidate:
                self.latest[key] = old
                return
            # A replay can fill either launch field independently or lose a
            # previous enrichment to pruning. Never erase a known value.
            if data["event"] == "launch" and dict(candidate, details=old["details"]) == old:
                merged = dict(old["details"])
                for field in ("model", "effort"):
                    if merged.get(field) is None:
                        merged[field] = data["details"].get(field)
                if all(data["details"].get(k) in (None, merged[k]) for k in ("model", "effort")) and (
                        dict(data["details"], model=merged["model"], effort=merged["effort"]) == merged):
                    self.latest[key] = dict(old, details=merged)
                    return
            self.generation += 1
            self.incomplete = True
            self.superseded[key] = old
        self.latest[key] = dict(data, generation=self.generation)


def terminate(proc):
    if proc.poll() is None:
        os.killpg(proc.pid, signal.SIGTERM)
        try:
            proc.wait(timeout=0.5)
        except subprocess.TimeoutExpired:
            os.killpg(proc.pid, signal.SIGKILL)
            proc.wait(timeout=0.5)


def follow(collector):
    delay = 1
    while not collector.stop.is_set():
        started = time.monotonic()
        try:
            with subprocess.Popen(FOLLOW, env=dict(os.environ, PR_PIPELINE_HOME=str(TICK.parents[1])),
                                  stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                  stderr=subprocess.PIPE, start_new_session=True) as proc:
                with collector.lock:
                    # Spawning a replacement does not prove that it can read.
                    collector.history.reader = None
                    collector.follower = proc
                try:
                    drain(collector, proc)
                    error = f"Reader exited ({proc.poll()})"
                finally:
                    terminate(proc)
        except READ_ERRORS as exc:
            error = type(exc).__name__
        with collector.lock:
            collector.history.error = error
        if time.monotonic() - started > 60:
            delay = 1
        collector.stop.wait(delay)
        delay = min(30, delay * 2)


def drain(collector, proc):
    # A quiet pipe must never prevent stderr polling or bounded shutdown.
    polls, lines = deque(), deque()
    with selectors.DefaultSelector() as selector:
        for pipe in (proc.stdout, proc.stderr):
            selector.register(pipe, selectors.EVENT_READ, bytearray())
        while selector.get_map() and not collector.stop.is_set():
            ready = selector.select(0.1)
            if not ready and proc.poll() is not None:
                break
            for key, _ in ready:
                chunk = os.read(key.fd, 65536)
                buf = key.data
                if not chunk:
                    selector.unregister(key.fileobj)
                    if buf:
                        with collector.lock:
                            collector.history.incomplete = True
                    continue
                buf.extend(chunk)
                while b"\n" in buf:
                    index = buf.index(b"\n")
                    line = bytes(buf[:index])
                    del buf[:index + 1]
                    if key.fileobj is proc.stderr:
                        poll = History(collector.repo)
                        poll.line(line, stderr=True)
                        if poll.error:
                            # The batch length is no longer trustworthy.
                            raise ValueError(poll.error)
                        polls.append(poll)
                    else:
                        lines.append(line)
                # The two pipes can arrive in either order. Publish a boundary
                # and its complete window together, never a partial replay.
                while polls:
                    poll = polls[0]
                    size = poll.reader.get("snapshot_size")
                    if size is not None and len(lines) < size:
                        break
                    polls.popleft()
                    if size is None:  # idle or failed scan
                        with collector.lock:
                            collector.history.reader = poll.reader
                            collector.history.error = None  # poll now owns read_failure
                        continue
                    poll.generation = collector.history.generation
                    for _ in range(size):
                        poll.line(lines.popleft(), previous=collector.history)
                    with collector.lock:
                        collector.history = poll
                if len(buf) > 2**21:
                    raise ValueError("Oversize event")


def signal_state(level, text, **details):
    return dict(level=level, text=text, **details)


def outcome(tick, events, complete):
    if tick is None:
        return signal_state("unknown", "Tick outcome unavailable")
    status = (tick.get("tick_state") or {}).get("status")
    if status == "FAILED":
        return signal_state("alarm", "Last tick failed")
    level, text = {"PARTIAL": ("warning", "Last tick incomplete"),
                   "ok": ("normal", "Last tick completed")}.get(status, ("unknown", "Tick outcome unknown"))
    fault = next((e for e in reversed(events) if e["event"] in ("crash", "startup_failure")), None)
    if fault:
        success = tick.get("last_successful_tick_completion_at")
        if not (complete and (tick.get("coverage") or {}).get("complete")
                and timestamp(success) and success != fault["ts"]):
            return signal_state("unknown", text + " · Earlier fault recovery unknown")
        if success < fault["ts"]:
            return signal_state("alarm", "Last tick failed")
    return signal_state(level, text)


def pickups(scope, github, repo, recorded):
    if not scope or not github:
        return None
    selected = None
    if scope.get("mode") != "full":
        if scope.get("mode") not in ("target", "only"):
            return None
        if recorded:
            tokens = scope.get("targets")
        elif scope.get("resolution") == "resolved":
            tokens = scope.get("items")
        else:
            return None
        if not isinstance(tokens, list) or not tokens:
            return None
        selected = set()
        for token in tokens:
            if not isinstance(token, str) or not re.fullmatch(r"(#|pr:)[1-9]\d*", token):
                return None
            if token.startswith("pr:"):
                selected.add("pr-" + token[3:])
                continue
            selected.add("issue-" + token[1:])
            if recorded:
                links = github["expansion"].get(token)
                if links is None or len(links) > 1:
                    return None
                for remote, n in links:
                    if remote.casefold() != repo.casefold() or f"pr-{n}" not in github["items"]:
                        return None
                    selected.add(f"pr-{n}")
    stages = [i["stage"] for key, i in github["items"].items() if selected is None or key in selected]
    return None if "Unknown" in stages else sum(stage in PICKUPS for stage in stages)


def affected_logs(health):
    return {*health["unreadable_logs"], *health["malformed_records"], *health["pending_logs"]}


def scheduling_tick(tick):
    """Only filename order selects scheduling evidence, unlike completion times."""
    if tick is None:
        return None
    health = tick["source_health"]
    if health["status"] != "degraded":
        return tick
    # A damaged or unfinished file could hide a newer tick or stop. Files
    # before the selected tick cannot change its scheduling evidence.
    source = tick.get("source_log")
    affected = affected_logs(health)
    return tick if source and affected and max(affected) < source else None


def schedule(tick, loop, engines, github, repo):
    if tick is None:
        return signal_state("unknown", "Tick evidence unavailable")
    state = tick.get("evidence_state")
    retained = loop.get("state") == "not_running" and loop.get("record_present") is True
    if state == "STALE":
        scope = (loop.get("record") or {}).get("scope") if retained else tick.get("scope")
        waiting = pickups(scope, github, repo, retained)
        level = "alarm" if engines else "warning"
        kind, text = "stale_tick", "Tick evidence stale"
        if loop.get("state") == "running":
            level, kind, text = "alarm", "stale_loop", "Loop running · tick evidence stale"
        elif retained:
            kind, text = "unclean_stop", "Loop ended without cleanup"
            if waiting:
                level = "alarm"
            elif not engines and (waiting is None or engines is None):
                level = "unknown"
                text += " · Cannot check " + ("current scope" if github else "GitHub unavailable")
        return signal_state(level, text, kind=kind, waiting=waiting, scope=scope)
    if state == "ended":
        stop = tick.get("loop_stop") or tick.get("cadence") or {}
        return signal_state("normal", "Stopped · " + (stop.get("reason") or "reason unknown"))
    if state == "active":
        wake = tick.get("next_wake_at")
        if tick.get("tick_completed_at") is None and timestamp(tick.get("tick_started_at")):
            text = "Tick started · completion not observed"
        elif timestamp(wake) and timestamp(tick.get("tick_completed_at")):
            text = "Next wake advertised" if loop.get("record_present") is False else "Next tick due by"
        else:
            return signal_state("unknown", "Tick evidence unavailable")
        return signal_state("normal", text, wake=wake, retained=retained)
    return signal_state("warning", "No tick evidence")


def condition(row, tick, result, held=False):
    """Apply §4.3 to the verdict, never to the underlying process or files."""
    health = row.get("source_health") or {}
    bad = [name for name in ("marker", "heartbeat", "completion", "result")
           if health.get(name) not in ("ok", "not_checked", "not_applicable", "absent")]
    if bad or health.get("marker") != "ok":
        return signal_state("alarm", "Engine evidence unavailable · " + ", ".join(bad or ["marker"]),
                            kind="engine_evidence")
    state = row.get("classification")
    if state == "launching":
        mtime, done = row.get("marker_mtime"), tick.get("last_completed_tick_at")
        if not timestamp(mtime) or not timestamp(done) or health.get("marker_mtime") != "ok":
            return signal_state("unknown", "Launching · age check unknown")
        # Engine scans and tick reads race. TickLog records whole seconds,
        # so a scan in the completion second cannot establish their order.
        observed = row.get("observed_at")
        if done > mtime and (not timestamp(observed) or int(observed) <= done):
            return signal_state("unknown", "Launching · age check unknown")
        if tick.get("source_health", {}).get("status") == "degraded":
            # Gaps elsewhere could hide a later completion, never undo one.
            source = tick.get("completion_source_log")
            affected = affected_logs(tick["source_health"])
            if (not isinstance(source, str) or not source or not affected
                    or source in affected or done <= mtime):
                return signal_state("unknown", "Launching · age check unknown")
        return signal_state("alarm" if done > mtime else "normal", "Launching", kind=state)
    if state == "hung":
        return signal_state("alarm", "Overdue", kind=state, note="The next tick attempts termination if identity is proven. "
                            "Current labels and custody determine subsequent workflow changes.")
    if state in ("complete", "failed", "stale"):
        text = {"complete": "Completed result awaiting reconciliation",
                "failed": "Engine failed, awaiting reconciliation",
                "stale": "Exited without accepted completion"}[state]
        if held:
            text += " · A hold prevents advancement. The tick publishes the held outcome before release."
        level = "normal" if state == "complete" else "waiting"
        if tick.get("evidence_state") != "active" or result.get("level") != "normal":
            level = "alarm"
        return signal_state(level, text, kind=state, note="The next tick reconciles current labels. Requeue or "
                            "escalation requires continuing workflow custody.")
    if state != "live":
        return signal_state("alarm", "Engine evidence unavailable · classification", kind="engine_evidence")
    label = row.get("label") or "?"
    stalled = re.fullmatch(r"STALLED-(\d+)m", label)
    if stalled:
        return signal_state("alarm", f"Stalled {stalled[1]} min", kind="stalled", note="Advisory only")
    if label == "?":
        return signal_state("unknown", "Progress unknown")
    if row.get("progress_source") == "heartbeat" and timestamp(row.get("progress_age_seconds")):
        return signal_state("normal", f'Last output {int(row["progress_age_seconds"] // 60)} min ago',
                            breathing=True)
    if row.get("progress_source") == "start_time":
        return signal_state("normal", "No output observed since launch", dot=True)
    if row.get("progress_source") == "none":
        return signal_state("normal", "Running, no progress signal", dim=True)
    return signal_state("unknown", "Progress unknown")


def attention(events):
    episodes = {}
    for event in events:
        name = f'{event["entity"]}-{event["number"]}'
        kind = event["event"]
        if kind == "attention":
            episodes.setdefault(name, []).append(event["details"].get("reason") or "reason unknown")
        elif kind in RECOVERIES:
            episodes.pop(name, None)
    return episodes


def process_evidence(value):
    try:
        validate_loop(value)
        return value
    except READ_ERRORS:
        return dict(state="unavailable", record_present=None, reason="classifier_unavailable")


def project(state, github):
    """Combine independent cached reads without mutating any of them."""
    state["plan"] = (github or {}).get("plan")
    loop = state["loop"] = process_evidence(state["loop"])
    events, sources = state["events"], state["sources"]
    alarms, unavailable = [], []

    def failed(name):
        alarms.append(dict(source=name, text=f"{name} read failed"))

    for name, info in sources.items():
        if info.get("error") or info["status"] == "failed":
            failed(name)
            unavailable.append(name)
        elif info.get("stale") or info["status"] in ("loading", "replaying"):
            unavailable.append(name)
        elif info["status"] == "degraded" and name != "Records":
            unavailable.append(name)
    if sources["GitHub"]["status"] == "degraded" and state.get("relationship_errors"):
        failed("GitHub relationships")
    if ((loop["state"] == "unavailable" and loop["reason"] != "record_missing")
            or (loop["state"] == "unknown" and loop["source_health"].get("process") == "unreadable")):
        unavailable.append("Loop process")
        # A missing engine snapshot supplies no independent loop failure.
        if state["engines"] is not None or loop["reason"] != "classifier_unavailable":
            failed("Loop process")
    if state["incomplete"] or (state["reader"] or {}).get("status") == "pending":
        unavailable.append("Event history")
    tick = state["tick"]
    result = state["outcome"] = outcome(
        None if "Tick" in unavailable else tick, events,
        "Events" not in unavailable and not state["incomplete"] and (state["reader"] or {}).get("history_complete"))
    # Vocabulary refreshes independently of GitHub. Give the scope count and
    # the page the same stages without changing the cached label observations.
    items = {key: dict(item, stage=stage(item, state.get("operator"), state.get("vocabulary")))
             for key, item in (state["items"] or {}).items()}
    if state["items"] is not None:
        state["items"] = items
    if github is not None:
        github = dict(github, items=items)
    scheduling = state["schedule"] = schedule(
        scheduling_tick(tick), loop, state["engines"], github, state["repo"])
    # Scheduling reports pickup labels. The map only queues ready plan items.
    plan_items = (state["plan"] or {}).get("items", {})
    for item in items.values():
        if item["stage"] != "Queued":
            continue
        node = plan_items.get(f'{state["repo"].casefold()}#{item["number"]}')
        if not node or node["status"] == "Unavailable":
            item["stage"] = "Unknown"
        elif node["status"] != "In pipeline: queued":
            item["stage"] = "Planning"
    if result["level"] == "alarm":
        alarms.append(dict(kind="tick_failed", text=result["text"]))
    if scheduling["level"] == "alarm":
        alarms.append(dict(kind=scheduling["kind"], text=scheduling["text"]))
    if scheduling["level"] == "unknown" and "Tick" not in unavailable:
        unavailable.append("Scheduling evidence")
    if "recovery unknown" in result["text"]:
        unavailable.append("Fault recovery")
    for item in items.values():
        if item.get("kind") == "pr":
            item["handoffs"] = []
        if github is None:
            item.update(issues=None, closing=None, actor=None, approved=None)
    for event in events:
        if event["event"] == "pr_handoff":
            details = event["details"]
            pr = items.get(f'pr-{details.get("pr_number")}')
            issue = details.get("issue_number")
            if pr and issue not in pr["handoffs"]:
                pr["handoffs"].append(issue)
    attention_flags = state["attention"] = attention(events)
    for name, reasons in attention_flags.items():
        for reason in dict.fromkeys(reasons):
            alarms.append(dict(key=name, kind="attention", reason=reason, text=f"Attention · {reason}"))
    if state["engines"] is not None:
        rows = state["engines"] = [dict(row) for row in state["engines"]]
        for row in rows:
            name = row["name"]
            held = github is not None and HOLD in items.get(name, {}).get("labels", [])
            verdict = row["condition"] = condition(row, tick or {}, result, held)
            if verdict["level"] == "alarm":
                alarms.append(dict(key=name, kind=verdict["kind"], dispatch_id=row.get("dispatch_id"),
                                   text=verdict["text"]))
            elif row.get("classification") == "launching" and verdict["level"] == "unknown":
                unavailable.append(f"{name} launch age")
    known = github is not None and not any(i["stage"] == "Unknown" for i in items.values())
    if github is not None and not known:
        unavailable.append("Task stage evidence")
    state["alarms"], state["unavailable"] = alarms, unavailable
    state["counts"] = dict(
        tasks=sum(bool(i["stage"]) and i["stage"] != "Planning" for i in items.values()) if known else None,
        alarms=None if unavailable else len(alarms),
        queued=sum(i["stage"] == "Queued" for i in items.values()) if known else None,
        turn=sum(i["stage"] in YOUR_TURN for i in items.values()) if known else None,
        engines=len(state["engines"]) if state["engines"] is not None else None)
    state["your_turn"] = sorted(YOUR_TURN)
    state["in_flight"] = list(IN_FLIGHT)
    return state


def target_id(identity):
    # Probes go to unrelated listeners too. Do not send them the checkout path.
    return hashlib.sha256(json.dumps(identity, sort_keys=True).encode()).hexdigest()


class Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        host = "127.0.0.1:" + str(self.server.server_port)
        if (self.headers.get_all("Host") != [host]
                or self.headers.get_all("Origin", ["http://" + host]) != ["http://" + host]
                or self.headers.get_all("Sec-Fetch-Site", ["none"]) not in (["none"], ["same-origin"])):
            self.send_error(403)
            return
        probe = self.headers.get("X-Mission-Control")
        if self.path == "/":
            data = self.server.page
            mime = "text/html"
        elif self.path == "/api/state":
            state = self.server.target if probe is not None else self.server.state()
            data = json.dumps(state, allow_nan=False).encode()
            mime = "application/json"
        else:
            self.send_error(404)
            return
        if probe is None or probe == target_id(self.server.target):
            self.server.viewed = time.monotonic()
        self.send_response(200)
        self.send_header("Content-Type", mime + "; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Content-Security-Policy", "default-src 'none'; script-src 'unsafe-inline'; "
                         "style-src 'unsafe-inline'; connect-src 'self'; frame-ancestors 'none'; "
                         "base-uri 'none'; form-action 'none'")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def log_request(self, *args):
        pass


def release(value):
    require(re.fullmatch(r"[0-9]+\.[0-9]+\.[0-9]+", value))
    return tuple(map(int, value.split(".")))


def check_install(current, candidate, page):
    """Run inside the enabled install, in the launcher's bounded process group."""
    if release(candidate) > release(current):
        require(b"__MONITOR_PAGE_ID__" in page)
        # Exercise local dependencies before the running monitor stops. Keep
        # these probes in this group so one timeout also kills their children.
        probe = Collector(threading.Event())
        probe.run = partial(subprocess.check_output, text=True)
        probe.resolve()
        probe.vocabulary()
        for helper in snapshot_readers(probe.stop, probe.root).values():
            helper.probe()
        subprocess.check_output([*FOLLOW, "--help"], env=dict(os.environ, PR_PIPELINE_HOME=str(INSTALL)))
    print(json.dumps(dict(version=candidate, python=sys.executable, script=str(HERE / "monitor.py"))))


class Updates:
    def __init__(self, current):
        self.current = current
        self.error = None
        self.restart = None

    def watch(self, collector):
        # The installed launcher survives removal of this version's cache.
        launcher = Path.home() / ".claude/pr-pipeline/bin/pr-pipeline"
        while not collector.stop.wait(UPDATE_INTERVAL):
            try:
                candidate = json.loads(collector.run(
                    [launcher, "monitor", "--check-update", self.current]))
                if release(candidate["version"]) > release(self.current):
                    python, script = Path(candidate["python"]), Path(candidate["script"])
                    require(python.is_absolute() and python.is_file() and os.access(python, os.X_OK))
                    require(script.is_absolute() and script.is_file() and os.access(script, os.R_OK))
                    self.restart = [python, "-B", script]
                    return
                self.error = None
            except READ_ERRORS:
                self.error = f"Plugin update check failed. Mission Control is still running version {self.current}."


class MonitorServer(ThreadingHTTPServer):
    def server_bind(self):
        # HTTPServer reverse-resolves the address. Only the numeric loopback
        # address is valid here, and DNS must not delay startup.
        TCPServer.server_bind(self)
        self.server_name, self.server_port = self.server_address


def listen(port, listener):
    if listener is not None:
        # Inherit the bound port across exec, including a port selected by --port 0.
        sock = socket.socket(fileno=listener)
        sock.set_inheritable(False)
        require(sock.getsockname() == ("127.0.0.1", port))
        server = MonitorServer(sock.getsockname(), Handler, bind_and_activate=False)
        server.socket.close()
        server.socket = sock
        server.server_port = port
        # macOS does not support reading SO_ACCEPTCONN, so listen again. A listener keeps
        # its waiting connections. A connected or datagram socket raises an error.
        server.server_activate()
        return server
    try:
        return MonitorServer(("127.0.0.1", port), Handler)
    except OSError as exc:
        if exc.errno != errno.EADDRINUSE:
            raise
        sys.exit(f"Port {port} is already in use. Use --port 0 to select a free port.")


def served_target(port, identity, timeout=3):
    """Return a monitor's identity, None for a free port, or {} for another service."""
    client = http.client.HTTPConnection("127.0.0.1", port, timeout=timeout)
    deadline = time.monotonic() + timeout
    timer = None
    try:
        client.request("GET", "/api/state", headers={"X-Mission-Control": target_id(identity)})
        # A socket timeout bounds each read. A streaming service can keep
        # sending bytes forever, so also bound the whole HTTP response.
        sock = client.sock

        def stop_reading():
            try:
                sock.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass  # The response already closed the socket.

        timer = threading.Timer(deadline - time.monotonic(), stop_reading)
        timer.start()
        response = client.getresponse()
        if response.status != 200:
            return {}
        body = response.read(2**26)
        if time.monotonic() >= deadline:
            return {}
        data = json.loads(body)
        return {key: data[key] for key in identity}
    except ConnectionRefusedError:
        return None
    except (*READ_ERRORS, http.client.HTTPException):
        return {}
    finally:
        if timer is not None:
            timer.cancel()
        client.close()


def launch(listener, lock, identity, idle_exit):
    """Hand off the listener and checkout lock. Confirm the page answers before reporting it."""
    port = listener.getsockname()[1]
    # The lock descriptor stays open across monitor execs. Reader subprocesses
    # close unrelated descriptors, so only the monitor keeps the lock alive.
    with tempfile.TemporaryFile() as log:
        child = subprocess.Popen([*PY, HERE / "monitor.py", "--port", str(port),
                                  "--listener", str(listener.fileno()), "--idle-exit", str(idle_exit)],
                                 pass_fds=(listener.fileno(), lock), stdin=subprocess.DEVNULL,
                                 stdout=log, stderr=log, start_new_session=True)
        listener.close()
        # The socket queues this request while the child imports and starts.
        if served_target(port, identity, BACKGROUND_START_DEADLINE) == identity:
            return f"http://127.0.0.1:{port}", None
        if child.poll() is None:
            terminate(child)
            return None, f"The monitor did not start within {BACKGROUND_START_DEADLINE} seconds."
        log.seek(0)
        lines = log.read(65536).decode(errors="replace").strip().splitlines()
        return None, lines[-1] if lines else "The monitor exited without output."


def background(port, idle_exit):
    """Print the address of this target's monitor. Start one if none is found."""
    target = Collector(threading.Event())
    try:
        target.resolve()
        # Linked worktrees share this existing directory. No lock file or
        # stale PID record is needed, even if a monitor dies during startup.
        lock = os.open(target.common, os.O_RDONLY)
    except READ_ERRORS as exc:
        sys.exit(failure(exc))
    try:
        start_background(port or DEFAULT_PORT, idle_exit, lock, target.identity())
    except OSError as exc:
        sys.exit(str(exc))
    finally:
        os.close(lock)


def start_background(port, idle_exit, lock, identity):
    # Take the lock before discovery. If another launcher owns it, wait for
    # its page to answer. A slow or unreachable owner must never be duplicated.
    deadline = time.monotonic() + BACKGROUND_START_DEADLINE
    while True:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            owner = True
        except BlockingIOError:
            owner = False
        candidates = []
        for candidate in range(port, min(port + BACKGROUND_PORTS, 65536)):
            served = served_target(candidate, identity)
            if served == identity:
                print(f"http://127.0.0.1:{candidate}")
                return
            if served is None:
                candidates.append(candidate)
        if owner:
            break
        if time.monotonic() >= deadline:
            sys.exit("A monitor for this checkout did not answer in the selected port range.")
        time.sleep(0.1)

    for candidate in candidates:
        try:
            listener = socket.create_server(("127.0.0.1", candidate))
        except OSError as exc:
            if exc.errno != errno.EADDRINUSE:
                raise
            # A bound socket can refuse connections without being free.
            # Check for a winning monitor once, then try the next candidate.
            if served_target(candidate, identity) == identity:
                print(f"http://127.0.0.1:{candidate}")
                return
            continue
        with listener:
            url, error = launch(listener, lock, identity, idle_exit)
        if error:
            sys.exit(error)
        print(url)
        return
    sys.exit("No free port in the Mission Control range.")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--port", type=int, default=DEFAULT_PORT,
                        help="Local port (0 selects a free port, or the default range with --background)")
    parser.add_argument("--background", action="store_true",
                        help="Reuse or start a background monitor, print its address and return")
    parser.add_argument("--idle-exit", type=int, metavar="SECONDS",
                        help="Exit this long after the last page view when no recorded loop runs "
                             f"(default: never, or {IDLE_EXIT} with --background)")
    parser.add_argument("--last-viewed", type=float, help=argparse.SUPPRESS)
    parser.add_argument("--listener", type=int, help=argparse.SUPPRESS)
    parser.add_argument("--github-after", type=float, default=0, help=argparse.SUPPRESS)
    parser.add_argument("--check-update", help=argparse.SUPPRESS)
    args = parser.parse_args()
    if not 0 <= args.port <= 65535:
        parser.error("port must be between 0 and 65535")
    if args.idle_exit is not None and args.idle_exit <= 0:
        parser.error("idle exit must be a positive number of seconds")
    if args.background:
        background(args.port, args.idle_exit or IDLE_EXIT)
        return
    page = HERE.joinpath("monitor.html").read_bytes()
    try:
        current = json.loads((INSTALL / ".claude-plugin/plugin.json").read_bytes())["version"]
        release(current)
    except READ_ERRORS:
        current = "unknown"
    if args.check_update is not None:
        check_install(args.check_update, current, page)
        return
    stop = threading.Event()
    for sig in (signal.SIGINT, signal.SIGTERM):
        signal.signal(sig, lambda *_: stop.set())
    with listen(args.port, args.listener) as server:
        page_id = hashlib.sha256(page).hexdigest()
        server.page = page.replace(b"__MONITOR_PAGE_ID__", page_id.encode())
        server.timeout = 0.2
        server.viewed = args.last_viewed if args.last_viewed is not None else time.monotonic()
        updates = Updates(current)
        while not stop.is_set():
            collector = Collector(threading.Event())
            collector.start(args.github_after)
            if "PR_PIPELINE_HOME" not in os.environ:
                collector.worker(lambda: updates.watch(collector))
            server.target = collector.identity()
            server.state = lambda: dict(collector.state(), plugin_version=current, page_id=page_id,
                                        update_error=updates.error)
            print(f"http://127.0.0.1:{server.server_port}", flush=True)
            try:
                while not stop.is_set() and not updates.restart:
                    server.handle_request()
                    if args.idle_exit:
                        if collector.loop_running():
                            server.viewed = time.monotonic()
                        elif time.monotonic() - server.viewed > args.idle_exit:
                            stop.set()
            finally:
                collector.close()
            if not stop.is_set() and updates.restart:
                args.github_after = collector.github_after
                server.socket.set_inheritable(True)
                idle_exit = (["--idle-exit", str(args.idle_exit), "--last-viewed", str(server.viewed)]
                             if args.idle_exit else [])
                try:
                    os.execv(updates.restart[0], [*updates.restart, "--port", str(server.server_port),
                                                  "--listener", str(server.fileno()),
                                                  "--github-after", str(args.github_after), *idle_exit])
                except OSError:
                    server.socket.set_inheritable(False)
                    updates.restart = None
                    updates.error = f"Plugin restart failed. Mission Control is still running version {current}."


if __name__ == "__main__":
    main()
