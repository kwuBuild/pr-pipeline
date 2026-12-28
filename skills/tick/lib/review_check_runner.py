"""Serve one review check over MCP and run it in disposable offline containers.

Codex starts this process beside a read-only reviewer. It offers one tool. The
job written by the controller supplies the command, image, limits and revisions.
Project code runs only inside a container that has no host mount, network,
capability or credential. There is no host fallback.
"""

from __future__ import annotations

import fnmatch
import io
import json
import os
from pathlib import Path
import re
import signal
import subprocess
import sys
import tarfile
import tempfile
import threading
import time
from collections.abc import Callable
from typing import BinaryIO

# `python -I` leaves this directory off sys.path. The working directory is the
# submitted checkout, so nothing may be imported from there.
sys.path.insert(0, str(Path(__file__).resolve().parent))
import pipeline  # noqa: E402
import review_check  # noqa: E402

USER = "65534:65534"
CPUS = "2"
OUTPUT_LIMIT = 16 * 2**20   # More than this from one run stops it.
KEPT_OUTPUT = 64 * 1024     # Only the end of the output stays in memory.
EXCERPT_CHARS = 2000
EXCERPT_LINES = 40
MIN_SECONDS = 5
CHANGED_INPUTS = 100        # Paths in one reply, and their total length.
CHANGED_CHARS = 8000
# Unpack into the only writable path, then become the operator's command. Some
# `tar` programs exit 1, so a failed setup uses a status no policy can accept.
SETUP = '{ mkdir /tmp/work && cd /tmp/work && tar -xf -; } || exit 126; exec "$@" </dev/null'
NO_TIME = "0001-01-01T00:00:00Z"  # Docker's value for an event that did not happen.
# Text can only withdraw a result. A project that hides it is limited by `ready`.
UNUSABLE_SIGNS = {
    b"No space left on device": "reached the storage limit",
    b"Resource temporarily unavailable": "reached the process limit",
    b"can't start new thread": "reached the process limit",
    b"ModuleNotFoundError: No module named": "reported a missing dependency",
    b"Cannot find module": "reported a missing dependency",
    b"cannot load such file": "reported a missing dependency",
    b"no required module provides package": "reported a missing dependency",
    b"cannot open shared object file": "reported a missing dependency",
}


class Inconclusive(Exception):
    """The check gave no usable observation. The review can continue without it."""

    def __init__(self, reason: str, output: bytes = b"") -> None:
        super().__init__(reason)
        self.output = output


class Unsafe(Exception):
    """A safety property did not hold. The evidence is invalid and the pilot stops."""


