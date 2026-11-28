// HFP card logic (#1342 T02): `node --test`, no dependencies.
"use strict";
const test = require("node:test");
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");

const SRC = path.join(
  __dirname, "..", "..", "..", "openbb_agents", "hermes_integration", "web", "extension", "hfp.js",
);
const H = require(SRC);
const PLAN = "plan_" + "a".repeat(32);
const RUN = "b".repeat(32);

function fakeFetch(responses) {
  const calls = [];
  const fn = (url, init) => {
    calls.push({ url, init });
    const next = responses.length > 1 ? responses.shift() : responses[0];
    if (next instanceof Error) { return Promise.reject(next); }
    return Promise.resolve({
      status: next.status,
      json: () => (next.raw ? Promise.reject(new Error("not json")) : Promise.resolve(next.body)),
    });
  };
  fn.calls = calls;
  return fn;
}

test("proxy 403/502/503 map to consent_required, sidecar_unreachable, token_unprovisioned", async () => {
  for (const [status, code] of [[403, "consent_required"], [502, "sidecar_unreachable"], [503, "token_unprovisioned"]]) {
    const client = H.createClient(fakeFetch([{ status, raw: true }]));
    assert.deepEqual(await client.getPlan(PLAN), { ok: false, code, status });
  }
  const down = H.createClient(fakeFetch([new Error("ECONNREFUSED 127.0.0.1")]));
  assert.equal((await down.getRun(RUN)).code, "sidecar_unreachable");
});

test("known sidecar codes pass through; raw server text never does", async () => {
  const known = H.createClient(fakeFetch([{ status: 503, body: { error: "plan_store_unavailable" } }]));
  assert.equal((await known.getPlan(PLAN)).code, "plan_store_unavailable");
  const raw = H.createClient(fakeFetch([{ status: 500, body: { error: "Traceback: secret path C:/x", detail: "boom" } }]));
  const res = await raw.getPlan(PLAN);
  assert.equal(res.code, "request_failed");
  assert.ok(!JSON.stringify(res).includes("Traceback"));
});

test("double click sends one approval request", async () => {
  const fetch = fakeFetch([{ status: 200, body: { result: "approved", card: { state: "approved" } } }]);
  const client = H.createClient(fetch);
  const card = { plan_id: PLAN, plan_sha256: "c".repeat(64), approval_nonce: "d".repeat(64) };
  const [a, b] = await Promise.all([client.approve(card), client.approve(card)]);
  assert.equal(fetch.calls.length, 1);
  assert.equal(a, b);
  assert.equal(fetch.calls[0].url, H.PROXY_PREFIX + "/plans/" + PLAN + "/approve");
  assert.equal(fetch.calls[0].init.method, "POST");
  assert.equal(fetch.calls[0].init.headers["Content-Type"], "application/json");
  assert.deepEqual(JSON.parse(fetch.calls[0].init.body), {
    plan_sha256: card.plan_sha256, approval_nonce: card.approval_nonce,
  });
});

test("ids are validated before any request", async () => {
  const fetch = fakeFetch([{ status: 200, body: {} }]);
  const client = H.createClient(fetch);
  assert.equal((await client.getPlan("../v1/session")).code, "plan_not_found");
  assert.equal((await client.getRun("x")).code, "run_unavailable");
  assert.equal((await client.approve({ plan_id: PLAN })).code, "bad_nonce");
  assert.equal(fetch.calls.length, 0);
  assert.throws(() => H.proxyPath("//evil"), /invalid_path/);
});

test("run polling stops at a terminal outcome and never posts", async () => {
  const fetch = fakeFetch([
    { status: 200, body: { outcome: "running" } },
    { status: 200, body: { outcome: "partial" } },
  ]);
  const seen = [];
  let stop;
  await new Promise((resolve) => {
    stop = H.pollRun(H.createClient(fetch), RUN, (res) => {
      seen.push(res.data.outcome);
      if (res.data.outcome === "partial") { setTimeout(resolve, 20); }
    }, { setTimeout: (f) => setTimeout(f, 1) });
  });
  stop();
  assert.deepEqual(seen, ["running", "partial"]);
  assert.equal(fetch.calls.length, 2);
  assert.ok(fetch.calls.every((c) => c.init.method === "GET"));
});

