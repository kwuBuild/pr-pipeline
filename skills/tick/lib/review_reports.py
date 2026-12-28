"""Versioned reviewer reports. Structure is evidence transport, not a quality score."""

from __future__ import annotations

import hashlib
import json
import re

VERSION = 4
VERSIONS = (2, VERSION)
# Handoff version for an approved reviewer's comment. It has no controller
# metadata, so the whole comment is one finding, ``C1``.
COMMENT_HANDOFF_VERSION = 3
COMMENT_FINDING_ID = "C1"
COMMENT_LIMIT = 60_000  # Both Unicode characters and UTF-8 bytes, including metadata.
# Leave space for controller identity and headings. Final rendering is still the
# authority: escaping markers and unusual ref names can consume more space.
AUTHOR_ALLOWANCE = COMMENT_LIMIT - 8_000
VERDICTS = {"ready_for_human", "changes_requested", "needs_human_decision"}
SEVERITIES = {"blocker", "major", "minor"}
ID_PATTERN = r"[A-Za-z][A-Za-z0-9_-]{0,63}"
METADATA_PREFIX = "<!-- pr-pipeline:report "
LEGACY_NOTE = "Legacy report: detailed reasoning, verification and remaining risks were not recorded."
REQUIRED = {"report_protocol_version", "verdict", "reasoning", "scope", "findings", "verification", "risks"}
FINDING_REQUIRED = {"id", "severity", "location", "explanation", "evidence"}
COVERAGE = {"rule", "owner", "discovery", "single_path_reason", "paths"}
PATH_FIELDS = {"id", "path", "status", "evidence"}
PATH_STATUSES = ("fails", "holds", "not checked")


def one_line(value: object) -> bool:
    return isinstance(value, str) and bool(value.strip()) and value.splitlines() == [value]


def valid_ids(ids: object) -> bool:
    return (isinstance(ids, list)
            and all(isinstance(i, str) and re.fullmatch(ID_PATTERN, i) for i in ids)
            and len(set(ids)) == len(ids))


def coverage_problem(finding: dict) -> str:
    paths = finding["paths"]
    if finding["severity"] == "minor" and paths == []:
        return "" if not any(finding[k] for k in COVERAGE - {"paths"}) else "Partial minor coverage."
    if not all(one_line(finding[k]) for k in ("rule", "owner", "discovery")):
        return "Give the rule, its owner and how the paths were found."
    if not isinstance(paths, list) or not paths:
        return "A blocking finding needs a nonempty path list."
    reason = finding["single_path_reason"]
    if (len(paths) == 1 and not one_line(reason)) or (len(paths) > 1 and reason):
        return "Explain a single path only when there is exactly one."
    for path in paths:
        if (not isinstance(path, dict) or set(path) != PATH_FIELDS
                or not all(one_line(value) for value in path.values())
                or path["status"] not in PATH_STATUSES):
            return "Each path needs an ID, path, status and evidence on one line."
    if not valid_ids([path["id"] for path in paths]):
        return "Invalid or duplicate path ID within a finding."
    return ""


