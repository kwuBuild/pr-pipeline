---
name: definition-of-done
description: Use when you implement a feature or a fix that changes runtime or workflow behavior. Read it before the first edit, and again before the first of these events — you commit, you push, you write the PR body, or you report the work complete. Use it whenever a green test suite is about to become the proof that the change works where users and operators reach it.
---

# Definition of Done

Green is not done. The verification commands of a repository show that the
change did not break the covered behavior. They do not show that the change does
anything.

Two phases supply the missing bar. Phase A shapes the work before the first
edit. Phase B tries to disprove the work before you hand it on. Reviewers use
the same bar, but they get the answers from the diff instead of from the author,
and they report a finding when an answer is wrong instead of when it is missing.

The result is a reviewable account of which requirements this revision meets,
the observations that support that conclusion, and the remaining uncertainty.
Test count or coverage percentage alone does not establish completion.

`references/why.md` holds the defects that each rule below comes from. Read it
when a Phase B answer comes out as "nothing here can fail in that way".

## Scope

Run both phases for each change that makes a claim about **runtime or workflow
behavior**: code that a user or an operator reaches, or a contract that controls
how work is done.

Some changes make no such claim: a typo, a comment, a format pass, a dependency
update with no behavior change, or a repair to test infrastructure. These have
no production entry point, and an entry point invented for one makes the false
receipt that this skill rejects. Decide this once, before Phase A, and write the
decision where the Phase B block goes:

```
Definition of done: n/a — <why this change makes no runtime or workflow claim>
```

That line is the full alternative contract: one decision, made in the open, that
a reviewer can check against the diff. If the answer is unclear, the change
makes a claim. Run both phases.

Check any exemption in the issue against the requested change. If it is
incorrect, run both phases and record the correction in Phase A. A valid
exemption still leaves the issue's acceptance criteria in force.

This skill controls **whether you proved the claim**. It does not control **how
you write the proof** — which composition root a test calls, what to assert. The
repository owns that, in its `CLAUDE.md` or `AGENTS.md` or in a skill that it
names. Where the repository states a testing contract, that contract controls
the construction and this skill still controls the bar.

Maintainers can [describe a project-specific check](references/project-verification.md)
once and route affected tasks to it from the repository instructions.

For a workflow-only change, exercise the guidance through its actual consumer
on a representative task or handoff. Record what the agent or operator could
establish, including failures. Do not invent an application entry point or claim
that a successful guidance exercise proves a runtime enforcement mechanism.

## Phase A — Declare the Contract Before You Edit

Do Phase A after you understand the task and before the first edit. It is the
only cheap moment to find a scope error.

Start with the declaration in the issue's `## Done when` section. Carry it
into the working file below. Check each line against the request and the
code. For each correction, record the original assumption, what replaces
it and the evidence for the change. Derive missing fields from the request
and project guidance. Derive all fields this way if there is no declaration
or no issue. Use one working declaration and record the actual checkout
baseline yourself.

Preserve the agreed outcome. If the work requires a different outcome, stop
for an owner decision. When preparing the PR body, summarize corrections and
their reasons once under `## Why this approach`. Keep the Phase B block intact.

1. **Production entry point and mode.** Name the entry point that a user or an
   operator reaches: the HTTP route, the worker loop, the command, or the
   invocation that an operator document prescribes. Do not name the function
   that you are about to edit. Then name the mode: which flag, which working
   directory, which configuration. Where the repository documents more than one
   mode, say which modes are in scope and which one is **authoritative**. If the
   entry point resolves paths, inherits a working directory, or reads
   environment variables, write down the values that production supplies.

2. **Invariant and owner.** Write the invariant in one sentence, and name the
   function or module that enforces it at runtime. Then draw the boundary of the
   change from that invariant, not from the type of artifact. A mechanism and
   the operator surface that describes it belong in one change when they own one
   invariant together. Two unrelated invariants go in two changes, even when
   they are in one file.

3. **Shared boundary.** Name the gate, guard, classifier, finalizer, cleanup
   step, persistence step, or emit point that you expect to move. If you are
   about to attach behavior to a *wrapper* around that boundary, write that down
   now. It is the sweep target in Phase B.

