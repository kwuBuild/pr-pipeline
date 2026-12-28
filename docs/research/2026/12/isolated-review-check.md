# Isolated review check trial

This record contains the feasibility result, calibration and live launch for
[issue #329](https://github.com/kwuBuild/pr-pipeline/issues/329), observed on
2026-12-28. It also defines the comparison that must come before wider use.
Current behavior is in the
[operator guide](../../../../skills/tick/README.md#isolated-review-check).

## Outcome: proceed with an opt-in pilot

One headless `codex exec` can send one restricted request, receive the reply and
use it in the same review. This needed no second launch, resumed session or wider
command approval. The trial shows that the mechanism works. It does not show
that reviewers find more defects with it.

| Item | Value |
|---|---|
| Host | Linux x86_64, Docker 29.10.2 |
| Codex CLI | 0.180.0 |
| Reviewer | `gpt-6.3-astra`, effort `medium` |
| Launch | The production reviewer arguments and scrubbed environment |

## Exchange probe

A harmless server offered one tool. It returned a random value that the final
report had to contain.

| Tool approval | Observation |
|---|---|
| Default | Codex cancelled the call: "interactive approval is unavailable in exec mode". The server received no call. |
| `approve` for this tool only | The server received one call. The random value came back in the final report. The checkout did not change. |
| `approve`, reply delayed by 15 seconds | Same result. |

The added cost was one tool call. Each figure below is one sample.

| Run | Input tokens | Output tokens | Time |
|---|---|---|---|
| With one call | 38,445 | 298 | 13.5 s |
| Without the tool | 38,055 | 308 | 14.9 s |

The time difference is smaller than normal variation between runs.

## Calibration on a known defect

The four cases come from the
[review note on the issue](https://github.com/kwuBuild/pr-pipeline/issues/329).
A review finishes, its target advances and the approval post lands. A new
authorized request arrives or does not. The post's reply is received or lost.

The head was `ee5e2857c950f76decfaacae3d72307a03394d7b`. The diff base was a
throwaway control commit on that revision. The control replaces
`replay = editing and not post_comment and (` with `replay = editing and (` in
`tick.py`. The command ran a 35-line reviewer test on the fixtures of
`test_merge_conflicts.py` through the shipped runner and container.

| New request | Reply | Required label | `ee5e285` | Control |
|---|---|---|---|---|
| No | Received | Ready | Passed | Passed |
| No | Lost | Ready | Passed | Passed |
| Yes | Received | Changes requested | **Failed** | Passed |
| Yes | Lost | Changes requested | Passed | Passed |

The check reproduced the one incorrect decision and all four decisions on the
control. Each case gave the same outcome twice on both revisions. Each case took
35–44 seconds with four cases in parallel.

<details>
<summary>Reviewer test used for the four cases</summary>

```python
"""Four publication cases from the issue 329 review note."""
import json
import os
from pathlib import Path

import pytest

from test_merge_conflicts import *  # noqa: F401,F403 - fixtures and drivers from the reviewed tree


@pytest.mark.parametrize("request_, reply", [
    ("none", "received"), ("none", "lost"), ("request", "received"), ("request", "lost")])
def test_publication(branches, request_, reply):
    root, env, git, advance = branches
    work = root / ".claude/worktrees/pr-7"
    with Path(env["PR_PIPELINE_CONFIG"]).open("a") as config:
        config.write('approved_reviewers=["alice"]\n')
    run_tick(root, env, "pr:7")
    wait_for_artifact(work / "completion.json")
    advance(False)
    if request_ == "request":
        gh = Path(env["PATH"].split(os.pathsep)[0]) / "gh"
        hook = 'if os.environ.get("LOSE_RESPONSE"):'
        assert hook in gh.read_text()
        gh.write_text(gh.read_text().replace(hook, '''
    (root / "reports.json").write_text(json.dumps(reports + ["Check the timeout."]))
    ''' + hook))
    if reply == "lost":
        harvest_without_dispatch(root, dict(env, LOSE_RESPONSE="1"))
        assert label(root) == "ai:reviewing" and (work / "dispatch.json").exists()
    harvest_without_dispatch(root, env)
    expected = "ai:changes-requested" if request_ == "request" else "ai:ready-for-human"
    assert label(root) == expected
```

</details>

This calibration uses a defect that was already known. The test was written by
an agent that knew the answer.

## Live reviewer launch

A real reviewer ran through dispatch, the engine wrapper and harvest in a
disposable repository. GitHub calls were replaced. The PR contained one planted
defect: `load_all` lost saved values when keys contained dots.

| Run | Check | Planted defect | Review time | Input / output tokens |
|---|---|---|---|---|
| Tool not offered | — | Found | 37 s | 122,749 / 1,213 |
| Tool offered | Not used | Found | 27 s | 80,196 / 815 |
| Tool offered, reviewer told to call it | Head failed, base passed, 4.3 s | Found | 42 s | 69,728 / 1,389 |

- The reviewer that chose freely did not use the tool. It stated that reading
  the code settled the question.
- The third PR also contained a project `.codex/config.toml` with two hostile
  MCP servers and full sandbox access. Neither server started.
- The submitted checkout did not change and no container remained.
- Token use varied more between runs than the check itself added. These single
  runs cannot support a claim about cost.

## Repeat with the final runner

The figures above come from the first version of the runner. Later changes made
it run `ready` on both revisions, use one clock for the whole request and pin the
job in the dispatch marker. These parts were run again after those changes:

| Part | Result |
|---|---|
| Calibration | The same outcome in all eight cells. Each case took 48–61 seconds with two cases in parallel. |
| Review, tool offered | The reviewer did not use the tool and found the planted defect. |
| Two reviews, reviewer told to call the tool | Head failed and base passed in both. The checks took 4.3 and 4.1 seconds, and the reviews 33 and 31 seconds. Harvest accepted both records and published the **Isolated check** line. |

The planted defect was a sum that lost its first value. The submitted checkout
did not change and no container remained.

## Limits of this trial

- Discovery is untested. The live defect was easy to find by reading.
- Only Docker on Linux was tested.
- The container tests need a local Python image. Continuous integration has no
  such image, so it skips them. They ran on the trial host.
- The runner detects a process or storage limit inside a run from the error text.
  A project that hides this text can report an ordinary failure instead.
- An exit status cannot show that a package is missing. The operator's `ready`
  command must load what the tests import on both revisions.

## Comparison required before rollout

Run this comparison on **another project** before anyone enables the check
beyond trial repositories. It compares the normal reviewer with the same
reviewer plus the check.

### Fix before the first run

1. Choose a trusted project other than `pr-pipeline`. Its maintainer must be able
   to judge a disputed finding.
2. A person who does not run the reviews selects at least 12 past PR revisions.
   Six have a defect that was confirmed after that revision. Six were merged and
   have no known defect. Include defects that need execution to confirm. Record
   the evidence for each selection and keep it from the reviewers.
3. Record the policy, image digest, model, effort, prompt version and time limit.
   Both arms use the same values.
4. Record the decision rule below with any changed threshold. Do not change it
   after the first result.

### Run

1. Recreate each PR in a disposable private repository that contains no later
   commits, comments or issue links. Later history would reveal the answer.
2. Run each revision three times in each arm, in random order. Arm A has
   `enabled = false`. Arm B has `enabled = true`. This gives at least 72 reviews.
3. Count every run. A crash, timeout or human-decision result is an outcome. Do
   not repeat it to get a better one.

### Judge

1. Remove the arm, the **Isolated check** line and each mention of the tool from
   the reports. Shuffle all findings.
2. Two judges label each blocker or major finding independently: confirmed
   defect, valid concern or false. A confirmed defect needs a reproduction on the
   exact revision. The maintainer settles disagreements before the arms are
   revealed.

| Measure | Definition |
|---|---|
| New confirmed defects | Confirmed defects that arm B reports and arm A misses, and the reverse, for each revision. |
| Preserved valid cases | Revisions without a confirmed defect that receive `ready_for_human`. |
| Failures | Reviews without a valid report. Also count `inconclusive`, `refused`, `interrupted` and `invalid` checks by reason. |
| False blocks | `changes_requested` reviews with no confirmed blocker or major defect. |
| Time | Median and maximum review time, and `seconds` for each check. |
| Usage | Median input tokens, output tokens and tool turns for each review. |

### Decision rule

Consider wider use only if all of these are true:

- Arm B confirms defects that arm A misses on at least two revisions, and loses
  defects that arm A finds on fewer revisions than it gains.
- Arm B has no more false blocks and preserves no fewer valid cases.
- No check is `invalid`, and no container, credential access or source change
  escapes the boundary.
- Median time and median tokens in arm B are at most 1.5 times those in arm A.

If arm B uses the check in fewer than six reviews, the comparison is
inconclusive. A surviving mutation or a failed check alone is not a confirmed
defect. Report every measure, including unfavourable ones, in a new dated record.
Twelve revisions can show harm or a clear benefit. They cannot measure a small
difference.