class Runner:
    """Run one validated request for one job."""

    def __init__(self, job: dict, directory: Path) -> None:
        self.job = job
        self.directory = directory
        self.policy = review_check.load_policy(job["policy"])
        self.docker_client = review_check.docker_client(job)
        self.cancelled = threading.Event()
        self.end = self.cleanup_end = 0.0

    # --- Time ---

    def start_clock(self) -> float:
        """Set the two limits of one request and return the seconds it may work.

        Nothing prepares or runs after ``end``. Cleanup and verification have
        their own time until ``cleanup_end``. Both come before the time that
        the review keeps for its report.
        """
        left = (self.job["deadline"] - time.time() - review_check.RESERVE_SECONDS
                - review_check.CLEANUP_SECONDS - review_check.REPLY_SECONDS)
        seconds = min(self.policy.seconds, left)
        self.end = time.monotonic() + seconds
        self.cleanup_end = self.end + review_check.CLEANUP_SECONDS
        return seconds

    def _still_wanted(self) -> None:
        if self.cancelled.is_set():
            raise Inconclusive("The check was cancelled.")
        if time.monotonic() >= self.end:
            raise Inconclusive("The check reached its time limit.")

    def _timeout(self, limit: float) -> float:
        """Bound one preparatory command by the time the whole check has left."""
        self._still_wanted()
        return min(limit, self.end - time.monotonic())

    # --- Decision ---

    def check(self, request: dict) -> tuple[dict, dict[str, str]]:
        """Return the retained result and the excerpts that only the reviewer sees."""
        started = time.monotonic()
        result: dict = {"status": "inconclusive", "reason": "", "seconds": 0.0,
                        **review_check.run_identity(self.job, request)}
        if self.start_clock() < MIN_SECONDS:
            result["reason"] = "Not enough review time remains for a check."
            return result, {}
        output: dict[str, bytes] = {}
        before = None
        try:
            before = self.checkout_state()
            self._compare(request, result, output)
        except Inconclusive as exc:
            result.update(status="inconclusive", reason=str(exc))
            if exc.output:
                output.setdefault("incomplete_run", exc.output)
        except subprocess.TimeoutExpired:
            result.update(status="inconclusive", reason="The check reached its time limit.")
        except Unsafe as exc:
            result.update(status="invalid", reason=str(exc))
        except Exception as exc:  # The reviewer waits for a reply, whatever failed.
            result.update(status="inconclusive", reason=f"The runner failed ({type(exc).__name__}).")
        # These checks outrank any observation, including on a failed run.
        problem = review_check.sweep(self.docker_client, [review_check.digest(self.job)],
                                     self.cleanup_end - time.monotonic())
        if not problem and before is not None:
            try:
                if self.checkout_state(cleanup=True) != before:
                    problem = "The submitted checkout changed during the check."
            except (Inconclusive, OSError, subprocess.SubprocessError):
                problem = "The submitted checkout could not be verified after the check."
        if problem:
            for side in (*review_check.SIDES, "matches_expectation"):
                result.pop(side, None)
            result.update(status="invalid", reason=problem)
        if result["status"] == "invalid":
            output = {}
        result["seconds"] = round(time.monotonic() - started, 1)
        return result, {name: excerpt(raw) for name, raw in output.items()}

    def _compare(self, request: dict, result: dict, output: dict[str, bytes]) -> None:
        shas = {side: self.job[f"{side}_sha"] for side in review_check.SIDES}
        trees = {side: self.tree(sha) for side, sha in shas.items()}
        paths = {side: {path for _, _, path in tree} for side, tree in trees.items()}
        extra = None
        if request["test_sha256"]:
            if any(self.policy.test_path in names for names in paths.values()):
                raise Inconclusive("The configured test_path already exists in the repository.")
            extra = (self.policy.test_path, request["test_file"].encode("utf-8"))
        named = {side: _named_paths(request["argv"], names) for side, names in paths.items()}
        if named["head"] != named["base"]:
            raise Inconclusive("The command names a path that is not in both revisions.")
        self._list_changed_inputs(named["head"], result)

        # The image must be able to load each copy. One revision can need more than the other.
        for side in review_check.SIDES:
            with self.source(shas[side], extra) as archive:
                self.require_ready(side, archive)
        exits: dict[str, list[int]] = {side: [] for side in review_check.SIDES}
        # Interleave the repeats so that a drifting environment looks flaky.
        for _ in range(review_check.RUNS):
            for side in review_check.SIDES:
                with self.source(shas[side], extra) as archive:
                    code, raw = self.container(archive, request["argv"])
                output[side] = raw
                exits[side].append(code)
                self._require_expected_exit(side, code, raw)
        for side, codes in exits.items():
            if not review_check.stable_exits(self.policy, codes):
                raise Inconclusive(f"The {side} result is flaky.")
        result.update(status="observed", reason="", **review_check.observation(self.job, request, exits))

    def require_ready(self, side: str, archive: BinaryIO) -> None:
        """Run the operator's readiness command in one copy, before any command under test."""
        code, raw = self.container(archive, list(self.policy.ready))
        if code != 0:
            raise Inconclusive(f"The test environment is not ready on the {side} (exit status {code}).", raw)

    def _require_expected_exit(self, side: str, code: int, raw: bytes) -> None:
        if code == 0:
            return
        if code in (126, 127):
            raise Inconclusive(f"The source copy or the command could not start on the {side}.")
        for sign, problem in UNUSABLE_SIGNS.items():
            if sign in raw:
                raise Inconclusive(f"The {side} run {problem}.")
        if code not in self.policy.fail_exits:
            raise Inconclusive(f"The {side} run ended with exit status {code}, which is not a test result.")

    # --- Pinned source ---

    def git(self, *args: str, stdin: BinaryIO | None = None, cleanup: bool = False) -> bytes:
        # Verification after the check must also work when the check was cancelled.
        timeout = max(0.0, self.cleanup_end - time.monotonic()) if cleanup else self._timeout(60)
        result = subprocess.run(["git", "-C", self.job["worktree"], *args],
                                stdin=stdin or subprocess.DEVNULL, capture_output=True, timeout=timeout)
        if result.returncode:
            raise Inconclusive("The pinned source could not be read.")
        return result.stdout

    def checkout_state(self, *, cleanup: bool = False) -> tuple[bytes, bytes]:
        head = self.git("rev-parse", "HEAD", cleanup=cleanup)
        if head.decode().strip() != self.job["head_sha"]:
            raise Unsafe("The submitted checkout is not at the pinned head.")
        return head, self.git("status", "--porcelain", "--untracked-files=no", cleanup=cleanup)

    def tree(self, sha: str) -> list[tuple[str, str, str]]:
        """List mode, object and path. Paths stay bytes-safe through surrogateescape."""
        entries = []
        for entry in self.git("ls-tree", "-r", "-z", "--full-tree", sha).split(b"\0"):
            if entry:
                meta, _, path = entry.partition(b"\t")
                mode, _, oid = meta.decode().split()
                entries.append((mode, oid, os.fsdecode(path)))
        return entries

    def _list_changed_inputs(self, named: set[str], result: dict) -> None:
        """Show the changed inputs of the command and count those that do not fit.

        Files that the command names come first, then watched files, then other
        files in a named directory. Without a named or watched file, the
        reviewer could trust a pass that the PR itself weakened.
        """
        ranked = []
        for path in map(os.fsdecode, filter(None, self.git(
                "diff", "--name-only", "--no-renames", "-z", self.job["base_sha"], self.job["head_sha"]).split(b"\0"))):
            if path in named:
                ranked.append((0, path))
            elif any(fnmatch.fnmatchcase(path, pattern) for pattern in self.policy.watch):
                ranked.append((1, path))
            elif any(path.startswith(name + "/") for name in named):
                ranked.append((2, path))
        ranked.sort()
        shown: list[str] = []
        size = 0
        for _, path in ranked[:CHANGED_INPUTS]:
            text = _printable(path)
            size += len(text)
            if size > CHANGED_CHARS:
                break
            shown.append(text)
        rest = ranked[len(shown):]
        result.update(changed_test_inputs=shown, changed_test_inputs_omitted=len(rest))
        if rest and rest[0][0] < 2:
            raise Inconclusive("The PR changes more named or watched files than a reply can list.")

    def source(self, sha: str, extra: tuple[str, bytes] | None) -> BinaryIO:
        """Copy one revision from Git objects into an unnamed temporary file.

        ``git archive`` obeys export rules in the submitted tree, which could hide
        files from their own check. Reading objects by ID cannot. The file has no
        path, so it disappears on every exit, including SIGKILL.
        """
        entries = [entry for entry in self.tree(sha) if entry[0] != "160000"]  # submodules have no content here
        with tempfile.TemporaryFile() as names:
            names.write("".join(oid + "\n" for _, oid, _ in entries).encode())
            names.seek(0)
            sizes = self.git("cat-file", "--batch-check=%(objectsize)", stdin=names)
            if sum(map(int, sizes.split())) > self.policy.storage_mb * 2**20 // 2:
                raise Inconclusive("The source copy does not fit the storage limit.")
            names.seek(0)
            blobs = tempfile.TemporaryFile()
            subprocess.run(["git", "-C", self.job["worktree"], "cat-file", "--batch"], stdin=names,
                           stdout=blobs, stderr=subprocess.DEVNULL, check=True, timeout=self._timeout(60))
            blobs.seek(0)
        stream = tempfile.TemporaryFile()
        with blobs, tarfile.open(fileobj=stream, mode="w", format=tarfile.GNU_FORMAT) as archive:
            for mode, _, path in entries:
                self._still_wanted()
                data = blobs.read(int(blobs.readline().split()[2]))
                blobs.read(1)
                _add(archive, path, data, mode)
            if extra:
                _add(archive, extra[0], extra[1], "100644")
        stream.seek(0)
        return stream

    # --- Container ---

    def docker(self, *args: str) -> str:
        result = subprocess.run([*self.docker_client, *args], stdin=subprocess.DEVNULL,
                                capture_output=True, text=True, errors="replace", timeout=self._timeout(30))
        if result.returncode:
            raise Inconclusive("The container runtime refused a request.")
        return result.stdout

    def container(self, archive: BinaryIO, argv: list[str]) -> tuple[int, bytes]:
        """Create, verify, run and remove one container. Return its exit status and output."""
        limits = self.policy
        name = self.docker(
            "create", "--interactive", "--init", "--pull", "never",
            "--label", review_check.container_label(self.job),
            "--network", "none", "--read-only", "--cap-drop", "ALL",
            "--security-opt", "no-new-privileges", "--user", USER, "--ipc", "private",
            "--memory", f"{limits.memory_mb}m", "--memory-swap", f"{limits.memory_mb}m",
            "--pids-limit", str(limits.processes), "--cpus", CPUS, "--log-driver", "none",
            "--tmpfs", f"/tmp:{scratch_options(limits)}",
            "--env", "HOME=/tmp", "--env", "TMPDIR=/tmp",
            "--entrypoint", "/bin/sh", limits.image, "-c", SETUP, "review-check", *argv,
        ).strip()
        try:
            problem = isolation_problem(self._inspect(name), limits)
            if problem:
                raise Unsafe(problem)
            client, raw = self._attach(name, archive)
            state = self._inspect(name)["State"]
            if state["OOMKilled"]:
                raise Inconclusive("A run reached the memory limit.", raw)
            if not _completed(state, client):
                raise Inconclusive("A run did not complete, so it has no result.", raw)
            return state["ExitCode"], raw
        finally:
            # The label sweep at the end of the check confirms removal.
            try:
                subprocess.run([*self.docker_client, "rm", "--force", "--volumes", name],
                               stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                               timeout=max(0.0, min(15, self.cleanup_end - time.monotonic())))
            except subprocess.TimeoutExpired:
                pass

    def _inspect(self, name: str) -> dict:
        return json.loads(self.docker("inspect", name))[0]

    def _attach(self, name: str, archive: BinaryIO) -> tuple[int, bytes]:
        """Start the container and stream bounded output. Return the client's own status.

        Leaving early is safe: the caller removes the container.
        """
        kept, total = bytearray(), 0

        def drain() -> None:
            nonlocal total
            while chunk := proc.stdout.read1(65536):
                total += len(chunk)
                kept.extend(chunk)
                del kept[:-KEPT_OUTPUT]

        self._still_wanted()  # Preparation can spend the time limit. Project code starts here.
        with subprocess.Popen([*self.docker_client, "start", "--attach", "--interactive", name],
                              stdin=archive, stdout=subprocess.PIPE, stderr=subprocess.STDOUT) as proc:
            reader = threading.Thread(target=drain, daemon=True)
            reader.start()
            try:
                while proc.poll() is None:
                    self._still_wanted()
                    if total > OUTPUT_LIMIT:
                        raise Inconclusive("A run reached the output limit.")
                    time.sleep(0.05)
            except Inconclusive as exc:
                exc.output = bytes(kept)
                raise
            finally:
                proc.kill()
                reader.join(timeout=5)
        return proc.returncode, bytes(kept)


