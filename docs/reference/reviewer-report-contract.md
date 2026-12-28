# Reviewer report contract

Use the [shared report contract](../../skills/tick/lib/prompts/pr-body-contract.md)
to decide what the PR owner needs to assess the reviewer's conclusion.
The reviewer supplies the report. The controller validates its structure, pins
its identity, publishes it, and passes it to the next fixer and reviewer.
Structural validity does not prove review quality or sufficient business judgment.

## Review scope

Every review round assesses the complete current PR against its pinned diff base
and head, including the original implementation and all accumulated revisions.
Inspect the affected callers and contracts as needed to judge the task. Previous
findings and the fixer report guide follow-up but do not restrict the review to
those findings, the latest commit, or the fixer's changed files. Report newly
discovered blocker or major findings within the task contract as well as any
unresolved original findings.

A revision-only diff helps explain what the fixer changed. It does not replace
the full PR diff. Reuse applicable evidence after checking its source, tested
revision and limits. Run targeted probes for material gaps when permitted.
The controller supplies the full diff range and discussion context. Its
structural checks do not enforce review depth or prose rules.

On re-review, the [reviewer prompt](../../skills/tick/lib/prompts/reviewer.txt)
requires a disposition for every earlier finding by its exact reference, even
when the fixer omitted it or made no change. Cite the reference in a continuing
finding. Explain a closed finding briefly in `verification`. The schema has no
separate disposition field.

