// node --test deploy/docker/siteping/tests/feedback.test.mjs
//
// The server tests need the bundled server (it imports SitePing packages):
// set SITEPING_SERVER_BUNDLE to the built server.mjs (the image's
// /app/server.mjs, or a local `bun build` of server.mjs inside a SitePing
// checkout). Without it they are skipped; the core tests always run.
import assert from "node:assert/strict";
import { mkdtempSync, readFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { describe, it } from "node:test";
import { pathToFileURL } from "node:url";
import {
  code,
  encodeContext,
  issueBody,
  issueLabels,
  issueTitle,
  parseContextHeader,
  redactAmounts,
  sanitizeContext,
  sanitizeFeedbackInput,
  submitStatus,
} from "../feedback-core.mjs";

const CONTEXT = {
  app: "Trading Intelligence",
  dashboardId: "dash-1",
  tabId: "ti-overview",
  header: { household_id: "hh-1", as_of: "2026-12-01", secret_balance: "$1,234,567" },
  widget: { id: "w-uuid-1", widgetId: "tt_signals", name: "Signals", rows: [["AAPL", 123.45]] },
  element: { selector: '[data-widget-id="w-uuid-1"] [data-testid="_navbar-controls-left"]', testid: "x", label: "Price $1,234.50", tag: "button" },
  viewport: "1440x900",
  timestamp: "2026-12-04T10:00:00.000Z",
  release: "d21e593bee8c",
  tableRows: ["leak"],
};

describe("feedback-core", () => {
  it("whitelists the context and drops unknown keys and amounts", () => {
    const parsed = parseContextHeader(encodeContext(CONTEXT));
    assert.equal(parsed.app, "Trading Intelligence");
    assert.deepEqual(parsed.header, { household_id: "hh-1", as_of: "2026-12-01" });
    assert.deepEqual(parsed.widget, { id: "w-uuid-1", widgetId: "tt_signals", name: "Signals" });
    assert.equal(parsed.element.label, "Price [amount]");
    assert.equal(JSON.stringify(parsed).includes("leak"), false);
    assert.equal(JSON.stringify(parsed).includes("123.45"), false);
  });

  it("rejects malformed or oversized context headers", () => {
    assert.equal(parseContextHeader("not-base64-json"), null);
    assert.equal(parseContextHeader("a".repeat(9000)), null);
    assert.equal(parseContextHeader(undefined), null);
    assert.equal(sanitizeContext({ app: "Evil App" }).app, null);
  });

  it("labels per app, base labels when the app is unknown", () => {
    assert.deepEqual(issueLabels(sanitizeContext(CONTEXT)), ["feedback", "app/trading", "triage"]);
    assert.deepEqual(issueLabels(sanitizeContext({ app: "Personal Financial Advisor" })), [
      "feedback",
      "app/advisor",
      "triage",
    ]);
    assert.deepEqual(issueLabels(sanitizeContext({ app: "Portfolio Manager" }))[1], "app/portfolio-manager");
    assert.deepEqual(issueLabels(null), ["feedback", "triage"]);
  });

  it("strips text, screenshots, diagnostics and query strings before storing", () => {
    const stored = sanitizeFeedbackInput({
      url: "https://host/app/dash-1?tab=x&token=abc",
      authorName: "Real Name",
      authorEmail: "real@example.com",
      screenshotDataUrl: "data:image/jpeg;base64,AAA",
      diagnostics: { console: ["x"], network: [] },
      annotations: [{ cssSelector: "div", textSnippet: "AAPL 123.45", textPrefix: "a", textSuffix: "b", neighborText: "c" }],
    });
    assert.equal(stored.url, "/app/dash-1");
    assert.equal(stored.screenshotDataUrl, null);
    assert.equal(stored.diagnostics, null);
    assert.equal(stored.authorEmail, "feedback@openbb.invalid");
    assert.deepEqual(
      [stored.annotations[0].textSnippet, stored.annotations[0].textPrefix, stored.annotations[0].neighborText],
      ["", "", ""],
    );
  });

  it("writes the note, exact element ids, location, header values and release into the body", () => {
    const feedback = { id: "fb-1", type: "bug", message: "Sort is wrong\n```\nbreakout", url: "/app/dash-1", annotations: [] };
    const body = issueBody(feedback, sanitizeContext(CONTEXT), { inboxUrl: "https://lan/feedback/" });
    for (const expected of [
      "`w-uuid-1`",
      "`tt_signals`",
      '`[data-widget-id="w-uuid-1"] [data-testid="_navbar-controls-left"]`',
      "`ti-overview`",
      "`dash-1`",
      "household_id: `hh-1`",
      "`1440x900`",
      "`2026-12-04T10:00:00.000Z`",
      "`d21e593bee8c`",
      "````text\nSort is wrong\n```\nbreakout\n````",
    ]) {
      assert.ok(body.includes(expected), expected);
    }
    assert.equal(issueTitle(feedback, sanitizeContext(CONTEXT)), "[Feedback] trading: Sort is wrong");
  });

  it("quotes inline values whatever backticks they hold, and hides amounts in labels", () => {
    assert.equal(code("a`b"), "``a`b``");
    assert.equal(code(null), "_none_");
    assert.equal(redactAmounts("Total 12,345 shares at 99.5% of 1234567"), "Total [number] shares at [number] of [number]");
    assert.equal(redactAmounts("Positions 2026"), "Positions 2026");
  });

  it("states a terminal result for every submit outcome (Gitea openbb-feedback#2)", () => {
    assert.deepEqual(submitStatus({ giteaIssue: { number: 7, pending: false, failed: false } }), {
      done: true,
      error: false,
      text: "Feedback sent: Gitea issue #7",
    });
    assert.deepEqual(submitStatus({ giteaIssue: { number: null, pending: true, failed: false } }), {
      done: false,
      error: false,
      text: "Feedback sent. Filing the Gitea issue...",
    });
    assert.equal(submitStatus({ giteaIssue: { number: null, pending: false, failed: true } }).done, true);
    assert.match(submitStatus({ giteaIssue: { number: null, pending: false, failed: true } }).text, /could not be filed/);
    // Gitea not configured: saved, shown in the inbox.
    assert.deepEqual(submitStatus({ giteaIssue: null }), { done: true, error: false, text: "Feedback sent" });
    // Still pending after the poll window: a final answer, not a spinner.
    assert.match(submitStatus({ giteaIssue: { number: null, pending: true, failed: false } }, { final: true }).text, /inbox/);
    assert.equal(submitStatus({ giteaIssue: { number: null, pending: true } }, { final: true }).done, true);
    assert.deepEqual(submitStatus(null, { error: new Error("Failed to send feedback") }), {
      done: true,
      error: true,
      text: "Feedback not sent: Failed to send feedback",
    });
  });
});

const bundle = process.env.SITEPING_SERVER_BUNDLE;

describe("server", { skip: !bundle && "SITEPING_SERVER_BUNDLE not set" }, async () => {
  const ORIGIN = "https://lan.example";
  const TOKEN = "r".repeat(43);
  const REPORTER = { Origin: ORIGIN, "X-OpenBB-Feedback-Token": TOKEN };
  const created = [];
  const tracker = {
    name: "Fake",
    async createIssue(draft) {
      created.push(draft);
      return { key: String(created.length + 40), url: `http://gitea/issues/${created.length + 40}` };
    },
    async updateIssueStatus() {},
    async addComment() {},
    async listComments() {
      return [];
    },
    async findSitepingIssues() {
      return { issues: [], truncated: false };
    },
  };
  const { createApp, createWindowLimiter, clientAddress } = bundle ? await import(pathToFileURL(bundle).href) : {};
  const dataDir = mkdtempSync(join(tmpdir(), "siteping-test-"));
  const app = bundle
    ? createApp({
        dataDir,
        publicOrigin: ORIGIN,
        basePath: "/feedback",
        inboxKey: "k".repeat(43),
        reporterToken: TOKEN,
        limits: { perIpPerMinute: 1000, globalPerHour: 1000 },
        tracker,
        release: "abc",
      })
    : null;
  const report = {
    projectName: "openbb-workspace",
    type: "bug",
    message: "[TEST] widget header overlaps",
    url: "/app/dash-1?tab=x",
    viewport: "1440x900",
    userAgent: "test",
    authorName: "x",
    authorEmail: "x@example.com",
    clientId: "client-1",
    annotations: [
      {
        anchor: {
          cssSelector: '[data-widget-id="w-uuid-1"]',
          xpath: "/html/body/div",
          textSnippet: "AAPL 123.45",
          elementTag: "DIV",
          textPrefix: "",
          textSuffix: "",
          fingerprint: "0:0:0",
          neighborText: "",
          anchorKey: "widget:w-uuid-1",
        },
        rect: { xPct: 0.1, yPct: 0.1, wPct: 0.2, hPct: 0.2 },
        scrollX: 0,
        scrollY: 0,
        viewportW: 1440,
        viewportH: 900,
        devicePixelRatio: 1,
      },
    ],
  };
  const post = (headers, body = report, target = app, clientIp = "192.0.2.1") =>
    target(
      new Request("http://siteping:6150/api", {
        method: "POST",
        headers: { "Content-Type": "application/json", ...headers },
        body: JSON.stringify(body),
      }),
      { clientIp },
    );

  it("opens one labelled issue per same-origin report and stores its number on the report", async () => {
    const response = await post({ ...REPORTER, "X-OpenBB-Feedback-Context": encodeContext(CONTEXT) });
    assert.equal(response.status, 201);
    const record = await response.json();
    assert.equal(created.length, 1);
    assert.deepEqual([...created[0].labels].sort(), ["app/trading", "feedback", "siteping", "triage"]);
    assert.ok(created[0].body.includes("`w-uuid-1`"));
    assert.ok(!created[0].body.includes("123.45"));
    assert.ok(created[0].title.startsWith("[Feedback] trading: [TEST]"));
    const stored = JSON.parse(readFileSync(join(dataDir, "feedback.json"), "utf8"));
    const saved = stored.find((r) => r.id === record.id);
    assert.equal(saved.annotations[0].textSnippet, "");
    assert.equal(saved.url, "/app/dash-1");
    assert.ok(saved.comments.some((c) => c.body === "Gitea issue #41: http://gitea/issues/41"));
    const links = JSON.parse(readFileSync(join(dataDir, "gitea-issues.json"), "utf8"));
    assert.equal(links[record.id].number, 41);
    // The widget's terminal state names the issue (Gitea openbb-feedback#2).
    assert.deepEqual(record.giteaIssue, { number: 41, pending: false, failed: false });
  });

  it("refuses cross-origin and anonymous writes, and triage by reporters", async () => {
    const evil = { Origin: "https://evil.example", "X-OpenBB-Feedback-Token": TOKEN };
    assert.ok([401, 403].includes((await post(evil, { ...report, clientId: "c2" })).status));
    assert.equal((await post({}, { ...report, clientId: "c3" })).status, 401);
    const patch = await app(
      new Request("http://siteping:6150/api", {
        method: "PATCH",
        headers: { "Content-Type": "application/json", ...REPORTER },
        body: JSON.stringify({ projectName: "openbb-workspace", id: "x", status: "resolved" }),
      }),
    );
    assert.equal(patch.status, 403);
    assert.equal(created.length, 1);
  });

  // PR #1491 F2: a spoofed Origin is not enough; only the inbox lists.
  it("refuses a spoofed same-origin request without the reporter token", async () => {
    for (const headers of [{ Origin: ORIGIN }, { ...REPORTER, "X-OpenBB-Feedback-Token": "r".repeat(42) + "x" }]) {
      assert.equal((await post(headers, { ...report, clientId: "spoof" })).status, 401);
    }
    assert.equal(created.length, 1);
  });

  it("never lets a reporter list reports; the inbox session may", async () => {
    const list = (headers) =>
      app(new Request("http://siteping:6150/api?projectName=openbb-workspace", { headers }));
    assert.equal((await list({ Origin: ORIGIN })).status, 401);
    assert.equal((await list({ "Sec-Fetch-Site": "same-origin" })).status, 401);
    assert.equal((await list(REPORTER)).status, 403);
    const ok = await app(
      new Request("http://siteping:6150/login", {
        method: "POST",
        headers: { "Content-Type": "application/x-www-form-urlencoded", Origin: ORIGIN },
        body: `key=${"k".repeat(43)}`,
      }),
    );
    const cookie = ok.headers.get("set-cookie").split(";")[0];
    const inbox = await list({ cookie });
    assert.equal(inbox.status, 200);
    assert.ok((await inbox.json()).feedbacks.length >= 1);
  });

  it("refuses reporters when no reporter token is configured (fail closed)", async () => {
    const closed = createApp({
      dataDir: mkdtempSync(join(tmpdir(), "siteping-closed-")),
      publicOrigin: ORIGIN,
      basePath: "/feedback",
      inboxKey: "k".repeat(43),
      tracker: null,
    });
    const headers = { ...REPORTER, "X-OpenBB-Feedback-Token": "" };
    assert.equal((await post(headers, { ...report, clientId: "closed" }, closed)).status, 401);
  });

  it("limits report POSTs per client address and minute", async () => {
    let clock = 0;
    const limited = createApp({
      dataDir: mkdtempSync(join(tmpdir(), "siteping-rate-")),
      publicOrigin: ORIGIN,
      basePath: "/feedback",
      inboxKey: "k".repeat(43),
      reporterToken: TOKEN,
      limits: { perIpPerMinute: 2, globalPerHour: 100 },
      now: () => clock,
      tracker: null,
    });
    const codes = [];
    for (let i = 0; i < 3; i++) codes.push((await post(REPORTER, { ...report, clientId: `ip-${i}` }, limited, "192.0.2.7")).status);
    assert.deepEqual(codes, [201, 201, 429]);
    // Unauthenticated attempts count too (no free brute force), per address.
    assert.equal((await post({ Origin: ORIGIN }, report, limited, "192.0.2.7")).status, 429);
    assert.equal((await post(REPORTER, { ...report, clientId: "ip-other" }, limited, "192.0.2.8")).status, 201);
    clock += 60_001;
    assert.equal((await post(REPORTER, { ...report, clientId: "ip-later" }, limited, "192.0.2.7")).status, 201);
  });

  it("caps accepted reports per hour across all clients", async () => {
    let clock = 0;
    const capped = createApp({
      dataDir: mkdtempSync(join(tmpdir(), "siteping-cap-")),
      publicOrigin: ORIGIN,
      basePath: "/feedback",
      inboxKey: "k".repeat(43),
      reporterToken: TOKEN,
      limits: { perIpPerMinute: 100, globalPerHour: 2 },
      now: () => clock,
      tracker: null,
    });
    const send = (i) => post(REPORTER, { ...report, clientId: `cap-${i}` }, capped, `192.0.2.${10 + i}`);
    assert.deepEqual([(await send(0)).status, (await send(1)).status, (await send(2)).status], [201, 201, 429]);
    clock += 3_600_001;
    assert.equal((await send(3)).status, 201);
  });

  it("takes the client address from the gateway's last X-Forwarded-For hop", () => {
    assert.equal(clientAddress("198.51.100.1, 192.0.2.9", "172.18.0.5"), "192.0.2.9");
    assert.equal(clientAddress(undefined, "172.18.0.5"), "172.18.0.5");
    const limiter = createWindowLimiter(1, 1000, () => 0);
    assert.equal(limiter.hit("a"), true);
    assert.equal(limiter.hit("a"), false);
    assert.equal(limiter.hit("b"), true);
  });

  it("unlocks the inbox only with the key", async () => {
    const login = (key) =>
      app(
        new Request("http://siteping:6150/login", {
          method: "POST",
          headers: { "Content-Type": "application/x-www-form-urlencoded", Origin: ORIGIN },
          body: `key=${key}`,
        }),
      );
    assert.equal((await login("wrong")).status, 401);
    const ok = await login("k".repeat(43));
    assert.equal(ok.status, 303);
    const cookie = ok.headers.get("set-cookie");
    assert.match(cookie, /HttpOnly; Secure; SameSite=Strict/);
    const page = await app(new Request("http://siteping:6150/", { headers: { cookie: cookie.split(";")[0] } }));
    assert.ok((await page.text()).includes("/feedback/inbox.js"));
    const meta = await (await app(new Request("http://siteping:6150/meta"))).json();
    assert.equal(meta.release, "abc");
  });

  // Gitea openbb-feedback#2: the submit spun because the response waited on
  // Gitea. The report is answered within a short bound; the issue is filed
  // after the response and its number is polled from /issue/<id>.
  const slowApp = (tracker) =>
    createApp({
      dataDir: mkdtempSync(join(tmpdir(), "siteping-slow-")),
      publicOrigin: ORIGIN,
      basePath: "/feedback",
      inboxKey: "k".repeat(43),
      reporterToken: TOKEN,
      tracker,
      issueWaitMs: 50,
    });
  const fakeTracker = (createIssue) => ({ ...tracker, createIssue });
  const send = (target, clientId) =>
    target(
      new Request("http://siteping:6150/api", {
        method: "POST",
        headers: { "Content-Type": "application/json", ...REPORTER },
        body: JSON.stringify({ ...report, clientId }),
      }),
    );
  const issueState = async (target, id, headers = REPORTER) => {
    const response = await target(new Request(`http://siteping:6150/issue/${id}`, { headers }));
    return { status: response.status, body: response.status === 200 ? await response.json() : null };
  };

  it("answers a report within the bound while Gitea is slow, then reports the issue number", async () => {
    let release;
    const gate = new Promise((resolve) => {
      release = resolve;
    });
    const target = slowApp(
      fakeTracker(async () => {
        await gate;
        return { key: "7", url: "http://gitea/issues/7" };
      }),
    );
    const started = Date.now();
    const response = await send(target, "slow-1");
    assert.ok(Date.now() - started < 2000, "the response must not wait for Gitea");
    assert.equal(response.status, 201);
    const record = await response.json();
    assert.deepEqual(record.giteaIssue, { number: null, pending: true, failed: false });
    assert.deepEqual((await issueState(target, record.id)).body, { number: null, pending: true, failed: false });
    release();
    await new Promise((resolve) => setTimeout(resolve, 20));
    assert.deepEqual((await issueState(target, record.id)).body, { number: 7, pending: false, failed: false });
  });

  it("answers 201 with a clear failed state when Gitea fails", async () => {
    const target = slowApp(
      fakeTracker(async () => {
        throw new Error("gitea down");
      }),
    );
    const response = await send(target, "fail-1");
    assert.equal(response.status, 201);
    const record = await response.json();
    assert.deepEqual(record.giteaIssue, { number: null, pending: false, failed: true });
    assert.deepEqual((await issueState(target, record.id)).body, { number: null, pending: false, failed: true });
  });

  it("serves issue state to token-bearing reporters only, for well-formed ids", async () => {
    assert.equal((await issueState(app, "00000000-0000-4000-8000-000000000000", { Origin: "https://evil.example" })).status, 403);
    assert.equal((await issueState(app, "00000000-0000-4000-8000-000000000000", { Origin: ORIGIN })).status, 403);
    assert.equal((await issueState(app, "not-an-id")).status, 404);
    assert.equal((await issueState(app, "00000000-0000-4000-8000-000000000000")).status, 404);
  });
});
