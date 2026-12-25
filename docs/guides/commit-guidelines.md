# Commit Guidelines

Commit hygiene in this repo is a hard requirement.

## Default History Shape

Keep one current commit per PR so GitHub's default squash message describes
the complete change. Reviewers use the PR discussion for the revision history.

1. Fetch the actual target branch. Reapply the full PR change on its tip,
   preserve upstream work and resolve the findings. Check the entire diff
   and run the required verification. Stop for owner input on conflicts
   unless the controller dispatched a [conflict repair](../../skills/tick/README.md#merge-conflicts).
   In that case, stop if the two changes have incompatible requirements.
2. For the implementation and each changed revision, prepare one commit whose
   only parent is that base tip. Refresh the subject and both body sections
   to describe the final behavior and rationale. Remove obsolete approaches.
   If only the message is wrong, correct it with the same staged PR tree.
   A change to whitespace or commit metadata alone does not count as a fix.
   Record the findings, alternatives and verification for each round on the PR.
3. For an existing branch, verify ownership and rewrite permission before
   replacing history. Use the original remote head in an explicit lease under
   the [PR guidelines](pr-guidelines.md#revising-and-merging). Respect target
   policy and branch protection. Never switch to appending commits on failure.
4. A no-change response creates no commit and makes no push. Explain the
   decision and verification on the PR. Only the owner can merge.

A dispatched writer follows its original dispatch contract. For new work the
[controller publishes the commit](../../skills/tick/README.md#revision-commits-and-review-scope).

## Commit Subject Format

- Use the subject format `<type>: <concise summary>`
- Allowed types: `feat`, `fix`, `refactor`, `test`, `docs`, `chore`
- Keep the subject under 72 characters
- Write the subject in plain descriptive language
- Use imperative or outcome-focused wording after the type

## Commit Body Format

Every task commit must include a brief body after the subject. The body should
make future archaeology easy without duplicating the full PR description.

Use this structure:

```text
<type>: <concise summary>

What:
- <1-3 bullets describing the concrete implementation>

Why:
- <1-2 bullets explaining why the change is needed>
```

Keep body bullets short and specific. Mention the architectural reason,
behavioral gap, or maintenance benefit that would not be obvious from the
subject alone.

Do not create subject-only commits. When committing manually, prefer writing the
message to a file in `tmp/` at the project root (gitignored) and using
`git commit --file tmp/<name>.txt` so the body is not accidentally skipped.

## Forbidden Content

- Do not include internal task codes or private planning labels
- `Co-Authored-By` trailers for AI agents are allowed

## Required Validation

Before publishing an implementation or revision commit, or asking the owner to merge:

1. Inspect the branch commit subjects:
   ```bash
   git log --format=%s origin/main..HEAD
   ```
2. Confirm each subject matches `<type>: <concise summary>`.
3. Inspect the full commit messages:
   ```bash
   git log --format=fuller origin/main..HEAD
   ```
4. Confirm one commit, its sole parent and its complete `What:` and `Why:` body.
   Check `git log -1 --format=%P HEAD` against `git rev-parse origin/main`.

Before merging, the owner checks the squash preview against the final PR.

## Examples

Good:

```text
feat: add label transition command

What:
- Add `transition` CLI command that atomically swaps workflow labels.
- Validate source and target labels against the allowed transition map.

Why:
- Orchestrator needs atomic label swaps to prevent race conditions between ticks.
```

```text
docs: add commit and PR workflow guidelines

What:
- Require task commits to include brief What and Why sections.
- Add a validation checklist for full commit messages.

Why:
- Preserve implementation context for future history archaeology.
```

Bad:

```text
feat: add label transition command
```

```text
Task 7: finish transition work
```

```text
Add label transition command (#42)
```
