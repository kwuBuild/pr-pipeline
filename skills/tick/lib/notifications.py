"""Private, checkout-scoped milestone delivery for the native loop."""
from __future__ import annotations

import argparse
import fcntl
import getpass
import hashlib
import http.client
import json
import os
import re
import select
import signal
import sqlite3
import stat
import subprocess
import sys
import time
import uuid
from contextlib import closing, contextmanager
from pathlib import Path
from urllib.parse import urlsplit

if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "status"))
import events
import pipeline


POST_TIMEOUT = 4
ALERT_ID_SCHEME = "record-v1"
OUTCOMES = {
    "ai:ready-for-human": "ready for human review",
    "ai:needs-human-decision": "needs a human decision",
    "ai:max-iterations": "reached the review limit",
}


class Refused(Exception):
    """Fixed operator-facing diagnostics. Never include a URL or response."""


def checkout():
    common = subprocess.check_output(["git", "rev-parse", "--git-common-dir"], text=True).strip()
    root = Path(common).resolve().parent
    key = hashlib.sha256(os.fsencode(root)).hexdigest()
    config, error = pipeline._operator_config_location()
    directory = config.parent / "notifications" / key
    trees = subprocess.check_output(["git", "worktree", "list", "--porcelain", "-z"])
    roots = [Path(os.fsdecode(field[9:])).resolve()
             for field in trees.split(b"\0") if field.startswith(b"worktree ")]
    location = directory.resolve()
    if (error or not config.is_absolute() or root not in roots
            or any(location.is_relative_to(tree) for tree in roots)):
        raise Refused("use a private operator configuration outside the checkout")
    return root / ".claude/worktrees/.tick-log", directory


def check_private(path, *, folder=False):
    mode = path.lstat()
    correct_kind = stat.S_ISDIR(mode.st_mode) if folder else stat.S_ISREG(mode.st_mode)
    if not correct_kind or mode.st_uid != os.geteuid() or mode.st_mode & 0o077:
        raise Refused("notification storage must be private and operator-owned")


def endpoint(url):
    try:
        if not url.isascii() or not all(" " < c <= "~" for c in url):
            raise ValueError
        target = urlsplit(url)
        if (not target.hostname or target.username is not None or "#" in url or "\\" in url
                or target.port == 0 or not re.fullmatch(r"[a-zA-Z0-9._-]+", target.hostname)
                or (target.scheme != "https" and
                    (target.scheme != "http" or target.hostname != "127.0.0.1"))):
            raise ValueError
        return target
    except ValueError:
        raise Refused("use an HTTPS URL without user info or fragments, or HTTP on 127.0.0.1") from None


def read_route(mode):
    if mode == "local":
        return ""
    # No URL in process listings, public config output or the repository.
    url = (getpass.getpass("Destination URL: ") if sys.stdin.isatty()
           else sys.stdin.read(4097).removesuffix("\n"))
    if len(url) > 4096:
        raise Refused("destination too long")
    endpoint(url)
    return url


def post(url, mode, message):
    """One HTTP request, without redirects."""
    target = endpoint(url)
    connection = (http.client.HTTPSConnection if target.scheme == "https"
                  else http.client.HTTPConnection)(target.hostname, target.port, timeout=3)
    path = target.path or "/"
    if target.query:
        path += "?" + target.query
    headers = {"Idempotency-Key": message["id"]}
    if mode == "ntfy":
        headers.update({"Title": "PR pipeline - " + message["repo"], "Click": message["url"],
                        "Content-Type": "text/plain; charset=utf-8"})
        # Updating the same item replaces stale progress on supporting clients.
        # Keep unrelated, repository-wide stops and errors separate.
        if message["url"] != f'https://github.com/{message["repo"]}':
            headers["X-Sequence-ID"] = hashlib.sha256(message["url"].encode()).hexdigest()[:24]
        body = message["message"]
    else:
        headers["Content-Type"] = "application/json"
        body = json.dumps(message)
    try:
        connection.request("POST", path, body.encode(), headers)
        return 200 <= connection.getresponse().status < 300
    finally:
        connection.close()


def send(url, mode, message, lock_fd):
    # flock follows the open file description. If the parent dies, the
    # sender's copy keeps disable and other senders out until it exits.
    try:
        result = subprocess.run(
            [sys.executable, "-I", "-B", __file__, "_post"],
            input=json.dumps([url, mode, message]).encode(), timeout=POST_TIMEOUT,
            pass_fds=(lock_fd,),
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        )
        return result.returncode == 0
    except (OSError, subprocess.TimeoutExpired):
        return False


