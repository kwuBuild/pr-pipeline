"""Fixer report transport. Mechanical validation never approves a revision."""

from __future__ import annotations

import re

import review_reports

VERSION = 4
VERSIONS = (2, VERSION)
AUTHOR_ALLOWANCE = review_reports.AUTHOR_ALLOWANCE
PUSHED = "FIXES_PUSHED_RECHECK_NEEDED"
NO_CHANGE = "NO_CHANGES_RECHECK_NEEDED"
HUMAN = "NEEDS_HUMAN_DECISION"
WAIVER = "VERIFICATION_UNCONFIGURED_WAIVER"
LEGACY_NOTE = "Legacy fixer evidence: this dispatch predates complete per-finding report validation."
TEXT_FIELDS = {"dispatch_id", "pinned_head", "published_head", "review_sha256", "outcome",
               "verification", "verification_status"}
COMMON = TEXT_FIELDS | {"report_protocol_version", "findings", "verification_waiver"}
REQUIRED = COMMON | {"test_evidence"}
# Accept the complete earlier v2 shape on either transport. Never advertise
# those fields to new writers or accept a partial mixture of the two shapes.
EARLIER_TEXT_FIELDS = {"revision_summary", "documentation", "remaining_work"}
EARLIER_REQUIRED = COMMON | EARLIER_TEXT_FIELDS
FINDING_FIELDS = {"reference", "disposition", "assessment", "evidence", "change"}
PATH_GROUPS = {"path_answers": "reference", "added_paths": "path"}
PROOF_KINDS = ("test", "no-change", "unresolved")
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


def version_for(handoff: dict) -> int:
    """Only a review with a pinned inventory uses the path response format."""
    return VERSION if handoff["version"] == review_reports.VERSION else 2


def schema(version: int = VERSION) -> dict:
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
    if version == VERSION:
        for field, key in PATH_GROUPS.items():
            finding["properties"][field] = {"type": "array", "items": {
                "type": "object", "additionalProperties": False,
                "required": [key, "kind", "evidence"],
                "properties": {
                    key: {"type": "string", "minLength": 1},
                    "kind": {"type": "string", "enum": list(PROOF_KINDS)},
                    "evidence": {"type": "string", "minLength": 1},
                },
            }}
        finding["required"] = sorted(finding["properties"])
    properties.update({
        "report_protocol_version": {"type": "integer", "const": version},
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
    if (type(version) is not int or version not in VERSIONS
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
    problem = validation_problem(report, version)
    return (None, problem) if problem else (report, "")


def path_problem(finding: dict) -> str:
    for field, key in PATH_GROUPS.items():
        if not isinstance(finding[field], list):
            return f"{field} must be an array."
        seen = set()
        for answer in finding[field]:
            if (not isinstance(answer, dict) or set(answer) != {key, "kind", "evidence"}
                    or not all(review_reports.one_line(v) for v in answer.values())
                    or answer["kind"] not in PROOF_KINDS):
                return f"Each {field} entry needs {key}, proof kind and one line of evidence."
            if answer[key] in seen:
                return f"Duplicate {field} entry."
            seen.add(answer[key])
            if answer["kind"] == "unresolved" and finding["disposition"] != "unresolved":
                return "An unverified path requires an unresolved finding."
    return ""


def validation_problem(report: object, version: int = VERSION) -> str:
    if not isinstance(report, dict):
        return "Missing or unknown revision report fields."
    fields = report.keys()
    if fields == REQUIRED:
        if not isinstance(report["test_evidence"], str):
            return "Revision test evidence must be text."
        text_fields = TEXT_FIELDS
    elif version == 2 and fields in (EARLIER_REQUIRED, EARLIER_REQUIRED | {"additional_context"}):
        if not isinstance(report.get("additional_context", ""), str):
            return "Additional context must be text."
        text_fields = TEXT_FIELDS | EARLIER_TEXT_FIELDS
    else:
        return "Missing or unknown revision report fields."
    if (type(version) is not int or version not in VERSIONS
            or type(report["report_protocol_version"]) is not int or report["report_protocol_version"] != version):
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
    required = FINDING_FIELDS | PATH_GROUPS.keys() if version == VERSION else FINDING_FIELDS
    for finding in findings:
        if (not isinstance(finding, dict) or set(finding) != required
                or any(not isinstance(finding[k], str) or not finding[k].strip() for k in FINDING_FIELDS)):
            return "Every finding needs a reference, disposition, assessment, evidence and change or reason."
        if finding["reference"] in refs:
            return "Duplicate finding reference."
        refs.add(finding["reference"])
        if finding["disposition"] not in DISPOSITIONS:
            return "Unknown finding disposition."
        if version == VERSION and (problem := path_problem(finding)):
            return problem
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
    if report["report_protocol_version"] != version_for(review_handoff):
        return "Revision protocol does not match the originating review."
    if "path_ids" in review_handoff:
        for finding in report["findings"]:
            ref = finding["reference"]
            ids = review_handoff["path_ids"][ref.split(":")[1]]
            expected = {f"{ref}:{path_id}" for path_id in ids}
            actual = {answer["reference"] for answer in finding["path_answers"]}
            if actual != expected:
                return f"Missing or unknown path answers for {ref}."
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


def render(report: dict, header: str, *, body_revision: str, recheck: bool) -> str:
    """Keep new proof in the comment unless the body edit precedes the post."""
    neutralize = review_reports.neutralize
    lines = [header]
    earlier = "revision_summary" in report
    if earlier:
        lines += ["", "## Revision summary", "", neutralize(report["revision_summary"])]
    lines += ["", "## Response to each finding"]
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
        for field, key in PATH_GROUPS.items():
            if finding.get(field):
                lines.append("")
                for answer in finding[field]:
                    label = ("Added " + neutralize(answer[key]) if field == "added_paths"
                             else f"`{neutralize(answer[key].rsplit(':', 1)[-1])}`")
                    lines.append(f"- {label} — **{answer['kind']}** — {neutralize(answer['evidence'])}")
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


def comment_marker(version: int) -> str:
    return f"<!-- pr-pipeline:fix-report {version} -->"


def is_current_comment(body: str) -> bool:
    """Only controller metadata before the first blank line declares protocol."""
    header = body.replace("\r\n", "\n").split("\n\n", 1)[0].splitlines()
    return any(comment_marker(version) in header for version in VERSIONS)
