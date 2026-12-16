# Mission Control

Use Mission Control to check alarms, open work, and engines on this machine.
The monitor makes read-only GitHub requests and spends no model tokens.
It cannot start or stop work, change labels, or send instructions to an engine.

## Start the monitor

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
   Keep the terminal open. Ctrl-C stops this server and its event reader.

If the launcher rejects `monitor`, refresh the copied launcher with
`skills/tick/install-launcher.sh` from the current install. For development,
set `PR_PIPELINE_HOME` to an absolute checkout path. The launcher resolves
code there and keeps the target as the working directory. The monitor uses
the [status target resolver](SKILL.md) and anchors state at the Git common
directory. Set `PIPELINE_REPO` to the intended `owner/name` if you have
multiple remotes.

The server accepts only the printed IPv4 loopback address and port. It serves
the page at `/` and cached JSON at `/api/state`. Both require GET. Browser
requests must come from the same origin or direct navigation. There is no
authentication between local users. Treat the host as trusted and keep the
port local. The page can contain private issue titles, event messages and
worktree paths.

## Read the page

1. Check **Source health** and the alarm strip. A failed read leaves affected
   counts unknown. A previous GitHub stage can remain visible as stale.
   Check the source and retry from the same terminal environment if necessary.
2. Read the last completed tick separately from the scheduling evidence and
   the [recorded loop process](LOOP-STATUS.md). A wake time is an upper bound.
   A retained loop record with a process that no longer runs raises an alarm
   when tick evidence is stale and local markers remain or current pickup work
   exists in that record's scope. An issue target includes its one open closing
   PR. If expansion fails, the monitor cannot establish the count.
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

## Evidence and limits

One collector serves all tabs. It samples the [local snapshots](SNAPSHOT.md),
label vocabulary, provider records and failure counters every five seconds.
It reads open GitHub items at most once per minute, with increasing delays
after errors. Local data becomes stale after 15 seconds and GitHub data after
180 seconds. GitHub failures do not suspend local polling.

The monitor compares the latest issue pickup label actor with the operator for
[this standalone invocation](CONFIG.md). Missing evidence leaves the comparison
unknown. This comparison cannot identify the operator or routes of a running
loop. Author eligibility, the PR pickup actor and per-item cooldown applicability
remain unknown. A provider record shows its file time and recorded end time.

One [event reader](EVENTS.md) follows retained logs without a cursor.
Reader polls establish freshness even when no events arrive. A restart replays
history. The monitor suppresses duplicates, fills missing launch model or
effort fields, and keeps incompatible reuse of an event ID in a new generation
with an incomplete-history warning. The recent list shows up to 100 events.
Task timelines and estimates cover only observed local results. Other hosts
and pruned logs can leave gaps. This feed lacks confirmed silent requeue and
held-result publication events, so an attention alarm can remain after recovery.
