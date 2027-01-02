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
    plan: {items:{}, rows:[], incomplete:false},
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
  assert.match(preview, /3 observed Reviewing tasks/);
  assert.match(preview, /more · 1 alarm</);
});

test("Goals keep unknown readiness separate and escape titles and external links", () => {
  const {draw, boxes, plan, first} = goalsFixture();
  first.status = "Readiness unknown";
  first.edges_complete = false;
  plan.rows[0].cells = {"Readiness unknown":[first.key]};
  draw("Goals");
  assert.match(boxes.drawing.innerHTML, /Unknown 1/);
  assert.match(boxes.drawing.innerHTML, /Blocked 0/);
  assert.doesNotMatch(boxes.drawing.innerHTML, /<img/);
  draw("Plan map");
  assert.match(boxes.drawing.innerHTML, /Edges unavailable/i);
  assert.match(boxes.drawing.innerHTML, /other\/api\/issues\/2/);
  draw("Goals", null);
  assert.match(boxes.drawing.innerHTML, /Unavailable/);
  assert.doesNotMatch(boxes.drawing.innerHTML, /Blocked 0/);
});

test("plan map follows the deepest blocker and leaves incomplete paths unplaced", () => {
  const {layout, first, plan} = goalsFixture();
  const second = {...first,key:"a/b#3", number:3, edges:[first]};
  const third = {...first,key:"a/b#4", number:4, edges:[first, second]};
  Object.assign(plan.items, {[second.key]:second, [third.key]:third});
  assert.equal(layout().get(third.key), 3);
  first.edges_complete = false;
  assert.equal(layout().get(third.key), null);
});

test("Goal filter updates stations and open tasks together and keeps failed selections", () => {
  const {draw, boxes, plan} = goalsFixture();
  draw("Pipeline");
  assert.match(boxes.map.innerHTML, /Queued: 1 task/);
  assert.match(boxes.tasks.innerHTML, /Build/);
  assert.doesNotMatch(boxes.tasks.innerHTML, /Standalone/);
  plan.incomplete = true;
  plan.items["a/b#2"].prs = null;
  draw("Pipeline");
  assert.match(boxes.mapStatus.textContent, /Unavailable/);
  assert.doesNotMatch(boxes.map.innerHTML, /Queued: 0 tasks/);
  assert.doesNotMatch(boxes.tasks.innerHTML, /Standalone/);
  draw("Pipeline", plan, "*");
  assert.match(boxes.tasks.innerHTML, /Standalone/);
  assert.match(boxes.tasks.innerHTML, /All tasks · — unknown/);
  assert.match(boxes.map.innerHTML, /Queued: — unknown tasks/);
  assert.match(boxes.map.innerHTML, /Reviewing: — unknown tasks/);
  plan.incomplete = false;
  plan.items["a/b#2"].prs = [];
  draw("Pipeline", plan, "*");
  assert.match(boxes.map.innerHTML, /Queued: 2 tasks/);
});