test("markers find plan and run ids only in their exact grammar", () => {
  const text = `see [[hfp:plan:${PLAN}]] and [[hfp:run:${RUN}]] not [[hfp:run:plan_${RUN}]]`;
  assert.deepEqual(H.findMarkers(text), [{ kind: "plan", id: PLAN }, { kind: "run", id: RUN }]);
});

test("extension never starts a chat turn or clicks send", () => {
  const src = fs.readFileSync(SRC, "utf8");
  for (const banned of ["/api/chat", "chat/start", ".click()", "submit()", "innerHTML", "eval("]) {
    assert.ok(!src.includes(banned), banned);
  }
});

test("starter pre-fills the composer and does not send", () => {
  const listeners = {};
  const made = [];
  const doc = {
    defaultView: { Event: function (type) { this.type = type; } },
    createElement: (tag) => {
      const node = {
        tag, children: [], attrs: {}, textContent: "",
        appendChild(c) { this.children.push(c); },
        setAttribute(k, v) { this.attrs[k] = v; },
        addEventListener(t, f) { listeners[t] = f; },
      };
      made.push(node);
      return node;
    },
  };
  const target = doc.createElement("div");
  const events = [];
  const composer = { value: "", dispatchEvent: (e) => events.push(e.type), focus() {} };
  H.renderWorkflows(doc, target, { workflows: [{ workflow_id: "synthetic.basket_xray", prompt: "Preview it" }] }, composer);
  listeners.click();
  assert.equal(composer.value, "Preview it");
  assert.deepEqual(events, ["input"]);
});

async function flush() {
  for (let i = 0; i < 5; i += 1) { await new Promise((r) => setImmediate(r)); }
}

function fakeDoc() {
  return {
    createElement: (tag) => ({
      tag, children: [], attrs: {}, textContent: "",
      appendChild(c) { this.children.push(c); },
      setAttribute(k, v) { this.attrs[k] = v; },
      addEventListener() {},
    }),
  };
}

function fakeStorage(initial) {
  const data = { ...initial };
  return {
    data,
    get: (k, d) => (Object.prototype.hasOwnProperty.call(data, k) ? data[k] : d),
    set: (k, v) => { data[k] = v; return true; },
    remove: (k) => { delete data[k]; return true; },
  };
}

test("poll backoff 2 s -> 10 s, resets on change and after reconnect, stops at terminal", async (t) => {
  t.mock.timers.enable({ apis: ["setTimeout"] });
  const running = { status: 200, body: { outcome: "running" } };
  const fetch = fakeFetch([
    running, running, running, running, running,
    new Error("ECONNREFUSED 127.0.0.1"), new Error("ECONNREFUSED 127.0.0.1"),
    running,
    { status: 200, body: { outcome: "succeeded" } },
  ]);
  const seen = [];
  H.pollRun(H.createClient(fetch), RUN, (res) => seen.push(res.ok ? res.data.outcome : res.code));
  await flush();
  assert.equal(fetch.calls.length, 1);
  // unchanged: 2, 4, 8, 10, 10 s; unreachable resets to 2, then 4; reconnect resets to 2.
  for (const ms of [2000, 4000, 8000, 10000, 10000, 2000, 4000, 2000]) {
    const before = fetch.calls.length;
    t.mock.timers.tick(ms - 1);
    await flush();
    assert.equal(fetch.calls.length, before, `no request before ${ms} ms`);
    t.mock.timers.tick(1);
    await flush();
    assert.equal(fetch.calls.length, before + 1, `request after ${ms} ms`);
  }
  assert.deepEqual(seen.slice(-4), ["sidecar_unreachable", "sidecar_unreachable", "running", "succeeded"]);
  t.mock.timers.tick(60000);
  await flush();
  assert.equal(fetch.calls.length, 9, "polling stopped at the terminal outcome");
  assert.ok(fetch.calls.every((c) => c.init.method === "GET"));
});

