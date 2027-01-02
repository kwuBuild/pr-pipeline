"""Controller custody for one current commit per PR."""

from __future__ import annotations

import json
import re
import subprocess
import time
from collections.abc import Callable, Sequence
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


def dispatch_path(root: str, marker: dict) -> Path:
    # One admitted writer per stage and item. A replacement dispatch ID
    # in scratch must not hide the controller's record of that launch.
    return directory(root) / f"{marker['stage']}-{marker['pr_number']}.json"


def _conflict_path(root: str, number: int) -> Path:
    return directory(root) / f"conflict-{number}.json"


def _text_key(body: str) -> str:
    # The controller digests its own text before GitHub can normalize the line endings.
    return pipeline.review_reports.digest(body.replace("\r\n", "\n").strip())


def _request_key(request: dict | None) -> dict | None:
    """Identify an approved request by its source and exact text, as a receipt does."""
    if request is None:
        return None
    return {"source": pipeline.approved_input_identity(request),
            "body_sha256": pipeline.review_reports.digest(request["body"])}


_MISSING_REVIEW = "The review that accompanied the merge conflict is missing. Run a new review."


def _valid_pair(pair: object) -> bool:
    return (isinstance(pair, list) and len(pair) == 2
            and all(isinstance(oid, str) and re.fullmatch("[a-f0-9]{40}", oid) for oid in pair))


def _conflict_record(root: str, number: int) -> dict | None:
    missing = object()
    try:
        record = read(_conflict_path(root, number), missing=missing)
    except OSError as exc:
        raise Refused("Cannot read the merge conflict record. Run a new review.") from exc
    if record is missing:
        return None
    if (not isinstance(record, dict) or set(record) - {"comparison"} != {"review", "request", "notice", "confirmed"}
            or not isinstance(record["review"], str) or not isinstance(record["notice"], str)
            or type(record["confirmed"]) is not bool
            or ("comparison" in record and (record["confirmed"] or not _valid_pair(record["comparison"])))
            or (record["request"] is not None and (
                not isinstance(record["request"], dict)
                or set(record["request"]) != {"source", "body_sha256"}
                or not all(isinstance(value, str) for value in record["request"].values())))):
        raise Refused("Invalid merge conflict record. Run a new review.")
    return record


def _selection(review: str, request: dict | None, confirmed: bool) -> dict:
    return {"review": _text_key(review), "request": _request_key(request), "notice": "", "confirmed": confirmed}


def check_selection(root: str, number: int, compare: Callable[[str, str], bool],
                    *, pair: tuple[str, str] | None = None,
                    ready: tuple[str, dict | None] | None = None) -> bool:
    """Start a merge check, or finish one interrupted before its result was saved.

    Record the fetched commits before asking Git. An interrupted write leaves
    the same two commits to check, even if the target has moved since then.
    Bind the original selection before checking the live history for losses.
    """
    record = _conflict_record(root, number)
    # A ready PR has no preceding fixer pickup. Save the original selection
    # and both commits in one write before Git can report a conflict.
    if ready and pair and record is None:
        record = _selection(*ready, confirmed=False)
    if record is None:
        return compare(*pair) if pair else False
    if record["confirmed"]:
        return True
    path = _conflict_path(root, number)
    if pair is not None:
        if "comparison" in record or not _valid_pair(list(pair)):
            raise Refused("Cannot start a new merge comparison.")
        record["comparison"] = list(pair)
        write(path, record)
    if "comparison" not in record:
        return False
    record["confirmed"] = compare(*record["comparison"])
    del record["comparison"]
    if ready and not record["confirmed"]:
        clear_conflict(root, number)
    else:
        write(path, record)
    return record["confirmed"]


