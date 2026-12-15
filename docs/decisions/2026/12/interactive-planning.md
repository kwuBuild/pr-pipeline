# Keep planning in the operator's session

Decision made on 6 December 2026 and recorded in [PR #178](https://github.com/kwuBuild/pr-pipeline/pull/178).

The [original proposal](https://github.com/kwuBuild/pr-pipeline/pull/128)
gave a dedicated planning skill responsibility for publication, review and
confirmation. The operator chose to plan in interactive sessions. An agent
can draft issues and dependencies on GitHub. The operator decides separately
whether to approve each issue and when to start it.

This keeps GitHub as the sole record of planning state. The pipeline needs
no review manifest or separate plan-review labels. Dependency links express
waiting for work. A human hold expresses waiting for a decision. The owner
therefore chose to remove `ai:blocked` from the design instead of renaming it.

The [planning decisions](../../../designs/2026/11/planning-and-dependencies.md#3-decisions)
identify the withdrawn rules. The [interactive workflow](../../../designs/2026/11/planning-and-dependencies.md#6-planning-in-interactive-sessions)
defines the replacement.
