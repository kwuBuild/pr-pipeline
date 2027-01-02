# Mission Control

Use Mission Control to check Goals, dependencies, alarms and open work.
The monitor makes read-only GitHub requests and spends no model tokens.
It cannot start or stop work, change labels, or send instructions to an engine.

## Start the monitor

`pr-pipeline tick --loop` [starts the monitor](../tick/README.md#mission-control-at-loop-start)
and prints its address. To start it yourself:

1. Open a terminal in the target repository or a linked worktree. Use the same
   user and process permissions as the tick. Restricted process visibility
   can change what the [engine and loop probes](SNAPSHOT.md) can establish.
2. Run the [installed launcher](../tick/README.md) with Python 3.11 or later,
   Git and an authenticated GitHub CLI on PATH.

   ```bash
   ~/.claude/pr-pipeline/bin/pr-pipeline monitor
   ```

3. Open the printed address, normally `http://127.0.0.1:8765`. Use
   `monitor --port 0` for a free port, or supply another port number.
   Keep the terminal open. Ctrl-C stops the server, both snapshot helpers
   and the event reader.
   If another process uses the port, the monitor names the port, suggests
   `--port 0` and exits with status 1 before it reads anything from GitHub.

### Run the monitor in the background

```bash
~/.claude/pr-pipeline/bin/pr-pipeline monitor --background
```

This command prints the address and returns. It checks ports 8765 to 8774
for a page with the same host name, checkout root and repository. It reuses
a match or starts a page on the first free port. Each discovery request has
three seconds to receive a complete response. If another process claims a
port, the launcher checks it once for a matching page before trying the next
port. Concurrent starts for the same checkout share one background monitor.
If all ports are busy or the existing background monitor does not respond,
the command reports a failure. The loop continues.

Use the same starting port on subsequent calls. A nonzero `--port` selects
a different range of up to ten ports. In background mode, `--port 0` uses
the default range so that the next launch can find the page.

A background monitor exits one hour after the last view or the end of the
[recorded loop](LOOP-STATUS.md), whichever is later. An open tab and a
command that reuses the page count as views. Searches for another checkout
leave the timer unchanged. A plugin update preserves the timer.
`--idle-exit SECONDS` changes the hour. A foreground monitor runs until
Ctrl-C unless you set `--idle-exit`.

To stop a background monitor early, use the port from its printed address
on the machine running the monitor. Replace `PORT` below with that number.
Check the command and working directory for the listed process before
replacing `PID` with its process ID. Stop only your own monitor.

```bash
lsof -nP -iTCP:PORT -sTCP:LISTEN
ps -p PID -o command=
lsof -a -p PID -d cwd
kill PID
```

For a remote host, replace `PORT` in both places with the printed port
and run `ssh -L PORT:127.0.0.1:PORT <host>` locally. Open the printed address
locally. The monitor rejects requests for any other address or port.

### Launcher and updates

If the launcher rejects `monitor`, refresh the copied launcher with
`skills/tick/install-launcher.sh` from the current install. For development,
set `PR_PIPELINE_HOME` to an absolute checkout path. The launcher resolves
code there and keeps the target as the working directory. The monitor uses
the [status target resolver](SKILL.md) and anchors state at the Git common
directory. Set `PIPELINE_REPO` to the intended `owner/name` if you have
multiple remotes.

Every three minutes, the monitor runs the installed launcher shown above
to find the enabled plugin. This copy stays available when Claude removes
the old plugin cache. Before switching versions, the monitor checks the
new page and sends two successive requests to each new helper. Each helper
must return a complete JSON line for each request while its input stays
open. The monitor validates both replies as it does during polling.
Only then does it stop the current helpers and event reader.
It restarts on the same port. Open tabs reconnect and reload automatically
if the page changed. GitHub items load at the next scheduled read, including
any retry delay. If the check fails or the monitor cannot start the new
process, the page shows the current version and a warning. The monitor
retries at the next check. If the new process starts and then exits,
run the launcher again with the same port.
It never installs an update.

Setting `PR_PIPELINE_HOME` disables these checks. After changing code in
that checkout, stop the monitor with Ctrl-C and run the launcher again.
Supply the previous port number to reconnect open tabs.

The server accepts only the printed IPv4 loopback address and port. It serves
the page at `/` and cached JSON at `/api/state`. Both require GET. Discovery
requests send the `X-Mission-Control` header and receive only the checkout
root, repository and host name. Browser requests must come from the same
origin or direct navigation. There is no authentication between local users.
Treat the host as trusted and keep the port local. The page can contain
private issue titles, event messages and worktree paths.

## Read the page

1. Check **Source health** and the alarm strip. A failed required read raises
   an alarm. The strip lists observed alarms even when the total and other
   affected counts are unknown. The page announces each new alarm once.
   A stall's elapsed minutes update silently. A stall after recovery or on
   a new dispatch triggers a new announcement.
   Loading, event replay and stale data alone do not raise a source alarm.
   A previous GitHub stage can remain visible as stale.
   Check the source and retry from the same terminal environment if necessary.
2. Read the last completed tick separately from the scheduling evidence and
   the [recorded loop process](LOOP-STATUS.md). A wake time is an upper bound.
   A retained loop record with a process that no longer runs raises an alarm
   when tick evidence is stale and local markers remain or current pickup work
   exists in that record's scope. An issue target includes its one open closing
   PR. If expansion fails, the monitor cannot establish the count. Damage
   confined to logs older than the selected tick leaves its scheduling
   evidence usable. The monitor still reports degraded history and cannot
   confirm the latest outcome or recovery from a fault.
   A launch alarm requires a tick completion after the marker's modification
   time and a later engine scan that still reports **Launching**. The tick
   records whole seconds. If the tick finished after the marker was written,
   a scan before or during the completion second leaves the age check
   unknown until the next scan. The completion can
   come from a different log than the current schedule. If history is degraded,
   an intact completion log can still confirm the alarm.
3. Select a station or **+N more** to see all its tasks. **All tasks** also
   includes items outside the stations. Order reflects conditions and item
   numbers. It does not predict dispatch order. Planning-only issues stay
   outside the pipeline map.
4. Select a task to inspect its labels, engine evidence, failure counter,
   retained results and timeline. Escape closes the sheet. Use **Your turn**
   to distinguish decisions, ready work, round limits and label conflicts.
   Before acting on an in-flight item with unknown custody, follow the
   [markerless item procedure](../tick/README.md#markerless-in-flight-items--why-the-tick-leaves-them-alone).
5. **Pause motion** and the system reduced-motion setting suppress decorative
   animation. **Pause updates** holds the recent event list in place. Both
   leave collection, pipeline loops and engines running.

## Inspect a Goal

1. Select **Goals** to compare progress. The board groups Goals under
   **Active**, **Proposals**, **Complete** and **Not started**. **No goal**
   holds standalone work. Select **Show backlog** to include hidden items.
2. Read across a row for proposals, blocked issues, work in the pipeline,
   decisions and completed issues. **Needs you** includes planned issues
   that are ready to start. **Unknown** in the Blocked column has its own
   count. The monitor could not establish readiness for these issues.
3. Select a Goal to see its attention, closing PRs and sub-issues. Progress
   counts each sub-issue, including work outside the pipeline. A shared PR
   has one token. Select it to see the issues it closes. Issues closed as
   duplicates or not planned count toward Goal closure but disappear from
   the board, progress and dependency links.
4. Select **Plan map** to follow arrows from blockers to dependent issues.
   Scroll inside the map for longer paths. Select an issue for **Waits for**
   and **Unblocks**. An item in another repository shows its repository
   name and links to that repository on GitHub.
5. From a Goal, select **Pipeline** to filter the stations, task list and
   planning counts to its work. The filter includes tasks in other
   repositories, including nested Goals with workflow stages. **All tasks**
   also lists conflicts, unsupported labels and parked items outside the
   stations. **All goals** clears the selection. The summary, alarms and
   **Your turn** still cover the repository.

Use Tab and Enter to open details and Escape to return. The views share
one snapshot. Changing views makes no GitHub request. Follow **GitHub**
to change a label, link or issue state there.

### What the board includes

The board identifies the operator's work by matching the author's login
to the [standalone operator login](CONFIG.md) exactly, including case.
It shows the operator's open issues with `ai:goal` or sub-issues, plus
other open issues and PRs by the operator with `ai:` labels. A Goal includes
other authors' sub-issues and issues without workflow labels. Only the
operator's nested Goals show their own attention and sub-issues. Another
author's open child counts toward progress as **No plan** or **Backlog**.
**Complete** means every sub-issue has closed.
An empty Goal stays open. A human hold takes precedence over completion.

The board and map hide a Goal labeled `backlog` only when the monitor can
establish that no child is **Blocked**, **In pipeline** or **Needs you**.
If a child's state is unavailable and could change that decision, the Goal
stays visible. The hidden Goal count and affected board totals show **unknown**.

The monitor uses the same blocker verdict as dispatch. An available issue
with open blockers waits outside the queue. If the Goal scope read fails,
a pickup label alone cannot establish queue membership. **Not sure** means
a blocker cannot be read. **Edges unavailable** marks an incomplete
dependency list. A closed blocker permits work to start even when its
closure reason is missing and the map cannot show a complete list.

Pipeline includes open local tasks discovered through Goal links after the
repository scan. It counts a shared PR once. If the reads disagree about
an item's labels, its plan state is **Unavailable** and its stage is
**Unknown**. The repository summary withholds totals that depend on a
disputed local item.

Incomplete membership or closing PRs leave known tasks visible with unknown
totals in the affected Goal, **All goals** and **No goal**. The detail
lists the members or PRs the monitor could confirm. If an open PR links
to an issue missing that PR in its earlier read, the monitor withholds
the start recommendation and queue entry until the reads agree. Select
a Goal with complete reads to see its planning counts, stations and task total.
Missing approval evidence makes the queue and task totals unknown only in
scopes that contain the affected issue.

A failed or stale GitHub read or an unresolved operator leaves the Goals
view unavailable. Check **Source health** before acting on a missing item.

## Evidence and limits

One collector serves all tabs. It samples the [local snapshots](SNAPSHOT.md),
provider records and failure counters every five seconds. Separate helpers
keep the engine and tick code loaded. If a stored clock is outside the
[snapshot range](SNAPSHOT.md#run), the reader reports the affected evidence
as unknown. A damaged marker leaves other engines and the loop observation
visible. The monitor accepts these degraded observations during polling and
update checks.

An out-of-range clock in a helper reply fails validation. If a helper exits,
sends an invalid reply or takes longer than 12 seconds, the monitor reports
a failed read and replaces only that helper. Retry delays start at one
second and double up to 30 seconds. Local observations become stale after
15 seconds.

The collector reads open GitHub items at most once per minute, with increasing
delays after errors. GitHub data becomes stale after 180 seconds.
The GitHub clock starts when the open-item read returns.
Relationship queries, Goal reads and operator lookup share the remaining time. Once the
labels expire, current links and pickup counts are unknown. GitHub failures
do not suspend local polling.

The collector reads the label vocabulary at startup and retries failed reads
every five seconds. The names belong to the install. A successful read stays
current until the monitor restarts.

**Parked** means the item has only unrecognized `ai:` labels and no other
stage applies. If the label vocabulary is loading or unavailable, the
monitor shows the raw labels in **Source health** and the task sheet. The
affected stage and counts stay unknown until a current vocabulary read.
Stages established by other evidence, such as **Needs decision**, remain visible.

The monitor uses dispatch's rule for `ai:available`. The newest addition by
timestamp must come from a user account whose login exactly matches the
operator for [this standalone invocation](CONFIG.md). The last addition in
timeline order wins a tie. An unreadable history leaves the decision unknown.
If the lookup fails and `PIPELINE_TRUSTED_AUTHOR` supplies no login, **Operator
configuration** shows the error class in **Source health** and raises an alarm.
A successful read with no login leaves the comparison unknown without raising
that alarm. In both cases the affected stage and counts stay unknown.

This comparison cannot identify the operator or routes of a running loop.
Eligibility for that loop, the PR pickup actor and per-item cooldown applicability
remain unknown. A provider record shows its file time and recorded end time.

One [event reader](EVENTS.md#replacement-windows) follows retained logs without
a cursor. Idle polls update freshness. Each complete snapshot replaces the
previous window, including after a restart. A failed or interrupted read leaves
the last window visible with a source warning. The recent list shows up to 100
events. Timelines, attention and estimates use the full retained window.

When an event replays, the monitor keeps known launch model and effort values.
If the same ID carries incompatible content, the monitor assigns the new event
a new generation and marks history incomplete. Source health shows the previous
observation separately until that ID leaves the window.

**Closes** lists current same-repository GitHub references. The PR timeline
and estimates include those issues' retained events. A historical handoff
adds only the handoff itself. If GitHub removes the reference or the read
fails, the PR excludes the issue's other events. A failed read leaves the
current links unknown. Estimates use the latest result per item, stage and
dispatch. Results without a dispatch ID count separately.

Malformed recovery events leave attention open and mark history incomplete.
Other hosts and pruned logs can leave gaps. Readers without
[the recovery update](https://github.com/kwuBuild/pr-pipeline/issues/119)
omit confirmed requeues and results published under a hold. An attention
alarm can remain open when the reader or the retained log lacks confirmation.