def record_conflict(root: str, number: int, reviews: Sequence[str], request: dict | None = None,
                    notices: Sequence[str] = (), *, confirmed: bool) -> None:
    """Save what a fix must answer before any step can consume or drop it.

    ``reviews`` is the authenticated history, oldest first. It ends with the
    outstanding review and is the only proof that a later review replaced the
    saved one. For the same review, a request can join the record, but a saved
    one cannot disappear or change on its own. ``notices`` are the trusted
    controller notices posted before ``request``. The one that held this record
    asks for a decision, so a later approved request is an explicit replacement.

    Until Git confirms a conflict, the record is only the first selection of an
    ordinary fix, which can still change its inputs. Keep that selection for the
    merge check to compare. Once ``confirmed``, a lost or changed input refuses.
    """
    keys = [_text_key(review) for review in reviews]
    fresh = _selection(reviews[-1], request, confirmed)
    record = _conflict_record(root, number)
    if record and "comparison" in record:
        raise Refused("Finish the pending merge comparison before replacing the selection.")
    if record is not None and not _superseded(record["review"], keys):
        fresh["confirmed"] = confirmed = confirmed or record["confirmed"]
        lost = ""
        if record["review"] != fresh["review"]:
            lost = _MISSING_REVIEW
        elif record["request"] == fresh["request"]:
            fresh["notice"] = record["notice"]
        elif record["request"] is not None and (
            request is None or record["notice"] not in map(_text_key, notices)
        ):
            lost = ("The approved request selected for the merge conflict is missing or changed. "
                    "Post a fresh approved request after this notice to replace it.")
        if lost and confirmed:
            # Git confirmed the conflict even though the selected input is
            # gone. Keep that selection binding through the refusal and any
            # later answer to its notice, even if the target then clears.
            if not record["confirmed"]:
                write(_conflict_path(root, number), {**record, "confirmed": True})
            raise Refused(lost)
        if lost or record == fresh:
            return
    write(_conflict_path(root, number), fresh)


def record_conflict_notice(root: str, number: int, body: str) -> None:
    """Name the notice whose answer may replace the saved request."""
    try:
        record = _conflict_record(root, number)
    except Refused:
        return  # The notice must still be able to report the damaged record.
    if record is not None:
        write(_conflict_path(root, number), {**record, "notice": _text_key(body)})


def answers_setup(root: str, number: int, review: str, notices: Sequence[str]) -> bool:
    """Only the saved setup question can authorize a replacement at hold release."""
    record = _conflict_record(root, number)
    return bool(record and record["review"] == _text_key(review)
                and record["notice"] in map(_text_key, notices))


def clear_conflict(root: str, number: int) -> None:
    """A receipt took custody, a new review superseded it, or no work remains."""
    _conflict_path(root, number).unlink(missing_ok=True)


def _superseded(key: object, keys: list[str]) -> bool:
    """A later review replaces an earlier one that is still in the history."""
    return key in keys and key != keys[-1]


def needs_conflict_history(root: str, number: int) -> bool:
    """Return whether a clean ready PR still needs its live instructions checked."""
    try:
        record = _conflict_record(root, number)
        if record and (record["confirmed"] or "comparison" in record):
            return True
        return _unfinished_conflict(root, number, [])
    except Refused:
        # Report damaged evidence only after checking who owns the ready label.
        return True


def owes_conflict_inputs(root: str, number: int, reviews: list[str]) -> bool:
    """Check whether a clean squash must still answer a confirmed conflict's inputs."""
    record = _conflict_record(root, number)
    if record and "comparison" in record:
        raise Refused("Finish the pending merge comparison before checking the selection.")
    if record is not None and record["confirmed"]:
        keys = [_text_key(review) for review in reviews]
        if record["review"] not in keys:
            raise Refused(_MISSING_REVIEW)
        if not _superseded(record["review"], keys):
            return True
    return _unfinished_conflict(root, number, reviews)