def _completed(state: dict, client: int) -> bool:
    """Prove that the command ran to its end and that its output was attached.

    A container that never started also reports exit code 0. The client repeats
    the container's status. Another value means that it lost the container.
    """
    return (state["Status"] == "exited" and state["Running"] is False and not state["Error"]
            and all(isinstance(state[key], str) and state[key] not in ("", NO_TIME)
                    for key in ("StartedAt", "FinishedAt"))
            and type(state["ExitCode"]) is int and state["ExitCode"] == client)


# --- Isolation ---


def scratch_options(limits: review_check.Policy) -> str:
    return f"rw,exec,nosuid,nodev,mode=1777,size={limits.storage_mb}m"


def isolation_problem(state: dict, limits: review_check.Policy) -> str:
    """Compare the created container with the policy before project code starts."""
    size = limits.memory_mb * 2**20
    host = state["HostConfig"]
    expected = {
        "NetworkMode": "none", "ReadonlyRootfs": True, "Privileged": False, "CapDrop": ["ALL"],
        "SecurityOpt": ["no-new-privileges"], "Memory": size, "MemorySwap": size,
        "PidsLimit": limits.processes, "IpcMode": "private", "Init": True, "Tmpfs": {"/tmp": scratch_options(limits)},
    }
    wrong = [key for key, value in expected.items() if host.get(key) != value]
    wrong += [key for key in ("CapAdd", "Binds", "Devices", "PidMode", "VolumesFrom", "GroupAdd") if host.get(key)]
    if state.get("Mounts") != []:
        wrong.append("Mounts")
    if state["Config"].get("User") != USER:
        wrong.append("User")
    if state["Config"].get("Image") != limits.image:
        wrong.append("Image")
    return "The container isolation differs from the policy: " + ", ".join(wrong) + "." if wrong else ""