test("run_unavailable stops polling", async (t) => {
  t.mock.timers.enable({ apis: ["setTimeout"] });
  const fetch = fakeFetch([{ status: 404, body: { error: "run_unavailable" } }]);
  H.pollRun(H.createClient(fetch), RUN, () => {});
  await flush();
  t.mock.timers.tick(60000);
  await flush();
  assert.equal(fetch.calls.length, 1);
});

test("test_resume_polls_existing_run_never_posts", async (t) => {
  t.mock.timers.enable({ apis: ["setTimeout"] });
  const storage = fakeStorage({ last_run_id: RUN });
  const fetch = fakeFetch([
    { status: 200, body: { run_id: RUN, outcome: "waiting_job", state: "unavailable", code: "worker_unavailable" } },
    { status: 200, body: { run_id: RUN, outcome: "succeeded", state: "available" } },
  ]);
  const doc = fakeDoc();
  const target = doc.createElement("div");
  const stop = H.resumeRun(doc, target, H.createClient(fetch), { storage });
  assert.equal(typeof stop, "function");
  await flush();
  assert.equal(target.children[0].attrs["data-hfp-code"], "worker_unavailable");
  t.mock.timers.tick(2000);
  await flush();
  const card = target.children[target.children.length - 1];
  assert.equal(card.attrs["data-hfp-run"], RUN);
  assert.equal(card.attrs["data-hfp-outcome"], "succeeded");
  assert.deepEqual(fetch.calls.map((c) => [c.init.method, c.url]), [
    ["GET", H.PROXY_PREFIX + "/runs/" + RUN], ["GET", H.PROXY_PREFIX + "/runs/" + RUN],
  ]);
  assert.equal(storage.data.last_run_id, undefined, "a terminal run is forgotten");
  const none = fakeFetch([{ status: 200, body: {} }]);
  assert.equal(H.resumeRun(doc, target, H.createClient(none), { storage }), null);
  assert.equal(H.resumeRun(doc, target, H.createClient(none), { storage: fakeStorage({ last_run_id: "../x" }) }), null);
  assert.equal(none.calls.length, 0);
});

test("a mounted run is remembered for resume until it is terminal", async (t) => {
  t.mock.timers.enable({ apis: ["setTimeout"] });
  const storage = fakeStorage({});
  const fetch = fakeFetch([{ status: 200, body: { run_id: RUN, outcome: "running" } }]);
  const doc = fakeDoc();
  const stop = H.mountRun(doc, doc.createElement("div"), H.createClient(fetch), RUN, { storage });
  await flush();
  stop();
  assert.equal(H.lastRun(storage), RUN);
});

// ---- fix round (#1342): approval recovery, dedupe, plan -> run card -------------

// A DOM stand-in whose `textContent = ""` clears children, with clickable nodes.
function richDoc() {
  function node(tag) {
    let text = "";
    const n = {
      tag, children: [], attrs: {}, listeners: {}, disabled: false, className: "",
      appendChild(c) { this.children.push(c); },
      setAttribute(k, v) { this.attrs[k] = v; },
      addEventListener(t, f) { this.listeners[t] = f; },
    };
    Object.defineProperty(n, "textContent", {
      get: () => text,
      set: (v) => { text = v; if (v === "") { n.children = []; } },
    });
    return n;
  }
  return { createElement: node };
}

function findAll(root, pred, out = []) {
  if (pred(root)) { out.push(root); }
  (root.children || []).forEach((c) => findAll(c, pred, out));
  return out;
}

const byClass = (cls) => (n) => (n.className || "").split(" ").includes(cls);
const SHA = "c".repeat(64);

function pendingCard(nonce) {
  return {
    status: 200,
    body: {
      plan_id: PLAN, state: "pending", plan_sha256: SHA, workflow_id: "synthetic.basket_xray",
      version: "1", can_approve: true, approval_nonce: nonce, run_id: null, stages: [],
    },
  };
}

function planCard(state, runId) {
  return {
    status: 200,
    body: {
      plan_id: PLAN, state, plan_sha256: SHA, workflow_id: "synthetic.basket_xray",
      version: "1", can_approve: false, approval_nonce: null, run_id: runId, stages: [],
    },
  };
}