def _unfinished_conflict(root: str, number: int, reviews: list[str]) -> bool:
    """A later clean squash cannot retire an unfinished conflict dispatch."""
    path = dispatch_path(root, {"stage": "fix", "pr_number": number})
    missing = object()
    try:
        state = read(path, missing=missing)
    except OSError as exc:
        raise Refused("Cannot read the previous fixer handoff.") from exc
    if state is missing:
        return False
    if not isinstance(state, dict):
        raise Refused("Cannot identify the previous fixer handoff.")
    if state.get("status") not in ("unstarted", "pending"):
        return False
    marker = state.get("dispatch")
    if not isinstance(marker, dict):
        raise Refused("Missing previous fixer dispatch.")
    target, handoff = marker.get("publication"), marker.get("review_handoff")
    conflict = handoff.get("conflict") if isinstance(handoff, dict) else None
    if isinstance(conflict, dict) and _superseded(
        conflict.get("review_sha256"), [pipeline.review_reports.digest(review) for review in reviews],
    ):
        return False
    return conflict is not None or (isinstance(target, dict) and "index" in target)


def fixer_handoff(root: str, number: int, head: str, fix_round: str, review: str,
                  *, retry_review: str = "", retry_approved: dict | None = None,
                  last_fix: str = "", retry_setup: Callable[[dict], bool] | None = None) -> dict | None:
    """Return the pinned snapshot only for the authenticated recheck and exact head."""
    path = dispatch_path(root, {"stage": "fix", "pr_number": number})
    try:
        path.lstat()
        state = read(path)
    except FileNotFoundError:
        return None  # No local controlled dispatch. Keep legacy and manual review behavior.
    except OSError as exc:
        raise Refused("Cannot read the previous fixer handoff.") from exc
    marker = state.get("dispatch") if isinstance(state, dict) else None
    # The receipt is also pending after a no-change fix or a lost result.
    # Require the exact controller question and a newer approved answer.
    if (retry_review and retry_approved and last_fix and isinstance(marker, dict)
            and state == _pending_record(marker)
            and pipeline.valid_marker({**marker, "state": "launching"}, expected_pr=number, expected_stage="fix")
            and "conflict" in marker["review_handoff"] and marker["head_sha"] == head
            and pipeline.reviewed_head(retry_review, head, marker["base_ref"], fix_round)
            and pipeline.review_reports.digest(retry_review) == marker["review_handoff"]["conflict"]["review_sha256"]
            and pipeline.approved_input_identity(retry_approved) != marker.get("approved_input_sha256")):
        token = pipeline.review_reports.digest(marker["dispatch_id"])
        metadata = last_fix.replace("\r\n", "\n").partition("\n\n")[0].splitlines()
        if (pipeline.fixer_reports.CONFLICT_QUESTION.format(token) in metadata
                and pipeline.fixer_reports.CONFLICT_MARKER.format(token) in metadata
                and f"<!-- pr-pipeline:fix-dispatch {token} -->" in metadata
                and f"<!-- pr-pipeline:fix-review {marker['review_sha256']} -->" in metadata):
            return None
    # Dispatch can also retry a proven launch failure without a new answer.
    if retry_review and isinstance(marker, dict) and state.get("status") == "unstarted":
        digest = pipeline.review_reports.digest
        selected = retry_approved["body"] if retry_approved else retry_review
        source = pipeline.approved_input_identity(retry_approved) if retry_approved else None
        if (state == _unstarted_record(marker, retry_review)
                and "publication" in marker
                and pipeline.valid_marker({**marker, "state": "launching"}, expected_pr=number, expected_stage="fix")
                and marker["head_sha"] == head
                and pipeline.reviewed_head(retry_review, head, marker["base_ref"], fix_round)):
            previous = marker.get("approved_input_sha256")
            if marker["review_sha256"] == digest(selected) and previous == source:
                return None
            # A different approved source starts a new dispatch only after
            # the controller's setup notice for this exact failed launch.
            conflict = marker["review_handoff"].get("conflict")
            if (source and source != previous and conflict and retry_setup
                    and conflict["review_sha256"] == digest(retry_review) and retry_setup(marker)):
                return None
        raise Refused("Unstarted fixer inputs differ from the current review.")
    if (not isinstance(marker, dict) or marker.get("stage") != "fix"
            or marker.get("pr_number") != number or not review
            or marker.get("review_sha256") != pipeline.review_reports.digest(review)
            or not pipeline.review_reports.valid_handoff(marker.get("review_handoff"))
            or marker["review_handoff"]["comment_sha256"] != marker["review_sha256"]
            or not isinstance(marker.get("dispatch_id"), str) or not marker["dispatch_id"]):
        raise Refused("Missing or inconsistent prior fixer evidence.")
    token = pipeline.review_reports.digest(marker["dispatch_id"])
    # A no-change fix leaves the original head and the pending receipt intact.
    if ((state.get("status") == "published" and head == state.get("candidate")
         and fix_round == f"changed:{token}")
            or (state.get("status") == "pending" and state.get("candidate") == ""
                and head == marker.get("head_sha") and fix_round == token)):
        return marker["review_handoff"]
    raise Refused("Prior fixer report does not match the current head and round.")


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