# --- Text and archives ---


def excerpt(raw: bytes) -> str:
    """Return the bounded end of project output as inert text."""
    text = raw.decode("utf-8", "replace").replace("\r\n", "\n")
    text = re.sub(r"\x1b\[[0-?]*[ -/]*[@-~]", "", text)
    text = "".join(ch for ch in text if ch in "\n\t" or ch.isprintable())
    lines = [line[:200] for line in text.replace("<!--", "").splitlines()[-EXCERPT_LINES:]]
    return "\n".join(lines)[-EXCERPT_CHARS:]


def _printable(path: str) -> str:
    """Escape a path that a terminal or a strict JSON reader could not accept."""
    return "".join(ch if ch.isprintable() else f"<{os.fsencode(ch).hex()}>" for ch in path)


def _named_paths(argv: list[str], paths: set[str]) -> set[str]:
    """Find arguments that name a file or directory, with any `::` selector removed."""
    folders = {parent for path in paths for parent in _parents(path)}
    names = {arg.partition("::")[0].removeprefix("./").rstrip("/") for arg in argv}
    return {name for name in names if name in paths or name in folders}


def _parents(path: str) -> list[str]:
    parts = path.split("/")[:-1]
    return ["/".join(parts[:n]) for n in range(1, len(parts) + 1)]