// Route fake: answers by method + path, so call order between routes does not matter.
function routeFetch(routes) {
  const calls = [];
  const fn = (url, init) => {
    calls.push({ url, init });
    const key = init.method + " " + url.slice(H.PROXY_PREFIX.length);
    const queue = routes[key];
    if (!queue) { throw new Error("unexpected " + key); }
    const next = queue.length > 1 ? queue.shift() : queue[0];
    return Promise.resolve({ status: next.status, json: () => Promise.resolve(next.body) });
  };
  fn.calls = calls;
  fn.count = (method, p) => calls.filter((c) => c.init.method === method && c.url === H.PROXY_PREFIX + p).length;
  return fn;
}

test("a settled approval is forgotten: after bad_nonce the next Approve sends again", async () => {
  const fetch = fakeFetch([
    { status: 403, body: { error: "bad_nonce" } },
    { status: 200, body: { result: "approved", card: { state: "approved" } } },
  ]);
  const client = H.createClient(fetch);
  const card = { plan_id: PLAN, plan_sha256: SHA, approval_nonce: "d".repeat(64) };
  assert.equal((await client.approve(card)).code, "bad_nonce");
  const second = await client.approve({ ...card, approval_nonce: "e".repeat(64) });
  assert.equal(fetch.calls.length, 2);
  assert.equal(second.ok, true);
  assert.equal(JSON.parse(fetch.calls[1].init.body).approval_nonce, "e".repeat(64));
});

test("plan card: bad_nonce re-reads the plan and Approve works with the fresh nonce", async (t) => {
  t.mock.timers.enable({ apis: ["setTimeout"] });
  const fetch = routeFetch({
    ["GET /plans/" + PLAN]: [pendingCard("n".repeat(64)), pendingCard("f".repeat(64)), planCard("approved", null)],
    ["POST /plans/" + PLAN + "/approve"]: [
      { status: 403, body: { error: "bad_nonce" } },
      { status: 200, body: { result: "approved", card: { state: "approved" } } },
    ],
  });
  const doc = richDoc();
  const target = doc.createElement("div");
  await H.mountPlan(doc, target, H.createClient(fetch), PLAN, { mounted: {} });
  findAll(target, byClass("hfp-approve"))[0].listeners.click();
  await flush();
  // Re-read: a new card with an enabled button and the bad_nonce notice.
  assert.equal(fetch.count("GET", "/plans/" + PLAN), 2);
  const button = findAll(target, byClass("hfp-approve"));
  assert.equal(button.length, 1);
  assert.equal(button[0].disabled, false);
  assert.equal(findAll(target, byClass("hfp-status"))[0].attrs["data-hfp-code"], "bad_nonce");
  button[0].listeners.click();
  await flush();
  const posts = fetch.calls.filter((c) => c.init.method === "POST");
  assert.equal(posts.length, 2);
  assert.equal(JSON.parse(posts[1].init.body).approval_nonce, "f".repeat(64));
  assert.equal(findAll(target, byClass("hfp-status"))[0].attrs["data-hfp-code"], "approved");
});

test("one plan card per plan id: a repeat marker renders a pointer and sends nothing", async () => {
  const fetch = routeFetch({ ["GET /plans/" + PLAN]: [pendingCard("n".repeat(64))] });
  const doc = richDoc();
  const opts = { mounted: {} };
  const first = doc.createElement("div");
  const second = doc.createElement("div");
  await H.mountPlan(doc, first, H.createClient(fetch), PLAN, opts);
  await H.mountPlan(doc, second, H.createClient(fetch), PLAN, opts);
  assert.equal(fetch.calls.length, 1, "a second GET would mint a new nonce");
  assert.equal(findAll(second, byClass("hfp-pointer"))[0].attrs["data-hfp-ref"], PLAN);
  assert.equal(findAll(second, byClass("hfp-plan")).length, 0);
});