def stop_summary(data):
    """Recognize only controller phrases. Never relay arbitrary label or reason text."""
    reason = data["reason"]
    action = data["source_action"]
    if action == "loop_quiescent_stop":
        return "Pipeline stopped after idle heartbeats", None, None
    if action == "loop_only_stop":
        summary = re.search(r"(?:^|; )--only list (settled|exhausted):", reason)
        if summary:
            return f"Pipeline stopped, selected list {summary[1]}", None, None
    target = re.match(r"target (issue|pr) #([1-9][0-9]{0,18}): ", reason)
    if not target:
        return "Pipeline stopped", None, None
    entity, number = target[1], int(target[2])
    subject = item_name(entity, number)
    observed = re.match(r"(issue|pr) #([1-9][0-9]{0,18}) ([^ ;,]+)(?:;| → stop|$)", reason[target.end():])
    if observed and observed[3] in OUTCOMES:
        entity, number = observed[1], int(observed[2])
        result = item_name(entity, number)
        if result != subject:
            subject += " · " + result
        return f"{subject} {OUTCOMES[observed[3]]}. Run stopped.", entity, number
    return f"{subject} run stopped", entity, number


def item_name(entity, number):
    return f'{"PR" if entity == "pr" else "issue"} #{number}' if number else "Pipeline"


def alert(item):
    """Only send fixed vocabulary and verified numeric observations."""
    kind, number, entity = item["event"], item["number"], item["entity"]
    data = item["details"]
    actor = {"implement": "implementer", "review": "reviewer", "fix": "fixer"}.get(item["stage"], "engine")
    description = {
        "launch": f"{actor} started",
        "attention": events.ATTENTION.get(data.get("source_action"), "needs attention"),
        "stalled": f"{actor} stalled",
        "stopped": "run stopped",
        "startup_failure": "startup failed",
        "crash": "tick crashed",
    }.get(kind)
    if kind == "terminal":
        description = OUTCOMES.get(data["label"], "reached a terminal label")
        if data.get("rounds") is not None and data.get("max_iterations") is not None:
            description += f' ({data["rounds"]}/{data["max_iterations"]})'
    if kind == "stalled" and data.get("progress_age_seconds") is not None:
        description += f' after {data["progress_age_seconds"]:g}s without progress'
    if kind == "stopped":
        message, entity, number = stop_summary(data)
    else:
        message = f"{item_name(entity, number)} {description}"
    url = f'https://github.com/{item["repo"]}'
    if number:
        url += f'/{"pull" if entity == "pr" else "issues"}/{number}'
    # Local reader IDs include inode numbers. Keep those off the wire.
    identity = [item["repo"], item["record_id"]]
    key = hashlib.sha256(json.dumps(identity).encode()).hexdigest()
    return dict(id=key, event=kind, repo=item["repo"], message=message,
                url=url, timestamp=events.timestamp(item["ts"]))


def cursor_checksum(state):
    # A damaged but full-length log digest would otherwise look like a log
    # replacement. Check the stored position independently of the live logs.
    return hashlib.sha256(json.dumps(state, sort_keys=True).encode()).hexdigest()


def save_position(reader):
    state = reader.checkpoint()
    state["alert_ids"] = ALERT_ID_SCHEME
    for item in state["files"]:
        identity = (item["dev"], item["ino"])
        item["at_enable"] = identity in reader.pinned
        skipped = reader.pinned.get(identity)
        if skipped is not None:
            item["skipped"] = sorted(skipped)
    state["checksum"] = cursor_checksum(state)
    return json.dumps(state)


def restore_position(reader, cursor):
    try:
        if not isinstance(cursor, str):
            raise ValueError
        state = json.loads(cursor)
        if not isinstance(state, dict):
            raise ValueError
        # Older positions gain a checksum on the first successful capture.
        checksummed = "checksum" in state
        if checksummed:
            expected = state.pop("checksum")
            if expected != cursor_checksum(state):
                raise ValueError
        # Notifications consume the full batch and never defer offsets.
        reader.restore(state, allow_undelivered=False)
        # Older inbox keys include a reader generation. Keep every position
        # known at upgrade so those records cannot return under new keys.
        legacy = "alert_ids" not in state
        if not legacy and state["alert_ids"] != ALERT_ID_SCHEME:
            raise ValueError
        for item in state["files"]:
            at_enable = item.get("at_enable", True)
            if not isinstance(at_enable, bool):
                raise ValueError
            identity = (item["dev"], item["ino"])
            if "skipped" in item:
                skipped = item["skipped"]
                pattern = rf'{item["dev"]}:{item["ino"]}:[0-9]+:[0-9a-f]{{64}}'
                if (not checksummed or not at_enable or not isinstance(skipped, list)
                        or not all(isinstance(key, str) and re.fullmatch(pattern, key) for key in skipped)):
                    raise ValueError
                reader.pinned[identity] = frozenset(skipped)
            elif at_enable or legacy:
                reader.pinned[identity] = None
    except (ValueError, RecursionError):
        raise Refused("invalid notification cursor, disable then re-enable "
                      "to start at the end of the current logs") from None