def _add(archive: tarfile.TarFile, path: str, data: bytes, mode: str) -> None:
    info = tarfile.TarInfo(path)
    info.mtime = 946684800  # A fixed date that every archive format accepts.
    if mode == "120000":
        info.type, info.linkname = tarfile.SYMTYPE, os.fsdecode(data)
        archive.addfile(info)
        return
    info.mode = 0o755 if mode == "100755" else 0o644
    info.size = len(data)
    archive.addfile(info, io.BytesIO(data))


# --- MCP over stdio ---


class Server:
    """Answer the MCP subset that offers and calls one tool."""

    def __init__(self, job: dict, directory: Path, output: Callable[[str], None]) -> None:
        self.runner = Runner(job, directory)
        self.claim_path = directory / review_check.CLAIM
        self.record_path = directory / review_check.RECORD
        self.output = output
        self.lock = threading.Lock()
        self.active: tuple[object, threading.Thread] | None = None

    def handle(self, message: object) -> None:
        if not isinstance(message, dict):
            return
        method, params = message.get("method"), message.get("params")
        params = params if isinstance(params, dict) else {}
        if "id" not in message:
            if (method == "notifications/cancelled" and self.active
                    and params.get("requestId") == self.active[0]):
                self.runner.cancelled.set()
            return
        if method == "initialize":
            result: dict = {"protocolVersion": params.get("protocolVersion", "2025-06-18"),
                            "capabilities": {"tools": {}},
                            "serverInfo": {"name": "pr-pipeline-review-check", "version": "1"}}
        elif method == "ping":
            result = {}
        elif method == "tools/list":
            result = {"tools": [{
                "name": review_check.TOOL,
                "description": "Run one operator-approved check on a disposable copy of the PR head and "
                               "its diff base. One request per review.",
                "inputSchema": review_check.request_schema(self.runner.policy),
            }]}
        elif method == "tools/call" and params.get("name") == review_check.TOOL:
            self._call(message["id"], params.get("arguments"))
            return
        else:
            self._send({"id": message["id"], "error": {"code": -32601, "message": "Unsupported request."}})
            return
        self._send({"id": message["id"], "result": result})

    def close(self) -> None:
        """Cancel and wait. The reviewer is gone, so only cleanup remains."""
        self.runner.cancelled.set()
        if self.active:
            self.active[1].join()

    def _call(self, number: object, arguments: object) -> None:
        claim = review_check.claim(self.runner.job)
        record = {**claim, "state": "running", "request": None, "result": None}
        try:
            # Exclusive creation makes the limit survive a restarted server. The
            # separate claim shows that a record existed if the record is lost.
            if os.path.lexists(self.claim_path):
                raise FileExistsError
            for path, content in ((self.record_path, record), (self.claim_path, claim)):
                with open(path, "x", encoding="utf-8") as stream:
                    json.dump(content, stream)
        except FileExistsError:
            self._reply(number, {"status": "refused", "reason": "This review has already used its one request."},
                        error=True)
            return
        except OSError:
            # Nothing ran. Do not leave a part of a record that harvest cannot read.
            for path in (self.record_path, self.claim_path):
                path.unlink(missing_ok=True)
            self._reply(number, {"status": "refused", "reason": "The request could not be recorded."}, error=True)
            return
        request, problem = review_check.validate_request(self.runner.policy, arguments)
        if request is None:
            record.update(state="finished", request={}, result={"status": "refused", "reason": problem})
            self._finish(number, record, {})
            return
        thread = threading.Thread(target=self._run, args=(number, record, request))
        self.active = (number, thread)
        thread.start()

    def _run(self, number: object, record: dict, request: dict) -> None:
        result, output = self.runner.check(request)
        record.update(state="finished", result=result, request=review_check.retained_request(request))
        self._finish(number, record, output)

    def _finish(self, number: object, record: dict, output: dict[str, str]) -> None:
        """Retain the result before replying, so harvest knows what the reviewer saw."""
        try:
            pipeline.atomic_write(str(self.record_path), json.dumps(record))
        except OSError:
            result = {"status": "inconclusive", "reason": "The result could not be retained."}
            if record["result"]["status"] == "invalid":
                # A claim without its record is invalid at harvest. An unfinished record is not.
                result = record["result"]
                self.record_path.unlink(missing_ok=True)
            self._reply(number, result, error=True)
            return
        reply = {**record["result"], "dispatch_id": record["dispatch_id"], "request": record["request"]}
        if output:
            reply["untrusted_output"] = output
        self._reply(number, reply)

    def _reply(self, number: object, payload: dict, *, error: bool = False) -> None:
        self._send({"id": number, "result": {
            "content": [{"type": "text", "text": json.dumps(payload, ensure_ascii=False)}], "isError": error}})

    def _send(self, message: dict) -> None:
        with self.lock:
            try:
                self.output(json.dumps({"jsonrpc": "2.0", **message}))
            except (OSError, ValueError):
                self.runner.cancelled.set()


def serve(directory: Path) -> int:
    with open(directory / review_check.JOB, encoding="utf-8") as stream:
        job = json.load(stream)
    server = Server(job, directory, lambda line: print(line, flush=True))

    def interrupt(_signum: int, _frame: object) -> None:
        raise KeyboardInterrupt

    signal.signal(signal.SIGTERM, interrupt)
    try:
        for line in sys.stdin:
            try:
                message = json.loads(line)
            except (ValueError, RecursionError):
                continue
            server.handle(message)
    except KeyboardInterrupt:
        signal.signal(signal.SIGTERM, signal.SIG_IGN)
    server.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(serve(Path(sys.argv[1])))
