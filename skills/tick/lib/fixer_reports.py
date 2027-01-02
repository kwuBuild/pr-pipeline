"""Fixer report transport. Mechanical validation never approves a revision."""

from __future__ import annotations

import re

import review_reports

VERSION = 2
AUTHOR_ALLOWANCE = review_reports.AUTHOR_ALLOWANCE
PUSHED = "FIXES_PUSHED_RECHECK_NEEDED"
NO_CHANGE = "NO_CHANGES_RECHECK_NEEDED"
HUMAN = "NEEDS_HUMAN_DECISION"
WAIVER = "VERIFICATION_UNCONFIGURED_WAIVER"
LEGACY_NOTE = "Legacy fixer evidence: this dispatch predates complete per-finding report validation."
COMMENT_MARKER = "<!-- pr-pipeline:fix-report 2 -->"
CONFLICT_MARKER = "<!-- pr-pipeline:merge-conflict {} -->"
CONFLICT_QUESTION = "<!-- pr-pipeline:conflict-question {} -->"
TEXT_FIELDS = {"dispatch_id", "pinned_head", "published_head", "review_sha256", "outcome",
               "verification", "verification_status"}
COMMON = TEXT_FIELDS | {"report_protocol_version", "findings", "verification_waiver"}
REQUIRED = COMMON | {"test_evidence"}
# Accept the complete earlier v2 shape on either transport. Never advertise
# those fields to new writers or accept a partial mixture of the two shapes.
EARLIER_TEXT_FIELDS = {"revision_summary", "documentation", "remaining_work"}
EARLIER_REQUIRED = COMMON | EARLIER_TEXT_FIELDS
FINDING_FIELDS = {"reference", "disposition", "assessment", "evidence", "change"}
OUTCOMES = (PUSHED, NO_CHANGE, HUMAN)
VERIFICATION_STATUSES = ("passed", "failed", "unavailable")
WAIVERS = ("", WAIVER)
DISPOSITIONS = ("repair", "replacement", "no-change", "unresolved")
# Dispatch-marker value for a fixer launched with ``claude -p --json-schema``.
# Its report arrives in the result's ``structured_output`` object. A marker
# without it predates the schema transport and keeps the final-message parse.
STRUCTURED_TRANSPORT = "structured_output"
MISSING_STRUCTURED_REPORT = (
    "Missing structured revision report: the fixer was launched with the report schema, "
    "but its result has no structured_output object."
)


def schema() -> dict:
    """Return the JSON Schema passed to ``claude -p --json-schema``.

    The field sets above are the single definition of the report shape. This
    schema only makes Claude Code return that shape in ``structured_output``;
    :func:`validation_problem` and the binding checks still decide validity.
    """
    enums = {"outcome": OUTCOMES, "verification_status": VERIFICATION_STATUSES}
    properties: dict[str, dict] = {
        field: ({"type": "string", "enum": list(enums[field])} if field in enums
                else {"type": "string", "minLength": 1})
        for field in sorted(TEXT_FIELDS)
    }
    finding = {
        "type": "object",
        "properties": {
            field: ({"type": "string", "enum": list(DISPOSITIONS)} if field == "disposition"
                    else {"type": "string", "minLength": 1})
            for field in sorted(FINDING_FIELDS)
        },
        "required": sorted(FINDING_FIELDS),
        "additionalProperties": False,
    }
    properties.update({
        "report_protocol_version": {"type": "integer", "const": VERSION},
        "findings": {"type": "array", "minItems": 1, "items": finding},
        "verification_waiver": {"type": "string", "enum": list(WAIVERS)},
        "test_evidence": {"type": "string"},
    })
    return {"type": "object", "properties": properties, "required": sorted(REQUIRED),
            "additionalProperties": False}


