// Run with node --test skills/status/test_monitor.cjs. No browser packages required.
const assert = require("node:assert/strict");
const { readFileSync } = require("node:fs");
const { join } = require("node:path");
const { test } = require("node:test");
const { runInNewContext } = require("node:vm");

const script = readFileSync(join(__dirname, "monitor.html"), "utf8").match(/<script>([\s\S]*?)<\/script>/)[1];
// These are not the pipeline's names. The page must use the names that the server sends.
const labels = {
  available: "ai:t-available", revised: "ai:t-revised", hold: "ai:t-hold", round_limit: "ai:t-rounds",
  planning: ["ai:t-goal"], pickup: ["ai:t-available", "ai:t-revised"]
};
const result = {
  id: "retry", generation: 0, ts: 5, entity: "pr", number: 7, stage: "review", dispatch_id: "d",
  event: "result", message: "PR result", details: { duration_ms: 1000, reported_cost: { amount: 1.25, unit: "USD" } }
};
const handoff = {
  id: "handoff", generation: 0, ts: 3, entity: "issue", number: 2, event: "pr_handoff",
  message: "Implementation confirmed", details: { issue_number: 2, pr_number: 7, created: true }
};
const later = { ...result, id: "later", ts: 4, entity: "issue", number: 2, stage: "implement",
  message: "Later issue result", details: { duration_ms: 99 } };

test("polling retries, reports an update failure and reloads only a changed page", async () => {
  const boxes = {}, timers = [];
  let state, reloads = 0;
  const refresh = runInNewContext(script + "\nrender=()=>{}; refresh", {
    AbortSignal, matchMedia: () => ({}), location: { reload() { reloads++; } },
    document: { addEventListener() {}, querySelectorAll: () => [], getElementById: id => boxes[id] ??= {
      contains: () => false, querySelectorAll: () => []
    } },
    fetch: () => state === undefined ? new Promise(() => {}) : { ok: !!state, json: () => state },
    setTimeout: (callback, delay) => timers.push([callback, delay])
  });
  state = null;
  await refresh();
  assert.match(boxes.loading.textContent, /retrying/);
  const [retry, delay] = timers.pop();
  assert.equal(delay, 5000);
  let announcements = 0, message = "";
  boxes.update = {
    get textContent() { return message; },
    set textContent(value) { message = value; announcements++; }
  };
  state = { page_id: "__MONITOR_PAGE_ID__", update_error: "Update check failed" };
  await retry();
  await refresh();
  assert.equal(announcements, 1);
  assert.equal(boxes.update.hidden, false);
  assert.match(boxes.update.textContent, /Update check failed/);
  state = null;
  await refresh();
  assert.ok(boxes.update.hidden);
  state = { page_id: "__MONITOR_PAGE_ID__", update_error: null };
  await refresh();
  assert.ok(boxes.update.hidden);
  assert.equal(reloads, 0);
  state.page_id = "changed";
  await refresh();
  assert.equal(reloads, 1);
});