4. **Controller-to-engine contract.** When an engine, a prompt, or a classifier
   is part of the claim, name the controller-owned artifact that supplies each
   required input, the tools and policy that the engine receives, and the
   validator that rejects an incomplete result. A prompt can request behavior. A
   prompt cannot give authority, supply missing context, or enforce completion.

5. **Acceptance and evidence plan.** Derive observable acceptance criteria from
   the request and governing requirements, including relevant failure outcomes.
   Name their source, the existing checks that cover them, and the missing proof.
   Trace the rule from the source of valid inputs through the code that owns
   the decision to each observable effect. Look for other callers, modes,
   stored states and recovery paths that could bypass the rule.

   For a rule with a finite set of conditions, start with a valid example
   from a trusted producer or an independent specification. Derive the
   expected result independently of the code under test. Change one condition
   at a time, then combine conditions that can affect the result together.
   For example, check what a cache returns after access is revoked and
   what it returns to a user who still has access. Include a valid control
   and, where relevant, valid exceptions and supported older inputs.

   For other work, choose checks suited to the risk, such as a second
   caller that relies on the same rule. In `Proof plan`, record the smallest
   set of cases that covers the risks and why you chose them. Use the
   project's guidance, fixtures and commands. Do not weaken a requirement
   to fit the implementation.

Write the result to `tmp/done-declaration-<branch>.md`, with each `/` in the
branch name replaced by `-`, so that the name stays one file instead of a nested
path. `tmp/` is not in version control, but the file is on disk, so Phase B
reads the declaration again instead of recalling it. Head the file with the
baseline, recorded as you write it:

```
Baseline HEAD:   <git rev-parse HEAD>
Baseline status: <git status --porcelain, or "clean">

Claim:      <one sentence: what will be true in production that is not true now>
Entry:      <entry point> in <mode>; authoritative mode: <mode>
Invariant:  <invariant> — owned by <runtime owner>
Boundary:   <shared gate/finalizer/classifier expected to move>
Controller: <required engine inputs/tools/policy and result validator, or "n/a — no engine">
Acceptance: <requirement source -> observable acceptance criteria>
Proof plan: <existing checks to reuse; missing evidence and how to obtain it>
Excluded:   <invariants and paths deliberately not in this change>
```

If a line still reads `<unknown>`, resolve it before you edit. An unnamed entry
point or owner means that the task is still research.

Do not write the declaration later. One written after the diff exists comes from
the diff, can only agree with it, and cannot catch the scope error that it
exists to catch. The baseline is what keeps that order checkable rather than
asserted, so record it truthfully. A dirty baseline is not a failure and needs
no cleanup: record what the working tree already held and continue.

For a pipeline fixer with controller-staged input, the checked-out HEAD is
the base. The controller supplies the complete PR in the index. Before editing,
verify that HEAD equals the dispatched base, `git diff --cached --quiet <tree> --`
matches the tree from the launch prompt, and `git diff --quiet --` finds no
unstaged changes. Record the source head, tree, checks and full status in Phase A.
Use this verified input for the before-change run. Stop if a check fails.

For a repair, reproduce the reported failure after recording the declaration
and before changing the implementation. Keep the result for Phase B.

When the controller reports a merge conflict, Git cannot write a staged tree.
Verify the detached base and the full index digest from the prompt instead.
Record the source head, digest, `git status --porcelain` and
`git ls-files --unmerged`. Check the listed paths against the prompt. Stop on
any mismatch. Use the failed merge and its index as the before-change evidence
for the conflict. Test other findings on the original input where executable.
Identify any checks that required a resolved input and run them after staging
the resolutions. All required checks still apply to the complete result.

A missing Phase A fails the definition of done, and disclosure is not an exit
from it. Two exits keep the contract, and both are visible in the Phase B
output:

- **Restart.** Set the diff aside — save the patch, or park it on a work commit
  on a scratch branch. Write the declaration from the task description instead
  of from the code, then make the change again against it. Report
  `Phase A: declared before first edit (restarted)`.