def capture(db, reader, route):
    """Never advance the cursor without preserving the corresponding messages."""
    reader.include_record_ids = True
    try:
        batch = reader.poll()
    except events.UnverifiedPosition:
        raise Refused("cannot verify the old notification cursor, restore the original logs "
                      "or disable then re-enable to start at the current end") from None
    rows = [alert(event) for event in batch if event["event"] in events.MILESTONES]
    position = save_position(reader)
    with db:
        db.executemany("INSERT INTO alerts VALUES (?, ?, ?) ON CONFLICT(id) DO NOTHING",
                       [(item["id"], json.dumps(item), "pending" if route else "local") for item in rows])
        db.execute("UPDATE subscription SET cursor=? WHERE cursor<>?", (position, position))
    return position


def deliver(db, route, mode, lock_fd, limit=None):
    """Ack each accepted POST separately. Limit work between observer scans."""
    rows = db.execute("SELECT id, payload FROM alerts WHERE state='pending' ORDER BY rowid LIMIT ?",
                      (limit if limit else -1,)).fetchall()
    for key, payload in rows:
        if not send(route, mode, json.loads(payload), lock_fd):
            return False
        with db:
            db.execute("UPDATE alerts SET state='accepted' WHERE id=?", (key,))
    return True


def fingerprint(mode, route):
    return hashlib.sha256(f"{mode}\0{route}".encode()).hexdigest()


def subscribe(db, reader, mode, route, current):
    if current and current["mode"] != "off":
        raise Refused("disable the existing subscription before changing it")
    binding = fingerprint(mode, route)
    if pending(db):
        if current is None:
            raise Refused("pending alerts have no subscription, restore the original inbox from backup")
        if current["fingerprint"] != binding:
            raise Refused("pending alerts require the original destination")
    reader.include_record_ids = True
    reader.poll()
    for cursor in reader.files.values():
        reader.pin(cursor)
    with db:
        db.execute("DELETE FROM subscription")
        db.execute("INSERT INTO subscription VALUES (?, ?, ?, ?, ?)",
                   (reader.repo, mode, route, save_position(reader), binding))
    print(f"{reader.repo} notifications enabled ({mode})")


def pending(db):
    return db.execute("SELECT count(*) FROM alerts WHERE state='pending'").fetchone()[0]


def status(db, repo, mode):
    print(f'{repo} • {"disabled" if mode == "off" else mode} • {pending(db)} pending')
    for payload, state in db.execute("SELECT payload, state FROM alerts ORDER BY rowid DESC LIMIT 20"):
        item = json.loads(payload)
        print(item["timestamp"], state, item["message"], item["url"])