def valid_write_transport(result: object, engine: str) -> bool:
    """Match the dispatch route before reading an outcome, including on failure."""
    if not isinstance(result, dict):
        return False
    if engine in ("claude", "claude-ds"):
        # The Claude adapter normally omits engine on both routes.
        return result.get("engine", engine) == engine
    return (engine == "codex" and result.get("engine") == "codex"
            and type(result.get("engine_exit_status")) is int
            and type(result.get("is_error")) is bool
            and type(result.get("turn_completed")) is bool)


def writer_succeeded(result: dict, *, engine: str) -> bool:
    """The dispatch selects the exit proof, even for contradictory results."""
    if not valid_write_transport(result, engine):
        return False
    codex = engine == "codex"
    status = result.get("engine_exit_status" if codex else "claude_exit_status")
    return (result.get("is_error") is False and type(status) is int and status == 0
            and (not codex or result.get("turn_completed") is True))


def parse_result(result: object, version: object,
                 transport: object = None, *, engine: str = "claude") -> tuple[dict | None, str]:
    """Read only the dedicated JSON outcome, never tokens in authored prose.

    ``transport`` comes from the dispatch marker, never from the result. With
    :data:`STRUCTURED_TRANSPORT` the report is the ``structured_output`` object
    and the final chat message is ignored. Without it (a dispatch launched
    before the schema transport) the whole final message must be the JSON report.
    """
    if (type(version) is not int or version != VERSION
            or transport not in (None, STRUCTURED_TRANSPORT)
            or not isinstance(result, dict)
            or type(result.get("report_protocol_version")) is not int
            or result.get("report_protocol_version") != version):
        return None, "Fixer result protocol does not match dispatch."
    if not writer_succeeded(result, engine=engine):
        return None, "Fixer engine did not complete successfully."
    if transport == STRUCTURED_TRANSPORT:
        report = result.get("structured_output")
        if not isinstance(report, dict):
            return None, MISSING_STRUCTURED_REPORT
    else:
        try:
            report = review_reports.loads(result["result"])
        except (KeyError, TypeError, ValueError, RecursionError):
            return None, "Missing or malformed JSON revision report; a bare sentinel is incomplete."
    problem = validation_problem(report)
    return (None, problem) if problem else (report, "")


def validation_problem(report: object) -> str:
    if not isinstance(report, dict):
        return "Missing or unknown revision report fields."
    fields = report.keys()
    if fields == REQUIRED:
        if not isinstance(report["test_evidence"], str):
            return "Revision test evidence must be text."
        text_fields = TEXT_FIELDS
    elif fields == EARLIER_REQUIRED or fields == EARLIER_REQUIRED | {"additional_context"}:
        if not isinstance(report.get("additional_context", ""), str):
            return "Additional context must be text."
        text_fields = TEXT_FIELDS | EARLIER_TEXT_FIELDS
    else:
        return "Missing or unknown revision report fields."
    if type(report["report_protocol_version"]) is not int or report["report_protocol_version"] != VERSION:
        return "Revision report protocol does not match dispatch."
    if any(not isinstance(report[k], str) or not report[k].strip() for k in text_fields):
        return "Required revision fields must contain text."
    if report["outcome"] not in OUTCOMES:
        return "Unknown revision outcome."
    if report["verification_status"] not in VERIFICATION_STATUSES:
        return "Unknown verification status."
    if report["verification_waiver"] not in WAIVERS:
        return "Invalid verification waiver."
    if any(not re.fullmatch(r"[a-f0-9]{40}", report[k]) for k in ("pinned_head", "published_head")):
        return "Revision heads must be full commit identities."
    if not re.fullmatch(r"[a-f0-9]{64}", report["review_sha256"]):
        return "Invalid original review fingerprint."
    findings = report["findings"]
    if not isinstance(findings, list) or not findings:
        return "Revision needs the original finding responses."
    refs = set()
    for finding in findings:
        if (not isinstance(finding, dict) or set(finding) != FINDING_FIELDS
                or any(not isinstance(v, str) or not v.strip() for v in finding.values())):
            return "Every finding needs a reference, disposition, assessment, evidence and change or reason."
        if finding["reference"] in refs:
            return "Duplicate finding reference."
        refs.add(finding["reference"])
        if finding["disposition"] not in DISPOSITIONS:
            return "Unknown finding disposition."
    try:
        review_reports.canonical(report).encode("utf-8")
    except UnicodeError:
        return "Report contains invalid Unicode."
    return ""