def validation_problem(obj: object, version: int = VERSION) -> str:
    """Return a mechanical protocol error, never a judgment of review quality."""
    if not isinstance(obj, dict) or not REQUIRED <= obj.keys():
        return "Incomplete review report: required report fields are missing."
    if not obj.keys() <= REQUIRED | {"observations"}:
        return "Unknown report fields."
    if (type(version) is not int or version not in VERSIONS
            or type(obj["report_protocol_version"]) is not int or obj["report_protocol_version"] != version):
        return "Report protocol version does not match dispatch."
    if not isinstance(obj["verdict"], str) or obj["verdict"] not in VERDICTS:
        return "Unknown review outcome."
    for field in ("reasoning", "scope", "verification"):
        if not isinstance(obj[field], str) or not obj[field].strip():
            return f"Missing or invalid {field}."
    for field in ("risks", "observations"):
        if not isinstance(obj.get(field, ""), str):
            return f"Invalid {field}."
    findings = obj["findings"]
    if not isinstance(findings, list):
        return "Findings must be an array."
    seen = set()
    required = FINDING_REQUIRED | COVERAGE if version == VERSION else FINDING_REQUIRED
    for finding in findings:
        if (not isinstance(finding, dict) or not required <= finding.keys()
                or not finding.keys() <= required | {"resolution"}):
            return "Incomplete or unknown finding fields."
        if any(not isinstance(finding[key], str) for key in finding.keys() - {"paths"}):
            return "Finding fields must be strings."
        identity = finding["id"]
        if not re.fullmatch(ID_PATTERN, identity) or identity in seen:
            return "Invalid or duplicate finding identifier."
        seen.add(identity)
        if finding["severity"] not in SEVERITIES:
            return "Unknown finding severity."
        if not finding["explanation"].strip() or not finding["evidence"].strip():
            return "A finding needs an explanation and evidence."
        if version == VERSION and (problem := coverage_problem(finding)):
            return problem
    blocking = any(f["severity"] in {"blocker", "major"} for f in findings)
    if ((obj["verdict"] == "ready_for_human" and blocking)
            or (obj["verdict"] == "changes_requested" and not blocking)):
        return "The outcome contradicts the blocking finding set."
    try:
        canonical(obj).encode("utf-8")
    except UnicodeError:
        return "Report contains invalid Unicode."
    return ""


