"""Controller custody for one current commit per PR."""

from __future__ import annotations

import json
import re
import subprocess
import time
from collections.abc import Callable
from pathlib import Path
from urllib.parse import quote

import pipeline
from status_evidence import regular_opener


def directory(root: str) -> Path:
    return Path(root, ".tick-state", "publication")


def binding(marker: dict) -> dict:
    return {key: value for key, value in marker.items()
            if key not in {"state", "pid", "pgid", "start_time"}}


def read(path: Path, *, missing: object = None) -> object:
    try:
        with open(path, encoding="utf-8", opener=regular_opener) as stream:
            return pipeline.review_reports.loads(stream.read())
    except FileNotFoundError:
        return missing
    except (ValueError, RecursionError):
        return None


def write(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    pipeline.atomic_write(str(path), json.dumps(data, sort_keys=True))


def reviewer_start(path: Path, marker: dict) -> float | None:
    """Use the peer's timestamp only for the exact wrapper and launch contract."""
    try:
        saved = read(path)
    except OSError:
        return None
    if not isinstance(saved, dict) or "start_time" not in saved or not pipeline.valid_marker_process_fields(saved):
        return None
    canonical = pipeline.review_reports.canonical
    if canonical(saved) != canonical({**marker, "start_time": saved["start_time"]}):
        return None
    return saved["start_time"]


def wait_reviewer_start(path: Path, marker: dict, *, exited: Callable[[], bool] | None = None) -> float | None:
    """Wait for the peer's exact process identity when the OS read failed."""
    deadline = time.monotonic() + 5
    while True:
        stamp = reviewer_start(path, marker)
        if stamp is not None or (exited and exited()):
            return stamp
        if time.monotonic() >= deadline:
            raise TimeoutError("cannot confirm the live review wrapper's start time")
        time.sleep(0.02)


def dispatch_path(root: str, marker: dict) -> Path:
    # One admitted writer per stage and item. A replacement dispatch ID
    # in scratch must not hide the controller's record of that launch.
    return directory(root) / f"{marker['stage']}-{marker['pr_number']}.json"


def matches_fixer_handoff(root: str, number: int, head: str, fix_round: str, review: str) -> bool:
    """Match the authenticated recheck to the dispatch that survives scratch cleanup."""
    path = dispatch_path(root, {"stage": "fix", "pr_number": number})
    try:
        path.lstat()
        state = read(path)
    except FileNotFoundError:
        return True  # No local controlled dispatch. Keep legacy and manual review behavior.
    except OSError:
        return False
    marker = state.get("dispatch") if isinstance(state, dict) else None
    if (not isinstance(marker, dict) or marker.get("stage") != "fix"
            or marker.get("pr_number") != number or not review
            or marker.get("review_sha256") != pipeline.review_reports.digest(review)):
        return False
    dispatch_id = marker.get("dispatch_id")
    if not isinstance(dispatch_id, str) or not dispatch_id:
        return False
    token = pipeline.review_reports.digest(dispatch_id)
    if state.get("status") == "published":
        return head == state.get("candidate") and fix_round == f"changed:{token}"
    # A no-change fix leaves the original head and the pending receipt intact.
    return (state.get("status") == "pending" and state.get("candidate") == ""
            and head == marker.get("head_sha") and fix_round == token)


def owner_path(root: str, number: int) -> Path:
    return directory(root) / f"pr-{number}.json"


def ownership(target: pipeline.ResolvedTarget, number: int, branch: str, base: str, head: str) -> dict:
    """The same exact record follows a created or explicitly adopted PR."""
    return {"repo": target.repo, "remote": target.remote, "pr": number, "managed": True,
            "branch": branch, "base": base, "head": head}


def require_owner(root: str, expected: dict, *, confirmed_head: str = "") -> None:
    number = expected["pr"]
    # Python equality treats True and 1 as equal. Compare typed JSON instead.
    canonical = pipeline.review_reports.canonical
    current = canonical(read(owner_path(root, number)))
    if current == canonical(expected):
        return
    # A retried confirmation may already have advanced this exact record.
    if confirmed_head and current == canonical({**expected, "head": confirmed_head}):
        return
    raise Refused(
        f"No rewrite permission for {expected['branch']} at {expected['head']}. "
        f"Inspect the PR. To authorize this head and later pipeline revisions, "
        f"run `pr-pipeline adopt pr:{number}` before requeueing."
    )


def check_branch(github: Callable, repo: str, branch: str, head: str) -> None:
    """Exclude the default branch and verify an existing destination before rewriting it."""
    metadata = github("repo", "view", "github.com/" + repo, "--json", "defaultBranchRef")
    default = metadata.get("defaultBranchRef") if isinstance(metadata, dict) else None
    if (not isinstance(default, dict) or not isinstance(default.get("name"), str)
            or not default["name"] or default["name"] == branch or branch == "main"):
        raise Refused("Cannot exclude the repository default branch or main.")
    if not head:  # Implementation creates a new branch with an empty lease.
        return
    record = github("api", f"repos/{repo}/branches/{quote(branch, safe='')}", "--hostname", "github.com")
    if (not isinstance(record, dict) or record.get("name") != branch
            or record.get("protected") is not False
            or not isinstance(record.get("commit"), dict) or record["commit"].get("sha") != head):
        raise Refused("PR branch is protected or GitHub cannot confirm its protection and head.")


def _issue_check_record(marker: dict) -> dict:
    """Controller proof that this implementer has not crossed the launch gate."""
    return {"dispatch": binding(marker), "status": "checking", "candidate": ""}


def begin_issue_check(root: str, marker: dict) -> None:
    write(dispatch_path(root, marker), _issue_check_record(marker))


def matches_issue_check(root: str, marker: dict) -> bool:
    """Only the exact controller record can distinguish an unstarted lease."""
    canonical = pipeline.review_reports.canonical
    return canonical(read(dispatch_path(root, marker))) == canonical(_issue_check_record(marker))


def pin(root: str, marker: dict) -> None:
    """Store the immutable launch contract outside the writer worktree."""
    write(dispatch_path(root, marker), {
        "dispatch": binding(marker), "status": "pending", "candidate": "",
    })


def fixer_authority_digest(root: str, marker: dict, head: str) -> str:
    """Bind the decision to its dispatch, PR head, publication receipt and owner."""
    context = [marker, head, read(dispatch_path(root, marker)), read(owner_path(root, marker["pr_number"]))]
    return pipeline.review_reports.digest(pipeline.review_reports.canonical(context))


class Refused(ValueError):
    """Publication needs an owner decision."""


class UnboundReceipt(Refused):
    """An interrupted update independently verified without a matching receipt."""

    def __init__(self, head: str, labels: set[str]):
        super().__init__("Missing or inconsistent controller publication record.")
        self.head = head
        self.labels = labels


class CandidateMismatch(Refused):
    """The reported commit does not identify the writer's local revision."""


class Held(Refused):
    """A human hold or another workflow stage takes precedence over harvest."""


class ConfirmationBlocked(Refused):
    """Fixer publication authority is unavailable. Retain the completed result."""


class ConfirmationPending(Exception):
    """Git has the published fix but the same PR still shows its original head."""

    def __init__(self, publisher: Publisher):
        self.marker = publisher.marker
        self.since = publisher.state["stale_since"]
        self.candidate = publisher.state["candidate"]


def fixer_custody(labels: set[str] | list[str], *, allow_handoff: bool) -> bool:
    """Only a fixer finishing publication can share the reviewer pickup."""
    owned = {pipeline.LABEL_FIXING, pipeline.LABEL_CHANGES_REQUESTED}
    allowed = owned | {pipeline.LABEL_REVISED} if allow_handoff else owned
    return bool(owned.intersection(labels)) and set(labels) <= allowed


class Publisher:
    """Dispatch-bound writer publication. Only a verified ref can enter review."""

    def __init__(self, root: str, work: str, marker: dict, *, target: pipeline.ResolvedTarget,
                 git: Callable[..., str], remote_git: Callable[..., str], github: Callable, labels: Callable):
        self.root, self.work, self.marker = root, work, marker
        self.git, self.remote_git = git, remote_git
        self.github, self.labels = github, labels
        self.target = target
        self.number = marker["pr_number"]
        self.create = marker["stage"] == "implement"
        self.original = "" if self.create else marker["head_sha"]
        self.base = marker["base_sha"]
        self.branch = marker["publication"]["branch"]
        self.ref = "refs/heads/" + self.branch
        self.path = dispatch_path(root, marker)
        missing = object()
        state = read(self.path, missing=missing)
        # A controlled fix can resume only with a dispatch-bound record.
        # Unknown state cannot rule out a push that already succeeded.
        unconfirmed = (isinstance(state, dict) and state.get("status") in ("pending", "prepared")
                       and "stale_since" not in state)
        if (marker["publication"]["repo"] != target.repo
                or marker["publication"]["remote"] != target.remote
                or self.branch == marker["base_ref"] or self.branch == "main"
                or (self.create and self.branch != f"agent/issue-{self.number}")):
            # A prepared fix may already have landed on the original target.
            pending = unconfirmed and state["status"] == "pending"
            error = Refused if self.create or pending else ConfirmationBlocked
            raise error("Dispatch repository, remote or destination branch is unsafe or changed.")
        fields = {"dispatch", "status", "candidate"}
        if (not self.create and isinstance(state, dict) and state.get("status") == "published"
                and "stale_since" in state):
            fields.add("stale_since")
            since = state["stale_since"]
            if type(since) is not int or not 0 <= since <= 253402300799:
                raise ConfirmationBlocked("Invalid first stale read in the publication record.")
        if self.create and isinstance(state, dict) and state.get("status") == "published":
            fields.add("handoff_pr")
            # An older published receipt cannot rule out a lost create response.
            number = state.setdefault("handoff_pr", "creating")
            if number is not None and number != "creating" and (type(number) is not int or number <= 0):
                raise Refused("Invalid implementation PR identity in the publication record.")
        if (not isinstance(state, dict)
                or pipeline.review_reports.canonical(state.get("dispatch")) != pipeline.review_reports.canonical(binding(marker))
                or set(state) != fields
                or state["status"] not in ("pending", "prepared", "published")
                or (state["status"] == "pending" and state["candidate"] != "")):
            if not self.create:
                if state is not missing and not unconfirmed:
                    raise ConfirmationBlocked("Invalid controller publication record.")
                # Preserve the owner decision for an interrupted push
                # only when Git and the managed PR still agree.
                head, labels = self.check_fixer_refusal(allow_interrupted=True)
                raise UnboundReceipt(head, labels)
            raise Refused("Missing or inconsistent controller publication record.")
        self.state = state

    def _checkpoint(self, status: str, candidate: str) -> None:
        # A failed prepare write leaves the dispatch pending. Only a saved
        # preparation can precede a push whose result is still unknown.
        state = {**self.state, "status": status, "candidate": candidate}
        if self.create and status == "published":
            state["handoff_pr"] = None
        write(self.path, state)
        self.state = state

    def begin_pr(self) -> None:
        """Record the attempt before GitHub can accept the creation request."""
        if not self.create or self.state["status"] != "published" or self.state["handoff_pr"] is not None:
            raise Refused("No authority to create another implementation PR.")
        self.state["handoff_pr"] = "creating"
        write(self.path, self.state)

    def bind_pr(self, number: int) -> None:
        """Pin the returned or rediscovered PR before any further side effect."""
        if (not self.create or self.state["status"] != "published"
                or type(number) is not int or number <= 0
                or self.state["handoff_pr"] not in (None, "creating", number)):
            raise Refused("Implementation PR differs from the publication record.")
        if self.state["handoff_pr"] != number:
            self.state["handoff_pr"] = number
            write(self.path, self.state)

    def _verify_target(self) -> None:
        try:
            pipeline.validate_target_context(self.target, cwd=Path.cwd())
        except ValueError as exc:
            raise Refused("Cannot verify the original Git remote in the controller checkout.") from exc

    def _remote(self, ref: str) -> str:
        # Exact ref only. A missing branch is usable only with a creation lease.
        result = self.remote_git("ls-remote", "--refs", self.target.remote, ref)
        if not result:
            return ""
        sha, _, name = result.partition("\t")
        if name != ref or not re.fullmatch("[a-f0-9]{40}", sha):
            raise Refused("Cannot verify remote ref " + ref)
        return sha

    def _open(self, kind: str, number: int, fields: str) -> tuple[dict, set[str]]:
        item = self.github(kind, "view", str(number), "--json", "state,labels" + fields)
        labels = self.labels(item)
        if labels is None or item.get("state") != "OPEN":
            raise Refused(f"Cannot verify that {kind} #{number} is open with readable workflow labels.")
        if pipeline.HOLD_LABELS.intersection(labels):
            raise Held("Publication stopped by a human hold.")
        return item, set(labels)

    def _pr_identity(self, number: int, *, with_body: bool = False) -> tuple[dict, set[str]]:
        fields = ",number,headRefName,headRefOid,baseRefName,isCrossRepository,headRepository,headRepositoryOwner"
        item, labels = self._open("pr", number, fields + (",body" if with_body else ""))
        if not self.create and not fixer_custody(labels, allow_handoff=True):
            raise Held("The fixer no longer owns this PR.")
        owner, repo = item.get("headRepositoryOwner"), item.get("headRepository")
        if (type(item.get("number")) is not int or item["number"] != number
                or item.get("isCrossRepository") is not False
                or not isinstance(owner, dict) or not isinstance(repo, dict)
                or not pipeline.same_repository(f"{owner.get('login')}/{repo.get('name')}", self.target.repo)
                or item.get("headRefName") != self.branch
                or item.get("baseRefName") != self.marker["base_ref"]):
            raise Refused("PR number, repository, branch or base differs from the publication contract.")
        return item, labels

    def check_fixer_refusal(self, *, allow_interrupted: bool = False) -> tuple[str, set[str]]:
        """Return the Git-confirmed head and workflow labels of the same managed PR."""
        try:
            self._verify_target()
            item, labels = self._pr_identity(self.number)
            head = self._remote(self.ref)
            if not head or item.get("headRefOid") != head:
                raise Refused("Git and GitHub disagree.")
            if head != self.original and not (
                allow_interrupted and head == self.git("-C", self.work, "rev-parse", "HEAD")
            ):
                raise Refused("Unexpected remote head.")
            require_owner(self.root, self._ownership(self.number, self.original))
            return head, labels
        except Held:
            raise
        except (ValueError, subprocess.CalledProcessError, OSError) as exc:
            raise ConfirmationBlocked("Cannot verify the PR for a publication refusal.") from exc

    def check_fixer_terminal(self, head: str, *, legacy: bool) -> set[str]:
        """Return the saved head's current workflow labels without advancing ownership."""
        if self.state["status"] == "pending":
            # A pending receipt rules out a push. A refusal can itself
            # concern missing ownership. Older archives have no record
            # of that exception, so require the original managed head.
            if legacy:
                if head != self.original:
                    raise Refused("Cannot verify a previous fixer decision at a different head.")
                require_owner(self.root, self._ownership(self.number, head))
        else:
            candidate = self.state["candidate"]
            if (not isinstance(candidate, str) or not re.fullmatch("[a-f0-9]{40}", candidate)
                    or candidate == self.original):
                raise Refused("The publication receipt does not identify a new revision.")
            if not self.published(head):
                if head != self.original or "stale_since" in self.state:
                    raise Refused("The saved refusal no longer matches the original head.")
                _, labels = self.check_fixer_refusal()
                return labels
        _, labels = self.check_pr(self.number, head, terminal=True)
        return labels

    def check_pr(self, number: int, head: str, *, with_body: bool = False,
                 confirming: bool = False, terminal: bool = False) -> tuple[dict, set[str]]:
        """Verify the PR and, for published fixes, the ref and current managed head."""
        item, labels = self._pr_identity(number, with_body=with_body)
        live_head = item.get("headRefOid")
        if terminal and live_head != head:
            raise Refused("PR head differs from the saved terminal decision.")
        if not self.create and self.state["status"] == "published":
            if number != self.number or not self.published(head) or live_head not in (self.original, head):
                raise Refused("PR head or identity differs from the published fix.")
            # A matching GitHub snapshot can itself lag a competing Git update.
            self._verify_target()
            if self._remote(self.ref) != head:
                raise Refused("Git no longer confirms the published fix.")
            # Only confirmation may advance the original owner. Later writes
            # require the candidate even if GitHub regresses to the old head.
            expected = self.original if confirming else head
            require_owner(self.root, self._ownership(number, expected), confirmed_head=head)
            if live_head == self.original:
                if "stale_since" not in self.state:
                    self.state["stale_since"] = int(time.time())
                    write(self.path, self.state)
                raise ConfirmationPending(self)
        elif live_head != head:
            raise Refused("PR head differs from the publication contract.")
        return item, labels

    def _ownership(self, number: int, head: str) -> dict:
        return ownership(self.target, number, self.branch, self.marker["base_ref"], head)

    def _policy(self) -> None:
        check_branch(self.github, self.target.repo, self.branch, self.original)
        if self.create:
            self._open("issue", self.number, "")
            return
        self.check_pr(self.number, self.original)
        require_owner(self.root, self._ownership(self.number, self.original))

    def _candidate(self, candidate: str) -> None:
        if (not re.fullmatch("[0-9a-f]{40}", candidate)
                or candidate == self.original
                or self.git("-C", self.work, "rev-parse", "HEAD") != candidate):
            raise CandidateMismatch("Candidate does not identify a new local HEAD.")
        # Read the object itself so grafts and replace refs cannot mask parents.
        raw = self.git("--no-replace-objects", "cat-file", "commit", candidate)
        headers, _, message = raw.partition("\n\n")
        parents = [line[7:] for line in headers.splitlines() if line.startswith("parent ")]
        if parents != [self.base]:
            raise Refused("Candidate must have the fetched base as its only parent.")
        subject, _, body = message.partition("\n\n")
        what, _, why = body.partition("\nWhy:\n")
        if (not subject.strip() or "\n" in subject or not what.startswith("What:\n")
                or not what[6:].strip() or not why.strip()):
            raise Refused("A complete subject and nonempty What: and Why: sections are required.")
        tree = self.git("-C", self.work, "write-tree")
        if (not headers.startswith("tree " + tree + "\n")
                or tree == self.git("rev-parse", self.base + "^{tree}")
                or self.git("-C", self.work, "diff", "--name-only", "HEAD", "--")):
            raise Refused("Local tree is dirty or empty. Verify the complete PR diff.")
        if not self.create and tree == self.marker["publication"]["tree"]:
            # A new parent or timestamp alone does not address a finding.
            original = self.git("--no-replace-objects", "cat-file", "commit", self.original)
            if message.split() == original.partition("\n\n")[2].split():
                raise Refused("Neither the staged PR nor its commit message changed.")

    def unchanged(self) -> None:
        """A no-change run must leave the pre-staged PR exactly as supplied."""
        if (self.state["status"] != "pending"
                or self.git("-C", self.work, "rev-parse", "HEAD") != self.base
                or self.git("-C", self.work, "write-tree") != self.marker["publication"]["tree"]
                or self.git("-C", self.work, "diff", "--name-only", "--")):
            raise Refused("No-change run modified the staged PR or created a commit.")
        self.check_pr(self.number, self.original)

    def publish(self, candidate: str) -> None:
        self._candidate(candidate)
        status = self.state["status"]
        if status != "pending" and self.state["candidate"] != candidate:
            raise Refused("Publication receipt names another candidate.")
        self._verify_target()
        live = self._remote(self.ref)
        if live == candidate and status in ("prepared", "published"):
            # A fixer already had authority over this branch. For creation,
            # a matching object cannot tell us who installed the ref.
            if status == "prepared":
                if self.create:
                    raise Refused("Cannot confirm who created the implementation branch. "
                                  "Check ownership before retrying.")
                self._checkpoint("published", candidate)
            return
        if not self.create and status != "pending":
            # The original SHA can also mean someone rolled back a successful push.
            raise Refused("Cannot confirm the previous rewrite. Check the branch before redispatch.")
        if live != self.original or status == "published":
            raise Refused("Remote head changed outside this publication. Original lease retained.")
        # The verified parent is the base fetched at dispatch. The lease
        # protects the destination branch even if the base advances.
        self._policy()
        if status == "pending":
            self._checkpoint("prepared", candidate)
        # Never derive the expected SHA from tracking refs or a retry's read.
        self._verify_target()
        refspec = f"{candidate}:{self.ref}"
        try:
            output = self.remote_git("-c", f"remote.{self.target.remote}.mirror=false", "push",
                                     "--porcelain", "--no-follow-tags", "--recurse-submodules=no",
                                     f"--force-with-lease={self.ref}:{self.original}",
                                     self.target.remote, refspec)
        except subprocess.CalledProcessError:
            if self.create or self._remote(self.ref) != candidate:
                raise Refused(f"Git rejected publication of {candidate} to {self.ref}. "
                              "Check branch protection, repository policy and the original lease.") from None
        else:
            # Git also exits zero for an up-to-date ref, even with an empty lease.
            if self.create and not any(line.startswith(f"*\t{refspec}\t") for line in output.splitlines()):
                raise Refused("Git did not confirm creation of the implementation branch. Check ownership.")
        if self._remote(self.ref) != candidate:
            raise Refused("Published head differs from the intended revision.")
        self._checkpoint("published", candidate)

    def published(self, candidate: str) -> bool:
        return self.state["status"] == "published" and self.state["candidate"] == candidate

    def check_fixer_replay(self, candidate: str | None) -> None:
        """A changed or invalid result cannot dismiss a possible rewrite."""
        status = self.state["status"]
        if status == "pending" or (candidate and self.state["candidate"] == candidate):
            return
        if status == "prepared" or not candidate or "stale_since" in self.state:
            raise ConfirmationBlocked("Fixer result no longer matches the publication candidate.")
        # A conflicting receipt before the first push still needs an owner
        # decision when both Git and the managed PR remain at the original.
        self.check_fixer_refusal()
        raise Refused("Publication receipt names another candidate.")

    def confirm_pr(self, number: int, candidate: str) -> set[str]:
        """Bind ownership to the verified PR and return its current workflow labels."""
        if not self.published(candidate) or (not self.create and number != self.number):
            raise Refused("No matching publication receipt for this PR.")
        _, labels = self.check_pr(number, candidate, confirming=True)
        if self.create:
            self.bind_pr(number)
        write(owner_path(self.root, number), self._ownership(number, candidate))
        return labels
