# Local Mode Design

**Status: proposal.** Written on 23 December 2026 and revised on
27 December 2026. See the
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
today until the operator permits issues by other people
([section 6.6](#66-issues-by-other-people-in-a-label-repository)).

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
| A [one-issue acceptance](#64-accepting-one-issue) | `accepted.json` on the operator's computer | Label file |
| Evidence of workers and their results: markers, results, receipts, counters and publication records | `.claude/worktrees` in the checkout | The same. A publication record also keeps [what the tick decided](#43-starting-a-worker-and-publishing-its-result) about the result. |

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
  "file_id": "5be1…",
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
      "accepted": null,
      "ended": ["impl-482-1798018800"]
    },
    "490": {
      "kind": "issue", "rev": 2,
      "label": {
        "name": "ai:available", "by": "command", "at": "2026-12-23T10:20:00Z",
        "closed": null
      },
      "hold": null,
      "assignment": null,
      "accepted": {"title": null, "text": "UCE_lA…", "closed": null},
      "ended": []
    },
    "500": {
      "kind": "pr", "rev": 3, "issue": 482,
      "label": {
        "name": "ai:reviewing", "by": "tick", "at": "2026-12-23T10:12:00Z",
        "dispatch": "review-500-1798020720", "publishing": false,
        "from": {"name": "ai:implemented", "by": "tick", "at": "2026-12-23T10:05:00Z"}
      },
      "hold": null,
      "ended": []
    }
  }
}
```

- `file_id` is a random ID. A rebuild, a mode change or a new repository name
  gives the file a new one, so a version from an earlier file never matches.
- `rev` is the item's version. Every change to the item raises it by one, and it
  never goes back. An item that is not in the file has version 0.
- `label` is the item's one stage or planning label. `by` is `command`,
  `dashboard`, `assignment` or `tick`. `status` and the dashboard show it.
- `dispatch`, `publishing` and `from` are parts of the in-progress label of a
  worker. `dispatch` is the ID of the worker's dispatch, which is also in its
  marker. `publishing` says that the tick has
  [decided to publish the result](#43-starting-a-worker-and-publishing-its-result).
  `from` keeps the complete label that the in-progress label replaced, with its
  source. An issue that is [taken by hand](#71-issue-labels) has none of these.
- `needs_start` is normally absent. [Recovery](#112-a-lost-label-file-or-a-new-checkout)
  sets it on an issue when the source of its earlier queue decision cannot
  be proved. The [start rule](#62-the-start-rule) explains how to clear it.
- `ended` lists the IDs of the item's dispatches that have ended: the result was
  published, or it can no longer be published. Every change that takes a `dispatch` out
  of a label adds it to this list in the same step. The list therefore shows whether the
  file [is older than a dispatch](#44-one-computer-and-one-checkout).
- `hold` is separate and stands for `ai:needs-human-decision`. It records who
  added it, when and why. A hold does not remove the label below it, so a
  release returns the item to the same stage. When the tick gives up on a stage,
  it adds a hold and puts back the label in `from`.
- `assignment` and `assignments_since` support
  [automatic pickup](#63-which-assignment-counts).
- `accepted` records a [one-issue acceptance](#64-accepting-one-issue).
- `closed` is in every issue label and every acceptance. It is the ID of the issue's
  last close event on GitHub when the operator or automatic pickup saved the label or
  the acceptance, or `null` if there was none. A change by the tick to a later stage or
  back to `from` keeps the value. The label and the acceptance each have their own value,
  and a change that saves one of them never changes the value of the other.
- A PR can also have a `push` entry: the operator's
  [permission to continue on its branch](#72-commands), with the branch and the
  head that the operator gave it for.

**When an issue or PR closes**, its label and its acceptance end. The tick reads the
state of the recorded items that [its run covers](#45-which-items-a-run-can-change)
in one batch. When an item is closed and no marker remains for it, the tick removes
the label and the acceptance. It keeps the hold, `assignment`, `ended`, `rev` and
any `needs_start` flag. A held item stays held.

An issue can also be closed and opened again while no tick looks. Its text is then the
same, and GitHub shows it as open, but GitHub keeps an event for each closing. The
batch therefore also reads the last close event of each issue. The label, the
acceptance and the assignment are three separate decisions, and the operator can renew
one without the others. Each one is therefore compared with that event on its own:

| Saved before the last closing | Result |
|---|---|
| The acceptance: its `closed` is another event | It no longer counts. This is true at once and in every stage, even while a marker remains. |
| The label: its `closed` is another event | It no longer starts a worker |
| The [assignment](#63-which-assignment-counts): it is older than the event | It has ended |

When no marker remains, the tick removes a label or an acceptance that has ended. It
never removes one that was saved after the closing. If Sam accepts Jo's issue again after
it was reopened, the old label goes away and the new acceptance stays. If Sam queues
Maria's issue again, an old acceptance goes away and the new label stays.

The result does not depend on when the tick runs. The tick, the commands and the
dashboard make the same comparison, and treat a label or an acceptance that has ended as
absent even while it is still in the file. The one exception is a label with a
`dispatch`: it reserves the item until the result is published or set aside, so no
command can replace it and no second worker starts. A command or the dashboard replaces
only what the operator decided and leaves the rest to the tick. If the issue has no label
that counts, the answer of `accept` therefore says that the issue is not queued and names
`start`.

A reopened issue does not start by itself. It starts after the operator queues it again,
or after a new assignment that counts under the [start rule](#62-the-start-rule).
The tick makes the same comparison in the
[last check](#62-the-start-rule). If the last close event cannot be read, the label and
the acceptance stay, and no worker starts.

The comparison is for issues only. A PR that was closed and opened again between two
ticks keeps its label, because people do this to run its checks again. The acceptance
of its issue is still checked before each worker starts.

### 4.2 Changing a label

The tick, the commands and the dashboard all use one function. It does these
steps:

1. Take the lock on `labels.lock`, which is a separate file. If the lock is not
   free after a few seconds, change nothing and tell the caller.
2. Read the operator config and check that the repository is still in the mode
   that the caller expects. Read the label file and check it. If the mode has
   changed, change nothing and tell the caller which mode is in use.
3. Compare the `file_id`, and the `rev` of each item, with the ones that the
   caller read before it decided. If one differs, change nothing and tell the
   caller.
4. Write a new file, flush it to disk, rename it over the old one, and flush the
   folder. The rename is the moment when the change takes effect.
5. Release the lock.

The lock covers this short sequence only. No caller holds it during a GitHub
request or while a worker starts. The tick also writes the publication record under it
when it [decides about a result](#43-starting-a-worker-and-publishing-its-result):
between steps 3 and 4, and for a decision to publish also between steps 4 and 5. The
tick's own lock is separate, so the operator can hold or queue an item while a loop
runs. Setup and `rebuild` take the tick's lock first, and `labels.lock` only for their
[final step](#113-changing-the-mode). Nothing takes the two locks in the other order.

One change can cover two items. This is how a label moves from an issue to its
PR: both items change, or neither does.

Step 3 compares versions and not labels. A label that changes and changes back
looks the same, but it is a new decision. Adding a hold needs no expected
version, so it never fails for this reason. It raises `rev`, so a change that the
tick prepared before the hold is refused, and the tick reads the item again. A
hold still needs step 2: after a mode change it is refused, and not accepted and
then lost.

A move replaces the label in one step, so an item can never have two stage or
planning labels, even after a crash. GitHub needs two requests for the same move,
so a label repository can show both for a moment, or for longer if the second
request fails.

### 4.3 Starting a worker and publishing its result

These two moments decide whether work can start twice or pass a hold.

**Start.** In a local repository the label changes before the worker starts:

1. Write a *publication record* for the new dispatch, without a decision. Then
   write the marker that reserves the item. Both store the same
   [start information](#43-starting-a-worker-and-publishing-its-result).
2. Do the [last check](#62-the-start-rule) on GitHub. If it fails, remove the
   marker and start nothing. If the label has ended, because of its
   [assignment](#63-which-assignment-counts) or because the issue
   [was closed](#41-location-and-contents), first remove the label. An acceptance that
   still counts stays.
3. Change the label to the in-progress label with the ID of the dispatch, and with
   the `rev` that was read before step 2. If this is refused, remove the marker and
   start nothing.
4. Start the worker. If it does not start, put back the label in `from` and remove
   the marker.

A hold or a move before step 3 therefore stops the start. After step 3, a hold
lets the worker finish and stops the next stage. A label repository keeps today's
order, in which the label changes after the worker starts.

**The publication record.** A worker that can push has such a record today. It is
in `.claude/worktrees`, outside the worker's own folder. In a local repository
every dispatch has one, including a review. The record names its dispatch.

**Start information.** In step 1, copy the complete earlier label into
`from` in both the marker and the publication record. Keep `name`, `by`,
`at` and, for an issue, `closed`. For an issue also copy the item's
`assignment` event ID or its absence into a separate field in both places.
An automatic start requires that ID. A manual start can have an ID too,
because a command covers earlier assignments. For an issue, `by` must be `assignment` for
automatic pickup or `command` or `dashboard` for a manual start. A field
that is missing or invalid never proves a manual start.

Bind both copies to the same repository, checkout, item, stage and dispatch.
They come from the version used for step 3 and stay unchanged as the record
acquires a decision. If step 3 fails, the copies prove no start by themselves.
[Rebuild](#112-a-lost-label-file-or-a-new-checkout) checks them before
restoring the earlier label. They confer no acceptance of an issue's text.

The publication record also keeps `decision`. The other fields keep their meaning.

| `decision` | What it proves without the label file |
|---|---|
| Empty | The tick has not decided, and has sent nothing to GitHub for this result |
| `ready` | The tick was about to decide to publish. It does not prove that the decision took effect. The tick has sent nothing to GitHub for this result. |
| `publish` | The decision to publish took effect. A part of the result can be on GitHub. |
| `set aside` | The tick decided to set the result aside, or was about to. Nothing more of the result can be published. |

**The decision.** When a worker has finished, the tick reads the item and decides
what happens to the result. The label must name the dispatch that is in the marker,
or the result is not published. One [locked change](#42-changing-a-label), with the
`rev` that the tick read, saves the decision in the record and in the label file. The
write of the label file is the moment when the decision takes effect. Each write is
flushed to disk before the next one:

| When | 1. Record | 2. Label file | 3. Record |
|---|---|---|---|
| The item is not held | `ready` | `publishing` becomes `true` | `publish` |
| The item is held | `set aside` | The label in `from` returns, and the hold stays | No write |
| The tick gives up on the stage | `set aside` | The label in `from` returns, and the tick adds a hold | No write |

The order is different for a reason. If the label file is lost, only the record is
left, and it must never allow more than the label file did. `set aside` is therefore
written before the decision takes effect, and `publish` only after it.

Every other change that puts back the label in `from` also records `set aside`
first. Each of these changes, and the move to the next stage, also adds the dispatch to
[`ended`](#41-location-and-contents). The tick sends nothing more to GitHub for a result
that is set aside, except the comment that gives the outcome.

`hold` and `release` take the same lock, so each one is complete before the decision
or comes after it. A hold before the decision raises `rev`. The tick must then read
the item again, and sets the result aside. A hold after the decision to publish does
not stop the publishing: it moves with the result. The answer of `hold` says which
of the two applies.

While the label file is there, it shows whether a decision has taken effect. If the
tick stops between two of these writes, the label file and the record do not agree. The
next tick then does this for an item whose label still names the dispatch:

| Label | `decision` | What the next tick does |
|---|---|---|
| Not `publishing` | `ready` | The tick reads the item, which can now have a hold, and decides again. If the decision had not taken effect, this is its first decision. If it had, the label file is older, but nothing was sent to GitHub yet. |
| Not `publishing` | `set aside` | The tick completes this decision: it puts back the label in `from` and holds the item, even if the operator has released the hold. The decision was interrupted, or it took effect and the label file is older. The two look the same, so the result is never published. |
| `publishing` | `ready` | The decision to publish took effect. The tick writes `publish` and then starts to publish. |
| `publishing` | `set aside` | The tick was giving up on a result that it had started to publish. It holds the item, as in the [recovery without evidence](#112-a-lost-label-file-or-a-new-checkout). |
| Not `publishing` | `publish` | No interrupted decision leaves this state. The label file is older than the record, for example after a backup was restored. The tick holds the item in the same way. |

When no label names the dispatch, [`ended`](#44-one-computer-and-one-checkout) shows
whether it has ended or the label file is older. When the label file is lost, the record
alone decides [what `rebuild` can offer](#112-a-lost-label-file-or-a-new-checkout).

**Publishing.** The tick changes nothing on GitHub before the record says `publish`.
It then pushes the branch and opens the PR, or posts the comment. It then moves the
label to the next stage, with any hold, and removes the marker. A hold on issue 482
during this time becomes a hold on PR 500.

If the tick stops before the label moves, the label still shows `publishing`. When the
record says `publish`, the next tick first looks on GitHub:

| GitHub shows | What the tick does |
|---|---|
| The pushed commit, the PR or the comment | It continues with the next step |
| None of these | It tries again where today's checks allow it, even if the item is now held. An earlier request can still arrive late, so this answer does not prove that nothing was published. |
| No answer, or an incomplete one | It changes nothing and looks again later |

A push and a new PR keep today's checks, for example that the branch still has the
expected head. If a check refuses, or cannot tell what an earlier attempt did, the
item is held or waits, as today. A comment keeps today's protection against a second
post.

**Setting a result aside.** The tick does these steps:

1. Copy the files to the evidence archive. The copy says nothing about the decision,
   because it exists before the decision does.
2. Decide `set aside` in one locked change, as described above. From this moment the
   result is never published.
3. Post the comment that gives the outcome, as today.
4. Remove the marker.

A finished implementation is therefore not pushed and opens no PR, and `status`
says so. After a release the stage can run again if it still passes the
[start rule](#62-the-start-rule). This can repeat paid work.

The label in `from` is the exact one from which the stage started. A first review
returns to `ai:implemented`, and a review after a fix returns to `ai:revised`. The
label also keeps its source, so an issue that automatic pickup queued must still
have its assignment.

| What happens | Result |
|---|---|
| The operator releases the hold before step 2 | The `rev` differs, so step 2 is refused. The tick reads the item again and decides to publish. |
| Step 1 fails, or step 2 fails before it writes the record | The in-progress label and the marker stay. The next tick reads the item and decides again. |
| Step 2 stops or fails after it wrote the record | The next tick completes step 2, as in the table above. If the hold was released in the meantime, the item is held again. |
| The tick stops after step 2 | The next tick finds the dispatch in `ended`, and the decision `set aside`. It does steps 3 and 4 only, even if the hold was released in the meantime. |
| The tick stops after it published a result and moved the label | The dispatch is in `ended`, and the decision is `publish`. The next tick only removes the marker, even if the operator has moved the PR to another stage in the meantime. |
| A worker ends without a result while the item is held | The same steps, without the comment |

No worker starts on an item before its earlier marker is gone.

A label repository keeps today's rules. `pipeline.reconcile_dispatch` publishes a
finished result that it finds at the earlier label, because the label changes
there after the start. A local repository must not use that rule. After a hold, a
label repository removes the in-progress label, and the operator chooses the next
label on GitHub.

### 4.4 One computer and one checkout

Markers and receipts are in one checkout, so only that checkout can run the
repository. Setup writes a random ID, the path of the checkout and a `machine` value
into both the label file and an ID file in `.claude/worktrees`. The tick refuses to
start when one of them differs. The ID detects a new clone at the old path, which has
none of the earlier receipts. `machine` is a hash of the operating system's own
ID (`IOPlatformUUID` on macOS and `/etc/machine-id` on Linux). It detects a home
folder that is copied or synchronized to a second computer.

**Evidence for a dispatch.** The ID and the path do not show that the files in the
checkout are the latest ones. A copy or a restored backup can have both and still
miss a marker, or have one from an earlier dispatch. The tick therefore continues an
item with a `dispatch` in its label only when this checkout has all of these:

- the marker of that dispatch;
- the publication record of that dispatch;
- matching [start information](#43-starting-a-worker-and-publishing-its-result)
  in both records and in the item, including the complete `from` label;
- if the label shows `publishing`, the finished result and the decision `ready` or
  `publish`.

If one is missing, the tick publishes nothing for the item and does not run the
stage again. It holds the item as the
[recovery without evidence](#112-a-lost-label-file-or-a-new-checkout) describes.

**A label file that is older than a dispatch.** The label file can also be the older
side, for example when only that file was restored from a backup. A backup from before the
dispatch does not name it, and its label would let the same stage start again. A label
that has moved on after publishing looks the same, so the label alone cannot tell the two
apart. [`ended`](#41-location-and-contents) can. Before the tick cleans up or starts
anything, it looks at each item that [its run covers](#45-which-items-a-run-can-change),
even if the item has no entry in the label file. It takes every dispatch of the item that
has a marker, or a publication record with a decision, and that no label names:

| The label file | What it proves | What the tick does |
|---|---|---|
| Lists the dispatch in `ended` | The label file has the result of this dispatch | When the worker has ended, it archives the files and removes the marker, if there is one. It publishes nothing more of the result and adds no hold. |
| Does not list it, and the launch record proves that no worker started | The start stopped [before the label changed](#111-failures) | It removes the marker |
| Does not list it, in any other case | The label file is older than the dispatch, or a crash left this in doubt | Follow recovery without evidence. Set the result aside. One locked change holds the item, gives the reason and adds the dispatch to `ended`. The next step is the first row. |

The hold follows [recovery without evidence](#112-a-lost-label-file-or-a-new-checkout).
It covers all unknown dispatches of the item together. If the file names a
different active dispatch, set that one aside too. Show the operator what
GitHub has from each worker. The operator can release the item or choose the
stage that fits. After a release the
same dispatch does not hold the item again, because it is now in `ended`.

A publication record stays after its marker is removed, until the next dispatch of the
same stage for the item. While that record is there, the tick also finds an older file
after the work was finished and cleaned up. A record without a decision does not count by
itself, because a start that was refused leaves one. A move or a new
checkout does not prove that earlier work ended.
[Rebuild](#112-a-lost-label-file-or-a-new-checkout) applies the same
table to the original file before it writes a new one. Only a
[completed change from labels to local mode](#113-changing-the-mode) can
initialize `ended` from all the decided records of earlier local work.

A second computer with its own setup has its own label file, and nothing local
can reveal the first one. GitHub limits the damage. The
[start rule](#62-the-start-rule) refuses an issue that has an open PR or an
`agent/issue-<N>` branch that this checkout did not create. Before either computer
has pushed, both can pay for the same work. Only the first can publish it, because
the controller creates the branch only when it does not exist.

Setup and the operator guide state this limit. #41 binds the files in
`.claude/worktrees` to one repository, and local mode adds the ID to that binding.

### 4.5 Which items a run can change

A tick can run for the full queue, for a list with `--only`, or for one positional
target such as `#482` or `pr:500`. Today
[`--only`](../../../../skills/tick/README.md#dispatch-list---only) limits what can
start, and a [positional target](../../../../skills/tick/README.md#targeted-single-issuepr)
limits every change. A local repository keeps this difference:

| Change in the label file | Full queue | `--only` | Positional target |
|---|---|---|---|
| Start a worker | Every item | The listed items, and the open PR of a listed issue | The target, and the open PR of a target issue |
| Add an automatic label, or remove one whose [assignment has ended](#63-which-assignment-counts) | Every issue | The listed issues | The target, if it is an issue |
| Finish earlier work: decide about a result, publish it or set it aside, hold an item without [evidence](#44-one-computer-and-one-checkout) or with a dispatch that the label file does not know, or clean up an [item that was closed](#41-location-and-contents) | Every item | Every item | The target, and the open PR of a target issue |

An automatic label only prepares a start, so it follows the first row and not the
third. A run for `pr:500` names no issue. It therefore adds and removes no automatic
label.

Nothing is lost when a run leaves an issue out. The assignment events stay on GitHub,
and the next run that covers the issue reads them. Until then, a label whose
assignment has ended starts nothing, because the [last check](#62-the-start-rule)
reads the assignment again. `max_in_flight` counts the workers of all items in every
run, as today.

## 5. One way to read and change labels

The tick reads and writes labels in many places today. All of them move behind
one interface with two versions:

| Operation | Label repository | Local repository |
|---|---|---|
| List the items that have a label | A paged query for issues, and `gh pr list --label` for PRs | Read the numbers from the file, then read each item from GitHub, as `--only` does today |
| Read one item's labels | `gh … view --json labels` | Read the file |
| Read labels together with GitHub fields, such as state or body | One `gh` request | GitHub supplies the other fields, and the file supplies the labels |
| Find who added a label | Label events | The recorded source |
| Change labels | `gh … edit`, as today | One locked change with the expected `rev` |
| Reserve an item before a start | Nothing. The label changes after the start. | One locked change ([section 4.3](#43-starting-a-worker-and-publishing-its-result)) |
| Move an issue's label to its PR | Two edits, as today | One locked change of both items |
| Read another person's `ai:` labels on GitHub | Not needed | One read, for the [start rule](#62-the-start-rule) only |

While the operator is the only approved author and has accepted no issue, the
GitHub version makes the same requests as today. The existing test suite proves
that. Permitting another person's issue adds
[one query](#66-issues-by-other-people-in-a-label-repository).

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
| Work queues | `_available_issues`, `dispatch_implementers`, `dispatch_reviewers`, `dispatch_fixers`, `_read_listed_prs`, `_log_filtered_issue_count` | Numbers come from the file. The count of issues by other authors is dropped. |
| Resuming a held PR after a comment | `_resume_answered_holds`, `_hold_release_refusal` | Off. Only the operator releases a hold ([section 7.2](#72-commands)). |
| Eligibility and the last check before a start | `_resolve_dispatchable_pickup_label`, `_read_issue_pickup`, `_issue_pickup`, `_read_pr_pickup`, `_pr_pickup` | The same rule on local labels. The recorded source replaces the label event. |
| Items in progress and holds | `read_authoritative_in_flight_labels`, `read_authoritative_human_holds`, `reconcile_engine`, `_reconcile_one`, `_reconcile_stale_in_flight_labels`, `_hold_still_observed`, `_hold_survived_custody_move` | Local labels, for the items that [the run covers](#45-which-items-a-run-can-change). An in-progress label without its [evidence](#44-one-computer-and-one-checkout) is held, and so is an item with a dispatch that the file does not know. Today such a label stays, because another computer could have the worker. |
| Finishing a stage | `_converge_pipeline_labels`, `relabel`, `_release_in_flight_label`, `_restore_released_in_flight_label`, `_terminal_relabel_state`, `_log_confirmed_revert` | One locked change. The marker, attempts and receipts keep their current rules. |
| A finished result under a hold | `_publish_held_result_and_archive`, `reconcile_dispatch` | The tick records `set aside`, and the label in `from` returns ([section 4.3](#43-starting-a-worker-and-publishing-its-result)) |
| Publication | `Publisher` in `publication.py`, `_implementation_issue_clear`, `_ensure_implementation_warning`, `_harvest_one_implementer`, `_fixer_publication_authority`, `adopt.py` | GitHub proves the PR and its head. The file supplies the labels. These functions check for a hold several times while they publish. Here the [decision](#43-starting-a-worker-and-publishing-its-result) is the only such check, and a later hold moves with the result. |
| The PR of an issue | `closedByPullRequestsReferences`, for `--only` and targets | Also uses the recorded pair. GitHub makes no closing link when a PR targets a branch that is not the default. |
| Cadence | `_queue_page_has_dispatchable`, `_observe_target_state`, `_observe_only_state`, `_any_dispatchable_item` | Local labels, with the same start rule and [the same items](#45-which-items-a-run-can-change) as dispatch |
| Views | `status.sh`, `monitor.py` | GitHub supplies the items, and the file supplies the labels. `status` needs Python 3.11 for this. Without it, the stages show as unavailable. |
| Events | `events.py` | No change. It reads the tick log. |
| Closing a finished Goal | `_close_completed_goals`, `_goal_queue`, `_closed_goal_children`, `_close_goal` | Off. The pipeline does not close issues in a shared repository. The dashboard shows the Goal as complete. |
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
needs only `ai:available`, as today.
[Section 6.6](#66-issues-by-other-people-in-a-label-repository) gives the rule
there for issues by other people.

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

**An unproved earlier start.** While an issue has `needs_start`, automatic
pickup cannot queue it and the tick cannot start its implementation. Show
the reason and the `start` command in the views. A successful operator move
to `ai:available`, including `start` or the same move on the dashboard,
clears the flag in the same locked change as the new label. The usual checks
and the hold still apply. A failed move, a hold, a release, a new assignment
or acceptance of the text cannot clear the flag.

**The last check.** Queueing and starting are two different moments. Just before
the worker starts, the tick repeats checks 1 to 5, and an acceptance counts for
checks 4 and 5. It never repeats check 7, because queueing the issue already
changed what that check tests. The source of the label decides the rest:

- **Automatic pickup added it.** The tick also repeats check 6, and confirms that
  the recorded assignment [has not ended](#63-which-assignment-counts).
- **The operator added it.** The tick repeats neither check 6 nor check 8. The
  operator can start an issue that is assigned to nobody, and has already answered
  both questions.

For check 1 it is not enough that the issue is open now. If the issue
[was closed](#41-location-and-contents) after its label or its acceptance was saved,
that label or acceptance has ended. Before a review or a fix, the tick makes this
comparison for the acceptance of the PR's issue.

One function applies this rule for dispatch, cadence, `status`, the commands and
the dashboard. An issue that passes still waits for its blockers, by the
[planning design](../11/planning-and-dependencies.md#52-dependency-check), and for
a free slot under `max_in_flight`. The views show why an issue waits.

A failed or incomplete GitHub read never counts as a pass. It also keeps the loop
awake, because the pipeline cannot prove that no work is waiting.

### 6.3 Which assignment counts

Automatic pickup is on by default, and `pickup_assigned = false` turns it off.
A tick for the full queue lists the open issues that are assigned to the operator.
A tick with `--only` or a target reads only
[the issues that it covers](#45-which-items-a-run-can-change). For an issue that
could start, the tick reads GitHub's assignment events. The newest event that
assigned the operator counts when all of these are true:

- The operator or a login in `issue_authors` made it. Anyone with triage access
  can assign an issue, so the assignment alone proves nothing. A bot or a deleted
  account does not count.
- It is later than `assignments_since`. Setup records that time from GitHub's
  clock, so work that was already assigned does not start at once.
- It is later than the last time that the issue was closed. GitHub keeps the
  assignment of a closed issue, so a reopened issue would otherwise start by itself.
- It is not the event in `assignment`. One assignment adds the label once.

One locked change adds the label and records the event in `assignment`.

**A decision by the operator covers earlier assignments.** The operator can queue, plan
or remove an issue before automatic pickup has seen its assignment. Each time that a
command or the dashboard sets, replaces or removes the label of an issue, it therefore
does this:

1. Read the assignment events and the last close event of the issue from GitHub.
2. Save the newest event that assigned the operator in `assignment`, in the same locked
   change as the label. It does not matter whether that event would count. The label
   gets the close event in [`closed`](#41-location-and-contents).

The same applies to `move 482 none` for an issue that has no label yet. An assignment
that existed at that moment can then never add a label: not after the operator removes
the label, and not after the PR of the issue is closed without a merge. An assignment
that is made after the read is a new one, and it can count.

If this read fails or is incomplete, the label does not change. The answer says so and
names `hold`, which does not need the read and stops the issue in the meantime.

**When an assignment ends.** An automatic label lasts only as long as the
assignment that added it. The assignment recorded in `assignment` has ended when
one of these is true:

- The operator is not assigned to the issue now. An unassignment adds no newer
  event that assigned the operator, so the tick reads the current assignment and
  not only the events.
- A newer event assigned the operator.
- The issue was closed after it, even if the issue is open again.
- The person who made it is no longer approved, or automatic pickup is off.

The tick tests this for every automatic label on
[the issues that it covers](#45-which-items-a-run-can-change), and again in the
[last check](#62-the-start-rule). When the assignment has ended, one locked change
with the expected `rev` removes the label, and no worker starts. The event stays in
`assignment`, so the old assignment does not add the label again. A new assignment
that counts does. If the operator changed the item in the meantime, the removal is
refused and the operator's change stays. If the read fails or is incomplete, the
label stays and no worker starts.

A label that the operator added stays when an assignment ends. If the operator
runs `start` on an issue that automatic pickup queued, the label becomes the
operator's. If the issue is unassigned or assigned to someone else after work
starts, the work continues and `status` says so.

### 6.4 Accepting one issue

The operator can accept one issue from a person who is not on the list. The
acceptance:

- covers that issue only, and adds nobody to a list;
- lasts through implementation, review and fixing. It ends when the issue is
  closed, when the operator moves the issue to `none`, or with
  `pr-pipeline accept 482 --remove`. If the issue is opened again, the acceptance
  [does not come back](#41-location-and-contents), even if no tick saw the issue closed
  and the text is the same;
- does not make the author's comments count.

**An acceptance covers what the operator saw.** The command or page shows the
title and text together with their *text version*. This is the ID of the last
change to the title and the ID of the last change to the text, or "none" where
there was no change. The answer must name the text version that was shown:

- The page sends it back with the answer. It also sends it with a move that needs no
  answer ([section 7.3](#73-the-dashboard)).
- A command with a terminal keeps it while it waits for the answer.
- A command without a terminal needs it as an option,
  `--text-version`, and prints the current one when the option is missing.

The pipeline then reads GitHub again and compares. If the text version differs,
nothing is accepted or queued, and the new text is shown. The `rev` cannot replace
this comparison, because an edit on GitHub does not change the label file. The
acceptance saves the text version that was shown, and not the text. An edit just
after the comparison is therefore a later change, and the next check finds it. If
the same answer also queues the issue, one locked change saves both.

The same read gives the last close event of the issue, which the acceptance saves in
`closed`. A closed issue cannot be accepted.

**Later changes.** Before each worker starts, the tick reads every change to the
title and the text since the acceptance, or since the issue was written when there
is no acceptance. It does not look only at the last change: an approved person who
ticks a checkbox would otherwise hide an earlier change by somebody else. If a
person who is not approved made one of the changes, or GitHub cannot name the
person, the tick holds the item that has the stage, which can be the PR. The hold
names the person and the issue. `pr-pipeline accept 482` shows the current text,
records the new acceptance and removes that hold. In a label repository, an
accepted issue gets the same check, and the operator removes the hold on GitHub.
#21 decides whether an issue by an approved author needs the check there.

**After an acceptance has ended**, the checks apply as if it had never been given. If
the author is not approved, no worker starts for the issue or its PR. The PR keeps its
label, and `status` gives the reason. `pr-pipeline accept 482` lets the work continue.

**The worker gets the text that was checked.** One request reads the title, the
text, the list of changes and, for an accepted issue, the last close event. The
worker's prompt uses that answer. If the read fails, no worker starts. Today the title
and the text come from separate requests before the last check, so the worker could get
a text that differs from the one that was checked. This correction applies to both
modes.

Today `trusted_issue_candidate` refuses every issue that the operator did not
write. Pickup and cadence call it, and so does `discussion_context.worker_view`
during review and fixing. All of them must use one shared check for a permitted
issue. In `worker_view`, an issue's title and body follow `issue_authors` and the
acceptance. Its comments still follow `approved_reviewers`.

### 6.5 Files that direct the reviewer

`allow_touching` is `false` in a local repository unless its own section in the
config sets it. A value in `[defaults]` does not apply, because the operator may
have chosen it for repositories where only they supply work. A PR that changes
`CLAUDE.md`, `AGENTS.md` or a listed checklist waits for the operator, because the
reviewer would otherwise follow the changed rules. In a label repository, #21
requires the same default when another author is approved. The PR of an accepted
issue gets it there too.

### 6.6 Issues by other people in a label repository

The lists and the one-issue acceptance also apply to a label repository. Automatic
pickup does not. There, the `ai:available` label that the operator adds on GitHub
starts the work, as today.

| Author of the issue | What it needs to start |
|---|---|
| The operator | `ai:available`, added by the operator, as today |
| A login in `issue_authors` | The same, and the operator is assigned to it now |
| Anyone else | The same as the row above, and an acceptance |

The assignment shows whose pipeline takes the issue. It does not matter who made
it, because the operator's label is the decision to start.

**Finding the issues.** Today one query supplies dispatch and cadence. It asks
GitHub for the open `ai:available` issues that the operator wrote, so an issue by
Maria never reaches the check above. That query stays. If `issue_authors` names
another person, or the operator has accepted an issue, `_available_issues` adds a
second query: the open `ai:available` issues by any author that are assigned to
the operator. It joins the two lists by issue number and drops each issue whose
author is neither approved nor accepted.

Both queries follow today's paging rule. The tick reads every page, or the whole
read counts as failed: nothing starts from a partial list, and the loop stays
awake. GitHub applies the label and the assignment, so the second list has only
the issues that somebody queued for this operator. Without another approved author
or an acceptance, there is no second query. The log's count of issues by other
authors leaves out the ones that were admitted.

A run with a target or `--only` reads its issues directly, as today, and applies
the same check, including the assignment. Closing a finished Goal stays limited to
the operator's own Goals.

**Keeping an acceptance.** `pr-pipeline accept 482` works as in a local
repository, and changes nothing on GitHub. The acceptance is saved in
`accepted.json`, in the folder that a local repository uses for its label file
([section 4.1](#41-location-and-contents)), with the repository's ID, and the text
version and `closed` value of each accepted issue. The function in
[section 4.2](#42-changing-a-label) writes it under the same lock. An acceptance is
a permission, like `issue_authors`, and not a stage. All stages of a label
repository therefore stay on GitHub.

**All three stages.** Pickup, the last check, and `worker_view` during review and
fixing read the acceptance through the one shared check, which also compares `closed`
with the [last close event](#41-location-and-contents) on GitHub. If the issue was
closed after the acceptance, no worker starts until the operator accepts it again. The
labels on GitHub stay, as today. Review and fixing take the issue from the PR's closing
link, as today, and do not need the assignment again.

If the file is missing, damaged or for another repository, no issue is accepted. No
worker then starts for the issue or its PR, the labels stay, and `status` says why.
The same happens on a second computer, which does not have the file. A lost file
can stop work, but it cannot start any.

## 7. Changing labels by hand

### 7.1 Issue labels

The operator can move an issue between no label, `ai:proposed`, `ai:planned` and
`ai:available`, in any order. A move to `ai:available` applies the
[start rule](#62-the-start-rule). Every move also
[covers the assignments](#63-which-assignment-counts) that exist at that moment. While
a worker has an issue or PR, the operator can hold it or release the hold, and cannot
change its label.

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
| `pr-pipeline accept 482` | Shows the issue and records an [acceptance](#64-accepting-one-issue). It does not queue the issue. `--remove` ends the acceptance. |
| `pr-pipeline take 482` | Claims the issue for [work done outside the pipeline](#71-issue-labels) |
| `pr-pipeline hold 482` | Holds an issue or PR. If the issue already has a pipeline PR, it holds the PR and says so. A running worker finishes, but its result does not start the next stage. If the tick has already [decided to publish](#43-starting-a-worker-and-publishing-its-result) the result, the command says so. |
| `pr-pipeline release 482` | Shows the reason for the hold and removes it. The item continues from the label below it. If there is none, the release does not queue it. Automatic pickup still can, for an [assignment that counts](#63-which-assignment-counts) if [no new start decision is required](#62-the-start-rule). |
| `pr-pipeline review 512` | Queues a PR for review, including one that the operator opened by hand |
| `pr-pipeline fix 500` | Queues a PR for the fixer |
| `pr-pipeline rebuild` | Reconnects or rebuilds the label file ([section 11.2](#112-a-lost-label-file-or-a-new-checkout)) |

GitHub uses one number series for issues and PRs, so a number is enough. The
command reads the type from the label file, or from GitHub for a new item. Without a
terminal, a command that needs an answer refuses and names the option that gives the
answer. An option that accepts an issue must also name the
[text version](#64-accepting-one-issue).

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

In a label repository, `accept` saves the
[acceptance](#66-issues-by-other-people-in-a-label-repository) on the operator's
computer. The other commands except `fix` change nothing and print the item's
GitHub address. The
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

The page reads GitHub about once a minute, as today. The same request gives the title,
the text and the [text version](#64-accepting-one-issue) of each issue. The page reads
the label file every few seconds, because that costs nothing and an old `rev` would make
a move fail.

**How the page makes a change.** Today the monitor answers `GET` only. For a local
repository it adds one `POST` request, and it does not add it for a label
repository.

1. `pr-pipeline monitor` prints an address with a random key after the `#`. The
   browser does not send this part of an address. The page keeps the key for that
   tab and removes it from the address bar.
2. The page sends the key, the issue number, the operator's choice, and what the choice
   was based on: the `file_id`, the `rev` and the text version that the page showed.
   Every move contains all three, also a move that needs no answer. If the page asked a
   question, it also sends which question the operator answered.
3. The server checks that the request came from its own page (the same `Host` and
   `Origin` rules as today, with `Origin` required), that it is JSON and that the
   key is correct.
4. The server reads the issue from GitHub again, with its
   [assignments](#63-which-assignment-counts), and compares the text version. If it
   differs, the move is refused, whoever changed the text and whatever the move is. For a
   move to `ai:available`, the server then applies the start rule to what it read. An
   answer counts only for the question that the page showed. If the rule now asks
   something else, the page asks that.
5. The server calls the same function as the command. One
   [locked change](#42-changing-a-label) compares `file_id` and `rev`, and saves
   the acceptance, the move and the newest assignment together.

If the text, the item, the file or the mode has changed, or the read fails, nothing is
written and the page shows the current state or the reason. This also covers a page or
monitor that was open before a rebuild or a mode change. After a refusal because of the
text, the page shows the new text, and the operator can move the issue again.

The text version protects the moment of the decision only. A label does not save it, so an
approved author can still change an issue that is already queued, and the worker gets the
[current text](#61-two-lists-of-people). A change by a person who is not approved is
found by the [last check](#62-the-start-rule). A command has no page that can be old. It
reads the issue when it runs, and compares a text version only when it
[showed the text](#64-accepting-one-issue).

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
change the route, so this change must not need that record. All of these writes
take one lock for the config, and read the config again after they have it. Without
this, an approval that started before a mode change could write the old mode back.

## 11. Recovery and mode changes

### 11.1 Failures

| Failure | Result |
|---|---|
| A crash before the label changes to in-progress | No worker started. For an issue, the launch record proves this until the tick is ready to change the label, so the next tick removes the marker and the issue can start again, as today. After that moment, and for a PR, the marker cannot prove it, and the item is held for the operator. |
| A crash after that change | The marker blocks a second start. If a worker runs, harvest publishes its result. If the marker names no worker, the item is held, as today. |
| A crash while the tick decides to publish a result | Nothing was sent to GitHub. If the label shows `publishing`, the decision took effect, and the next tick publishes the result. Otherwise the next tick decides again, so a hold in the meantime sets the result aside ([section 4.3](#43-starting-a-worker-and-publishing-its-result)). |
| A crash while a result is published | The label shows `publishing`. The next tick looks on GitHub and continues ([section 4.3](#43-starting-a-worker-and-publishing-its-result)). |
| A crash while a held result is set aside | Before the record says `set aside`, the next tick decides again. After that, the next tick completes the decision or only cleans up. The result stays in the evidence archive and is not published. |
| The checkout lost the marker or the record of a worker, or has older ones, for example after a backup was restored | The tick publishes nothing for the item and holds it ([section 4.4](#44-one-computer-and-one-checkout)) |
| The label file is older than the checkout, for example after a backup of that file was restored | The tick holds each item with a dispatch that the file does not know ([section 4.4](#44-one-computer-and-one-checkout)). It also holds an item whose record is ahead of its label: `publish` without `publishing`, or `set aside` ([section 4.3](#43-starting-a-worker-and-publishing-its-result)). No such result is published again, and no stage runs again without the operator. Nothing shows other changes that the file has lost, for example a plan, or a hold on an item without such a dispatch. If the checkout comes from the same backup, nothing on the computer shows the difference. |
| A crash while the label file is written | The old file stays complete |
| A crash between creating a PR and moving the label | The marker and receipt stay. The next tick finds the PR and moves the label from the issue to the PR in one change. |
| The label file is missing, damaged, or for another repository, checkout or computer | The tick refuses to start and names the cause. Running workers continue, and their results stay on disk. |
| The operator's disk is full | The change fails and the item keeps its label. The tick retries as it does for a failed GitHub edit. |

A missing file is never read as an empty one. An empty file knows none of the
dispatches in the checkout, so the tick would
[set aside](#44-one-computer-and-one-checkout) every finished result.

### 11.2 A lost label file, or a new checkout

`pr-pipeline rebuild` covers both cases. It refuses while a loop or another tick
runs, and it writes nothing until the operator confirms. It makes its last checks
and its change in the [final step](#113-changing-the-mode) that a mode change also
uses.

**The label file is intact.** An intact file can still be older than a worker.
Stopping the loop does not stop its workers. The command first identifies the
checkouts it can inspect and applies the refusals in the table below.
It retains every existing hold, acceptance, `needs_start` flag and item
version. Each item changed by recovery advances its version. Before it
copies a label, continues a result or adds a dispatch to `ended`, it compares the
**original** file with the markers and publication records in those checkouts.
It includes items that are absent from the file. A manually claimed issue has
no `dispatch`.

1. Keep each item's original `ended` list. Apply the
   [older-file check](#44-one-computer-and-one-checkout) to every marker and
   decided record whose dispatch the item's label does not name. This includes a
   record left after cleanup. A dispatch already in `ended` needs no new hold.
   For a reservation absent from both the label and `ended`, skip the hold
   only when the launch record proves that the start stopped before step 3
   and no worker ran.
2. If the check requires a hold, show the operator what GitHub has and use
   [recovery without evidence](#112-a-lost-label-file-or-a-new-checkout).
   Set the unknown result aside. If the label names a different dispatch,
   recover that one as well. Continue neither result. The check affects only
   that item.
3. For the remaining items, use the table below. Only a dispatch named by the
   original label can continue. Its marker, record and result must pass the
   [evidence check](#44-one-computer-and-one-checkout). The
   [decision table](#43-starting-a-worker-and-publishing-its-result) still applies.
   A move cannot turn `set aside` into permission to publish.

| Case | How the command knows | Result |
|---|---|---|
| The checkout moved, or this is a copy and the original is gone | This checkout has the recorded ID, on the recorded computer, and the old path no longer has it | The command refuses while a worker still runs, because that worker uses the old paths. Otherwise it repairs the paths of Git's worktrees and records the new path. It keeps holds, acceptances and labels without a `dispatch`. For a label with a `dispatch` it requires the matching evidence and a finished result. The next tick follows the decision table, deciding for the first time if necessary. Missing evidence requires the recovery below. |
| A new clone, and the old checkout can be read | The recorded path has the recorded ID, on the recorded computer | The command takes the tick's lock in the old checkout too. It refuses while the old checkout has a marker or an item has an in-progress label from the tick, and it lists them. Otherwise it keeps every label, hold and acceptance and records the new checkout. |
| The old checkout cannot be read | Any other case, such as a deleted folder or another computer | The command keeps every item without an in-progress label from the tick. The other items need the recovery below. |

To finish work in the old checkout, the operator lets the pipeline run there. If
that takes too long, the operator holds the items. Each worker then ends, the next
tick there sets its result aside, and the stage can run again in the new checkout
after a release.

A copy of a checkout has the same ID as the original. If the recorded path still
has that ID, the command refuses in the copy and names the original. If the original
is gone, the command cannot tell a copy from a checkout that moved. A copy can be
older than the last worker, so the command tests the evidence for each dispatch and
does not trust the ID alone.

*Recovery without evidence.* This is for an item whose old checkout cannot be read,
or whose [evidence](#44-one-computer-and-one-checkout) is missing here. The command
cannot know whether a worker still runs, or how far its result was published. It does
not guess:

1. The operator confirms that the pipeline is stopped in the old checkout. On
   another computer this matters most, because that computer can have its own copy
   of the label file. [Section 4.4](#44-one-computer-and-one-checkout) states this
   limit.
2. For each item with an in-progress label from the tick, the command shows what
   GitHub has from that worker: the `agent/issue-<N>` branch, a PR that closes the
   issue, a changed head on the PR, or a pipeline comment that is newer than the
   label.
3. Before changing the file, write `set aside` in each matching publication
   record. If one is missing or belongs to a different dispatch, preserve
   the available evidence. No such result can continue. Save the hold,
   reason and entries in `ended` in one locked change. An intact in-progress
   label returns to its own `from`. Keep a label without a dispatch as it
   was. Leave an absent label absent. If an issue already has a PR, hold the PR
   without a label and remove the issue label. Show the operator how to
   continue the PR with `review` or `fix`.

Steps 2 and 3 also apply to [unknown dispatches](#44-one-computer-and-one-checkout),
even for an item without a label. List each dispatch and its evidence.
For an unknown implementation, or if copies of an issue's start information
conflict, retain a queue decision only if the [start information](#43-starting-a-worker-and-publishing-its-result)
proves it. Otherwise remove the queue label and set [`needs_start`](#62-the-start-rule).
A missing checkout alone does not invalidate `from` in an intact label
that names the dispatch.

A tick that finds such an item in its own checkout does steps 2 and 3 by itself.
Step 1 does not apply, because no other checkout is recorded.

No stage runs again until the operator releases its item. A worker that survives
in the old checkout cannot publish, because only a tick publishes, and a tick there
now fails the checks in [section 4.4](#44-one-computer-and-one-checkout). Its result
stays there as a file that the operator can read. If the operator connects the old
checkout again later, the tick cleans up dispatches in `ended`. Any unknown
dispatch still requires the [older-file check](#44-one-computer-and-one-checkout).

A new clone has no receipts that show which branches the pipeline can push to. The
next `fix` of each PR therefore asks for that permission again.

**The label file is lost or damaged.** GitHub has no copy of plans, holds or
acceptances, so the command says that they are lost. It does not guess a stage.
If this checkout has no ID, the command also says that workers and results can be
in an earlier checkout. Every rebuild after a loss sets `assignments_since` to
the current GitHub time for new automatic pickups. The command asks about one
item at a time.

**Restoring the earlier label.** Check the two copies of the
[start information](#43-starting-a-worker-and-publishing-its-result) before
restoring a dispatch. The identities and complete values must agree and
belong to this checkout, at its recorded path on its recorded computer. Restore
`from` exactly and, for an issue, restore the saved `assignment` separately.
The act of rebuilding, continuing a result, holding it or releasing the hold
does not change who queued the work. When an automatic label returns, check
the **original** assignment under [section 6.3](#63-which-assignment-counts)
and repeat the GitHub label check before another start. The new cutoff for discovering
assignments does not replace the identity of an existing one. A replacement
event can qualify only as a new pickup under [section 6.3](#63-which-assignment-counts).

If the earlier issue label or its source cannot be proved, including a
missing automatic assignment ID, show any effect on GitHub and hold the
issue **without a queue label**. Set [`needs_start`](#62-the-start-rule).
Keep the evidence and use recovery without evidence. If a PR's earlier
stage is unknown, hold the PR without a label and ask the operator to
choose `review` or `fix`. These rules also apply when the copies disagree,
even if publication began. Show any partial publication. Never repeat an
effect to fill a gap in the evidence. A missing source never becomes `command`.

First remove reservations proved to have failed before the label change,
as in [section 11.1](#111-failures). For each remaining item, show all
decided records and apply the first matching row. The first three rows
require a single marker that passes the check above and a finished result
for a decision that needs one. Only its dispatch can continue. If another
record makes the active dispatch uncertain, use recovery without evidence
for the item. List any other, already settled dispatches in `ended`.

| Found | What the operator decides |
|---|---|
| A marker of a running or finished worker with a matching record, and no decision or only `ready` | Continue, so that the tick publishes the result, or hold the item. Both restore the tick's in-progress label with its dispatch and the verified `from`. Hold lets the worker finish but sets the result aside if the hold still applies when the tick decides. The command first shows what GitHub has from the worker. It also says that a hold on this item can be lost with the file, because the record does not show holds. It never continues without the operator's answer. |
| The same, but the decision is `publish` | Only whether to add a hold. The item was not held when the decision took effect, and a part of the result can already be on GitHub, so the item gets the same label with `publishing`. The next tick [finishes the publishing](#43-starting-a-worker-and-publishing-its-result), and the hold moves with the result. |
| The same, but the decision is `set aside` | Nothing. The result is not published, even if the decision did not take effect. The command shows what GitHub has from the worker. The item is held at the verified earlier label if available, and its `ended` lists the dispatch. When the worker has ended, the tick archives the files and removes the marker. |
| Any other marker, including one without a readable matching record, or in a checkout whose ID file has another path or `machine` value | Nothing. The command cannot prove that the result was not set aside, so it does the same as in the row above. |
| One or more decided records without a marker | Show every record and any effects on GitHub. Hold the item without a label and add the dispatches to `ended` in the same change. An issue needs a new start. If a PR already exists, show the next command as in recovery without evidence. |
| An open PR by the operator that this checkout published, or on an `agent/issue-<N>` branch, without a marker or decided record | Nothing yet. The PR is held, and the command shows the last pipeline comment and the command that would continue it: `review` or `fix`. |
| An open issue assigned to the operator without a marker or decided record | Nothing. It is listed. The new `assignments_since` prevents an old assignment from starting again. |

A copy in the evidence archive decides nothing here, because the tick makes it before
it [decides](#43-starting-a-worker-and-publishing-its-result). One limit remains. If
the checkout was restored from a backup at the same path, its records can be older
than the last decision, and nothing on the computer shows that after the label file
is lost. The command says so before the operator chooses to continue.

A release alone never supplies a missing queue decision. New assignments
after the recovery follow [the start rule](#62-the-start-rule).

### 11.3 Changing the mode

A mode change is a setup action, and it copies no labels, holds or acceptances.
Setup takes the tick's lock for the whole change, so no tick runs and no worker
starts. It refuses while a marker exists, or while an open item has a hold or any
label other than `ai:proposed`, `ai:planned` or `ai:ready-for-human`. The operator
finishes that work first. A PR that is ready for a person needs nothing more from
the pipeline. Setup lists the planned issues, so that the operator can plan them
again in the new mode.

Before leaving local mode, apply the [older-file check](#44-one-computer-and-one-checkout)
to every item, including one with no label or marker. Every decided local
dispatch must already be in the item's `ended` list. If any is missing,
refuse the change and direct the operator to recover that item first.
Repeat this check in the final step. A switch of mode cannot settle a result.

**The final step.** The tick's lock does not stop the commands or the dashboard. An
operator can hold an issue while setup is still creating labels on GitHub. Setup
therefore checks the conditions once at the start, to refuse early, and again in a
final step. The final step makes no GitHub request:

1. Take `labels.lock`, then the lock for the config.
2. Read the label file again, if the old mode has one, and repeat the conditions.
   An item that changed after the first check counts as open. If a condition fails,
   for example because of a new hold, release the locks, change nothing and name
   the item.
3. Write the config. This one write changes the mode.
4. Rename the file of the old mode, so that it is not used again by mistake.
5. Release the locks, and list the planned issues that step 2 read.

A hold, a move or an acceptance takes the same lock and reads the mode under it
([section 4.2](#42-changing-a-label)). It is therefore complete before step 1, and
setup sees it, or it comes after step 5 and is refused. The refusal names the new
mode and, for a label repository, gives the item's GitHub address. This is also
true for a command or a monitor that was already running.

- **Labels to local.** Before step 3, the final step also writes a new label file
  with a new `file_id`. The file has no labels, holds or acceptances. It has only the
  [`ended` list](#44-one-computer-and-one-checkout) for earlier local work in this
  checkout. The check on leaving local mode settled those dispatches.
  Setup never uses an old file again. The conditions are
  about labels on GitHub here, and no local lock covers those. Setup reads them
  just before the final step. A label or hold that somebody adds on GitHub after
  that starts nothing: the new file has no labels, and a GitHub `ai:` label stops
  automatic pickup. Setup names the `ai:` labels that remain on GitHub, because
  they stop automatic pickup until someone removes them.
- **Local to labels.** Setup shows the labels that it will create on GitHub, and
  creates them after the operator confirms and before the final step. If the final
  step refuses, these labels stay on GitHub and start nothing.

The config decides the mode, and one write changes it. An interrupted change
therefore leaves either the old mode or the new one in use, and never a mixture. If
setup stops between steps 3 and 4, the file of the old mode is still there, but
every change to it is refused because of the mode. The next setup run renames it.

`rebuild` uses the same final step to write the label file. It repeats its own
conditions in step 2 and does not change the config. Compare the state on
disk with the inspection that the operator confirmed.

- For an intact file, compare `file_id`, all item versions, active dispatches
  and `ended`. For a missing file, check that it is still missing. For a
  damaged file, check that its contents have not changed.
- Recheck the checkout, marker and record identities, the start information,
  worker states, results and decisions. Any change requires a new inspection
  and confirmation. If the check cannot finish, replace nothing.
- Write each required `set aside` decision before replacing the file. Only
  the replacement saves the holds and new entries in `ended`. If interrupted,
  repeat the comparison against the file on disk. A `set aside` record alone
  cannot prove that the file includes the hold. The new `file_id` refuses
  every request prepared before the rebuild.

In a local repository, `ai:` labels on GitHub never decide a stage. They only
stop automatic pickup, as the [start rule](#62-the-start-rule) says.

If a repository is renamed, setup finds the existing file by `repo_id` and offers
to move it, with the same final step.

## 12. Acceptance examples

Maria and Jo are teammates. Maria is in `issue_authors`, and Jo is in
`approved_reviewers`. Sam is the operator. "Starts" means that a worker starts
without a command while the pipeline runs. An example keeps its number when others are
added, so the numbers are not in order.

| # | Situation in a local repository | Expected result |
|---|---|---|
| 1 | Maria writes an issue and assigns Sam | Starts |
| 2 | Maria writes an issue, and Sam assigns it to themself | Starts |
| 3 | Maria writes an issue, and Jo assigns Sam | Does not start. `start` works. |
| 4 | Jo writes an issue and assigns Sam | Does not start. `start` asks Sam to accept the issue or approve Jo. |
| 5 | Maria writes an issue and assigns nobody, or only Jo | Does not start. `start` works. It asks first if the issue is assigned to Jo. |
| 6 | An issue was assigned to Sam before setup | Does not start unless Sam selects it |
| 7 | Sam removes `ai:available` from issue 1 before work starts | Does not start again until there is a new assignment or Sam moves it |
| 8 | Maria's assignment is queued. Maria then withdraws it, and Jo assigns Sam. | Does not start, and the local label is removed |
| 9 | Sam has marked Maria's assigned issue `ai:planned` | Does not start |
| 10 | Sam runs `take` on Maria's assigned issue, implements it in their own session, opens a PR and runs `review` | No worker implements it. The dashboard shows "Taken by hand" until `review`. The PR then goes through review and fixing. |
| 11 | Sam accepts Jo's issue | It goes through implementation, review and fixing. Jo's next issue is not accepted. |
| 12 | Jo edits an issue after Sam opened it and before Sam accepts it, on the page or with a command. The item's `rev` is the same. | Nothing is accepted or queued. Sam sees the new text. Without an edit, one change accepts and queues it. |
| 13 | Jo edits the accepted issue after the PR is open | The PR is held before the next worker starts. `accept` on the issue lets it continue. |
| 14 | Jo edits Maria's issue, and Maria then ticks a checkbox in it | Does not start until Sam accepts it |
| 15 | Sam holds Maria's issue. The issue is closed, opened again and assigned to Sam. | Does not start. It is still held. |
| 16 | Maria comments on the PR | The fixer does not act on it |
| 17 | Jo comments on the PR, and Sam runs `fix` | The fixer acts on it |
| 18 | Sam holds a PR, and Jo comments "nice work" | The PR stays held |
| 19 | Sam holds an issue just before its worker starts | No worker starts |
| 20 | Sam holds an issue while the pipeline opens its PR, after the push | The PR opens and is held. The issue has no label. |
| 21 | Sam moves an issue on the dashboard after a command changed it, even if the label is the same again | Nothing is written, and the page shows the current state |
| 22 | A program calls the dashboard without the key | Refused |
| 23 | A pushed fix, and a fix that needed no change | Each one gets its next review |
| 24 | An implementation fails | A comment on the issue gives the reason, without permission details or a folder path. `status` shows them. |
| 25 | The label file is deleted while a worker runs | The tick refuses to start. `rebuild` asks, and harvest then publishes the result. |
| 26 | The tick runs from a second checkout, or from a new clone at the same path | Refused, with the reason |
| 27 | An older version runs on the local repository | Refused as not set up |
| 28 | Setup changes the mode while a PR is in review | Refused, with a list of the open work |
| 29 | A full task runs from setup to a clean review | No label on GitHub is created, added or removed |
| 30 | Maria's assignment is queued. Maria withdraws it before the worker starts, and nobody assigns Sam again. | The local label is removed, and no worker starts. A new assignment by Maria queues the issue again. |
| 31 | The same as 30, but Sam ran `start` on the issue | Starts |
| 32 | The same as 30, but GitHub does not answer the last check | No worker starts. The label stays until a read succeeds. |
| 33 | Sam holds a PR during its first review or a later review, and the reviewer finishes | The result is set aside. The label is `ai:implemented` or `ai:revised` again, under the hold. After a release that review runs again. |
| 34 | Sam releases the hold before the tick sets the result aside | The result is published as usual |
| 35 | The tick stops after it put the label back, and Sam releases the hold | The next tick removes the marker without publishing the result. The review then runs again. |
| 36 | A reviewer runs in the old checkout, and Sam runs `rebuild` in a new clone | Refused, with the PR's number. It works when nothing is in progress there, for example with planned issues only. |
| 37 | Sam moves the checkout to another folder after a reviewer finished | `rebuild` records the new path, and the next tick publishes the review |
| 38 | The old checkout was deleted during a review | `rebuild` shows what GitHub has and holds the PR at its earlier label. No review starts until Sam releases it. |
| 39 | Sam runs `hold` while setup creates labels on GitHub for a mode change | The hold is saved and setup refuses, or the mode has changed and `hold` is refused |
| 40 | Setup changes the mode with only planned issues, and nobody changes anything meanwhile | The mode changes, and setup lists the planned issues |
| 41 | Sam moves an issue on a page that was open before a rebuild or a mode change | Nothing is written, and the page shows the current state |
| 42 | The same as 35, but the label file is lost before the next tick | `rebuild` does not offer to publish the result. It holds the PR at its earlier label. |
| 43 | A worker has finished, and the label file is lost before the tick decides about the result | `rebuild` offers to publish it. The next tick does so after Sam agrees. |
| 44 | The same as 43, but the publication record is missing or names another dispatch | `rebuild` does not offer to publish it. It holds the item. An issue without proof of its earlier queue decision needs `start`. |
| 45 | Sam holds an issue after its worker finished and before the tick decides about the result | No branch is pushed and no PR opens. After a release the issue is implemented again. |
| 46 | Sam holds the issue after the tick decided to publish and before the push reaches GitHub | `hold` says that the result is being published. The PR opens and is held. |
| 47 | The tick stops after it decided to publish, and a push or comment was perhaps sent | The next tick looks on GitHub first. It continues if the result is there, and tries again if it is not and today's checks allow that. It waits if GitHub does not answer. |
| 48 | Sam copies an idle checkout. A review starts in the original, the original is deleted, and Sam runs `rebuild` in the copy. | `rebuild` shows what GitHub has and holds the PR at its earlier label. The result is the same if the copy has the marker of an earlier review, and that earlier review is not published. |
| 49 | A backup from before that review is put back at the path of the original | The next tick holds the PR in the same way, without `rebuild` |
| 50 | Maria assigns issue 482 to Sam and withdraws her assignment of the queued issue 483. Sam runs a tick for `pr:500`. | Neither issue changes. The next tick for the full queue queues 482 and removes the label from 483. |
| 51 | The same as 50, but Sam runs a tick with `--only '#482'`, and a review of PR 501 has finished | 482 is queued and starts. 483 does not change. The review of PR 501 is published. |
| 58 | The tick stops after it wrote `ready` in the record and before it wrote the label file. Sam then holds the issue. | The next tick sets the result aside. If the label file is lost before that tick, `rebuild` asks as in 43, says that a hold can be lost, and publishes nothing without Sam's answer. |
| 59 | The same as 46, but the label file is lost after the push | `rebuild` finishes the publishing. It asks only whether to hold the PR. |
| 60 | Maria assigns issue 482 to Sam while the pipeline is stopped. Sam runs `start 482` and then `move 482 none`, and starts the pipeline. | Does not start. It is the same if Maria assigns Sam after `start`, or if Sam runs only `move 482 none`. A new assignment by Maria after the move starts it. |
| 61 | GitHub does not answer the read of the assignments when Sam runs `move 482 none` | Nothing changes. The command says so and names `hold`. |
| 62 | Sam runs `start` on Maria's assigned issue, and the team closes its PR without a merge | Maria's old assignment does not queue the issue again |
| 63 | Sam accepts and queues Jo's issue. While the pipeline is stopped, the issue is closed and opened again with the same text. | Does not start, and the local label is removed. `start` asks Sam to accept it again. If nobody closes it, it starts. |
| 64 | The same as 63, but the PR of the issue waits for a review or a fix | No worker starts, and `status` says why. The PR keeps its label and continues after `accept` on the issue. |
| 65 | Maria's assigned issue is closed and opened again while the pipeline is stopped | Does not start. A new assignment by Maria after the closing starts it. |
| 67 | Sam's label file is replaced by a backup from before a review of PR 500 started. The tick had already decided to publish that review. | The PR is held, and the hold gives the reason. No second review starts until Sam releases it. The result is the same if the review was already published and its marker removed, or if the reviewer still runs. |
| 68 | The tick publishes a review and moves the label, and stops before it removes the marker. No backup is restored. | The next tick only removes the marker. The PR is not held. The result is the same if Sam ran `fix 500` in the meantime, and the fixer then starts. |
| 69 | A review was set aside because Sam held the PR. The label file is then replaced by a backup from the time when the reviewer ran, without the hold. | The review is not published, and the PR is held again |
| 70 | The same as 63, but Sam runs `accept 482` after the issue was opened again and before the next tick | The old label is removed and the new acceptance stays. The issue does not start, and `accept` says so. `start` then queues it without a question. |
| 71 | Sam accepted Maria's issue, and later added Maria to `issue_authors`. The issue is closed and opened again while the pipeline is stopped, and Sam runs `start`. | Starts. The old acceptance is removed, and the new label stays. |
| 72 | Maria changes the text of her issue while Sam's page shows the old text. Sam moves the issue to `ai:available` or to any other state. The item's `rev` is the same, and no question is needed. | Nothing is written, and the page shows the new text. A move from that page is saved. |
| 73 | Maria changes the text after Sam's move was saved | Starts, and the worker gets the new text |
| 74 | As in 67, Sam restores only the label file. It still says `ai:implemented`. Sam moves the checkout with the review's `publish` record and runs `rebuild`. | The original file neither names the review nor lists it in `ended`. Rebuild holds PR 500 and records the dispatch as ended in the same change. No review is published or started. The outcome is the same if cleanup already removed the marker. |
| 75 | Sam moves a checkout with the current file and a finished review with the decision `publish`. | For a matching active dispatch with `publishing` set, the tick checks GitHub and completes publication once. If the label has already advanced and `ended` lists the dispatch, the tick only cleans up. Neither case adds a hold. |
| 76 | Rebuild stops after writing `set aside` in 74 but before writing the new file. | The next rebuild still checks the original file and requires the hold. If the operator has changed the item since the inspection, the command asks again. |
| 77 | Maria assigns issue 482 to Sam. Automatic pickup starts it. Sam loses the file, chooses Hold in `rebuild`, and the tick sets the result aside. Maria withdraws the assignment before Sam releases the hold. | The label has source `assignment` and the original event ID. The tick removes it. No worker starts. With the original assignment still current, a GitHub `ai:` label also prevents a start. |
| 78 | As in 77, but another event assigns Sam after recovery. | The old label expires. Only the new event can queue the issue, and only if it passes the ordinary pickup checks. |
| 79 | Sam ran `start 482` before the loss in 77. The records agree that the label came from the command. | After release, the issue can start even when unassigned. A later close still invalidates the old decision. |
| 80 | The copies disagree on the source in 77, or an automatic source has no event ID. | Sam sees the evidence and the reason for the hold. Release, acceptance and another assignment cannot start the issue. Sam must queue it explicitly. A successful `start 482` restores eligibility. |

In a label repository, with the same people:

| # | Situation in a label repository | Expected result |
|---|---|---|
| 52 | Sam is the only approved author and has accepted no issue | The current behavior, with the same GitHub requests. The dashboard shows a GitHub link and accepts no change. |
| 53 | Maria's issue is assigned to Sam, and Sam adds `ai:available` | Starts, from the full queue and with `--only` |
| 54 | The same as 53, but the issue is not assigned to Sam, or Maria added the label | Does not start |
| 55 | Jo's issue is assigned to Sam, and Sam adds `ai:available` | Does not start until Sam runs `accept`. It then goes through implementation, review and fixing. |
| 56 | `accepted.json` is lost while the PR of 55 waits for the fixer | No fixer starts, and `status` says why. It starts after Sam accepts the issue again. |
| 57 | One page of the second query fails | No issue starts from the partial list, and the loop stays awake |
| 66 | The issue of 55 is accepted. It is then closed and opened again with the same text while the loop is stopped. | No worker starts for the issue or its PR until Sam runs `accept` again. The labels on GitHub stay. |

The end-to-end check runs a label repository and a local repository from one
install, on the `claude`, `claude-ds` and Codex writer routes.

## 13. Decisions

The numbers match the [Goal](https://github.com/kwuBuild/pr-pipeline/issues/235).

| # | Choice | Reason, and what was not chosen |
|---|---|---|
| D1 | One interface for labels, with a GitHub version and a local version ([section 5](#5-one-way-to-read-and-change-labels)) | A copy of the tick would drift. Changing `gh` output in one hidden place would be smaller, but a missed query would silently read GitHub's labels. |
| D2 | One JSON file for each repository, beside the operator config, with a short lock and a version for each item ([section 4](#4-the-label-file)) | The operator can read it, and the pipeline's other records are JSON. SQLite would add a second format for a few hundred small records. |
| D3 | Two lists of people ([section 6.1](#61-two-lists-of-people)) | Supplying work and directing the fixer are different kinds of trust |
| D4 | One start rule for every caller, and an acceptance for one issue that covers what the operator saw and ends when the issue is closed, in both modes ([section 6](#6-what-can-start)) | After a closing, the label and the acceptance are compared one by one, because the operator can renew one without the other. Saving a copy of the approved text was rejected by the owner. People change issues, and the operator approves people. In a label repository the acceptance is a local permission, because a label cannot show which text the operator saw. |
| D5 | Automatic pickup by assignment, on by default ([section 6.3](#63-which-assignment-counts)) | A command for each issue would be the label step again. Only new assignments by approved people count, so setup starts nothing by surprise. A decision by the operator, or a closed issue, ends the earlier ones. Saving only the assignment that added a label would miss those that automatic pickup never saw. |
| D6 | `allow_touching = false` in local repositories ([section 6.5](#65-files-that-direct-the-reviewer)) | Other authors can supply work there |
| D7 | Draft PRs ([section 8](#8-the-pull-request)) | The team is not asked to review before the pipeline has finished |
| D8 | Comments are always on. PR comments have the same text in both modes, and a comment on an issue leaves out details of the operator's computer ([section 8](#8-the-pull-request)). | The fixer and the reviewer read the PR comments, so an off switch or a second text would need a second path. Reporting a failure only on the dashboard would also need one, and the team would not see why the work stopped. |
| D9 | Setup suggests a mode, and the operator chooses ([section 10](#10-setup)). A mode change copies no labels, and its final step shares the lock of every label change ([section 11.3](#113-changing-the-mode)). | Whether a repository is shared decides the suggestion. Push access is a requirement for both modes. Copying labels both ways is much work for a rare action, and a hold could be lost on the way. |
| D10 | A separate config section ([section 10](#10-setup)) | An older version stops instead of using labels |
| D11 | The label file is the source of truth for a local repository ([section 3](#3-where-each-fact-is-kept)). The decision about a result is also in its publication record ([section 4.3](#43-starting-a-worker-and-publishing-its-result)). After a loss, the operator decides what continues, but a result that was set aside is not published ([section 11.2](#112-a-lost-label-file-or-a-new-checkout)). | The [decision record](../../../decisions/2026/12/local-labels.md) states the exception. `AGENTS.md` and the control-plane guide change when the code does. Working out each stage from comments could restart work that the operator had stopped. With the decision only in the label file, a loss would also lose it. The record says `publish` only after the decision took effect, because an attempt that stopped earlier could otherwise pass a hold. The label file lists the dispatches that have ended ([section 4.4](#44-one-computer-and-one-checkout)), because a restored older file and a finished stage otherwise look the same. A note in the record after the label moved would leave a gap between the two writes. |
| D12 | The operator's own fork is a normal repository ([section 10](#10-setup)) | Sending changes to the original project needs different rules for reading and pushing |
| D13 | Issue labels change in the Goals view, with a key ([section 7.3](#73-the-dashboard)) | Every move names the text that the page showed, because the server cannot see that the page was old. A second issue page would repeat the same list. Other actions stay commands, so the page can do little if it is misused. |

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