test("approved plan card polls the plan until the run starts, then mounts the run card", async (t) => {
  t.mock.timers.enable({ apis: ["setTimeout"] });
  const storage = fakeStorage({});
  const fetch = routeFetch({
    ["GET /plans/" + PLAN]: [pendingCard("n".repeat(64)), planCard("approved", null), planCard("started", RUN)],
    ["POST /plans/" + PLAN + "/approve"]: [{ status: 200, body: { result: "approved", card: { state: "approved" } } }],
    ["GET /runs/" + RUN]: [{ status: 200, body: { run_id: RUN, plan_id: PLAN, outcome: "running" } }],
  });
  const doc = richDoc();
  const target = doc.createElement("div");
  await H.mountPlan(doc, target, H.createClient(fetch), PLAN, { mounted: {}, storage });
  findAll(target, byClass("hfp-approve"))[0].listeners.click();
  await flush();
  assert.equal(fetch.count("GET", "/plans/" + PLAN), 2, "first watch read right after approval");
  assert.equal(fetch.count("GET", "/runs/" + RUN), 0);
  t.mock.timers.tick(2000);
  await flush();
  assert.equal(fetch.count("GET", "/plans/" + PLAN), 3);
  const run = findAll(target, (n) => n.attrs["data-hfp-run"] === RUN);
  assert.equal(run.length, 1, "run card mounted inside the plan card");
  assert.equal(H.lastRun(storage), RUN);
  // The plan poll stopped once the run was named; only the run card polls now.
  t.mock.timers.tick(60000);
  await flush();
  assert.equal(fetch.count("GET", "/plans/" + PLAN), 3);
});

test("plan polling stops when the plan expires; a pending plan card never polls", async (t) => {
  t.mock.timers.enable({ apis: ["setTimeout"] });
  const fetch = routeFetch({ ["GET /plans/" + PLAN]: [planCard("approved", null), planCard("approved", null), planCard("expired", null)] });
  const doc = richDoc();
  await H.mountPlan(doc, doc.createElement("div"), H.createClient(fetch), PLAN, { mounted: {} });
  await flush();
  t.mock.timers.tick(2000);
  await flush();
  t.mock.timers.tick(60000);
  await flush();
  assert.equal(fetch.count("GET", "/plans/" + PLAN), 3);
  const again = routeFetch({ ["GET /plans/" + PLAN]: [pendingCard("n".repeat(64))] });
  await H.mountPlan(doc, doc.createElement("div"), H.createClient(again), PLAN, {});
  t.mock.timers.tick(60000);
  await flush();
  assert.equal(again.calls.length, 1, "a pending plan card does not poll");
});

test("after reload a resumed run is not polled again by its plan card", async (t) => {
  t.mock.timers.enable({ apis: ["setTimeout"] });
  const storage = fakeStorage({ last_run_id: RUN });
  const fetch = routeFetch({
    ["GET /plans/" + PLAN]: [planCard("started", RUN)],
    ["GET /runs/" + RUN]: [{ status: 200, body: { run_id: RUN, plan_id: PLAN, outcome: "running" } }],
  });
  const doc = richDoc();
  const opts = { mounted: {}, storage };
  const client = H.createClient(fetch);
  H.resumeRun(doc, doc.createElement("div"), client, opts);
  const target = doc.createElement("div");
  await H.mountPlan(doc, target, client, PLAN, opts);
  await flush();
  assert.equal(fetch.count("GET", "/runs/" + RUN), 1, "one poller per run");
  assert.equal(findAll(target, byClass("hfp-pointer"))[0].attrs["data-hfp-ref"], RUN);
  t.mock.timers.tick(2000);
  await flush();
  assert.equal(fetch.count("GET", "/runs/" + RUN), 2);
});

// ---- #1343: private metric hydration stays inside the card ------------------------

const SENTINEL = "$4,242,424.42";
const ART = "d".repeat(32);
const HANDLE = "mt1." + RUN + "." + ART + ".total_value.1999999999." + "e".repeat(64);
const REF = "[[metric:run_0123456789abcdef:art_0123456789abcdef:total_value]]";

function metricRunCard() {
  return {
    status: 200,
    body: {
      run_id: RUN, outcome: "succeeded", jobs: [], artifacts: [],
      metrics: [{ artifact_id: ART, field: "total_value", ref: REF, handle: HANDLE }],
    },
  };
}

function textOf(node) {
  return [node.textContent, ...(node.children || []).map(textOf)].join(" ");
}