def binding_problem(report: dict, *, dispatch_id: str, pinned_head: str,
                    review_sha256: str, review_handoff: object) -> str:
    if (not review_reports.valid_handoff(review_handoff)
            or review_handoff["comment_sha256"] != review_sha256):
        return "Missing or inconsistent originating review snapshot."
    if (not dispatch_id or report["dispatch_id"] != dispatch_id
            or report["pinned_head"] != pinned_head or report["review_sha256"] != review_sha256):
        return "Revision report does not match its dispatch, pinned head or originating review."
    if {f["reference"] for f in report["findings"]} != set(review_handoff["finding_refs"]):
        return "Missing or unknown originating finding references."
    if review_handoff.get("conflict", {}).get("paths") and report["outcome"] != HUMAN:
        if (report["outcome"] != PUSHED or any(
                f["disposition"] not in {"repair", "replacement"}
                for f in report["findings"] if ":merge:" in f["reference"])):
            return "Each merge conflict requires a verified resolution in a new commit."
    return ""


def outcome_problem(report: dict, *, current_head: str, verification_unconfigured: bool) -> str:
    if report["published_head"] != current_head:
        return "Reported published head does not match the current PR head."
    outcome = report["outcome"]
    dispositions = {f["disposition"] for f in report["findings"]}
    if outcome == HUMAN:
        return ""
    if "unresolved" in dispositions or report["verification_status"] != "passed":
        return "Unresolved findings or unavailable/failed verification require a human-decision outcome."
    if verification_unconfigured and report["verification_waiver"] != WAIVER:
        return "Empty verification grants require an explicit completion waiver."
    if outcome == NO_CHANGE:
        if dispositions != {"no-change"} or report["published_head"] != report["pinned_head"]:
            return "No-change completion requires all no-change dispositions and the unchanged pinned head."
    elif not dispositions & {"repair", "replacement"} or report["published_head"] == report["pinned_head"]:
        return "Pushed completion requires a repair/replacement and an advanced published head."
    return ""


_SUMMARY_HEADING = "Revision summary"
_RESPONSE_HEADING = "Response to each finding"


def unpublished_conflict(body: str) -> bool:
    """A conflict run's no-change response leaves the PR head and its inputs as they were."""
    lines = body.replace("\r\n", "\n").partition("\n\n")[0].splitlines()
    return any(re.fullmatch("<!-- pr-pipeline:no-change [a-f0-9]{64} -->", line)
               and CONFLICT_MARKER.format(line.split()[2]) in lines for line in lines)


def render(report: dict, header: str, *, body_revision: str, recheck: bool) -> str:
    """Keep new proof in the comment unless the body edit precedes the post."""
    neutralize = review_reports.neutralize
    lines = [header]
    earlier = "revision_summary" in report
    if earlier:
        lines += ["", "## " + _SUMMARY_HEADING, "", neutralize(report["revision_summary"])]
    lines += ["", "## " + _RESPONSE_HEADING]
    replaced = body_revision == "ready"
    fallback = "" if replaced else report.get("test_evidence", "")
    # A recheck can use the current list alongside fresh observations.
    # A withheld candidate cannot vouch for the list in the live body.
    link_tests = not earlier and recheck and body_revision in ("ready", "", "warning-only")
    for finding in report["findings"]:
        lines += ["", "### " + neutralize(finding["reference"]), "",
                  "**Disposition:** " + finding["disposition"], "",
                  neutralize(finding["assessment"]), "", "**Evidence**", "",
                  neutralize(finding["evidence"]), "", "**Change or reason**", "",
                  neutralize(finding["change"])]
        if link_tests:
            lines += ["", "[PR test list](#new-and-changed-tests)"]
    if fallback:
        lines += ["", "## Revision evidence", "", neutralize(fallback)]
    lines += ["", "## Verification", "", "**Status:** " + report["verification_status"]]
    if earlier or (not replaced and report["verification"] != "No exceptions."):
        lines += ["", neutralize(report["verification"])]
    if report["verification_waiver"]:
        lines += ["", "**Verification waiver:** `" + report["verification_waiver"] + "`"]
    for field, title in (("documentation", "PR and documentation updates"), ("remaining_work", "Remaining work"),
                         ("additional_context", "Additional context")):
        if report.get(field):
            lines += ["", "## " + title, "", neutralize(report[field])]
    return "\n".join(lines)