def _pending_record(marker: dict) -> dict:
    return {"dispatch": binding(marker), "status": "pending", "candidate": ""}


def pin(root: str, marker: dict) -> None:
    """Store the immutable launch contract outside the writer worktree."""
    write(dispatch_path(root, marker), _pending_record(marker))


def _unstarted_record(marker: dict, review: str) -> dict:
    return {"dispatch": binding(marker), "status": "unstarted", "candidate": "",
            "pipeline_review_sha256": pipeline.review_reports.digest(review)}


def record_unstarted_fixer(root: str, marker: dict, review: str) -> None:
    """The launcher knows no child started. Never downgrade a different receipt."""
    path = dispatch_path(root, marker)
    canonical = pipeline.review_reports.canonical
    if canonical(read(path)) != canonical(_pending_record(marker)):
        raise Refused("Cannot confirm the unstarted fixer dispatch.")
    write(path, _unstarted_record(marker, review))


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


class InputsUnavailable(Held):
    """GitHub cannot confirm the inputs of a conflict fix. Retain the work for retry."""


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
        if "index" in self.marker["publication"]:
            if self.git("-C", self.work, "ls-files", "--unmerged"):
                raise Refused("The fixer left unmerged entries in the index.")
            try:
                self.git("-C", self.work, "diff", "--check", self.base, candidate, "--")
            except subprocess.CalledProcessError:
                raise Refused("Check the resolution for leftover conflict markers or whitespace errors.") from None
        tree = self.git("-C", self.work, "write-tree")
        if (not headers.startswith("tree " + tree + "\n")
                or tree == self.git("rev-parse", self.base + "^{tree}")
                or self.git("-C", self.work, "diff", "--name-only", "HEAD", "--")):
            raise Refused("Local tree is dirty or empty. Verify the complete PR diff.")
        if not self.create and tree == self.marker["publication"].get("tree"):
            # A new parent or timestamp alone does not address a finding.
            original = self.git("--no-replace-objects", "cat-file", "commit", self.original)
            if message.split() == original.partition("\n\n")[2].split():
                raise Refused("Neither the staged PR nor its commit message changed.")

    def unchanged(self) -> None:
        """A no-change run must leave the pre-staged PR exactly as supplied."""
        if ("index" in self.marker["publication"] or self.state["status"] != "pending"
                or self.git("-C", self.work, "rev-parse", "HEAD") != self.base
                or self.git("-C", self.work, "write-tree") != self.marker["publication"]["tree"]
                or self.git("-C", self.work, "diff", "--name-only", "--")):
            raise Refused("No-change run modified the staged PR or created a commit.")
        self.check_pr(self.number, self.original)

    def publish(self, candidate: str, confirm_inputs: Callable[[], None] = lambda: None) -> None:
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
        # Last read before the first push. A refusal here leaves a pending
        # receipt, which still rules out a rewrite.
        confirm_inputs()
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