test("the PR sheet includes other issue events only for a current closing reference", () => {
  for (const issues of [[], [4], null, [2]]) {
    const sheet = detailFor(issues, [handoff, later, result]);
    assert.match(sheet, /Historical handoff from #2/);
    assert.match(sheet, /Implementation confirmed/);
    assert.equal(sheet.includes("Closing issues unknown"), issues === null);
    assert.equal(sheet.includes("Closes #4"), Boolean(issues?.includes(4)));
    const linked = Boolean(issues?.includes(2));
    assert.equal(sheet.includes("Closes #2"), linked);
    assert.equal(sheet.includes("Later issue result"), linked);
    assert.ok(sheet.includes(linked ? "Duration 1099 ms" : "Duration 1000 ms"));
  }
});

test("the sheet shows the retained boundary and counts each dispatch once", () => {
  const retry = { ...result, id: "new-id", ts: 6 };
  const sheet = detailFor([], [handoff, result, retry]);
  assert.match(sheet, /history starts at <time datetime="1970-01-01T00:00:03.000Z"/);
  assert.match(sheet, /Duration 1000 ms/);
  assert.match(sheet, /USD 1\.25</);
  const updated = { ...retry, details: { duration_ms: 500 } };
  assert.match(detailFor([], [result, updated]), /Duration 500 ms/);
  assert.match(detailFor([], [result, { ...retry, dispatch_id: null }]), /Duration 2000 ms/);
  assert.match(detailFor([], []), /Duration unknown ms/);
});

test("the sheet gives labels the meaning that the server names", () => {
  const vocabulary = ["ai:t-hold", "ai:t-revised", "ai:t-active"];
  const held = detailFor([], [{ ...result, event: "terminal",
    details: { label: "ai:t-hold", reason: "Operator must choose" } }],
    { stage: "Needs decision", labels: ["ai:t-hold", "ai:t-goal", "ai:t-other"] }, { vocabulary });
  assert.match(held, /ai:t-hold · hold</);
  assert.match(held, /ai:t-goal</);
  assert.match(held, /ai:t-other · unknown</);
  assert.match(held, /<small>Operator must choose<\/small>/);

  const active = { stage: "Reviewing", labels: ["ai:t-active", "ai:t-revised"] };
  const reviewing = detailFor([], [], active, { vocabulary, in_flight: ["Reviewing"] });
  assert.match(reviewing, /Re-review/);
  assert.match(reviewing, /Extra label/);
  const alone = detailFor([], [], { ...active, labels: ["ai:t-active"] }, { vocabulary, in_flight: ["Reviewing"] });
  assert.doesNotMatch(alone, /Re-review|Extra label/);

  const queued = detailFor([], [], { kind: "issue", labels: ["ai:t-available"], actor: "octo" });
  assert.match(queued, /ai:t-available added by octo/);
  assert.match(queued, /Label actor octo/);
  const limit = { ...result, event: "terminal", details: { label: "ai:t-rounds", rounds: 3, max_iterations: 3 } };
  assert.match(detailFor([], [limit]), /Round 3 of 3/);
});

test("an invalid date leaves the schedule and task sheet readable", () => {
  const boxes = {};
  const render = runInNewContext(script + "\n(state => { data = state; toolbar(); })", {
    AbortSignal, matchMedia: () => ({}), fetch: () => new Promise(() => {}),
    document: { addEventListener() {}, getElementById: id => boxes[id] ??= {
      contains: () => false, querySelectorAll: () => []
    } }
  });
  render({
    now: 10, sources: { GitHub: { status: "ok", at: 5 } }, counts: { alarms: 0 },
    unavailable: [], alarms: [], loop: { reason: "record_missing" },
    schedule: { text: "Next tick due by", wake: 11 }, outcome: { text: "Last tick completed" },
    tick: { last_completed_tick_at: 1e13 }
  });
  assert.match(boxes.schedule.innerHTML, /Last tick completed<\/span> unknown/);
  assert.match(boxes.schedule.innerHTML, /1970-01-01T00:00:11.000Z/);
  const row = { name: "pr-7", condition: { text: "Running" }, observed_at: 5, start_time: -1e13, deadline: 1e13 };
  const sheet = detailFor([], [], {}, { engines: [row] });
  assert.match(sheet, /Started unknown · deadline unknown/);
  assert.match(sheet, /Deadline unknown/);
  assert.doesNotMatch(sheet, /min left/);
  const valid = { ...row, start_time: 0, deadline: 120 };
  assert.match(detailFor([], [], {}, { engines: [valid] }), /2 min left of 2/);
});

test("the alarm strip announces a failed read once and rearms after recovery", () => {
  const boxes = {};
  const render = runInNewContext(script + "\n(state => { data = state; toolbar(); })", {
    AbortSignal, matchMedia: () => ({}), fetch: () => new Promise(() => {}),
    document: { addEventListener() {}, getElementById: id => boxes[id] ??= {
      contains: () => false, querySelectorAll: () => []
    } }
  });
  const alarm = { source: "GitHub", text: "GitHub read failed" };
  for (const [status, announce] of [["loading", false], ["failed", true], ["failed", false],
                                   ["ok", false], ["failed", true]]) {
    const failed = status === "failed";
    render({
      sources: { GitHub: { status, error: failed ? "TimeoutExpired" : null } },
      counts: { alarms: status === "ok" ? 0 : null }, alarms: failed ? [alarm] : [],
      unavailable: status === "ok" ? [] : ["GitHub"], loop: { reason: "record_missing" },
      schedule: { text: "No tick evidence" }, outcome: { text: "Tick outcome unknown" }
    });
    assert.equal(boxes.newAlarms.innerHTML.includes('role="alert"'), announce);
    if (announce) assert.match(boxes.newAlarms.innerHTML, /GitHub read failed/);
    assert.equal(boxes.alarms.hidden, status === "ok");
    if (failed) {
      assert.match(boxes.alarms.innerHTML, /unknown alarms · 1 observed/);
      assert.match(boxes.alarms.innerHTML, /Cannot check · GitHub read failed/);
      assert.equal(boxes.sourceChange.textContent, "");
    }
  }
  render({
    sources: { GitHub: { status: "ok" } }, counts: { alarms: 1, tasks: 1, engines: 0 },
    alarms: [{ text: "Loop ended without cleanup" }], unavailable: [],
    loop: { state: "not_running", reason: "process_dead" },
    schedule: { text: "Loop ended without cleanup", waiting: 1 }, outcome: { text: "Last tick completed" }
  });
  assert.match(boxes.alarms.innerHTML, />1 alarm<\/h2>/);
  assert.match(boxes.summary.innerHTML, />1 task<\/a>/);
  assert.match(boxes.schedule.innerHTML, /1 item at a pickup label/);
});

test("the strip updates a continuous stall silently and announces each new incident", () => {
  const boxes = {}, announcements = [];
  const render = runInNewContext(script + "\n(state => { data = state; indexTasks(); toolbar(); })", {
    AbortSignal, matchMedia: () => ({}), fetch: () => new Promise(() => {}),
    document: { addEventListener() {}, getElementById: id => boxes[id] ??= {
      contains: () => false, querySelectorAll: () => [],
      set innerHTML(markup) {
        this.markup = markup;
        if (id === "newAlarms" && markup.includes('role="alert"')) announcements.push(markup);
      }
    } }
  });
  const state = {
    sources: { GitHub: { status: "ok" } }, unavailable: [], loop: { reason: "record_missing" },
    schedule: { text: "No tick evidence" }, outcome: { text: "Tick outcome unknown" },
    items: { "pr-7": { kind: "pr", number: 7, title: "PR" } }, labels,
    events: [], attention: {}, in_flight: [], your_turn: [], engines: []
  };
  const stall = { key: "pr-7", kind: "stalled", dispatch_id: "one", text: "Stalled 31 min" };
  const next = { ...stall, text: "Stalled 32 min" };
  const replacement = { ...next, dispatch_id: "two" };
  for (const [alarm, total] of [[stall, 1], [stall, 1], [next, 1], [null, 1], [next, 2],
                               [replacement, 3], [{ ...replacement, kind: "hung", text: "Overdue" }, 4]]) {
    render({ ...state, alarms: alarm ? [alarm] : [], counts: { alarms: alarm ? 1 : 0 } });
    assert.equal(announcements.length, total);
    if (alarm) assert.ok(boxes.alarms.markup.includes(alarm.text));
  }
  assert.match(announcements[0], /pr-7 Stalled 31 min/);
  assert.match(announcements[1], /pr-7 Stalled 32 min/);
});

test("the task list preserves an unknown total while showing the affected issue", () => {
  const boxes = {};
  const render = runInNewContext(script + `
    (state => { data = state; indexTasks(); station = "All tasks"; pipeline(); })
  `, {
    AbortSignal, matchMedia: () => ({}), fetch: () => new Promise(() => {}),
    document: { addEventListener() {}, querySelectorAll: () => [], getElementById: id => boxes[id] ??= {
      contains: () => false, querySelectorAll: () => []
    } }
  });
  const issue = { kind: "issue", number: 2, title: "Check login", stage: "Unknown", labels: ["ai:available"] };
  const state = {
    repo: "example/consumer", items: { "issue-2": issue }, events: [], engines: [], attention: {},
    in_flight: [], your_turn: [], labels, stations: { Queued: ["ai:available"] }, counts: { tasks: null },
    sources: { GitHub: { status: "ok" }, Events: { status: "ok" }, "Operator configuration": { status: "failed" } }
  };
  render(state);
  assert.match(boxes.tasks.innerHTML, /All tasks · — unknown/);
  assert.match(boxes.tasks.innerHTML, /aria-label="All tasks"/);
  assert.match(boxes.tasks.innerHTML, /Check login/);
  issue.stage = "Queued";
  state.counts.tasks = 1;
  state.sources["Operator configuration"].status = "ok";
  render(state);
  assert.match(boxes.tasks.innerHTML, /All tasks · 1/);
});

test("the crowd preview reports a single hidden alarm", () => {
  const rows = [1, 2, 3].map(n => ({ key: "pr-" + n, level: n < 3 ? "alarm" : "waiting", labels: [] }));
  const preview = runInNewContext(script + '\ndata = { labels }; tokens("Reviewing", rows, 2).value', {
    rows, labels, AbortSignal, matchMedia: () => ({}), fetch: () => new Promise(() => {}),
    document: { addEventListener() {}, getElementById: () => ({}) }
  });
  assert.match(preview, /1 alarm not shown/);
  assert.match(preview, /more · 1 alarm</);
});

// --- Helpers ---

function detailFor(issues, events, item = {}, overrides = {}) {
  // Keep the first fetch pending. Drive the shipped index and detail renderer
  // with an API fixture and capture the HTML where the browser would insert it.
  const sheet = { contains: () => false, querySelectorAll: () => [] };
  const state = {
    repo: "example/consumer", now: 10, events, engines: [], attention: {}, in_flight: [], your_turn: [],
    sources: { GitHub: { status: "ok" }, Events: { status: "ok" } },
    items: { "pr-7": { kind: "pr", number: 7, title: "PR", issues, handoffs: events.includes(handoff) ? [2] : [],
      ...item } },
    reader: { oldest_retained_at: events[0]?.ts, history_complete: true }, labels, ...overrides
  };
  runInNewContext(script + '\ndata = state; selected = "pr-7"; indexTasks(); detail();', {
    state, AbortSignal, matchMedia: () => ({}), fetch: () => new Promise(() => {}),
    document: { addEventListener() {}, getElementById: id => id === "detail" ? sheet : {} }
  });
  return sheet.innerHTML;
}