for (const failure of ["members", "Goal PRs", "child PRs"]) {
  test("a named Goal isolates incomplete " + failure, () => {
    const {draw, boxes, plan, first} = goalsFixture();
    const goal = {...plan.items["a/b#1"], key:"a/b#3", number:3};
    const ready = {...first, key:"other/api#4", repo:"other/api", number:4,
      stage:null, status:"Needs you: ready to start"};
    const held = {...ready, key:"other/api#5", number:5,
      stage:"Needs decision", status:"Needs you: needs decision"};
    Object.assign(plan.items, {[goal.key]:goal, [ready.key]:ready, [held.key]:held});
    plan.rows.push({key:goal.key, members:[ready.key, held.key]}, {key:"", members:null});
    plan.incomplete = true;
    if (failure === "members") plan.rows[0].members = null;
    else plan.items[failure === "Goal PRs" ? "a/b#1" : first.key].prs = null;
    for (const scope of ["a/b#1", "*", ""]) {
      draw("Pipeline", plan, scope);
      assert.match(boxes.tasks.innerHTML, /All tasks · — unknown/);
      assert.match(boxes.map.innerHTML, /Queued: — unknown tasks/);
      assert.match(boxes.planningStrip.innerHTML, /Unavailable/);
    }
    draw("Pipeline", plan, goal.key);
    assert.match(boxes.tasks.innerHTML, /All tasks · 1/);
    assert.match(boxes.tasks.innerHTML, /other\/api#5/);
    assert.match(boxes.map.innerHTML, /Needs decision: 1 task/);
    assert.match(boxes.planningStrip.innerHTML, /Ready to start 1/);
    assert.doesNotMatch(boxes.mapStatus.textContent, /Unavailable/);
    draw("Pipeline", plan, "*");
    assert.match(boxes.tasks.innerHTML, /All tasks · — unknown/);
  });
}

for (const part of ["children", "prs"]) {
  test("a named Goal retains observed " + part + " without counting an incomplete connection", () => {
    const {draw, boxes, plan, first} = goalsFixture();
    const held = {...first,key:"other/api#5",repo:"other/api",number:5,kind:part==="prs"?"pr":"issue",
      stage:"Needs decision", status:"Needs you: needs decision", prs:[]};
    plan.items[held.key] = held;
    plan.incomplete = true;
    if (part === "children") {
      plan.rows[0].members = null;
      plan.items["a/b#1"].partial_children = [held.key];
    } else {
      first.prs = null;
      first.partial_prs = [held.key];
    }
    for (const scope of ["*", "a/b#1"]) {
      draw("Pipeline", plan, scope, false, part === "children" ? "a/b#1" : first.key);
      assert.match(boxes.tasks.innerHTML, /other\/api#5/);
      assert.match(boxes.tasks.innerHTML, /All tasks · — unknown/);
      assert.match(boxes.detail.innerHTML, /other\/api#5/);
      assert.match(boxes.detail.innerHTML, /Unavailable/);
      assert.match(boxes.planningStrip.innerHTML, /Unavailable/);
    }
  });
}

test("a disputed shared PR makes each linked selection uncertain", () => {
  const {draw, boxes, plan, first} = goalsFixture();
  const pr = {...first,key:"other/api#5",repo:"other/api",number:5,kind:"pr",
    disputed:true,stage:"Unknown",status:"Unavailable"};
  plan.items[pr.key] = pr;
  first.prs = [pr.key];
  plan.incomplete = true;
  draw("Pipeline");
  assert.match(boxes.map.innerHTML, /Reviewing: — unknown tasks/);
  assert.match(boxes.tasks.innerHTML, /All tasks · — unknown/);
  assert.match(boxes.tasks.innerHTML, /other\/api#5/);
  first.prs = [];
  draw("Pipeline");
  assert.match(boxes.map.innerHTML, /Reviewing: 0 tasks/);
  assert.match(boxes.tasks.innerHTML, /All tasks · 1/);
});

test("All goals preserves known tasks when membership or closing PRs are unavailable", () => {
  const {draw, boxes, plan, first} = goalsFixture();
  const remote = {...first,key:"other/api#2",repo:"other/api",stage:"Reviewing",kind:"pr",
    status:"In pipeline: Reviewing"};
  plan.items[remote.key]=remote;
  plan.items["a/b#1"].prs=[remote.key];
  plan.incomplete=true;
  plan.rows[0].members=null;
  draw("Pipeline");
  assert.match(boxes.tasks.innerHTML,/other\/api#2/);
  assert.doesNotMatch(boxes.tasks.innerHTML,/data-task="issue-/);
  assert.match(boxes.tasks.innerHTML,/All tasks · — unknown/);
  draw("Pipeline",plan,"*");
  assert.match(boxes.tasks.innerHTML,/other\/api#2/);
  assert.match(boxes.tasks.innerHTML,/All tasks · — unknown/);
  assert.match(boxes.map.innerHTML,/Reviewing: — unknown tasks/);
  draw("Pipeline",null,"*");
  assert.match(boxes.tasks.innerHTML,/Standalone/);
  assert.match(boxes.tasks.innerHTML,/All tasks · — unknown/);
  plan.incomplete=false;
  plan.rows[0].members=[first.key];
  draw("Pipeline",plan,"*");
  assert.match(boxes.map.innerHTML,/Reviewing: 1 task/);
  assert.match(boxes.tasks.innerHTML,/All tasks · 3/);
});

test("Goals details identify unreadable edges and PRs without sending writes", () => {
  const {draw, boxes, first} = goalsFixture();
  first.edges_complete=false;
  first.verdict="unresolvable";
  first.prs=null;
  draw("Goals");
  assert.match(boxes.detail.innerHTML,/other\/api#2/);
  assert.match(boxes.detail.innerHTML,/PR.*cannot be read/);
  assert.match(boxes.detail.innerHTML,/Edges unavailable/);
  assert.equal(script.match(/fetch\(/g).length,1);
  assert.match(script,/fetch\("\/api\/state",\{cache:"no-store",signal:AbortSignal.timeout\(10000\)\}\)/);
  assert.doesNotMatch(script,/XMLHttpRequest|sendBeacon|WebSocket|\.submit\(/);
});

test("show backlog reveals standalone issues on the board", () => {
  const {draw, boxes, plan, first} = goalsFixture();
  first.status="Backlog";
  plan.rows=[{key:"",section:"No goal",members:[first.key],cells:{}}];
  draw("Goals");
  assert.doesNotMatch(boxes.drawing.innerHTML,/Build/);
  draw("Goals",plan,"*",true);
  assert.match(boxes.drawing.innerHTML,/Build/);
});

for (const companion of ["No plan", "Blocked", "In pipeline: queued", "Needs you: check labels"]) {
  test("backlog with an unavailable child and " + companion, () => {
    const {draw, boxes, plan, first} = goalsFixture();
    const row=plan.rows[0];
    plan.items[row.key].labels=["backlog"];
    first.status="Unavailable";
    row.cells={Unavailable:[first.key]};
    const sibling={...first,key:"a/b#3",number:3,status:companion};
    plan.items[sibling.key]=sibling;
    row.members.push(sibling.key);
    if(companion!=="No plan")row.cells[companion.split(":")[0]]=[sibling.key];
    for(const view of ["Goals","Plan map"]){
      draw(view,plan,"*");
      assert.match(boxes.drawing.innerHTML,/Unavailable/);
      assert.match(boxes.backlog.textContent,companion==="No plan"?/unknown/:/0 goals/);
      if(view==="Goals")assert.match(boxes.drawing.innerHTML,/Needs you — unknown/);
    }
  });
}

test("backlog visibility follows the latest child classification", () => {
  const {draw, boxes, plan, first} = goalsFixture();
  const row=plan.rows[0];
  plan.items[row.key].labels=["backlog"];
  for(const status of ["Unavailable","Needs you: check labels","In pipeline: queued","No plan"]){
    first.status=status;
    row.cells=status==="No plan"?{}:{[status.split(":")[0]]:[first.key]};
    draw("Goals");
    if(status==="No plan"){
      assert.match(boxes.backlog.textContent,/1 goal/);
      assert.match(boxes.drawing.innerHTML,/No visible Goals/);
      draw("Goals",plan,"*",true);
    }else{
      assert.match(boxes.backlog.textContent,status==="Unavailable"?/unknown/:/0 goals/);
      assert.match(boxes.drawing.innerHTML,status==="Unavailable"?/Needs you — unknown/:
        status.startsWith("Needs you")?/Needs you 1/:/In pipeline 1/);
    }
    assert.match(boxes.drawing.innerHTML,/heading-a\/b#1/);
  }
});

test("an incomplete Goal replaces its cells with a single warning", () => {
  const {draw, boxes, plan} = goalsFixture();
  plan.incomplete=true;
  Object.assign(plan.rows[0],{members:null,total:null,done:null,cells:{}});
  draw("Goals");
  assert.doesNotMatch(boxes.drawing.innerHTML,/class="cell"/);
  assert.match(boxes.drawing.innerHTML,/Unavailable/);
});

test("Goal detail lists a shared child PR once, apart from direct links", () => {
  const {draw, boxes, plan, first} = goalsFixture();
  const pr={...first,key:"a/b#4",kind:"pr",number:4,status:"Needs you: Ready for you"};
  plan.items[pr.key]=pr;
  first.prs=[pr.key];
  const second={...first,key:"a/b#3",number:3};
  plan.items[second.key]=second;
  plan.rows[0].members.push(second.key);
  draw("Goals",plan,"*",false,"a/b#1");
  assert.equal(boxes.detail.innerHTML.match(/data-plan="a\/b#4"/g)?.length, 1);
  plan.items["a/b#1"].prs=[pr.key];
  draw("Goals",plan,"*",false,"a/b#1");
  assert.equal(boxes.detail.innerHTML.match(/data-plan="a\/b#4"/g)?.length, 1);
});

test("a PR closing the Goal and its children has one board token", () => {
  const {draw, boxes, plan, first} = goalsFixture();
  const pr={...first,key:"a/b#4",kind:"pr",number:4,status:"Needs you: Ready for you"};
  plan.items[pr.key]=pr;
  plan.items["a/b#1"].prs=[pr.key];
  first.prs=[pr.key];
  plan.rows[0].cells={"Needs you":[pr.key]};
  draw("Goals");
  assert.equal(boxes.drawing.innerHTML.match(/data-plan="a\/b#4"/g).length, 1);
  draw("Plan map");
  assert.match(boxes.drawing.innerHTML, /data-plan="a\/b#4"/);
});

test("external unknown stage affects only its scope and dependent totals", () => {
  const {draw, boxes, plan, first} = goalsFixture();
  const remote = {...first,key:"other/api#2",repo:"other/api",stage:"Unknown",status:"Unavailable"};
  plan.items[remote.key]=remote;
  plan.rows[0].members=[remote.key];
  draw("Pipeline");
  assert.match(boxes.map.innerHTML, /Queued: — unknown tasks/);
  assert.match(boxes.map.innerHTML, /Reviewing: 0 tasks/);
  assert.match(boxes.tasks.innerHTML, /All tasks · — unknown/);
  assert.doesNotMatch(boxes.tasks.innerHTML, /No labeled open items/);
  draw("Pipeline", plan, "*");
  assert.match(boxes.map.innerHTML, /Queued: — unknown tasks/);
  plan.rows[0].members=[first.key];
  draw("Pipeline");
  assert.match(boxes.map.innerHTML, /Queued: 1 task/);
  remote.stage="Queued";
  remote.status="In pipeline: queued";
  plan.rows[0].members=[remote.key];
  draw("Pipeline");
  assert.match(boxes.map.innerHTML, /Queued: 1 task/);
  assert.match(boxes.tasks.innerHTML, /other\/api#2/);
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

function goalsFixture() {
  const boxes = {};
  const goal = {key:"a/b#1",repo:"a/b",number:1,kind:"issue",title:"<img>",goal:true,
    status:"None",labels:[],prs:[],edges:[],edges_complete:true,children:["a/b#2"]};
  const first = {...goal,key:"a/b#2",number:2,goal:false,title:"Build",stage:"Queued",
    edges:[{key:"other/api#2",repo:"other/api",number:2,state:"OPEN",title:"Release"}],
    status:"In pipeline: queued"};
  const plan = {items:{[goal.key]:goal,[first.key]:first}, rows:[
    {key:goal.key, members:[first.key], cells:{"In pipeline":[first.key]}, total:1, done:0, section:"Active"}
  ]};
  const state = {
    repo:"a/b", items:{"issue-2":{number:2,kind:"issue",title:"Build",stage:"Queued",labels:[]},
      "issue-9":{number:9,kind:"issue",title:"Standalone",stage:"Queued",labels:[]}},
    events:[], engines:[], attention:{}, in_flight:[], your_turn:[], labels,
    stations:{Queued:[],Reviewing:[],"Needs decision":[]},
    counts:{tasks:2,queued:2}, sources:{GitHub:{status:"ok"}, Events:{status:"ok"}}
  };
  const {draw,layout} = runInNewContext(script + `
    ({draw(view, snapshot=plan, scope=goal.key, show=false, selection="a/b#2") { backlog=show;
       data={...state, plan:snapshot}; indexTasks(); station="All tasks";
       workView=view; goalFilter=scope; workRegion(); planSelection=selection; planDetail();
     }, layout:()=>depths(plan.items)})`, {
    state, plan, goal, AbortSignal, matchMedia:()=>({}), fetch:()=>new Promise(()=>{}),
    document:{addEventListener(){}, querySelectorAll:()=>[], getElementById:id=>boxes[id]??={
      contains:()=>false, querySelectorAll:()=>[]
    }}
  });
  return {draw,layout,boxes,plan,first};
}