CONFLICT_INTRO = ("Controller detected a merge conflict. The numbered paths match "
                  "the `:merge:N` responses below.\n\n    ")
RECOVERY_INTRO = ("The target now merges cleanly. The findings from before it "
                  "cleared still require responses.\n\n    ")


def conflict_proof(head: str, token: str, snapshot: dict) -> str:
    """Bind the readable controller snapshot to one published commit and dispatch."""
    identity = review_reports.digest(review_reports.canonical([head, token, snapshot]))
    return f"<!-- pr-pipeline:conflict-proof {identity} -->"


def conflict_context(body: str, head: str, token: str, prior: dict) -> dict | None:
    """Rebuild the handoff from an authenticated fixer comment, never engine prose."""
    metadata, _, content = body.replace("\r\n", "\n").partition("\n\n")
    lines = metadata.splitlines()
    markers = [line for line in lines if line.startswith("<!-- pr-pipeline:merge-conflict ")]
    proofs = [line for line in lines if line.startswith("<!-- pr-pipeline:conflict-proof ")]
    if not markers and not proofs:
        return None
    dispatch = token.removeprefix("changed:")
    if (not re.fullmatch("[a-f0-9]{64}", dispatch)
            or markers != [CONFLICT_MARKER.format(dispatch)]
            or lines.count(f"<!-- pr-pipeline:fix-dispatch {dispatch} -->") != 1):
        raise ValueError("Missing or inconsistent published conflict dispatch.")
    # Only the controller part, ahead of the first authored heading, can supply paths.
    controller, _, report = content.partition("\n\n## ")
    heading, newline, _ = report.partition("\n")
    intro = RECOVERY_INTRO if RECOVERY_INTRO in controller else CONFLICT_INTRO
    if (not newline or heading not in (_SUMMARY_HEADING, _RESPONSE_HEADING)
            or controller.count(CONFLICT_INTRO) + controller.count(RECOVERY_INTRO) != 1):
        raise ValueError("Missing controller conflict context.")
    try:
        conflict = review_reports.loads(controller.partition(intro)[2])
    except RecursionError as exc:
        raise ValueError("Invalid conflict context.") from exc
    if (not isinstance(conflict, dict) or not isinstance(conflict.get("paths"), list)
            or not isinstance(conflict.get("review_refs", []), list)):
        raise ValueError("Invalid conflict fields.")
    snapshot = review_reports.with_conflict(prior, conflict)
    if (not review_reports.valid_handoff(snapshot)
            or bool(conflict["paths"]) != (intro == CONFLICT_INTRO)
            or (not token.startswith("changed:") and (conflict["paths"] or head != conflict["head_sha"]))
            or proofs != [conflict_proof(head, token, snapshot)]):
        raise ValueError("Conflict references or published head do not match.")
    return snapshot


def is_current_comment(body: str) -> bool:
    """Only controller metadata before the first blank line declares protocol."""
    return COMMENT_MARKER in body.replace("\r\n", "\n").split("\n\n", 1)[0].splitlines()