def canonical(obj: object) -> str:
    return json.dumps(obj, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def loads(raw: str) -> object:
    def unique(pairs):
        result = {}
        for key, value in pairs:
            if key in result:
                raise ValueError("Duplicate JSON field: " + key)
            result[key] = value
        return result
    return json.loads(raw, object_pairs_hook=unique)


def digest(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def neutralize(text: str) -> str:
    """Escape only reserved marker openers; authored Markdown/fences stay intact."""
    return re.sub(r"<!--(?=\s*pr-pipeline:)", "&lt;!--", text)


def within_limit(body: str) -> bool:
    return len(body) <= COMMENT_LIMIT and len(body.encode("utf-8")) <= COMMENT_LIMIT


def envelope_base(obj: object, version: int, *, captured: bool) -> dict | None:
    """Validate protocol binding before stripping extensions for legacy gates."""
    if (type(version) is not int or version not in VERSIONS or not isinstance(obj, dict)
            or type(obj.get("report_protocol_version")) is not int
            or obj.get("report_protocol_version") != version
            or obj.get("result_captured") is not captured
            or type(obj.get("result_valid")) is not bool
            or not isinstance(obj.get("validation_reason"), str)):
        return None
    if obj["result_valid"] == bool(obj["validation_reason"]):
        return None
    return {k: v for k, v in obj.items()
            if k not in {"report_protocol_version", "result_captured", "validation_reason"}}


def render(report: dict, *, identity: str, audit: str, header: str) -> str:
    """Render the complete report with a controller-owned identity header."""
    metadata = {
        "version": report["report_protocol_version"], "identity": digest(identity),
        "report_sha256": digest(canonical(report)),
        "finding_ids": [f["id"] for f in report["findings"]],
    }
    if metadata["version"] == VERSION:
        metadata["path_ids"] = {f["id"]: [p["id"] for p in f["paths"]] for f in report["findings"]}
    lines = [header, METADATA_PREFIX + canonical(metadata) + " -->", "",
             f"**Outcome:** `{report['verdict']}`"]
    if report["findings"]:
        lines += ["", "## Findings"]
        for finding in report["findings"]:
            lines += ["", f"### {finding['id']} — {finding['severity']}", "",
                      f"**Reference:** `{metadata['identity']}:{finding['id']}`"]
            if finding["location"].strip():
                lines += ["", "**Location:** " + neutralize(finding["location"])]
            lines += ["", neutralize(finding["explanation"]), "", "**Evidence**", "",
                      neutralize(finding["evidence"])]
            if finding.get("paths"):
                lines += ["", "**Rule:** " + neutralize(finding["rule"])
                          + " — **Owner:** " + neutralize(finding["owner"]),
                          "", "**Paths:** " + neutralize(finding["discovery"])]
                if finding["single_path_reason"]:
                    lines[-1] += " " + neutralize(finding["single_path_reason"])
                lines.append("")
                for path in finding["paths"]:
                    lines.append(f"- `{path['id']}` {neutralize(path['path'])} — "
                                 f"**{path['status']}** — {neutralize(path['evidence'])}")
            if finding.get("resolution", "").strip():
                lines += ["", "**Suggested resolution**", "", neutralize(finding["resolution"])]
    for key, title in (("reasoning", "Reasoning"), ("scope", "Scope"),
                       ("verification", "Verification"), ("risks", "Remaining risks and follow-ups"),
                       ("observations", "Additional observations")):
        if report.get(key, "").strip():
            lines += ["", f"## {title}", "", neutralize(report[key])]
    lines += ["", "---", "", audit]
    return "\n".join(lines)


def handoff(body: str) -> dict:
    """Adapt an already authenticated controller report, retaining its exact text.

    New reports carry controller metadata. Historical reports must match the
    old renderer's unambiguous one-line finding grammar; prose is never guessed
    into a finding set. Authentication belongs to pipeline.trusted_marker_comments.
    """
    lines = body.replace("\r\n", "\n").splitlines()
    if (len(lines) < 3 or lines[0] != "<!-- pr-pipeline:review -->"
            or not re.fullmatch(r"<!-- pr-pipeline:round:[^\r\n]+ -->", lines[1])):
        raise ValueError("Review has no unambiguous controller round identity.")
    if lines[2].startswith(METADATA_PREFIX):
        if not lines[2].endswith(" -->"):
            raise ValueError("Malformed report metadata.")
        try:
            meta = loads(lines[2][len(METADATA_PREFIX):-4])
        except (ValueError, TypeError) as exc:
            raise ValueError("Malformed report metadata.") from exc
        version = meta.get("version") if isinstance(meta, dict) else None
        fields = {"version", "identity", "report_sha256", "finding_ids"}
        if version == VERSION:
            fields.add("path_ids")
        if (type(version) is not int or version not in VERSIONS
                or set(meta) != fields or not valid_ids(meta["finding_ids"])):
            raise ValueError("Invalid or ambiguous report finding identity.")
        identity, report_digest, ids = meta["identity"], meta["report_sha256"], meta["finding_ids"]
    else:
        legacy = body.replace("\r\n", "\n")
        if legacy.endswith("\n\n" + LEGACY_NOTE):
            legacy = legacy[:-len("\n\n" + LEGACY_NOTE)]
        old = legacy.splitlines()
        if (len(old) < 8 or old[2] or old[4] or old[6]
                or not re.fullmatch(r"\*\*Codex review\*\* \([^\r\n]+\)", old[3])
                or old[5] != "🔧 Changes requested."):
            raise ValueError("Historical review does not match the unambiguous controller format.")
        findings = [re.fullmatch(r"- \*\*(blocker|major|minor)\*\* `([^`\r\n]+)` — ([^\r\n]+)", line)
                    for line in old[7:]]
        if not findings or not all(findings):
            raise ValueError("Historical finding boundaries are ambiguous; recover the original report.")
        ids = [f"F{i}" for i in range(1, len(findings) + 1)]
        identity = report_digest = digest(body)
        version = 1
    snapshot = {"version": version, "identity": identity, "report_sha256": report_digest,
                "comment_sha256": digest(body), "finding_refs": [f"{identity}:{i}" for i in ids]}
    if version == VERSION:
        snapshot["path_ids"] = meta["path_ids"]
    if not valid_handoff(snapshot):
        raise ValueError("Invalid report identity or digest.")
    return snapshot


def comment_handoff(body: str) -> dict:
    """Pin an approved input body as one finding.

    The caller owns authentication: :func:`pipeline.fixer_input_comment` selects
    the input from an approved author and refuses controller metadata. Prose is
    never split into findings; the complete comment is finding ``C1``.
    """
    identity = digest(body)
    snapshot = {"version": COMMENT_HANDOFF_VERSION, "identity": identity,
                "report_sha256": identity, "comment_sha256": identity,
                "finding_refs": [f"{identity}:{COMMENT_FINDING_ID}"]}
    if not valid_handoff(snapshot):
        raise ValueError("Invalid approved comment identity.")
    return snapshot


def valid_handoff(obj: object) -> bool:
    if not isinstance(obj, dict) or type(obj.get("version")) is not int:
        return False
    fields = {"version", "identity", "report_sha256", "comment_sha256", "finding_refs"}
    if obj["version"] == VERSION:
        fields.add("path_ids")
    if set(obj) != fields or obj["version"] not in (1, *VERSIONS, COMMENT_HANDOFF_VERSION):
        return False
    if not all(isinstance(obj[k], str) and re.fullmatch(r"[a-f0-9]{64}", obj[k])
               for k in ("identity", "report_sha256", "comment_sha256")):
        return False
    refs = obj["finding_refs"]
    if (not isinstance(refs, list) or not refs
            or not all(isinstance(ref, str) and re.fullmatch(obj["identity"] + ":" + ID_PATTERN, ref) for ref in refs)
            or len(set(refs)) != len(refs)):
        return False
    if obj["version"] == VERSION:
        paths = obj["path_ids"]
        return (isinstance(paths, dict) and set(paths) == {ref.split(":")[1] for ref in refs}
                and all(valid_ids(ids) for ids in paths.values()))
    return True


def schema() -> dict:
    # Strict provider output requires every property on the wire. Keep the
    # logical validator compatible with reports that omit optional prose.
    text = {"type": "string"}
    path = {"type": "object", "additionalProperties": False, "required": sorted(PATH_FIELDS),
            "properties": {
                "id": {"type": "string", "pattern": "^" + ID_PATTERN + "$"},
                "path": {**text, "description": "One route or combination of conditions through its final effect."},
                "status": {"type": "string", "enum": list(PATH_STATUSES)},
                "evidence": {**text, "description": "Short observation, trace or reason this was not checked."},
            }}
    finding = {"type": "object", "additionalProperties": False,
               "required": sorted(FINDING_REQUIRED | COVERAGE | {"resolution"}), "properties": {
                   "id": {"type": "string", "pattern": "^" + ID_PATTERN + "$"},
                   "severity": {"type": "string", "enum": sorted(SEVERITIES)},
                   "rule": {**text, "description": "Required behavior shared by these paths."},
                   "owner": {**text, "description": "Code responsible for the rule."},
                   "discovery": {**text, "description": "How the governed paths were enumerated."},
                   "single_path_reason": {**text, "description": "Why there is only one path, otherwise empty."},
                   "paths": {"type": "array", "items": path},
                   "location": {**text, "description": "Precise file/line or boundary; empty if not applicable."},
                   "explanation": {**text, "description": "Trigger and consequence; Markdown paragraphs, lists and code are welcome."},
                   "evidence": {**text, "description": "Reproduction with inputs, expected and actual results. Identify the source or revision and distinguish observed from inferred results."},
                   "resolution": {**text, "description": "Optional suggestion; use an empty string when no particular fix is justified."},
               }}
    return {"type": "object", "additionalProperties": False,
            "description": f"Protocol {VERSION}. Allow at most {AUTHOR_ALLOWANCE} characters AND UTF-8 bytes across authored text. The complete rendered comment has a {COMMENT_LIMIT} character AND byte safety bound, including controller metadata; this is not a preferred length or quality score.",
            "required": sorted(REQUIRED | {"observations"}), "properties": {
                "report_protocol_version": {"type": "integer", "enum": [VERSION]},
                "verdict": {"type": "string", "enum": sorted(VERDICTS)},
                "reasoning": {**text, "description": "Brief basis for the verdict without repeating findings."},
                "scope": {**text, "description": "Describe the task boundary in one or two sentences. Omit accounts of effort."},
                "findings": {"type": "array", "items": finding},
                "verification": {**text, "description": "Keep independent probes that bear on the verdict, short links to each claim's source or revision, and each missing check with its consequence. Omit test counts and restatements of author results."},
                "risks": {**text, "description": "Remaining uncertainty, nonblocking concerns and follow-ups with owner or reference when known. Use an empty string when absent."},
                "observations": {**text, "description": "Optional Markdown discussion, titled subsections, tradeoffs or diagrams; identify observations outside agreed scope. Use an empty string when absent."},
            }}