- **Escalate.** Stop, and ask the owner to waive Phase A for this task. Report
  `Phase A: waived by <owner> — <where the waiver is recorded>`.

`Phase A: skipped` is not a third exit.

## Phase B — Prove the Contract Before You Hand It On

Do Phase B before the first of these four events: you commit, you push, you
write the PR body, or you report the work complete. Each of the four is named
because each one leaks alone.

1. **Production-path proof.** Run the declared entry point in the declared mode.
   A helper, a fixture, or an in-process copy of the entry point is not the
   entry point. Supply the production values for everything that the entry point
   resolves — path, working directory, environment, configuration. A proof that
   passes an absolute temporary path, where production passes a relative root,
   cannot see the defect in the resolution. If the change alters the documented
   mode, change the documents in the same diff.

   Run the same entry point on the code before the change first, and keep its
   output. If you look only for the new behavior, you confirm the addition and
   stay blind to the subtraction beside it: a line that stopped, a record now
   processed that the run used to skip, a count that moved. Each difference
   between the two runs is either one that the claim predicts or a second change
   that you did not declare.

   Exercise the selected cases through the affected entry points. Check the
   final effect, including any write that must not occur. When recovery is
   in scope, interrupt the operation and check both the saved state and the
   next action after restart. Verify that valid behavior still works.

   For each acceptance criterion, compare the expected outcome with what was
   actually observed. Keep the cases, revision, command or probe, result,
   evidence location and any gaps in your existing working record. Name
   substituted external services, injected lifecycle state and other limits on
   what the run proves. Attribute CI and author-supplied results to their source
   and revision. Give the reviewer the reproduction steps and the observation
   that establishes the result. Link to retained output when needed.

2. **Shared-boundary sweep.** Search for the boundary symbol that Phase A named,
   and read each result. Fix each one, or defer it and name its owner and its
   consequence. Silence is not a deferral, and a named deferral is not a
   permission: when the deferred site is inside the claim, make the claim
   smaller. A claim that still spans a path that you recorded as broken is the
   same defect with a receipt. If the change attached behavior to a wrapper,
   sweep the callers of the *wrapped* boundary. The callers of the wrapper are
   the set that already works.

3. **Disproof attempt.** Write the claim again in one sentence, then try to make
   it false. Both halves are necessary:
   - **Static sweep** — the sibling call sites; each other documented mode; each
     adjacent contract (README, SKILL.md, design documents, the PR body) that
     this change makes wrong — a document it makes wrong ships in this diff; and
     reachability: is there a production path on which the new code never runs?
     When an engine takes part, trace each claimed obligation to a
     controller-supplied input, a permitted tool, a trusted policy, or a result
     validator. Prompt text alone is not proof.
   - **Execution attempt** — run the change with a production-shaped topology
     and production-shaped inputs. Then apply the failure conditions that are
     applicable: an interruption or a crash between two writes that must agree,
     malformed or unknown stored state, a second concurrent actor, a repeated
     run, or an external call that fails.

   If you cannot write down a condition that *would* make the claim false, you
   have not tried to disprove it yet.

4. **Applicability record.** Exercise each applicable failure condition. In
   your working record, mark each other condition `n/a — <reason>` on one line.
   For example, a change with no multi-write boundary owes no crash test.
   Keep these exclusions out of the report.

5. **Scope re-check.** Read `tmp/done-declaration-<branch>.md` again — the file,
   not your memory of it — and compare the final diff with its `Invariant` and
   `Excluded` lines. Then check the order: run `git status --porcelain` and
   `git rev-parse HEAD` again, confirm that each path you touched is absent from
   the recorded `Baseline status`, and confirm that the recorded `Baseline HEAD`
   is an ancestor of the current one. For controller-staged fixer input only,
   compare the recorded staged entries with `git diff --name-status <base> <tree>`
   using the verified Phase A tree. Only those matching staged changes belong
   to the original PR. For a merge conflict, use the verified Phase A index
   record instead. Account for each unmerged path and each clean staged edit
   in the final diff. Exclude only the verified input from the overlap check. Any other overlap
   means the path was already modified before the declaration. If the work found
   a second invariant, move it to its own change or defer it with an owner. To
   absorb it silently turns a reviewable change into an unreviewable one. Delete
   the file after you write the block.

   Reconcile every declared acceptance criterion with the observed evidence.
   Required proof that failed, is unavailable, or applies only to an earlier
   affected revision prevents a completion claim: state the missing proof and use
   the repository's existing incomplete/blocked outcome. Explain material
   limits on the claim even when they do not block completion.

