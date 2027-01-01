# Run verified main commits from an operator-owned store

Decision made on 31 December 2026 for [#340](https://github.com/kwuBuild/pr-pipeline/issues/340).

Operators use pr-pipeline to develop other repositories, so a release delay
also delays feedback. They need current `main` in Claude Code and Codex, and
different targets need different channels at the same time.

**Revisions live beside the operator config, not in a host's plugin cache.**
Each host installs one plugin for all targets and updates it by version number.
Two `main` commits can share a version, and a host cannot serve edge to one
target and stable to another. The installed skill instead asks the shared store
which revision the target uses and continues from that revision's text. The
tick refuses a session that skips this step, because prompt text alone cannot
enforce it.

**Each commit declares its own required checks.** A list in the launcher would
reject every later commit after a CI job is renamed. The list is
`skills/tick/required-checks.json`, and a test holds it equal to the jobs in
`ci.yml`. A commit without a list cannot become edge. This proves quality, not
authority: a person who can merge to `main` can change both files, as they can
change any code that edge runs. Evidence is read again before every activation
through an update, also for a stored copy, because a later rerun can fail.
Rollback uses the earlier evidence so that it works offline. A channel can only
run a revision that has evidence for that same channel.

**A copy has the committed bytes.** The files are written from Git's objects and
not by a checkout. A checkout applies the operator's own attributes and filters,
and the digest would then accept the changed files as the verified commit.

**An unknown target selects nothing.** If a repository has its own channel, a
failed lookup of the target's name stops the command. The default would be a
guess, and it could start edge in a repository that is pinned to stable. The
launcher hands its choice to the selected revision in `PR_PIPELINE_HOME`, which
release 0.4.0 also reads. It marks that value as a selection with
`PR_PIPELINE_SELECTED`, so the tick compares it again and Mission Control can
tell it from an operator's checkout.

**A stored copy is compared with its digest before each use.** The files are
ordinary files that an editor or a cleanup can change, and an edited copy is no
longer the commit that passed its checks. A failed update is not a reason to
stop, because the last copy still works. A changed copy is. The comparison reads
about 6 MB, which takes a small part of a second. A running loop is not
interrupted, and `PR_PIPELINE_HOME` remains the way to run an edited tree.

**The copied launcher keeps its own channel code.** Update and rollback must
work when the selected revision is broken or older than channels. Every other
command runs the selected revision's own launcher. Release 0.4.0 predates
channels, and its setup would install a launcher without these commands. The
loaded skill text therefore keeps the shared setup steps and gives a pinned
repository's revision only that repository's step. A session check restores a
launcher that such a release replaced.

**Release 0.4.0 gets a checked start.** It cannot refuse a stale session, and its
skill text runs `tick.sh` directly. An instruction to use another command could be
skipped, and the stored copy must stay equal to its commit. The host and the
terminal therefore use a directory of verified links to the release. Two
scripts supply the missing channel behavior. The tick checks the selection
before launch. Status prints the revision before the release reads the queue.

**A loop without a recorded revision is found through its process.** Release
0.4.0 and host plugins write no revision. Refusing a channel change while such
a loop runs was the alternative, but the operator default covers checkouts that
the command cannot see. The process's command line is compared with known
installs, so a target cannot supply a path. Helpers look for a running loop
before they read the selection, because the next revision can be unusable while
the loop still works.

**Rollback pauses automatic updates.** Otherwise the next loop would return to
the commit that the operator just left.

**Old revisions stay on disk.** A detached engine can outlive its loop, so no
local record proves that a revision is unused.
