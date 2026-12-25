# Local Mode Design

**Status: proposal.** Written on 23 December 2026 and revised on
24 December 2026. See the
[Goal](https://github.com/kwuBuild/pr-pipeline/issues/235) for delivery status and the
[decision record](../../../decisions/2026/12/local-labels.md) for the owner's
choices. For current behavior, see the
[architecture overview](../../../architecture/overview.md).

## 1. Purpose and scope

Local mode lets an operator run the pipeline on a GitHub repository that they
share with other people, without creating or changing any label there. The `ai:`
labels keep their names and meaning, but they are saved in a file on the
operator's computer. Everything else stays as it is: the same workers write and
review the code, and the pipeline still pushes the branch, opens the pull
request (PR) and posts its comments on GitHub.

| Term | Meaning |
|---|---|
| Label repository | A repository that keeps the `ai:` labels on GitHub, as every repository does today |
| Local repository | A repository whose `ai:` labels are in the label file |
| Label file | The file on the operator's computer that holds the local labels ([section 4](#4-the-label-file)) |
| Approved author | The operator, or a login in `issue_authors` ([section 6.1](#61-two-lists-of-people)) |
| Worker | A dispatched implementer, reviewer or fixer |

One install runs both kinds of repository. A label repository behaves as it does
today.

The operator needs push access to the repository, because the pipeline pushes
the branch there. Local mode removes the need for labels, not the need for push
access.

[Section 14](#14-out-of-scope) lists what this design leaves out.

## 2. One task from start to finish

Sam works on `acme/app` with a team. Maria is on Sam's list of approved authors.

1. **Set up.** Sam runs setup in the checkout. It finds that `acme/app` is shared
   and has no `ai:` labels, so it suggests local. Sam accepts and names Maria.
   Setup writes only to Sam's computer. It ends with the command that runs the
   pipeline, `pr-pipeline tick --loop`.
2. **Queue.** Maria writes issue 482 and assigns it to Sam. While the pipeline
   runs, it adds a local `ai:available` to 482. For an issue that is not ready,
   Sam moves it from `ai:proposed` to `ai:planned` to `ai:available` on the
   dashboard.
3. **Build.** The pipeline starts a worker, pushes `agent/issue-482` and opens a
   draft PR, number 500. The local label moves from the issue to the PR.
4. **Review and fix.** Codex reviews the PR, and the fixer answers. Both comments
   appear on PR 500 from Sam's account. The local label follows each stage.
5. **Hand over.** After a clean review, the PR has the local label
   `ai:ready-for-human`. The dashboard shows it, and on macOS Sam also gets a
   notification. Sam marks the PR ready on GitHub, and the team reviews it.
6. **Answer the team.** Sam sends the PR back to the fixer with
   `pr-pipeline fix 500`. The command first shows what the fixer will act on.

The team sees an assigned issue, a branch, a draft PR and comments. They never
see a pipeline label on GitHub.

## 3. Where each fact is kept

| Fact | Label repository | Local repository |
|---|---|---|
| Stage, plan and hold of an issue or PR | `ai:` labels on GitHub | Label file |
| Issues, assignments, sub-issues, blockers, branches, PRs, reviews and comments | GitHub | GitHub |
| Who can start work and direct the fixer | Operator config | Operator config |
| Evidence of running workers: markers, results, receipts and counters | `.claude/worktrees` in the checkout | The same |

For a local repository, the label file is the source of truth for stages. This is
an exception to the rule that GitHub holds all workflow state. Everything that a
marker or receipt proves today, it still proves. A marker never overrides a
hold in either mode.

## 4. The label file

### 4.1 Location and contents

The file is `local/<owner>/<name>/labels.json`, beside the operator's
`config.toml`. Folder names are in lower case, because GitHub names ignore case.

It is outside the checkout for two reasons. The files in `.claude/worktrees` are
disposable by design, and the labels are not: the labels decide what an old
marker means. A checkout can also be deleted while its PRs are still open.

```json
{
  "version": 1,
  "repo": "acme/app",
  "repo_id": "R_kgDOABC123",
  "checkout": {"path": "/Users/sam/code/app", "id": "9f2c…", "machine": "sha256:…"},
  "assignments_since": "2026-12-23T09:00:00Z",
  "items": {
    "482": {
      "kind": "issue", "rev": 5,
      "label": null,
      "hold": null,
      "assignment": "AE_kwDO…",
      "accepted": null
    },
    "500": {
      "kind": "pr", "rev": 3, "issue": 482,
      "label": {"name": "ai:reviewing", "by": "tick", "at": "2026-12-23T10:12:00Z"},
      "hold": null
    }
  }
}
```

- `rev` is the item's version. Every change to the item raises it by one, and it
  never goes back.
- `label` is the item's one stage or planning label. `by` is `command`,
  `dashboard`, `assignment` or `tick`. `status` and the dashboard show it.
- `hold` is separate and stands for `ai:needs-human-decision`. It records who
  added it, when and why. A hold does not remove the label below it, so a
  release returns the item to the same stage. When the tick gives up on a stage,
  it adds a hold and puts back the label from which the stage started.
- `assignment` and `assignments_since` support
  [automatic pickup](#63-which-assignment-counts).
- `accepted` records a [one-issue acceptance](#64-accepting-one-issue).
- A PR can also have a `push` entry: the operator's
  [permission to continue on its branch](#72-commands), with the branch and the
  head that the operator gave it for.

When an issue or PR is closed and no marker remains for it, the tick removes its
label and its acceptance. It keeps the hold, `assignment` and `rev`, so a reopened
issue does not start by itself and stays held if it was held. The tick reads the
state of all recorded items in one batch.

### 4.2 Changing a label

The tick, the commands and the dashboard all use one function. It does these
steps:

1. Take the lock on `labels.lock`, which is a separate file. If the lock is not
   free after a few seconds, change nothing and tell the caller.
2. Read the label file and check it.
3. Compare the `rev` of each item with the `rev` that the caller read before it
   decided. If one differs, change nothing and tell the caller.
4. Write a new file, flush it to disk, rename it over the old one, and flush the
   folder. The rename is the moment when the change takes effect.
5. Release the lock.

The lock covers this short sequence only. No caller holds it during a GitHub
request or while a worker starts. The tick's own lock is separate, so the
operator can hold or queue an item while a loop runs.

One change can cover two items. This is how a label moves from an issue to its
PR: both items change, or neither does.

Step 3 compares versions and not labels. A label that changes and changes back
looks the same, but it is a new decision. Adding a hold needs no expected
version, so it never fails for this reason. It raises `rev`, so a change that the
tick prepared before the hold is refused, and the tick reads the item again.

A move replaces the label in one step, so an item can never have two stage or
planning labels, even after a crash. GitHub needs two requests for the same move,
so a label repository can show both for a moment, or for longer if the second
request fails.

### 4.3 Starting a worker and publishing its result

These two moments decide whether work can start twice or pass a hold.

**Start.** In a local repository the label changes before the worker starts:

1. Write the marker that reserves the item.
2. Do the [last check](#62-the-start-rule) on GitHub.
3. Change the label to the in-progress label, with the `rev` that was read before
   step 2. If this is refused, remove the marker and start nothing.
4. Start the worker. If it does not start, put the earlier label back.

A hold or a move before step 3 therefore stops the start. After step 3, a hold
lets the worker finish and stops the next stage. A label repository keeps today's
order, in which the label changes after the worker starts.

**Publish.** When a worker has finished, the tick reads the item again.

- If the item is held, the tick does not publish the result as a new stage. A
  finished implementation is not pushed and opens no PR. The files are kept in the
  evidence archive, and `status` says so. A comment also gives the outcome, as
  today. After a release the stage runs again, which can repeat paid work.
- If a hold arrives while the tick is already publishing, the pushed branch, PR or
  comment stays. The label moves to the next stage, and the hold moves with it. A
  hold on issue 482 at that moment becomes a hold on PR 500.

### 4.4 One computer and one checkout

Markers and receipts are in one checkout, so only that checkout can run the
repository. Setup writes a random ID into both the label file and
`.claude/worktrees`. The tick refuses to start when the ID, the checkout path or
the `machine` value differs. The ID detects a new clone at the old path, which has
none of the earlier receipts. `machine` is a hash of the operating system's own
ID (`IOPlatformUUID` on macOS and `/etc/machine-id` on Linux). It detects a home
folder that is copied or synchronized to a second computer.

A second computer with its own setup has its own label file, and nothing local
can reveal the first one. GitHub limits the damage. The
[start rule](#62-the-start-rule) refuses an issue that has an open PR or an
`agent/issue-<N>` branch that this checkout did not create. Before either computer
has pushed, both can pay for the same work. Only the first can publish it, because
the controller creates the branch only when it does not exist.

Setup and the operator guide state this limit. #41 binds the files in
`.claude/worktrees` to one repository, and local mode adds the ID to that binding.

## 5. One way to read and change labels

The tick reads and writes labels in many places today. All of them move behind
one interface with two versions:

| Operation | Label repository | Local repository |
|---|---|---|
| List the items that have a label | `gh issue list` or `gh pr list` with `--label` | Read the numbers from the file, then read each item from GitHub, as `--only` does today |
| Read one item's labels | `gh … view --json labels` | Read the file |
| Read labels together with GitHub fields, such as state or body | One `gh` request | GitHub supplies the other fields, and the file supplies the labels |
| Find who added a label | Label events | The recorded source |
| Change labels | `gh … edit`, as today | One locked change with the expected `rev` |
| Reserve an item before a start | Nothing. The label changes after the start. | One locked change ([section 4.3](#43-starting-a-worker-and-publishing-its-result)) |
| Move an issue's label to its PR | Two edits, as today | One locked change of both items |
| Read another person's `ai:` labels on GitHub | Not needed | One read, for the [start rule](#62-the-start-rule) only |

The GitHub version makes the same requests as today. The existing test suite
proves that.

No code outside the interface can read or write a GitHub label. A test checks the
three ways to do it: the `gh` options `--label`, `--add-label`, `--remove-label`
and the `labels` field, REST paths that return issues or labels, and GraphQL
queries that ask for `labels` or label events. A later change therefore cannot
read GitHub's labels for a local repository by mistake.

This table covers every part of the pipeline that uses labels today:

| Part | Functions or files | In a local repository |
|---|---|---|
| Startup check | `labels.verify`, `labels.read_labels` | Checks the label file instead: present, valid, and for this repository, checkout and computer |
| Creating labels | `labels.provision`, `setup.sh labels`, `pr-pipeline labels` | Refused |
| Configuration | `resolve_config`, `tick.py config --json`, `[scan] repos` | Accept the local section and report the mode ([section 10](#10-setup)) |
| Work queues | `dispatch_implementers`, `dispatch_reviewers`, `dispatch_fixers`, `_read_listed_prs`, `_log_filtered_issue_count` | Numbers come from the file. The count of issues by other authors is dropped. |
| Resuming a held PR after a comment | `_resume_answered_holds`, `_hold_release_refusal` | Off. Only the operator releases a hold ([section 7.2](#72-commands)). |
| Eligibility and the last check before a start | `_resolve_dispatchable_pickup_label`, `_read_pr_pickup`, `_pr_pickup` | The same rule on local labels. The recorded source replaces the label event. |
| Items in progress and holds | `read_authoritative_in_flight_labels`, `read_authoritative_human_holds`, `reconcile_engine`, `_reconcile_one`, `_reconcile_stale_in_flight_labels`, `_hold_still_observed`, `_hold_survived_custody_move` | Local labels |
| Finishing a stage | `_converge_pipeline_labels`, `relabel`, `_release_in_flight_label`, `_restore_released_in_flight_label`, `_terminal_relabel_state`, `_log_confirmed_revert` | One locked change. The marker, attempts and receipts keep their current rules. |
| Publication | `Publisher` in `publication.py`, `_implementation_issue_clear`, `_pr_body_snapshot`, `_ensure_implementation_warning`, `_harvest_one_implementer`, `_fixer_publication_authority`, `adopt.py` | GitHub proves the PR and its head. The file supplies the labels. |
| The PR of an issue | `closedByPullRequestsReferences`, for `--only` and targets | Also uses the recorded pair. GitHub makes no closing link when a PR targets a branch that is not the default. |
| Cadence | `_queue_page_has_dispatchable`, `_observe_target_state`, `_observe_only_state`, `_any_dispatchable_item` | Local labels, with the same start rule as dispatch |
| Views | `status.sh`, `monitor.py` | GitHub supplies the items, and the file supplies the labels. `status` needs Python 3.11 for this. Without it, the stages show as unavailable. |
| Events | `events.py` | No change. It reads the tick log. |
| Closing a finished Goal | Planned in #157 | Off. The pipeline does not close issues in a shared repository. The dashboard shows the Goal as complete. |
| Comments that name a label | `render_fix_comment` and the escalation comments | No change ([section 8](#8-the-pull-request)) |

## 6. What can start

### 6.1 Two lists of people

Both lists are in the operator config, for each repository. Both start with the
operator only. Adding a person to one list does not add them to the other.

| List | Decides | State |
|---|---|---|
| `issue_authors` | Whose issues the pipeline can work on, and whose assignments count | Planned in #21 |
| `approved_reviewers` | Whose comments the fixer and reviewer read and act on | Exists |

The operator approves people and not texts. An issue by an approved author can
change after approval, and the pipeline uses the current text.

The lists apply to both modes. In a label repository, the operator's own issue
needs only `ai:available`, as today. An issue by another approved author needs
`ai:available` and an assignment to the operator.

### 6.2 The start rule

In a local repository, an issue starts when it has the local `ai:available`
label. The pipeline can add that label by itself, or the operator can add it.
Both apply these checks:

| # | Check | If it fails: automatic pickup | If it fails: the operator starts it |
|---|---|---|---|
| 1 | The issue is open and has no sub-issues | Skips | Refused |
| 2 | It is not held, and no worker has it | Skips | Refused, with the reason |
| 3 | No open PR closes it, and there is no `agent/issue-<N>` branch that this checkout did not create | Skips | Refused, with a link |
| 4 | Its author is approved | Skips | Asks: accept this issue, approve the author, or cancel |
| 5 | Everyone who changed its title or text is approved ([section 6.4](#64-accepting-one-issue)) | Skips | Shows the issue and asks whether to accept it |
| 6 | It has no `ai:` label on GitHub, where another person's pipeline could have it | Skips | Asks whether to start anyway |
| 7 | It has no other local label, such as `ai:proposed`, `ai:planned` or `ai:implementing` | Skips | Starts. The operator's move replaces the label. |
| 8 | It is assigned to the operator, and the assignment counts ([section 6.3](#63-which-assignment-counts)) | Skips | Asks only if it is assigned to other people and not to the operator |

An acceptance satisfies checks 4 and 5 only when the operator starts the issue.
Automatic pickup needs an approved author.

**The last check.** Queueing and starting are two different moments. Just before
the worker starts, the tick repeats checks 1 to 5, and an acceptance counts for
checks 4 and 5. If automatic pickup added the label, the tick also repeats check 6
and confirms that the recorded assignment is still the newest one that assigned
the operator. It does not repeat checks 7 and 8, because queueing the issue
already changed what they test.

One function applies this rule for dispatch, cadence, `status`, the commands and
the dashboard. An issue that passes still waits for its blockers, by the
[planning design](../11/planning-and-dependencies.md#52-dependency-check), and for
a free slot under `max_in_flight`. The views show why an issue waits.

A failed or incomplete GitHub read never counts as a pass. It also keeps the loop
awake, because the pipeline cannot prove that no work is waiting.

### 6.3 Which assignment counts

Automatic pickup is on by default, and `pickup_assigned = false` turns it off.
Each tick lists the open issues that are assigned to the operator. For an issue
that could start, it reads GitHub's assignment events. The newest event that
assigned the operator counts when all of these are true:

- The operator or a login in `issue_authors` made it. Anyone with triage access
  can assign an issue, so the assignment alone proves nothing. A bot or a deleted
  account does not count.
- It is later than `assignments_since`. Setup records that time from GitHub's
  clock, so work that was already assigned does not start at once.
- It is not the event in `assignment`. One assignment adds the label once.

One locked change adds the label and records the event in `assignment`. If the
operator removes the label, it does not come back. A new assignment adds it again.

If the assignment is withdrawn before work starts, the tick removes the label
that it added. This is also true when a person who is not approved assigns the
operator again. A label that the operator added stays. If the issue is assigned to
someone else after work starts, the work continues and `status` says so.

### 6.4 Accepting one issue

The operator can accept one issue from a person who is not on the list. The
acceptance:

- covers that issue only, and adds nobody to a list;
- lasts through implementation, review and fixing. It ends when the issue is
  closed or the operator moves the issue to `none`;
- does not make the author's comments count.

**An acceptance covers what the operator saw.** The command or page shows the
title and text, and saves the ID of the last change to each. It does not save the
text. If the issue changed between showing it and accepting it, nothing is
accepted, and the new text is shown.

**Later changes.** Before each worker starts, the tick reads every change to the
title and the text since the acceptance, or since the issue was written when there
is no acceptance. It does not look only at the last change: an approved person who
ticks a checkbox would otherwise hide an earlier change by somebody else. If a
person who is not approved made one of the changes, or GitHub cannot name the
person, the tick holds the item that has the stage, which can be the PR. The hold
names the person and the issue. `pr-pipeline accept 482` shows the current text,
records the new acceptance and removes that hold. #21 decides whether a label
repository that permits other authors needs the same check.

**The worker gets the text that was checked.** One request reads the title, the
text and the list of changes, and the worker's prompt uses that answer. If the
read fails, no worker starts. Today the text is a separate request, and a worker
starts with an empty text when that request fails. This correction applies to
both modes.

Today two places refuse an issue that the operator did not write:
`trusted_issue_candidate` at pickup, and `discussion_context.worker_view` during
review and fixing. Both must use one shared check for a permitted issue. In
`worker_view`, an issue's title and body follow `issue_authors` and the
acceptance. Its comments still follow `approved_reviewers`.

### 6.5 Files that direct the reviewer

`allow_touching` is `false` in a local repository unless its own section in the
config sets it. A value in `[defaults]` does not apply, because the operator may
have chosen it for repositories where only they supply work. A PR that changes
`CLAUDE.md`, `AGENTS.md` or a listed checklist waits for the operator, because the
reviewer would otherwise follow the changed rules. #21 requires the same default
when another author is approved.

## 7. Changing labels by hand

### 7.1 Issue labels

The operator can move an issue between no label, `ai:proposed`, `ai:planned` and
`ai:available`, in any order. A move to `ai:available` applies the
[start rule](#62-the-start-rule). While a worker has the issue, the only change
that the operator can make is a hold.

**Work done outside the pipeline.** The operator, or an agent in the operator's own
session, can implement an issue. The pipeline then reviews and fixes the PR like
any other:

1. `pr-pipeline take 482` claims the issue, so that no worker starts on it. The
   issue gets `ai:implementing` with the source `command`, and `status` and the
   dashboard show "Taken by hand".
2. The operator or the agent writes the code and opens a PR that closes the issue.
3. `pr-pipeline review 512` adds the PR to the pipeline. It asks once whether the
   fixer can push to that branch. The claim ends, and the label moves from the
   issue to the PR.

Step 1 is optional. It only prevents a second start while the work is in progress.
A claim also ends when the operator moves the issue again or the issue is closed.
In a label repository the views can only show that the custody is unknown, because
the label could also belong to a worker on another computer.

The pipeline moves the PR labels. `ai:goal` has no local copy: sub-issue links
stay on GitHub, and an issue with sub-issues is a Goal in both modes. A planned
Goal that has no sub-issues yet gets `ai:proposed`, which also stops automatic
pickup.

### 7.2 Commands

| Command | Result in a local repository |
|---|---|
| `pr-pipeline move 482 planned` | Sets the issue's label. Also `proposed`, `available` or `none`. |
| `pr-pipeline start 482` | The same as `move 482 available` |
| `pr-pipeline accept 482` | Shows the issue and records an [acceptance](#64-accepting-one-issue). It does not queue the issue. |
| `pr-pipeline take 482` | Claims the issue for [work done outside the pipeline](#71-issue-labels) |
| `pr-pipeline hold 482` | Holds an issue or PR. If the issue already has a pipeline PR, it holds the PR and says so. A running worker finishes, but its result does not start the next stage. |
| `pr-pipeline release 482` | Shows the reason for the hold and removes it. The item continues from the label below it. If there is none, it waits for the next command. |
| `pr-pipeline review 512` | Queues a PR for review, including one that the operator opened by hand |
| `pr-pipeline fix 500` | Queues a PR for the fixer |
| `pr-pipeline rebuild` | Reconnects or rebuilds the label file ([section 11.2](#112-a-lost-label-file-or-a-new-checkout)) |

GitHub uses one number series for issues and PRs, so a number is enough. The
command reads the type from GitHub. Without a terminal, a command that needs an
answer refuses and names the option that gives the answer.

**Holds.** Only the operator releases a hold in a local repository. Today an
approved reviewer's comment on a held PR starts the fixer, even when the operator
added the hold and the comment is only "nice work". Teammates cannot see a local
hold, so they would do this without knowing. When a worker held the PR to ask a
question, the operator reads the answer on the PR and runs `fix`.

**`fix` and `review` check first.** Each command shows what will happen before it
queues anything:

- `fix` shows the review or comment that the fixer will act on. If there is
  nothing to act on, for example after a clean review with only inline comments,
  it refuses and says why. Otherwise the fixer would stop and post that failure on
  the PR.
- If the PR is held, `fix` shows the reason and asks whether to release it.
- The fixer can push only to a branch that the pipeline manages, at the head that
  the pipeline last saw. If the operator opened the PR or pushed to it, the
  command asks for permission to continue on the branch. `adopt` does this today,
  but only while the loop is stopped. Here the command saves the permission with
  the label, and the tick applies the same checks before the fixer starts.

After a change, the command writes the existing `wake-request` file, so
`pr-pipeline tick --loop` acts within seconds. A schedule that starts one tick at
a time acts on its next tick.

In a label repository, these commands except `fix` change nothing and print the
item's GitHub address. The
[`/fix` Goal](https://github.com/kwuBuild/pr-pipeline/issues/246) defines `fix` for
label repositories and decides which comments a fix must answer. Until then,
`fix` in a local repository uses today's input rule.

### 7.3 The dashboard

The control is in the Goals view of [Mission Control](../11/mission-control/design.md).
There is no second issue list.

| Repository | On an issue |
|---|---|
| Local | A control moves the issue between the four states in [section 7.1](#71-issue-labels) |
| Label | A link opens the issue on GitHub, where the operator changes the label |

A shared repository can have hundreds of issues. In a local repository, the view
lists issues in this order: with a local label, assigned to the operator, then
other issues by approved authors. The operator can open any other issue by its
number.

The control can change issue labels only. Take, hold, release, review and fix stay
commands. When a move needs an answer from the [start rule](#62-the-start-rule),
the page asks the same question as the command and shows the issue text. The page
can accept one issue, but it cannot approve an author. That gives lasting
permission and changes the operator config, so the page shows the command for it.

The page reads GitHub about once a minute, as today. It reads the label file every
few seconds, because that costs nothing and an old `rev` would make a move fail.

**How the page makes a change.** Today the monitor answers `GET` only. For a local
repository it adds one `POST` request, and it does not add it for a label
repository.

1. `pr-pipeline monitor` prints an address with a random key after the `#`. The
   browser does not send this part of an address. The page keeps the key for that
   tab and removes it from the address bar.
2. The page sends the key, the issue number, the `rev` that it showed and the
   operator's choice.
3. The server checks that the request came from its own page (the same `Host` and
   `Origin` rules as today, with `Origin` required), that it is JSON and that the
   key is correct.
4. The server calls the same function as the command. If the item has changed,
   nothing is written and the page shows the current state.

The key is in a file beside the label file that only the operator's account can
read. It stays the same when the monitor restarts, so an open tab keeps working.
A program that can read this file could change the label file directly, so a new
key for each run would protect nothing more. The operator can replace the key by
deleting the file.

A page that is opened without the key is read-only and says how to get control.
The key is needed because every account and program on the computer can reach
`127.0.0.1`. The page and `/api/state` never contain it.

### 7.4 What stops a worker

Workers run on the same computer as the label file. No single protection is
complete:

| Protection | Stops | Does not stop |
|---|---|---|
| The label commands refuse when `PR_PIPELINE_BACKGROUND_WRITER` is set. Dispatch already sets it for writers. | A writer that runs a label command | A writer that clears the variable |
| The label file, config and key are outside the checkout | Codex writers and the reviewer, because their sandbox blocks writes there | An action that was approved to run outside the sandbox, or a Claude writer without a sandbox |
| Claude writers start with rules that deny edits in the operator's folder. This is new: their `Edit` and `Write` grants have no path limit today. | The file tools of a Claude writer | A shell command that writes the file |
| The dashboard key | Another account on the computer, and a web page | A program that runs as the operator and reads the key file |
| Every label shows its source | Nothing by itself. It lets the operator notice. | |

Two risks remain. A writer that sets out to change a label can still do it. Code
from the repository, such as its tests, also runs with the operator's access when
a writer runs it without a sandbox. Neither risk is new: in a label repository,
both have the operator's GitHub login and can add `ai:available` there. The
prompts forbid label changes in both modes. The operator guide tells the operator
to use local mode only in repositories whose code they already run on their
computer.

## 8. The pull request

- **Draft.** The pipeline opens the PR as a draft. A draft cannot be merged, and
  GitHub does not ask
  [code owners](https://docs.github.com/en/repositories/managing-your-repositorys-settings-and-features/customizing-your-repository/about-code-owners)
  to review it before it is ready. People who watch the repository can still get
  GitHub's usual notifications about the PR and its comments.
- **No draft support.** If GitHub answers that the repository does not support
  drafts, no PR was created, and the pipeline opens a normal PR and says so in
  `status`. Any other failure keeps today's rule: the tick looks for the PR before
  it tries again.
- **Ready.** Only the operator marks the PR ready. The pipeline never does.
- **PR comments.** Review and fix comments are always posted. The fixer reads the
  review from its PR comment, and the comments leave a record of each decision.
- **Their text is the same in both modes.** A fix report contains a line such as
  ``Outcome: `recheck` → `ai:revised` ``. A teammate can therefore read a label
  name that is not in the repository. The tick finds the last fix by this exact
  line. Different words would stop every review after a fix, so a clearer text
  needs its own change to both the writer and the reader of the line.
- **Issue comments.** When an implementation fails, there is no PR yet, so the
  pipeline comments on the issue, as today. The comment says why the worker
  stopped and gives its last message. In a local repository it leaves out the
  permission details and the folder path on the operator's computer, because the
  issue is shared with the team. `status` shows them.
- **Rounds.** `max_iterations` counts rounds from the PR's comments, as today.
- **Reviewer limits.** The reviewer still accepts only the operator's PRs from a
  branch in the same repository.

## 9. When the pipeline is stopped

Automatic pickup works only while the pipeline runs. A full-queue loop stops
after three quiet checks that are 30 minutes apart, by default. An assignment
made after that waits for the next start.

`status` and the dashboard therefore show that the pipeline is stopped, and how
many assigned issues would start. They use the start rule from
[section 6.2](#62-the-start-rule). An operator who wants a longer watch raises
`loop_quiescent_stop_after`.

## 10. Setup

Setup asks these questions in order and writes only to the operator's computer:

1. **Which repository?** Only when the checkout has remotes for more than one,
   for example a fork and its original project. The answer is saved in the
   operator config under `[checkouts]`, by checkout path. The entry points read it
   and set `PIPELINE_REPO` before they call `resolve-target.sh`, which stays free
   of Python. An explicit `PIPELINE_REPO` still wins.
2. **Labels or local?** Setup suggests an answer from this table. The first row
   that matches decides:

   | Repository | Suggested |
   |---|---|
   | The operator cannot push | Neither. Setup explains that the pipeline must push a branch, and stops. |
   | Already set up | Its current mode |
   | Owned by the operator, including their own fork | Labels |
   | Shared, and it has all the `ai:` labels | Labels |
   | Any other shared repository | Local |

   The operator can choose either mode in every row except the first. If GitHub
   refuses to create a label, setup reports that and offers local.
3. **Whose issues** can the pipeline work on?
4. **Whose PR comments** can the fixer act on?
5. **Automatic pickup?** On by default, for a local repository only.
6. **Which assigned issues start now?** Setup lists the open issues that are
   already assigned to the operator. It starts only the ones that the operator
   selects.

In the operator's own fork, issues, branches and PRs all stay in the fork, and
the pipeline never synchronizes it with the original project. GitHub turns issues
off in a new fork, so setup checks for that and tells the operator how to turn
them on.

A local repository has its own config section:

```toml
[local_repos."acme/app"]
issue_authors      = ["maria"]
approved_reviewers = ["jo"]
pickup_assigned    = true
verify_tools       = ["npm test *"]
```

It accepts every key that `[repos."owner/name"]` accepts. The separate section
protects against an older version of the pipeline. That version ignores a section
that it does not know, reports the repository as not set up and stops. If local
mode were a new key in `[repos]`, the older version would ignore the key and run
label mode. A repository in both sections is an error, and the tick refuses to
start.

Setup stays the only writer of the operator config. When the operator approves
an author from `start`, the command uses setup's writer. That writer refuses today
when no recent test of the worker route is recorded. Approving a person does not
change the route, so this change must not need that record.

## 11. Recovery and mode changes

### 11.1 Failures

| Failure | Result |
|---|---|
| A crash before the label changes to in-progress | No worker started, but the marker cannot prove that. The item is held for the operator, as today. |
| A crash after that change | The marker blocks a second start. If a worker runs, harvest publishes its result. If the marker names no worker, the item is held, as today. |
| A crash while the label file is written | The old file stays complete |
| A crash between creating a PR and moving the label | The marker and receipt stay. The next tick finds the PR and moves the label from the issue to the PR in one change. |
| The label file is missing, damaged, or for another repository, checkout or computer | The tick refuses to start and names the cause. Running workers continue, and their results stay on disk. |
| The operator's disk is full | The change fails and the item keeps its label. The tick retries as it does for a failed GitHub edit. |

A missing file is never read as an empty one. If a worker has finished and its
item has no label, reconciliation treats the item as taken over by a person and
cleans up without publishing the result. An empty file would therefore discard
finished work.

### 11.2 A lost label file, or a new checkout

`pr-pipeline rebuild` covers both cases. It refuses while a loop or another tick
runs, and it writes nothing until the operator confirms.

**The label file is intact, and the checkout moved or was cloned again.** The
command keeps every label, hold and acceptance, and records the new checkout.
Receipts that show which branches the pipeline can push to may be gone, so the
next `fix` of each PR asks for that permission again.

**The label file is lost or damaged.** GitHub has no copy of plans, holds or
acceptances, so the command says that they are lost. It does not guess a stage.
It asks about one item at a time:

| Found | What the operator decides |
|---|---|
| A marker in this checkout, with a running or finished worker | Continue, so that harvest publishes the result, or hold the item |
| An open PR by the operator that this checkout published, or on an `agent/issue-<N>` branch | Nothing yet. The PR is held, and the command shows the last pipeline comment and the command that would continue it: `review` or `fix`. |
| An open issue that is assigned to the operator | Nothing. It is listed, and `assignments_since` is set to the current time, so an old assignment does not start again. |

After a loss, only work that the operator names can start.

### 11.3 Changing the mode

A mode change is a setup action, and it copies no labels. Setup takes the tick's
lock. It refuses while a marker exists, or while an open item has a hold or any
label other than `ai:proposed`, `ai:planned` or `ai:ready-for-human`. The operator
finishes that work first. A PR that is ready for a person needs nothing more from
the pipeline. Setup lists the planned issues, so that the operator can plan them
again in the new mode.

- **Labels to local.** Setup creates an empty label file, then changes the config.
  It names the `ai:` labels that remain on GitHub, because they stop automatic
  pickup until someone removes them.
- **Local to labels.** Setup shows the labels that it will create on GitHub, and
  creates them after the operator confirms. It changes the config, then renames
  the label file so that it is not used again by mistake.

The config decides the mode, and one write changes it. An interrupted change
therefore leaves either the old mode or the new one in use, and never a mixture.

In a local repository, `ai:` labels on GitHub never decide a stage. They only
stop automatic pickup, as the [start rule](#62-the-start-rule) says.

If a repository is renamed, setup finds the existing file by `repo_id` and offers
to move it.

## 12. Acceptance examples

Maria and Jo are teammates. Maria is in `issue_authors`, and Jo is in
`approved_reviewers`. Sam is the operator. "Starts" means that a worker starts
without a command while the pipeline runs.

| # | Situation in a local repository | Expected result |
|---|---|---|
| 1 | Maria writes an issue and assigns Sam | Starts |
| 2 | Maria writes an issue, and Sam assigns it to themself | Starts |
| 3 | Maria writes an issue, and Jo assigns Sam | Does not start. `start` works. |
| 4 | Jo writes an issue and assigns Sam | Does not start. `start` asks Sam to accept the issue or approve Jo. |
| 5 | Maria writes an issue and assigns nobody, or only Jo | Does not start. `start` works. It asks first if the issue is assigned to Jo. |
| 6 | An issue was assigned to Sam before setup | Does not start unless Sam selects it |
| 7 | Sam removes `ai:available` from issue 1 before work starts | Does not start again until there is a new assignment or Sam moves it |
| 8 | Maria's assignment is queued. Maria then withdraws it, and Jo assigns Sam. | Does not start |
| 9 | Sam has marked Maria's assigned issue `ai:planned` | Does not start |
| 10 | Sam runs `take` on Maria's assigned issue, implements it in their own session, opens a PR and runs `review` | No worker implements it. The dashboard shows "Taken by hand" until `review`. The PR then goes through review and fixing. |
| 11 | Sam accepts Jo's issue | It goes through implementation, review and fixing. Jo's next issue is not accepted. |
| 12 | Jo edits an issue after Sam opened it and before Sam accepts it | Nothing is accepted. Sam sees the new text. |
| 13 | Jo edits the accepted issue after the PR is open | The PR is held before the next worker starts. `accept` on the issue lets it continue. |
| 14 | Jo edits Maria's issue, and Maria then ticks a checkbox in it | Does not start until Sam accepts it |
| 15 | Sam holds Maria's issue. The issue is closed, opened again and assigned to Sam. | Does not start. It is still held. |
| 16 | Maria comments on the PR | The fixer does not act on it |
| 17 | Jo comments on the PR, and Sam runs `fix` | The fixer acts on it |
| 18 | Sam holds a PR, and Jo comments "nice work" | The PR stays held |
| 19 | Sam holds an issue just before its worker starts | No worker starts |
| 20 | Sam holds an issue while the pipeline opens its PR | The PR opens and is held. The issue has no label. |
| 21 | Sam moves an issue on the dashboard after a command changed it, even if the label is the same again | Nothing is written, and the page shows the current state |
| 22 | A program calls the dashboard without the key | Refused |
| 23 | A pushed fix, and a fix that needed no change | Each one gets its next review |
| 24 | An implementation fails | A comment on the issue gives the reason, without permission details or a folder path. `status` shows them. |
| 25 | The label file is deleted while a worker runs | The tick refuses to start. `rebuild` asks, and harvest then publishes the result. |
| 26 | The tick runs from a second checkout, or from a new clone at the same path | Refused, with the reason |
| 27 | An older version runs on the local repository | Refused as not set up |
| 28 | Setup changes the mode while a PR is in review | Refused, with a list of the open work |
| 29 | A full task runs from setup to a clean review | No label on GitHub is created, added or removed |
| 30 | Any of the above in a label repository | The current behavior. The dashboard shows a GitHub link and accepts no change. |

The end-to-end check runs a label repository and a local repository from one
install, on the `claude`, `claude-ds` and Codex writer routes.

## 13. Decisions

The numbers match the [Goal](https://github.com/kwuBuild/pr-pipeline/issues/235).

| # | Choice | Reason, and what was not chosen |
|---|---|---|
| D1 | One interface for labels, with a GitHub version and a local version ([section 5](#5-one-way-to-read-and-change-labels)) | A copy of the tick would drift. Changing `gh` output in one hidden place would be smaller, but a missed query would silently read GitHub's labels. |
| D2 | One JSON file for each repository, beside the operator config, with a short lock and a version for each item ([section 4](#4-the-label-file)) | The operator can read it, and the pipeline's other records are JSON. SQLite would add a second format for a few hundred small records. |
| D3 | Two lists of people ([section 6.1](#61-two-lists-of-people)) | Supplying work and directing the fixer are different kinds of trust |
| D4 | One start rule for every caller, and an acceptance for one issue that covers what the operator saw ([section 6](#6-what-can-start)) | Saving a copy of the approved text was rejected by the owner. People change issues, and the operator approves people. |
| D5 | Automatic pickup by assignment, on by default ([section 6.3](#63-which-assignment-counts)) | A command for each issue would be the label step again. Only new assignments by approved people count, so setup starts nothing by surprise. |
| D6 | `allow_touching = false` in local repositories ([section 6.5](#65-files-that-direct-the-reviewer)) | Other authors can supply work there |
| D7 | Draft PRs ([section 8](#8-the-pull-request)) | The team is not asked to review before the pipeline has finished |
| D8 | Comments are always on. PR comments have the same text in both modes, and a comment on an issue leaves out details of the operator's computer ([section 8](#8-the-pull-request)). | The fixer and the reviewer read the PR comments, so an off switch or a second text would need a second path. Reporting a failure only on the dashboard would also need one, and the team would not see why the work stopped. |
| D9 | Setup suggests a mode, and the operator chooses ([section 10](#10-setup)). A mode change copies no labels ([section 11.3](#113-changing-the-mode)). | Whether a repository is shared decides the suggestion. Push access is a requirement for both modes. Copying labels both ways is much work for a rare action, and a hold could be lost on the way. |
| D10 | A separate config section ([section 10](#10-setup)) | An older version stops instead of using labels |
| D11 | The label file is the source of truth for a local repository ([section 3](#3-where-each-fact-is-kept)). After a loss, the operator decides what continues ([section 11.2](#112-a-lost-label-file-or-a-new-checkout)). | The [decision record](../../../decisions/2026/12/local-labels.md) states the exception. `AGENTS.md` and the control-plane guide change when the code does. Working out each stage from comments could restart work that the operator had stopped. |
| D12 | The operator's own fork is a normal repository ([section 10](#10-setup)) | Sending changes to the original project needs different rules for reading and pushing |
| D13 | Issue labels change in the Goals view, with a key ([section 7.3](#73-the-dashboard)) | A second issue page would repeat the same list. Other actions stay commands, so the page can do little if it is misused. |

## 14. Out of scope

- PRs from a fork to the original project
- GitLab and other hosts
- The rules for which comments a fix must answer, which are in the
  [`/fix` Goal](https://github.com/kwuBuild/pr-pipeline/issues/246)
- Two computers that share one local repository
- Work that starts from a text file and not from an issue
- Turning PR comments off, or changing their text
- Copying labels when the mode changes
- Following a person who changes their GitHub login. The lists hold logins, as
  `approved_reviewers` does today.
- Steering a running worker, or showing its current action
