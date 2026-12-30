# Project verification

Give the author and reviewer a way to check a requirement even when both
start with the same wrong assumption. Put the check in the project that
owns the behavior. A small project can point straight to a test. Use a
project skill when the reviewer needs to choose fixtures, interpret an
exception or follow a rule across several components.

## What to put in the project

1. **Route the work.** In the repository instructions, name the changes
   that need the check and link to it. Include changes to the inputs and
   readers of the rule. Use a source the worker can read.
2. **Name the authority.** Link to the accepted requirement and say who
   owns it. Identify a source of examples independent of the code being
   checked. A producer can supply valid records when reviewing a reader.
   If the producer changes too, use an accepted example or a separate
   specification to establish the expected result.
3. **Show the difference.** Start with a valid case and predict what the
   user should observe. Change one condition that should change the
   result. Include a supported exception that should still work. Give
   the command or procedure that observes the result at the public entry
   point. Keep the executable examples with the project tests.

For example, an order system could route changes to refunds and statements
to its accounting tests. An approved receipt for a $30 order with a $10
refund establishes a $20 balance. A duplicate delivery of the same refund
must leave $20. A second, distinct $10 refund must leave $10. Read the
statement to check both cases. Calling the refund handler twice and using
its own calculation as the expected balance would miss a shared error.

## How to use the check

The author uses the rule to plan the proof. The reviewer derives the
expected result from the source before judging the author's tests. When
possible, try a plausible faulty implementation in a disposable copy to
see whether the check detects it. A surviving mutation shows where to
investigate. Establish a reachable failure on the submitted revision
before reporting a defect.

The approved task still determines scope. A missing example alone does
not justify a change request. If the sources leave a necessary decision
open, ask the owner. Report an unrelated existing failure separately.

See how this repository routes scheduler changes to the
[cadence skill](../../loop-cadence-contract-review/SKILL.md#retained-scheduler-records).
The procedure uses the existing review workflow. It requires no additional
pipeline stage, configuration file or grant of write access.