Before picking individual findings, derive important rules from the change and
required outcomes. Follow the [investigation method](../../skills/review-response-hygiene/SKILL.md#investigate-the-rule-behind-a-finding)
from each shared owner through all callers, failures, valid exceptions and
observable effects. Include interacting conditions. Trace recovery from before
the first interruption through saving, restart and the next write or cleanup.
Re-review starts with the published paths and answers, checks them independently
and searches for omissions. A new failure of the same rule cites the earlier
finding reference and the path it missed.

### Late findings

For a major first raised after round 1, distinguish origin in an earlier PR
revision from scope against the pinned merge base. Compare the same failure
on `base_sha` and `head_sha` by read-only probe or trace. Record both revisions
and effects in `evidence`. A regression, a governing requirement, or an explicit
PR promise keeps the finding blocking. An inconclusive comparison also blocks
and needs an explanation. An unchanged defect covered by neither source belongs
in `risks` as a nonblocking follow-up with the comparison and scope evidence.
A PR-only claim beyond requirements can be explicitly corrected and the defect
tracked separately. Verify scope again before downgrading. These judgments
belong to the reviewer.

## Report content

The first visible line gives the verdict. Findings follow immediately, each
with its reproduction and any suggested resolution. The controller places the
reviewed base ref, diff base, base tip and head at the end. State each fact
once. Omit effort narration, test counts and restatements of the author's
verification. Link to evidence instead of repeating it.

New dispatches use `report_protocol_version: 4`. The strict
[review schema](../../skills/tick/review-schema.json) requires every declared
property, including each finding's `id`. Use an empty string for absent
`risks`, `observations`, `location` or `resolution`. The renderer skips empty
sections and preserves authored Markdown. The runtime validator still accepts
retained protocol-2 reports that omit `observations` or `resolution`.

| Field | Required content |
|---|---|
| `verdict` | `ready_for_human`, `changes_requested`, or `needs_human_decision`. |
| `findings` | An array, empty for a clean review. Each entry has a unique `id`, `severity` (`blocker`, `major`, `minor`), `location` if applicable, and `explanation` of the trigger and consequence. Give the inputs, expected and actual results in `evidence`. Distinguish observed results from deductions. Suggest a `resolution` only when justified. |
| `reasoning` | A brief explanation of the verdict, including for a clean review. |
| `scope` | The task boundary in one or two sentences. |
| `verification` | Independent probes that support or change the verdict, with inputs and observations. Give a short link to the source or revision for each claim, including any CI or author evidence used. Identify each missing check and its consequence. |
| `risks` | Remaining uncertainty, nonblocking concerns and deferred work with an owner or reference when known. |
| `observations` | Optional discussion, tradeoffs, questions, diagrams or titled subsections. Identify observations outside agreed scope. These are not required findings. |

For each blocker or major, give the `rule`, the code `owner`, and the method
of `discovery` (for example all callers of a named function). Include a nonempty
`paths` array. Each entry renders as one line with a finding-local `id`, a
`path` naming the route and conditions, a `status` of `fails`, `holds` or
`not checked`, and short `evidence` of the effect or why it is unknown. Use
`single_path_reason` to explain why only one path exists, otherwise leave it
empty. A minor can use empty coverage strings and an empty array.

Use `changes_requested` only with a blocker or major finding. A contradictory
new report is a protocol failure. Use `needs_human_decision` when required
evidence, authority, or access prevents a defensible conclusion. Nonessential
checks not run do not automatically require that outcome. A reviewer can
report a gap without inventing a code finding.

## Normal sequence and compatibility

1. Reviewer dispatch pins protocol 4 in `dispatch.json` and wrapper arguments.
   The wrapper carries it into `completion.json`. Missing version means an
   already-running legacy dispatch; an unknown version retains custody.
2. The wrapper retains the original output before publishing completion.
   `result_valid` describes validation; `result_captured` describes retention.
   Captured invalid versioned output can reach harvest, which validates again.
   A worker cannot choose an older schema by changing the result version.
3. Harvest keeps the existing pinned-commit freshness and authenticated-comment
   gates. It archives `review.json`, `review-rendered.md`, and
   `review-manifest.json` before publication. The manifest records dispatch,
   source and rendered digests, validation reason, and outcome.
4. A complete successful review uses the existing review/round header and
   single-round retry behavior. A valid human-decision report uses the escalation
   header. Invalid or oversized output produces a concise escalation notice
   with the local archive location. These escalations do not count as completed
   code-review rounds and do not dispatch a code fixer to repair prose.
5. Archive, notice, or relabel failure retains source and custody for retry.
   Existing terminal-intent and receipt recovery owns escalation retries.
   Evidence is retained after the remote transition and scratch cleanup.

In-flight protocol 2 reviews and fixes retain their original validation,
capture and publication rules. Versionless legacy reports keep their existing
validation and freshness gates. Published
legacy reviews visibly state that detailed reasoning, verification, and risks
were not recorded. Schema-rejected legacy output is retained as
`review-rejected.json`; its existing completion gates remain unchanged. Older
controllers reject the new marker fields and retain custody instead of cleaning
up a run they cannot understand.

## Publication and finding identity

Publish one complete comment. The final rendered comment, including controller
metadata, must fit both 60,000 characters and 60,000 UTF-8 bytes. The schema and
prompt derive a 52,000 character/byte authored-text allowance from that shared
bound. The final render remains authoritative because headings and escaping add
size. This is a platform safety bound, not a target report length. Oversized
reports remain intact locally; the controller does not truncate or split them.

The publication boundary escapes reserved `<!-- pr-pipeline:` openers in
authored text while preserving Markdown and code fences. Only controller header
records supply outcome identity and round counting; quoted sentinels and markers
do not.

A finding reference combines an immutable originating review identity with its
report-local ID. `F1` from two reviews is not one finding. Protocols 2 and 4 record
a dispatch-derived identity, a canonical report digest and the finding IDs.
Protocol 4 adds `path_ids`, keyed by local finding ID. Fixer dispatch pins
these data, the full `finding_refs` and the exact published comment digest
in `review_handoff`. Discarded reports never supply this list. Re-review gets
the same snapshot, originating review and published answers, inline or by file.

For a protocol 4 review, each [fixer response](../../skills/tick/README.md#complete-fixer-reports)
includes two arrays. Under the complete finding reference, `path_answers`
contains exactly one answer per listed ID. Each `reference` appends a colon
and that ID to the full finding reference. `added_paths` uses a `path`
description instead. Each entry has a `kind` and one line of `evidence` naming
the test and result (`test`), giving the reason no change is needed
(`no-change`), or identifying an unverified required case (`unresolved`).
An unresolved path requires an unresolved finding and a human decision.
Harvest rejects missing, duplicate, substituted and cross-finding answers.
Extra paths cannot fill a gap. The controller checks the declared list.
Independent review assesses completeness and proof.

Historical authenticated one-line comments use ordinal IDs such as `F1` only
when finding boundaries are unambiguous. Ambiguity requires a human decision.
Published protocol 2 comments retain their exact references. Ordinary approved
comments remain a single `C1` under handoff version 3. All three inputs use
protocol 2 fixer reports without invented path requirements.

## Examples

A clean report can be concise:

```json
{
  "report_protocol_version": 4,
  "verdict": "ready_for_human",
  "reasoning": "The change retains failed-post evidence without changing the successful path.",
  "scope": "Result cleanup after a comment publication attempt.",
  "findings": [],
  "verification": "When the GitHub double rejected a comment, the next tick retried the [saved result](worker.py#L42). After acceptance, cleanup removed it.",
  "risks": "The double cannot establish how the live service handles a lost acknowledgement.",
  "observations": ""
}
```

A finding can retain the reproduction and omit a speculative fix:

```json
{
  "id": "F1",
  "severity": "major",
  "location": "worker.py:42",
  "rule": "Keep a result until the server acknowledges publication.",
  "owner": "worker.finish",
  "discovery": "All callers of finish after a post attempt.",
  "single_path_reason": "",
  "paths": [
    {"id": "P1", "path": "post rejected", "status": "fails", "evidence": "Retry finds no result."},
    {"id": "P2", "path": "post accepted", "status": "holds", "evidence": "Cleanup follows acknowledgement."}
  ],
  "explanation": "When comment publication fails, cleanup deletes the only result.\n\nThe next tick cannot retry publication.",
  "evidence": "Reject a comment and run another tick. I expected a retry. The result file was absent and the tick sent no request.",
  "resolution": ""
}
```

A blocked reviewer can use `needs_human_decision` and an empty finding array.
Explain the decision in `reasoning` and identify the missing production access
in `verification`. Human review must assess whether the evidence and limitations
justify the conclusion in each example.