## Keep Verification Proportionate

Reuse or extend adequate existing coverage before adding a test. Each addition
must protect a distinct requirement, failure mode, or boundary. For a regression,
show that the check detects the original defect. Keep focused tests for isolated
logic and use integration or end-to-end checks when the claim spans those paths;
do not impose a fixed mix or duplicate every case at every layer.

Separate evidence gathered for this change from permanent regression coverage.
Exploratory probes can remain review artifacts; retain repeatable tests where
they provide continuing protection. Explain the distinct value and significant
runtime cost of additions, and justify removed assertions, expanded mocks, or
skipped tests. Do not discard useful regression protection merely to reduce count.

Run the repository's required checks. Beyond those, repeat successful checks
only for relevant changes, failures, stale evidence, or an unresolved concern.
This skill does not waive required verification or authorize a CI configuration
change. Another full suite or another collection of helper tests is not a
substitute for missing acceptance evidence.

## Independent Review

Assess the requirement-to-evidence mapping against the governing request, diff,
and actual artifacts. Check that the exercised path owns the claimed behaviour
and that test changes preserve meaningful assertions. Reproduce material gaps
with targeted probes when permitted; otherwise report the missing evidence and
its consequence through the existing review outcome. Do not routinely regenerate
tests or repeat successful CI. Distinguish independently observed results from
supplied evidence.

An author's self-review does not supply independent approval. A populated report
or passing suite does not prove every requirement, and this guidance does not
make a controller's structural report check validate execution or approve a merge.

## Required Output

Phase B ends in one block. When you publish the change as a PR, the block goes
in the `## Test coverage` section. When you do not, it goes in the completion
report, word for word — a task handed back with an uncommitted working tree
still owes it. If a PR opens later, copy that block in without changes.

The block describes one diff, and `Proved at:` says which one. A diff moves
after Phase B more often than not — a rebase, an amend, a conflict fix, a
revision after review — and the block does not move with it. When the head
moves, do the Phase B steps that the new change touches again, then update those
lines and `Proved at:`. A format pass touches none of them. A change to the code
that the claim is about touches step 1 as a minimum.

Connect acceptance criteria to observations and remaining gaps. Name the
paths, symbols and inputs a reviewer can use to reproduce each claim. Follow
the [shared report contract](../tick/lib/prompts/pr-body-contract.md#test-evidence)
for the single test list. In a standalone completion report, put the same
list beside the block. Link to it from `Disproof (execution)` in Markdown.
Keep test counts and passing commands out of the block.

```
Phase A: <declared before first edit | waived by <owner> — <where recorded>>
Proved at: <head sha, or "uncommitted, baseline <sha>">
Entry point: <entry point> run in <mode> — <how you drove it>
Boundary swept: <symbol> — <call sites reached>; deferred: <site> (<owner>, <consequence>)
Controller proof: <engine obligation> — <controller input/tool/policy/validator that enforces it>
Disproof (static): <what you swept> — <what it showed>
Disproof (execution): <production-shaped run> — <what it showed>. [Tests](#new-and-changed-tests)
Scope rechecked: <Phase A invariant> — <what the final diff holds against it>
Deferred scope: <second invariant found> — <owner or issue>
```

Remove the `deferred` part, `Controller proof` and `Deferred scope` only
when there is nothing to report. Always keep the other seven lines.
`Scope rechecked` is one of the seven: a silently absorbed second invariant
leaves no trace, so "the diff still holds the declared invariant and nothing
else" is a result, not an empty line.
