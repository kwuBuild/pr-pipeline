### Shared PR report contract

Start with what the reader must act on. Each report has one job.

| Report | Reader | Job |
|---|---|---|
| PR body | Person merging the PR | Describe the current state of the change, including its impact and limits. |
| Review comment | PR owner | Give the verdict, findings, independent checks that support or change the verdict, and any missing proof with its consequence. |
| Fixer comment | Next reviewer | Respond to each finding by reference. Explain the decision and what changed or why it did not. |

State each fact in one place. Link to it everywhere else. Keep the reproduction
for each claim and the observations from production-shaped runs. Omit command
logs and accounts of effort such as “read X, inspected Y”.

Implementers and fixers must run all required checks. Passing is the default.
If a check fails or a required check cannot run, report it once with the reason.
Do not count tests. Do not list passing commands or checks that did not apply.
Keep required status fields.

#### Test evidence

The PR body owns one list under `### New and changed tests`. For each new or
changed test, give its name, the behavior it proves and whether it failed
before the change. If the earlier result is unknown, explain why. Link to the
list from finding responses and the definition-of-done block.

Keep entries that still apply to the current PR. If a revision changes no
tests, say so and explain why in the list. If the PR body stays unchanged,
put that explanation in the fixer comment instead.

#### PR body template

The template and publication rules below apply only to initial PR bodies and
fixer replacements. Use paragraphs, nested lists or subsections as needed.
`Structure` and `Impact` are content to explain, not required bullet tokens or
positions. Replace `#N` with the primary issue number and the instructions with
the report.

```md
## Summary
Closes #N

Explain the problem and the resulting behavior.

## Why this approach
Explain the decisions and tradeoffs.

## What changed
Describe the components, their normal flow, and their impact.

## Test coverage
Put the definition-of-done block or reasoned exemption here.

### New and changed tests
- `test_name` — <behavior proved>. Before the change, <observed result>.

## Test plan
Report any exceptions to the required checks. Give remaining manual checks
and their expected outcomes, or state that none remain.

## Additional context
Optional. Include migration steps or scope limits that affect the merge.
```

Authors should include a standalone `Closes #N` line, or a bullet/numbered list
item with that exact text, under Summary outside code blocks. Initial publication
uses the controller's dispatched issue; fixer replacements use the primary issue
pinned from the original PR at dispatch. Markdown layout does not own that target.

If a readable report omits the primary line, uses a different heading, or hides
it inside a code block, harvest preserves the report and prepends a Summary with the
known target and a marked **Controller issue reference** explanation. It does
not infer authority from an example. When the primary is absent, a conflicting
standalone closure outside Summary remains invalid. Ambiguous or wrong primary
references under Summary also remain invalid. A replacement must preserve the
complete set of all closing directives
in the body, including cross-repository and URL references, after the controller
supplies any missing primary reference. Do not add or drop other directives.
An empty fixer candidate remains invalid; an absent candidate leaves the body alone.

Harvest recognizes level-two ATX headings with case variants, up to three leading
spaces, and optional closing hashes. Backtick and tilde fences inside list items
use indentation relative to the list content, including nested lists. A new
ordered list can interrupt a paragraph in the same container only at 1. A
marker at the previous item's level may start a sibling or a new list with
another number, including after a change of list type or delimiter. An empty
marker can continue on the next line; a following blank line ends that empty
item, while its enclosing list item stays open. Inline code, hashtag-prefixed
text, and ordinary
tilde-prefixed text remain paragraph content. Actual headings, thematic breaks,
and setext underlines end a paragraph. A fence ends at its closing delimiter or
the end of its list item. Indented code cannot interrupt a paragraph. Headings
and closure examples inside fenced or indented code do not define sections or
primary authority.
Custom subsections and additional sections are retained.
Missing non-control template sections produce one metadata/layout notice; they
do not discard authored content. On replacement or handoff recovery, harvest
refreshes a known leading controller layout notice to match the current report,
or removes it when all sections are present. Authored prose and embedded notice
examples remain unchanged. Prefix recognition normalizes CRLF to LF before
refreshing notices; it preserves authored indentation and Markdown hard breaks.
There is no mandatory final Impact line.

Implementation publication checks for the completion evidence required by
[definition-of-done](../../../definition-of-done/SKILL.md#required-output)
under Test coverage. It recognizes the seven required
labels with nonempty values, or `Definition of done: n/a — <reason>` with a
nonempty reason. Plain text, list items, bold labels, and fenced or indented
evidence blocks are accepted. HTML comments outside literal code cannot supply
coverage headings, evidence fields, or exemption reasons. Comment markers in
literal code remain visible evidence. A heading inside a code block does not
establish Test coverage.
This is a structural presence check; it does not validate the claims or approve
the change. Missing evidence adds one leading **Implementation evidence missing**
notice, separate from layout and verification-grant notices. The complete
authored report remains intact.

On implementation handoff recovery, harvest checks the current live report and
refreshes that notice through the guarded body-update path. An accepted fixer
replacement also refreshes an existing evidence notice. The controller removes
its leading notice when the report supplies the evidence or exemption; embedded
copies remain authored content.

Publication converts CRLF line endings to LF and removes the single blank
separator after the title envelope. The controller header described above is
the only added issue authority. The authored report retains other whitespace,
code blocks, evidence, closure references, commit identity, and scope. The body,
including controller notices, must fit 65,536 characters and UTF-8 bytes. Harvest does not
rewrite meaning, synthesize impact or test claims, or certify report quality.
Concurrent-edit comparison remains separate: it ignores only CRLF/LF differences
and surrounding whitespace, as in the established GitHub round-trip contract.