// Records every touch of storage, events, the composer and the console.
function tripwires(t) {
  const touched = [];
  const spy = (name) => new Proxy({}, { get: (_o, k) => { touched.push(name + "." + String(k)); return () => {}; } });
  for (const name of ["localStorage", "sessionStorage", "hermesExt"]) {
    const had = Object.prototype.hasOwnProperty.call(globalThis, name);
    const old = globalThis[name];
    Object.defineProperty(globalThis, name, { value: spy(name), configurable: true, writable: true });
    t.after(() => {
      if (had) { globalThis[name] = old; } else { delete globalThis[name]; }
    });
  }
  for (const level of ["log", "info", "warn", "error", "debug"]) {
    t.mock.method(console, level, () => touched.push("console." + level));
  }
  return touched;
}

test("hydrated value lands only in [data-hfp-private] via textContent; no storage/composer/events", async (t) => {
  const touched = tripwires(t);
  const fetch = routeFetch({
    ["GET /runs/" + RUN]: [metricRunCard()],
    "POST /metrics/hydrate": [{
      status: 200,
      body: { results: [{ status: "ok", run_id: RUN, artifact_id: ART, field: "total_value", value: SENTINEL }] },
    }],
  });
  const doc = richDoc();
  doc.querySelector = (s) => { touched.push("querySelector:" + s); return null; };
  const target = doc.createElement("div");
  const storage = fakeStorage({});
  const stop = H.mountRun(doc, target, H.createClient(fetch), RUN, { storage, setTimeout: () => 0 });
  await flush();
  if (stop) { stop(); }
  const cells = findAll(target, (n) => n.attrs && Object.prototype.hasOwnProperty.call(n.attrs, "data-hfp-private"));
  assert.equal(cells.length, 1);
  assert.equal(cells[0].textContent, SENTINEL);
  assert.equal(cells[0].attrs["data-hfp-ref"], REF);
  const others = findAll(target, (n) => !cells.includes(n) && n.textContent === SENTINEL);
  assert.deepEqual(others, []);
  assert.ok(!JSON.stringify(storage.data).includes(SENTINEL));
  assert.deepEqual(touched, []);
  const post = fetch.calls.find((c) => c.init.method === "POST");
  assert.deepEqual(JSON.parse(post.init.body), { handles: [HANDLE] });
  assert.equal(post.url, H.PROXY_PREFIX + "/metrics/hydrate");
});

test("denied hydration shows a closed code; raw server text never renders", async () => {
  for (const [result, shown] of [
    [{ status: "denied", code: "token_expired" }, "token_expired"],
    [{ status: "denied", code: "<b>raw</b>" }, "request_failed"],
    [{ status: "ok", field: "beta", value: SENTINEL }, "request_failed"],
  ]) {
    const fetch = routeFetch({
      ["GET /runs/" + RUN]: [metricRunCard()],
      "POST /metrics/hydrate": [{ status: 200, body: { results: [result] } }],
    });
    const doc = richDoc();
    const target = doc.createElement("div");
    const stop = H.mountRun(doc, target, H.createClient(fetch), RUN, { setTimeout: () => 0 });
    await flush();
    if (stop) { stop(); }
    const [cell] = findAll(target, (n) => n.attrs && "data-hfp-private" in n.attrs);
    assert.equal(cell.textContent, shown);
    assert.ok(!textOf(target).includes(SENTINEL));
  }
});

test("malformed handles are never sent", async () => {
  const fetch = fakeFetch([{ status: 200, body: {} }]);
  const client = H.createClient(fetch);
  assert.deepEqual(await client.hydrate(["../etc/passwd", "mt1.x"]), { ok: false, code: "token_malformed" });
  assert.deepEqual(await client.hydrate(new Array(33).fill(HANDLE)), { ok: false, code: "token_malformed" });
  assert.equal(fetch.calls.length, 0);
});

test("hydration code never touches storage, console, events or the composer (source)", () => {
  const src = fs.readFileSync(SRC, "utf8");
  const start = src.indexOf("function metricCode");
  const end = src.indexOf("function renderRun");
  assert.ok(start > 0 && end > start);
  const body = src.slice(start, end);
  for (const banned of ["storage", "console", "hermesExt", "events", "composer", "innerHTML", "dispatchEvent", "postMessage"]) {
    assert.ok(!body.replace(/\/\/.*$/gm, "").includes(banned), banned);
  }
});

