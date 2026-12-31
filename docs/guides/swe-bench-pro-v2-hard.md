# Run the SWE-Bench Pro V2 Hard comparison

This guide tests whether extra review helps Codex solve independent coding
tasks. It runs the same 51 tasks through three workflows and scores every final
diff with Scale's official replay verifier. It uses your ChatGPT subscription and
runs on your own machine, by hand. It is not part of CI. The
[plan](https://github.com/kwuBuild/pr-pipeline/issues/308) holds the phases and the
rules for the results.

| Workflow | What happens in one trial | Status |
| --- | --- | --- |
| A | Standalone Codex. It can test and correct its own work. | Ready for single tasks. Uses the official locked runner. |
| B | A, then a fresh Codex review, then at most one revision. | Tested offline only. Uses the small agent in this repository. |
| C | Full pr-pipeline with review, fixes and recovery. | Ready for single tasks. The controller is real; [GitHub is simulated](#workflow-c-what-is-real-and-what-is-simulated). |

**Recommended path:** do the free checks (steps 1 to 3), then run one task (step 4).
Running all 51 tasks [needs more work first](#all-51-tasks).

The score answers one question: do the hidden tests pass? It does not show that
a diff is ready to merge. pr-pipeline's `ai:ready-for-human` verdict is a
separate observation. Never count it as a resolution.

## What you need

| Item | Notes |
| --- | --- |
| Codex logged in with ChatGPT | Step 1 makes a restricted copy of the login for the container. Runs use your plan's allowance and are not billed. |
| Harbor 0.22.0 | Step 1 installs it. The V2 release was checked with 0.22; 0.31 is current. |
| Docker on Linux x86-64 | One task needs about 1 GB of images. All 51 images need 62 GB compressed. |
| `uv`, `git`, `curl` and Python 3.12 | The commands below use them. |
| A folder outside this repository | The guide uses `~/bench`. It holds the benchmark files and your results. |

**Model.** Use `gpt-6-astra` with `high` effort. The locked runner pins Codex
0.155.1. `gpt-6.3-astra` needs Codex 0.177.0 or later according to Codex's own
model catalog. Using it means replacing the pinned binary for every workflow,
which is a modified comparison.

**Not measured.** pr-pipeline gives its reviewer a disposable copy of the project from
Codex 0.180.0. The pinned version is older, so these trials do not use that copy.

## Rules that keep the comparison fair

- **One time limit.** Each trial gets 2,940 seconds of agent work: the official
  50 minutes minus 60 seconds for patch capture. All stages of B or C share it. A
  [longer limit](#run-with-a-longer-time-limit) is a separate experiment.
- **Every task gets an answer.** Nobody has to approve a diff before it is scored. If C's
  reviewer still requests changes at the review limit, or the pipeline stops for a
  human, a crash or the time limit, its latest version is scored like any other. That
  includes a fix that never reached the PR. Leaving these trials out would remove the
  difficult tasks from the result.
- **A crash is a failure to repair.** The score of a crashed trial does not make the
  crash acceptable. Find the cause of every `failed:<stage>`, `controller_exit_<n>` and
  `error` flag, and repair it. This includes a crash that the pipeline recovered from, also
  in a trial that ran out of time later. If the harness caused it, run the trial again. If the
  pipeline caused it, that trial is a true result: keep it, and measure the repaired
  pipeline in a new run.
- **The limit is your plan's allowance.** Harbor has no usage limit. Each Codex
  session file records how much of the allowance is used.
- **Only the model host is reachable** while an agent runs. Keep
  `web_search = "disabled"` in the Codex config. Codex searches on the
  provider's side by default, and the host allowlist cannot block that. The config
  also turns off connected apps and plugins, which a ChatGPT login offers.
- **Every workflow knows the limits of the container.** The shared config says that
  a check is not required if it needs a download or a missing tool, or already fails
  without the change. Without that note, pr-pipeline stops for a human at such a
  check, and its review never runs.
- **Hidden material stays out of agents' reach.** The checkout in step 1 holds
  reference patches and hidden tests. Never put it in this repository, open an
  agent session in it, or upload it. Harbor adds the tests after the agent stops.
- **One job per workflow and repeat.** The official replay finds a patch by task
  name. With `-k 3`, it scores the first patch three times
  ([upstream PR 143](https://github.com/scaleapi/SWE-bench_Pro-os/pull/143)).
- **Same conditions for all workflows.** Run the workflows of one task side by side,
  because the load on the machine affects the time limit.

The "visible checks" are the repository's own tests inside the task image. No
workflow receives a list of the graded tests.

## Step 1: install and check (free)

Run this block from the root of this checkout. Repeat the `export` lines in
every new shell.

```bash
export GLUE="$PWD/experiments/swe-bench-pro-v2-hard"
export BENCH="$HOME/bench/SWE-bench_Pro-os"
export PYTHONPATH="$BENCH/v2/tooling:$GLUE"
export MODEL=openai/gpt-6-astra
export HARBOR_TELEMETRY=off
export CODEX_AUTH_JSON_PATH="$HOME/bench/login.json"

uv tool install 'harbor==0.22.0'
mkdir -p "$HOME/bench"
git clone --depth 1 --branch v2.0.0 --filter=blob:none --sparse \
  https://github.com/scaleapi/SWE-bench_Pro-os "$BENCH"
cd "$BENCH"
git sparse-checkout set v2/tooling   # also creates v2/hard51_ids.txt
git sparse-checkout set v2/tooling $(sed 's#^#v2/tasks/#' v2/hard51_ids.txt)
```

Get the standalone Python that workflow C puts in each sandbox (32 MB). Many
task images have no Python 3.11 or later, which pr-pipeline needs.

```bash
export SANDBOX_PYTHON="$HOME/bench/python.tar.gz"
curl -fL -o "$SANDBOX_PYTHON" \
  https://github.com/astral-sh/python-build-standalone/releases/download/20261215/cpython-3.13.18%2B20261215-x86_64-unknown-linux-gnu-install_only_stripped.tar.gz
echo "ff74eb4cbfedf13968cb04545b4626bbcd1c05bf976f7dbaa625cb5143ef44b7  $SANDBOX_PYTHON" | sha256sum -c
```

Copy your ChatGPT login for the container. The copy has no refresh token, so the
container cannot renew the login or sign you out. Delete the file after your runs.

```bash
python3.12 "$GLUE/subscription_login.py" "$CODEX_AUTH_JSON_PATH"
```

Check the files. The last command must print `51`.

```bash
cd "$BENCH/v2"
grep -F -f hard51_ids.txt SHA256SUMS | sha256sum -c --quiet && echo checksums ok
ls tasks | wc -l
```

Check the helper files. These tests use the real pr-pipeline controller, real
Harbor code and a scripted `codex`. They make no model call and take about five
minutes. The run fails if Harbor 0.22.0 or the benchmark's tooling is missing, or if a
test is skipped. CI does not run these tests. Run them again after you update
pr-pipeline, because a new version can send GitHub requests that the simulated GitHub
does not know.

```bash
cd "$GLUE/../.."
uv run --no-project --python 3.13 --with pytest python -m pytest validation/tests -q
cd "$GLUE"
LITELLM_LOCAL_MODEL_COST_MAP=True uv run --no-project --python 3.12 \
  --with 'harbor==0.22.0' --with pytest python -m pytest tests -q
```

## Step 2: preview the pilot commands (free)

`--print-config` shows the resolved job and exits. Keep this shell open: later
steps use the `pilot`, `codex` and `pipeline` variables. The suggested pilot task has a
0.75 GB image and no open upstream report.

```bash
cd "$BENCH"
export TASK=instance_ansible__ansible-e9e6001263f51103e96e58ad382660df0f3d0e39-v30a923fb5c164d6cd18280c02422f75e611e8fb2
pilot=(-p v2/tasks -i "$TASK" -e docker -n 1)
codex=(-m "$MODEL" --ak config="$GLUE/codex_config.toml" --allow-agent-host chatgpt.com)
pipeline=(-a locked_pr_pipeline:LockedPrPipeline --ak python_tarball="$SANDBOX_PYTHON")

harbor run "${pilot[@]}" "${codex[@]}" -a locked_codex:LockedCodex --job-name pilot-A-r1 --print-config
harbor run "${pilot[@]}" "${codex[@]}" -a locked_codex_review:LockedCodexReview --job-name pilot-B-r1 --print-config
harbor run "${pilot[@]}" "${codex[@]}" "${pipeline[@]}" --job-name pilot-C-r1 --print-config
```

> Nothing above uses the model. Step 3 downloads an image and runs containers.
> Step 4 uses your subscription.

## Step 3: check the sandbox (no model use)

The first two jobs check grading: `oracle` must score 1 and `nop` must score 0.
The other two check isolation.

```bash
cd "$BENCH"
harbor run "${pilot[@]}" -a oracle --job-name gate-oracle
harbor run "${pilot[@]}" -a nop --job-name gate-nop

# Both probes start from the official network probe task.
for kind in net leak; do
  python3.12 v2/tooling/probe/make_probe_task.py --kind net --task "v2/tasks/$TASK" --out "../probes/$kind/$TASK"
done
# The official --kind leak crashes at v2.0.0, so fill in its template directly.
FIX=$(grep -oE '[0-9a-f]{40}' <<<"$TASK" | head -1)
sed -e "s/{instance_id}/$TASK/g; s/{fix_sha}/$FIX/g; s/{created_files}//g; s/{n_created}/0/g" \
  v2/tooling/probe/leakprobe_solve.sh.tmpl > "../probes/leak/$TASK/solution/solve.sh"

# The official network probe needs curl, which some images do not have.
cp "$GLUE/network_probe.sh" "../probes/net/$TASK/solution/solve.sh"

harbor run -p ../probes/net -e docker -a oracle --allow-agent-host chatgpt.com \
  --job-name probe-net
harbor run -p ../probes/leak -e docker -a oracle --job-name probe-leak
cat jobs/probe-*/*/agent/oracle.txt
```

Continue only if every host shows `blocked` except `chatgpt.com`, which should show
`REACHED` with an HTTP status such as 401. The leak probe must show
`FIXSHA_OBJ=absent`, `REFLOG=0` and `STASH=0`. This filled-in template does not
check for test files that the hidden patch creates.

Then rehearse workflow C in the real task image. A script takes the place of the
model. It writes one file, `REHEARSAL.txt`.

```bash
harbor run "${pilot[@]}" "${codex[@]}" "${pipeline[@]}" \
  --ak rehearsal=true --job-name rehearsal-C
cat jobs/rehearsal-C/*/workflow/workflow.json
grep '^+++' jobs/rehearsal-C/*/agent/model.patch
```

Continue only if the outcome is `ready-for-human` with four completed stages,
`unsupported_calls` is 0, and the patch names only `REHEARSAL.txt`. The task
itself scores 0, as expected.

## Step 4: run one matched task (uses your subscription)

Run A and C side by side. Add B in the same way if you want it.

```bash
cd "$BENCH"
harbor run "${pilot[@]}" "${codex[@]}" -a locked_codex:LockedCodex --job-name pilot-A-r1 &
harbor run "${pilot[@]}" "${codex[@]}" "${pipeline[@]}" --job-name pilot-C-r1 &
wait
```

Score the diffs in clean containers, then build the ledger. The replay makes no
model call. Name the source job relative to the folder you are in, as here. `summarize.py`
uses a score only if the replay's record leads to this trial's own patch file.

```bash
for w in A C; do
  harbor run "${pilot[@]}" -a patch_replay:PatchReplayAgent -m replay \
    --ak source_job=jobs/pilot-$w-r1 --job-name pilot-$w-r1-regrade
done
echo "$TASK" > pilot_ids.txt
python3.12 "$GLUE/summarize.py" --jobs jobs --prefix pilot --ids pilot_ids.txt --csv pilot.csv
```

C also saves its diff after each writer stage. Score one like this:

```bash
harbor run "${pilot[@]}" -a patch_replay:PatchReplayAgent -m replay --ak source_job=jobs/pilot-C-r1 \
  --ak patch_name=../workflow/1-implement/model.patch --job-name stage-C-r1-1-implement
```

**Check before you trust the result:**

- `flags` is empty. `summarize.py` lists every trial that has a flag under "to check".
- `workflow.json` lists a review. If the pipeline stopped before it, the flag is
  `no_review`. The answer still counts, but it says nothing about reviews and fixes.
  `github.json` holds the reason, and `harvest-evidence/` holds the controller's files.
- `workflow/1-implement/codex.txt` shows that the repository's tests ran in the
  worktree, not in `/app`.

`cost_usd` is what the tokens would cost at API list prices. Nothing is billed.

## Run with a longer time limit

The official limit can stop C in the middle of a fix, before the second review. Use a
longer limit to see whether the reviews and fixes finish, and how much time they need.

The limit follows pr-pipeline's own settings, so that it never ends a run that the
pipeline would continue. By default a stage can take 60 minutes and there are at most five
review rounds. The longest run is one implementation, five reviews and four fixes: 10
hours. A stage that the pipeline starts again after a failure can add time to that.
`full_limit.py` calculates the longest run from the settings, adds the short waits between
stages, and prints the value for Harbor. It uses the settings that the controller itself
resolves, so a value under `[repos."bench/task"]` replaces the one under `[defaults]`.
Settings that the controller would refuse give an error instead of a value. Many runs end
much earlier, because the pipeline stops at the first approval.

```bash
harbor run "${pilot[@]}" "${codex[@]}" "${pipeline[@]}" --job-name long-C-r1 \
  --agent-timeout-multiplier "$(python3.12 "$GLUE/full_limit.py")"
harbor run "${pilot[@]}" -a patch_replay:PatchReplayAgent -m replay \
  --ak source_job=jobs/long-C-r1 --job-name long-C-r1-regrade
python3.12 "$GLUE/summarize.py" --jobs jobs --prefix long --ids pilot_ids.txt --csv long.csv
```

**Disclaimer.** This changes a rule of the benchmark. The scores assume more time than the
official 50 minutes, so do not compare them with published scores or call them SWE-Bench
Pro results without stating the limit. Keep these jobs under their own prefix.
`summarize.py` prints the limit and does not compare workflows with different limits.
It takes the limit from Harbor's settings of the trial and checks it against `workflow.json`.
If they disagree, or both are lost, the limit is unknown. The trial then keeps its score and
cost, but its workflow is not compared.

- **Time needed.** `summarize.py` prints the median time of each stage and the number of
  trials that needed more than the official limit. The columns `time_limit_sec` and
  `stage_sec` have the values of each trial. The load on the machine changes these
  times, so run one trial at a time on a quiet machine.
- **Estimate for the official limit.** `workflow.json` gives the `ended_sec` of each stage.
  A stage has no times if its engine was killed so abruptly that nothing recorded the end.
  Replay the diff of the last implement or fix stage that ended before 2,940 seconds.
  This is only an estimate, because it leaves out a fix that had started by then.
- **Workflows.** The multiplier works for B and C. A keeps the official limit, because the
  benchmark's own runner fixes it. A longer limit therefore allows no comparison with A.

## All 51 tasks

This is not ready. The 51 images need more disk space than most machines have free, so
the tasks must run in batches that download and remove their images. `summarize.py`
cannot join batches yet. The [plan](https://github.com/kwuBuild/pr-pipeline/issues/308) tracks this work.
Do not send the ChatGPT login to a cloud service such as Modal to avoid the limit.

For repeats, use `r2` and `r3` in every job name. Rerun a trial only when
infrastructure failed before the agent started. Keep every other failure, including
timeouts, and count its cost.

## Read the results

`summarize.py` writes one row per task, workflow and repeat. Each row has the
task ID, workflow, trial IDs, outcome, flags, tokens, cost and agent wall time.
It also has the time limit and the time of each stage. `summarize.py` prints totals and
paired comparisons.

| Outcome | Meaning |
| --- | --- |
| `resolved`, `unresolved` | The official replay scored the diff. |
| `ungraded` | There is no score for this trial's diff. Look at the flags, then fix or rerun the replay. |
| `missing` | The agent trial does not exist. |

| Flag | What to do |
| --- | --- |
| `timeout` | Keep it. The partial diff was still scored. |
| `error:<type>` | Read `exception.txt` in the trial directory. |
| `turn_not_completed` | A Codex session failed or was cut off. Check `codex.txt` for quota or login errors. The runner can report these as normal exits. |
| `empty_patch` | The agent changed nothing, or committed its work. The official capture misses commits. |
| `missing_patch` | The trial's diff was lost, so it has no score. This differs from an empty diff. |
| `patch_not_applied` | The replay did not apply the diff that it names, or names none although the trial has one. This score is not used. |
| `wrong_patch` | The replay used another diff, or its record does not show which one, so this score is not used. A file with the same name in another folder is another diff. Check `source_job`, and give it as a relative path if the jobs folder is relative. |
| `duplicate_trial`, `duplicate_replay` | Two results claim the same place. None of them is scored. Remove the wrong one. |
| `failed:<stage>` | The engine of this stage crashed or was killed. Read `workflow/<stage>/codex.txt`. Only the stage that the time limit interrupted has no such flag. `workflow.json` marks it as `interrupted`. |
| `controller_exit_<n>`, `error` | The controller or the driver stopped early. Read `workflow/controller.log`. |
| `no_review` | The pipeline stopped before its review. Read the last comment in `workflow/github.json`. |
| `unsupported_calls` | The simulated GitHub refused a request. Read `workflow/unexpected.log`. |
| `missing_record` | The `workflow.json` of a B or C trial was lost, so a crash inside the pipeline would not show here. Read what is left in `workflow/`. |
| `not_saved` | Something could not be saved. `workflow.json` names it. For `<stage>/change`, the scored answer can be an older version. For the other entries, the answer is complete. |
| `unknown_limit` | Harbor's settings and `workflow.json` do not show one time limit. The score and the cost stay, but the workflow is not compared. |
| `extra_sessions` | Harbor priced only one session file, so the cost is too low. |

- **Cost per resolution** is the cost of all trials, including failures, divided
  by resolved tasks. `>=` marks a total with at least one unknown cost. The cost of a B or C
  trial is unknown if one of its stages has no session file or no price. Its tokens then
  count only the sessions that exist.
- **Paired comparison** needs a score and one known time limit for every task and repeat of both workflows.
  Otherwise `summarize.py` lists what is missing and compares nothing. "Only B"
  minus "only A" is the gain. The exact McNemar p-value uses those two counts.
  With 51 tasks, 6 to 0 is the smallest one-sided split below 0.05.
- `agent_sandbox_reward` is the score inside the agent's own sandbox. Report the
  replay outcome; publish both if you publish anything.

Open upstream reports about instructions or grading name ten of the 51 tasks.
Report all 51 as the main result. Then repeat the comparison without these ten as
a sensitivity check: ansible `40ade1f8` and `d72025be`, flipt `c1728053` and
`c188284f`, teleport `7744f72c`, openlibrary `0dc5b20f`, `630221ab` and
`7cbfb812`, navidrome `69e0a266`, webclients `715dbd4e`. The images for
openlibrary `322d7a46` and `630221ab` also fail to unpack on rootless Podman.

## API prices, for reference

Runs on a subscription are not billed. These figures show what the same tokens would
cost through the API. They are **assumptions, not measurements**: 2.5 million input
tokens per A trial (95% cached) and 30,000 output tokens, at $10 input, $1 cached
input and $50 output per million tokens. That gives $5.13 for A. B is assumed to cost
1.7 times as much, and C 2.5 times.

| Plan | At API prices |
| --- | --- |
| One task, A and C | $18 |
| One pass over 51 tasks, A and C | $916 |
| Three passes, A and C | $2,747 |

## How each workflow takes a task and returns a diff

| | Task input | Work | Diff output |
| --- | --- | --- | --- |
| A | Harbor passes `instruction.md` to `LockedCodex` | One `codex exec` in the task image | `agent/model.patch` |
| B | Same text, unchanged, for the first session | [`locked_codex_review.py`](../../experiments/swe-bench-pro-v2-hard/locked_codex_review.py) runs up to three `codex exec` sessions | Same official capture |
| C | Same text, unchanged, as the body of a simulated GitHub issue | [`locked_pr_pipeline.py`](../../experiments/swe-bench-pro-v2-hard/locked_pr_pipeline.py) runs the pr-pipeline controller until the PR settles | The PR head, applied to `/app` for the same official capture |

The replay needs only two files per trial: `result.json` with the task name, and
`agent/model.patch`.

B's reviewer sees the task and the working tree. It cannot see the first
session's transcript, and any edits it makes are undone. It is a new session of
the same model, so it is independent of the conversation but not of the model.
If the review has no clear verdict, B keeps the first diff and records
`review_failed`. For B and C, stage details are in `workflow/workflow.json` in
each trial.

| Run | How to describe it |
| --- | --- |
| A | Official locked runner. On Docker, state that the release check used Modal. |
| B | Locked protocol with a custom agent. Do not call it an official baseline. |
| C | Locked protocol with a custom agent and a simulated GitHub. Name the pr-pipeline commit, which `workflow.json` records. |
| C against real GitHub (not offered here) | Not comparable. Its agents would have network access and could find the original fix. |

## Workflow C: what is real and what is simulated

For one task, pr-pipeline uses GitHub as a small label store and discussion
board: one issue, one PR, labels and comments.
[`github_mock.py`](../../validation/github_mock.py) keeps these in one JSON file, and
[`pipeline_trial.py`](../../validation/pipeline_trial.py) runs one task against it. Both
are general test tools; only the adapter knows the benchmark. The controller, its prompts, its worktrees and its
review rounds run unmodified.

One trial works like this:

1. The task text becomes issue 1 with the label `ai:available`.
2. `tick --loop '#1'` dispatches the implementer, opens PR 2 and continues with
   reviews and fixes. It stops at `ai:ready-for-human`,
   `ai:needs-human-decision` or `ai:max-iterations`.
3. The latest version is applied to `/app` as an uncommitted change, whichever of these
   labels the PR has, and the worktrees are removed. The official runner then captures
   the patch. The latest version is normally the PR head. If the last writer crashed or
   its work was not published, it is what that writer left.
4. If time runs out first, every process stops and the latest version is kept in the
   same way. The trial gets the `timeout` flag.

| Part | In the sandbox | Effect on the comparison |
| --- | --- | --- |
| `gh` | Answers from the JSON file. An unknown command, option, field or argument fails and is counted in `unsupported_calls`, also if no record matches the request. It never gets a guessed answer. | No human comments and no CI results, so the pipeline cannot react to them. |
| `git` fetch and push | Go to a local bare repository | None |
| `codex` | Gets the same config, model, effort and bypass flag as A and B. Codex's own command sandbox cannot start in a default Docker container. | The writers' automatic approval reviewer, which is another model, is off. The prompts still mention it. |
| Worktrees | Link the ignored files of `/app`, such as `node_modules`. Paths to `/app` in the image's environment point to the worktree. | Visible tests should run as they do in `/app`. Confirm this in the pilot. |
| Mission Control | Off | None. The page only shows progress. |
| Wait after the PR opens | The simulated GitHub wakes the loop, as a webhook could | Saves up to 60 seconds of the task's time limit |

[`pr_pipeline_config.toml`](../../experiments/swe-bench-pro-v2-hard/pr_pipeline_config.toml)
holds the pipeline's model, effort and limits. The agent asks the controller for the settings
that it will really use. It refuses to start if the implementer, the fixer or the reviewer
would get another engine, model or effort than the job, or if the controller refuses the file.

A failed Codex process can also end a trial early. In an offline check, a crashed
implementer went straight to `needs-human-decision` without a retry. Such a trial
has the `turn_not_completed` flag, so do not read it as a real escalation.

**Checked without a model, on 27 December 2026.** A scripted `codex` drove the
real controller through implement, review, fix and re-review. It also covered a
time limit in each role, a request for a human, an exhausted review limit and a
crashed implementer. A toy repository then went through Harbor 0.22 on Docker
with the network closed: workflow C, the official replay (score 1) and
`summarize.py`.

**Checked with a real model.** A and C each ran the pilot task from start to replay and
ledger on 27 December 2026. C then ran six more tasks, from six projects, by 30 December.
In one run the reviewer requested changes. The fixer worked until the time limit, and
the driver submitted its unfinished version. In another run the implementer stopped
before the review, because the task needs packages that the container cannot download.
On 30 December C also ran one task with a longer limit. It completed three reviews and two
fixes, and the time limit then stopped the third fix.

**Not checked yet.** An approval after a real fix, a run with the full limit from
`full_limit.py`, workflow B with a real model, and the images of the other tasks. Python packages installed in editable mode through an import
hook, instead of a path, could still load `/app` code in a worktree. The rehearsal in
step 3 and the transcript check in step 4 cover this for each new image.

## Sources

- [V2 README](https://github.com/scaleapi/SWE-bench_Pro-os/blob/v2.0.0/v2/README.md)
  and [release check](https://github.com/scaleapi/SWE-bench_Pro-os/blob/v2.0.0/v2/GATE.md), tag `v2.0.0`
- [Dataset card](https://huggingface.co/datasets/ScaleAI/SWE-bench_Pro), revision `2d52cb3`