@contextmanager
def exclusive(directory, *, wait):
    """Serialize a scan/send with retries and settings changes, never with tick."""
    fd = os.open(directory / "delivery.lock", os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX if wait else fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise Refused("notification delivery busy, try again shortly") from None
        yield fd
    finally:
        os.close(fd)


def subscription(db, repo):
    rows = db.execute("SELECT repo, mode, route, cursor, fingerprint FROM subscription LIMIT 2").fetchall()
    if not rows:
        return None
    if len(rows) != 1 or rows[0]["repo"] != repo:
        raise Refused("checkout target changed or subscription ambiguous")
    row = rows[0]
    mode, route = row["mode"], row["route"]
    if mode != "off":
        if (mode not in {"local", "ntfy", "webhook"} or not isinstance(route, str)
                or bool(route) != (mode != "local")
                or fingerprint(mode, route) != row["fingerprint"]):
            raise Refused("invalid notification subscription")
        if route:
            endpoint(route)
    return row


def observe(db, logs, repo, directory, *, watch):
    """The loop holds the write end of stdin. EOF also works on controller death."""
    position = None
    retry_at, delay = 0.0, 5
    read_failed = False
    while True:
        finishing = not watch or bool(select.select([sys.stdin], [], [], events.POLL_SECONDS)[0])
        with exclusive(directory, wait=watch) as lock_fd:
            row = subscription(db, repo)
            if not row or row["mode"] == "off":
                if watch:
                    return 0
                raise Refused("notifications disabled")
            mode, route, cursor = row["mode"], row["route"], row["cursor"]
            # A manual retry may have advanced the cursor during our wait.
            if position is None or position != cursor:
                reader = events.EventReader(logs, repo)
                reader.notices = []
                restore_position(reader, cursor)
            try:
                position = capture(db, reader, route)
                read_failed = False
            except OSError:
                if not read_failed:
                    print("notify: history unavailable, keeping the previous position", file=sys.stderr)
                read_failed = True
                position = None
            if finishing or time.monotonic() >= retry_at:
                if deliver(db, route, mode, lock_fd, limit=None if finishing else 1):
                    retry_at, delay = 0.0, 5
                else:
                    if not retry_at or finishing:
                        print("notify: delivery failed, alerts pending. Run pr-pipeline notify retry.",
                              file=sys.stderr)
                    retry_at = time.monotonic() + delay
                    delay = min(delay * 2, 300)
            if finishing:
                return int(bool(retry_at or read_failed))


def run(db, logs, repo, directory, action, mode, route):
    if action in ("retry", "_watch"):
        return observe(db, logs, repo, directory, watch=action == "_watch")
    if action == "status":
        row = subscription(db, repo)
        status(db, repo, row["mode"] if row else "off")
        return 0
    with exclusive(directory, wait=False) as lock_fd:
        row = subscription(db, repo)
        if action == "enable":
            reader = events.EventReader(logs, repo)
            reader.notices = []
            subscribe(db, reader, mode, route, row)
        elif action == "disable":
            with db:
                db.execute("UPDATE subscription SET mode='off', route=''")
            print("Notifications disabled")
        elif action == "test":
            if not row or row["mode"] not in {"webhook", "ntfy"}:
                raise Refused("no outbound destination configured")
            test = dict(id=uuid.uuid4().hex, event="test", repo=repo, message="Test notification",
                        url=f"https://github.com/{repo}", timestamp=events.timestamp(time.time()))
            if not send(row["route"], row["mode"], test, lock_fd):
                raise Refused("destination did not accept the test")
            print("Test accepted by destination")
    return 0


def main():
    if sys.argv[1:] == ["_post"]:
        # DNS can block outside the socket timeout, even after the parent
        # exits. Use the kernel's default action, independent of Python's GIL.
        signal.signal(signal.SIGALRM, signal.SIG_DFL)
        signal.pthread_sigmask(signal.SIG_UNBLOCK, {signal.SIGALRM})
        signal.alarm(POST_TIMEOUT)
        return 0 if post(*json.load(sys.stdin)) else 1
    parser = argparse.ArgumentParser(prog="pr-pipeline notify", description=__doc__)
    parser.add_argument("action", choices=["enable", "disable", "test", "status", "retry"],
                        nargs="?", default="status")
    routes = parser.add_mutually_exclusive_group()
    for mode in ("webhook", "ntfy"):
        routes.add_argument("--" + mode, action="store_const", dest="mode", const=mode,
                            help="enable delivery to a URL read privately from stdin")
    parser.set_defaults(mode="local")
    args = (argparse.Namespace(action="_watch", mode="local")
            if sys.argv[1:] == ["_watch"] else parser.parse_args())
    if args.mode != "local" and args.action != "enable":
        parser.error("delivery options require enable")
    logs, directory = checkout()
    database = directory / "inbox.sqlite"
    if args.action != "enable" and not database.exists():
        if args.action in {"test", "retry"}:
            raise Refused("notifications disabled")
        if args.action != "_watch":
            print("Notifications disabled")
        return 0
    repo = pipeline.resolve_target().repo
    route = read_route(args.mode) if args.action == "enable" else ""
    os.umask(0o077)
    for folder in (directory.parent, directory):
        if args.action == "enable":
            folder.mkdir(mode=0o700, parents=True, exist_ok=True)
        check_private(folder, folder=True)
    if os.path.lexists(database):
        check_private(database)
    with closing(sqlite3.connect(database, timeout=1)) as db:
        db.row_factory = sqlite3.Row
        if args.action == "enable":
            db.execute("CREATE TABLE IF NOT EXISTS subscription"
                       "(repo TEXT, mode TEXT, route TEXT, cursor TEXT, fingerprint TEXT)")
            db.execute("CREATE TABLE IF NOT EXISTS alerts(id TEXT PRIMARY KEY, payload TEXT, state TEXT)")
        return run(db, logs, repo, directory, args.action, args.mode, route)


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except Refused as exc:
        print(f"notify: {exc}", file=sys.stderr)
        raise SystemExit(1)
    except (OSError, ValueError, KeyError, TypeError, RecursionError, sqlite3.Error,
            subprocess.SubprocessError, http.client.HTTPException) as exc:
        print(f"notify: {type(exc).__name__}. Check the target and private inbox.", file=sys.stderr)
        raise SystemExit(1)