test("a card entry with a malformed handle gets no private cell and no request", async () => {
  const card = metricRunCard();
  card.body.metrics[0].handle = "../metrics/" + ART;
  const fetch = routeFetch({ ["GET /runs/" + RUN]: [card] });
  const doc = richDoc();
  const target = doc.createElement("div");
  const stop = H.mountRun(doc, target, H.createClient(fetch), RUN, { setTimeout: () => 0 });
  await flush();
  if (stop) { stop(); }
  assert.deepEqual(findAll(target, (n) => n.attrs && "data-hfp-private" in n.attrs), []);
  assert.equal(fetch.count("POST", "/metrics/hydrate"), 0);
});

test("re-rendering a card with an unchanged handle set keeps the value and never re-hydrates", async () => {
  const fetch = routeFetch({
    "POST /metrics/hydrate": [{
      status: 200,
      body: { results: [{ status: "ok", run_id: RUN, artifact_id: ART, field: "total_value", value: SENTINEL }] },
    }],
  });
  const client = H.createClient(fetch);
  const doc = richDoc();
  const target = doc.createElement("div");
  const card = metricRunCard().body;
  const cellOf = () => findAll(target, (n) => n.attrs && "data-hfp-private" in n.attrs)[0];
  await H.renderRun(doc, target, card, client);
  assert.equal(cellOf().textContent, SENTINEL);
  // Three more poll ticks while the run is not terminal, one before the first settles.
  await H.renderRun(doc, target, { ...card, outcome: "running" }, client);
  assert.equal(cellOf().textContent, SENTINEL, "value is kept, not reset to '-'");
  await H.renderRun(doc, target, { ...card, outcome: "running" }, client);
  await flush();
  assert.equal(cellOf().textContent, SENTINEL);
  assert.equal(fetch.count("POST", "/metrics/hydrate"), 1);
  // A changed handle set hydrates again.
  const other = "mt1." + RUN + "." + ART + ".total_value.1999999999." + "f".repeat(64);
  await H.renderRun(doc, target, { ...card, metrics: [{ ...card.metrics[0], handle: other }] }, client);
  assert.equal(fetch.count("POST", "/metrics/hydrate"), 2);
});

test("a re-render while hydration is in flight shows the value once it settles", async () => {
  let release;
  const gate = new Promise((r) => { release = r; });
  const fetch = (url, init) => {
    fetch.calls.push({ url, init });
    return gate.then(() => ({
      status: 200,
      json: () => Promise.resolve({ results: [{ status: "ok", run_id: RUN, artifact_id: ART, field: "total_value", value: SENTINEL }] }),
    }));
  };
  fetch.calls = [];
  const client = H.createClient(fetch);
  const doc = richDoc();
  const target = doc.createElement("div");
  const card = metricRunCard().body;
  const first = H.renderRun(doc, target, card, client);
  const second = H.renderRun(doc, target, card, client);
  release();
  await Promise.all([first, second]);
  await flush();
  const [cell] = findAll(target, (n) => n.attrs && "data-hfp-private" in n.attrs);
  assert.equal(cell.textContent, SENTINEL);
  assert.equal(fetch.calls.length, 1);
});

test("whole-request hydrate failure codes are shown, not collapsed to request_failed", async () => {
  for (const code of ["metric_store_unconfigured", "metric_store_unavailable", "projection_key_unconfigured", "projection_key_in_repo"]) {
    assert.ok(H.KNOWN_CODES.includes(code), code);
    assert.equal(H.codeFor(503, { error: code }), code);
    const fetch = routeFetch({ "POST /metrics/hydrate": [{ status: 503, body: { error: code } }] });
    const doc = richDoc();
    const target = doc.createElement("div");
    await H.renderRun(doc, target, metricRunCard().body, H.createClient(fetch));
    const [cell] = findAll(target, (n) => n.attrs && "data-hfp-private" in n.attrs);
    assert.equal(cell.textContent, code);
  }
});
