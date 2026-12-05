// SitePing feedback service for the OpenBB Docker stack (#1490).
//
// Served by the HTTPS gateway at https://<public host>/feedback/ (the prefix
// is stripped, so this server sees /, /api, /widget.js ...). Same origin as
// the Workspace, so no CORS. It stores reports in DATA_DIR/feedback.json and
// opens one Gitea issue per accepted report (labels feedback, app/<app>,
// triage; plus `siteping`, which SitePing's hooks use to find their issues).
// The Gitea issue number is stored back on the report as a team comment,
// shown in the triage inbox, and in DATA_DIR/gitea-issues.json.
//
// Access (PR #1491 F2):
//   * reporter: a same-origin request carrying the reporter token in
//     X-OpenBB-Feedback-Token. The token is a file secret that
//     seed_workspace.py stores on the Advisor Demo connection, so only an
//     authenticated Workspace session can read it; the overlay hands it to
//     the widget. A reporter may only CREATE reports (and poll the Gitea
//     issue of one it just sent): it can never list them;
//   * maintainer: the triage inbox, unlocked with the inbox key (a file
//     secret, never in the browser bundle): every action.
// Abuse limits: at most `perIpPerMinute` report POSTs per client address and
// `globalPerHour` accepted reports per hour (each opens a Gitea issue).
// The Gitea token is read from a file secret and only ever sent to Gitea.
import { createHmac, randomUUID, timingSafeEqual } from "node:crypto";
import { existsSync, readFileSync, renameSync, writeFileSync } from "node:fs";
import { createServer } from "node:http";
import { dirname, join } from "node:path";
import { Readable } from "node:stream";
import { fileURLToPath } from "node:url";
import { createCollectionStore, StorePersistenceError } from "@siteping/adapter-kit";
import { createIssueTrackerHooks } from "@siteping/integration-issues";
import { createGiteaTracker } from "@siteping/integration-issues/gitea";
import { createSitepingHandler } from "@siteping/server";
import {
  CONTEXT_HEADER,
  issueBody,
  issueLabels,
  issueTitle,
  linkComment,
  PROJECT,
  parseContextHeader,
  sanitizeFeedbackInput,
} from "./feedback-core.mjs";

const HERE = dirname(fileURLToPath(import.meta.url));
const COOKIE = "openbb_feedback";
const REPORTER_HEADER = "x-openbb-feedback-token";
const DATE_FIELDS = new Set(["createdAt", "updatedAt", "resolvedAt"]);
const SECURITY_HEADERS = {
  "Cache-Control": "no-store",
  "X-Content-Type-Options": "nosniff",
  "Referrer-Policy": "same-origin",
};

function equal(left, right) {
  const a = Buffer.from(left);
  const b = Buffer.from(right);
  return a.length === b.length && timingSafeEqual(a, b);
}

/** Sliding-window counter: `hit` records one event, false when over `limit`. */
export function createWindowLimiter(limit, windowMs, now = Date.now) {
  const hits = new Map(); // key -> timestamps (ms)
  return {
    hit(key) {
      const t = now();
      const recent = (hits.get(key) ?? []).filter((at) => t - at < windowMs);
      if (recent.length >= limit) {
        hits.set(key, recent);
        return false;
      }
      recent.push(t);
      hits.set(key, recent);
      if (hits.size > 10_000) {
        for (const [k, v] of hits) if (!v.some((at) => t - at < windowMs)) hits.delete(k);
      }
      return true;
    },
    full(key) {
      const t = now();
      return (hits.get(key) ?? []).filter((at) => t - at < windowMs).length >= limit;
    },
  };
}

function readSecret(path) {
  const value = readFileSync(path, "utf8").trim();
  if (!value) throw new Error(`secret file ${path} is empty`);
  return value;
}

/** Atomic JSON file store (SitePing's collection engine), comments enabled. */
export function createFileStore(dataDir) {
  const path = join(dataDir, "feedback.json");
  return createCollectionStore({
    load: () =>
      existsSync(path)
        ? JSON.parse(readFileSync(path, "utf8"), (key, value) =>
            DATE_FIELDS.has(key) && typeof value === "string" ? new Date(value) : value,
          )
        : [],
    persist: (records) => {
      try {
        const temporary = join(dataDir, "feedback.pending.json");
        writeFileSync(temporary, JSON.stringify(records), { mode: 0o600 });
        renameSync(temporary, path);
      } catch {
        throw new StorePersistenceError("The feedback store could not be saved");
      }
    },
    generateId: randomUUID,
    comments: true,
  });
}

function readIssues(dataDir) {
  const path = join(dataDir, "gitea-issues.json");
  try {
    return existsSync(path) ? JSON.parse(readFileSync(path, "utf8")) : {};
  } catch {
    return {};
  }
}

const UUID = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i;

function recordIssue(dataDir, feedbackId, issue) {
  const path = join(dataDir, "gitea-issues.json");
  const links = existsSync(path) ? JSON.parse(readFileSync(path, "utf8")) : {};
  links[feedbackId] = { number: Number(issue.key), url: issue.url };
  const temporary = join(dataDir, "gitea-issues.pending.json");
  writeFileSync(temporary, JSON.stringify(links, null, 1), { mode: 0o600 });
  renameSync(temporary, path);
}

/** First line of an issue body is the hooks' marker: `<!-- siteping-feedback {"id":...} -->`. */
function feedbackIdOfBody(body) {
  const match = /^<!-- siteping-feedback (\{.*\}) -->/.exec(body);
  try {
    return match ? JSON.parse(match[1]).id : null;
  } catch {
    return null;
  }
}

/**
 * @param {object} options
 * @param {string} options.dataDir
 * @param {string} options.publicOrigin  e.g. https://docker-host.example
 * @param {string} options.basePath      e.g. /feedback (as the browser sees it)
 * @param {string} options.inboxKey
 * @param {string} [options.reporterToken]  the Workspace overlay's token; empty
 *   means no reporter is accepted (fail closed)
 * @param {{perIpPerMinute?: number, globalPerHour?: number}} [options.limits]
 * @param {() => number} [options.now]  clock in ms (tests)
 * @param {object|null} options.tracker  a SitePing IssueTracker (Gitea), or null to store only
 * @param {string} [options.release]
 * @param {string} [options.assetsDir]
 * @param {{error: Function}} [options.logger]
 * @param {number} [options.issueWaitMs]  how long a report's response waits for
 *   its Gitea issue; after that the issue is filed in the background and the
 *   widget polls GET /issue/<id> (Gitea openbb-feedback#2)
 */
export function createApp({
  dataDir,
  publicOrigin,
  basePath,
  inboxKey,
  reporterToken = "",
  limits = {},
  now = Date.now,
  tracker,
  release = "",
  assetsDir = join(HERE, "assets"),
  logger = { error: (message) => console.error(message) },
  issueWaitMs = 3000,
}) {
  const session = createHmac("sha256", inboxKey).update("openbb-feedback-session").digest("base64url");
  const isMaintainer = (request) =>
    (request.headers.get("cookie") ?? "").split(";").some((part) => equal(part.trim(), `${COOKIE}=${session}`));
  const isSameOrigin = (request) => {
    const origin = request.headers.get("origin");
    if (origin) return origin === publicOrigin;
    return request.headers.get("sec-fetch-site") === "same-origin";
  };
  // Origin alone is spoofable by a non-browser client: the token is the gate.
  const isReporter = (request) =>
    Boolean(reporterToken) &&
    isSameOrigin(request) &&
    equal(request.headers.get(REPORTER_HEADER) ?? "", reporterToken);
  const perIp = createWindowLimiter(limits.perIpPerMinute ?? 10, 60_000, now);
  const perHour = createWindowLimiter(limits.globalPerHour ?? 30, 3_600_000, now);
  const tooMany = () =>
    new Response(JSON.stringify({ error: "Too many feedback reports; try again later." }), {
      status: 429,
      headers: { ...SECURITY_HEADERS, "Content-Type": "application/json", "Retry-After": "60" },
    });

  const store = createFileStore(dataDir);
  const contexts = new Map(); // feedbackId -> sanitized context, while its issue is created
  const pendingIssues = new Set(); // feedbackIds whose Gitea issue is being created
  const failedIssues = new Set(); // feedbackIds whose Gitea issue could not be created
  const reportIds = new Set(); // reports created by this process

  /** What the widget shows after a report: the Gitea issue number, or why there is none. */
  const issueState = (feedbackId) => {
    const link = readIssues(dataDir)[feedbackId];
    if (link && Number.isFinite(link.number)) return { number: link.number, pending: false, failed: false };
    return { number: null, pending: pendingIssues.has(feedbackId), failed: failedIssues.has(feedbackId) };
  };

  let hooks = null;
  if (tracker) {
    // Per-report app label: the hooks' labels are static, so the tracker adds
    // the app label of the report whose marker opens the body.
    const labelled = {
      ...tracker,
      name: tracker.name,
      createIssue: (draft) => {
        const context = contexts.get(feedbackIdOfBody(draft.body));
        const labels = [...new Set([...draft.labels, ...issueLabels(context)])];
        return tracker.createIssue({ ...draft, labels });
      },
    };
    hooks = createIssueTrackerHooks({
      tracker: labelled,
      labels: ["feedback", "triage"],
      siteUrl: publicOrigin,
      deepLinkParam: false,
      formatIssue: (feedback) => {
        const context = contexts.get(feedback.id) ?? null;
        return {
          title: issueTitle(feedback, context),
          body: issueBody(feedback, context, { inboxUrl: `${publicOrigin}${basePath}/` }),
        };
      },
      onIssueCreated: async (feedback, issue) => {
        recordIssue(dataDir, feedback.id, issue);
        await store.addComment(feedback.id, {
          body: linkComment(issue),
          authorName: "Gitea sync",
          authorEmail: "gitea-sync@openbb.invalid",
          authorRole: "team",
          clientId: `gitea-${feedback.id}`,
        });
      },
    });
  }

  const api = createSitepingHandler({
    store,
    maxBodyBytes: 128 * 1024,
    allowedOrigins: [publicOrigin],
    access: {
      authenticate: (request) => {
        if (isMaintainer(request)) return { role: "maintainer" };
        if (isReporter(request)) return { role: "reporter" };
        return null;
      },
      // Reporters create only: listing (every report) is the inbox's.
      authorize: ({ principal, action, projectName }) =>
        projectName === PROJECT && (principal.role === "maintainer" || action === "create"),
      canReadAuthorEmail: () => false,
      canCommentAsTeam: (principal) => principal.role === "maintainer",
    },
    beforeCreate: (input) => sanitizeFeedbackInput(input),
    hooks: hooks
      ? {
          // The report is saved before this runs. The response waits at most
          // issueWaitMs for the Gitea issue, then the issue is filed in the
          // background: a slow or unreachable Gitea used to hold the widget's
          // submit (10 s per Gitea call, after which the widget resent it).
          onCreated: async (feedback, { request }) => {
            contexts.set(feedback.id, parseContextHeader(request.headers.get(CONTEXT_HEADER)));
            pendingIssues.add(feedback.id);
            const filed = Promise.resolve()
              .then(() => hooks.onCreated(feedback))
              .then(() => {
                if (!readIssues(dataDir)[feedback.id]) failedIssues.add(feedback.id);
              })
              .catch((error) => {
                failedIssues.add(feedback.id);
                logger.error(`siteping: Gitea issue not created ${error?.message ?? ""}`.trim());
              })
              .finally(() => {
                pendingIssues.delete(feedback.id);
                contexts.delete(feedback.id);
              });
            let timer;
            await Promise.race([
              filed,
              new Promise((resolve) => {
                timer = setTimeout(resolve, issueWaitMs);
              }),
            ]);
            clearTimeout(timer);
          },
          onUpdated: (feedback) => hooks.onUpdated(feedback),
          onDeleting: (target) => hooks.onDeleting(target),
        }
      : undefined,
    logger: {
      // Messages only: request details (and so tokens or cookies) never reach the log.
      error: (message, details) => logger.error(`siteping: ${message} ${details?.error?.message ?? ""}`.trim()),
    },
  });

  const html = (body) =>
    new Response(body, {
      headers: {
        ...SECURITY_HEADERS,
        "Content-Type": "text/html; charset=utf-8",
        "X-Frame-Options": "DENY",
        "Content-Security-Policy":
          "default-src 'self'; style-src 'self' 'unsafe-inline'; img-src 'self' data:; frame-ancestors 'none'",
      },
    });

  const loginPage = (failed) => `<!doctype html><html lang="en"><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>OpenBB feedback inbox</title>
<body style="font:16px system-ui;max-width:560px;margin:10vh auto;padding:0 16px;background:#151518;color:#fff">
<h1>OpenBB feedback inbox</h1>
<p>Triage inbox for feedback sent from the Advisor Workspace. Reports also open issues in the local Gitea.</p>
${failed ? '<p role="alert" style="color:#ff8080">Wrong key.</p>' : ""}
<form action="${basePath}/login" method="post">
<label for="key">Inbox key</label>
<input id="key" name="key" type="password" required autocomplete="current-password">
<button type="submit">Unlock</button></form>
<p style="color:#aaa">The key is in the Docker host's openbb-env secrets (siteping_inbox_key).</p></body></html>`;

  const inboxPage = `<!doctype html><html lang="en"><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>OpenBB feedback inbox</title>
<body style="margin:0;background:#151518;color:#fff;font:14px system-ui">
<header style="padding:12px 20px"><a style="color:#67c9ff" href="/app">Back to Workspace</a>
 &middot; Each report links its Gitea issue in its thread. No screenshots or diagnostics are collected.</header>
<main id="root" style="height:calc(100vh - 45px)"></main>
<script type="module" src="${basePath}/inbox.js"></script></body></html>`;

  /** The created report plus `giteaIssue` (its number, or pending / failed). */
  const withIssueState = async (response) => {
    let record;
    try {
      record = await response.clone().json();
    } catch {
      return response;
    }
    if (!record || typeof record.id !== "string") return response;
    reportIds.add(record.id);
    const headers = new Headers(response.headers);
    headers.delete("content-length");
    return Response.json({ ...record, giteaIssue: tracker ? issueState(record.id) : null }, { status: 201, headers });
  };

  /** @param {Request} request @param {{clientIp?: string}} [info] */
  return async function handle(request, info = {}) {
    const url = new URL(request.url);
    const path = url.pathname;
    const method = request.method;
    if (path === "/health" && method === "GET") {
      return Response.json(
        { service: "openbb-siteping", ready: true, gitea: Boolean(tracker) },
        { headers: SECURITY_HEADERS },
      );
    }
    if (path === "/meta" && method === "GET") {
      return Response.json({ release, project: PROJECT }, { headers: SECURITY_HEADERS });
    }
    if (path === "/api") {
      const handler = ["GET", "POST", "PATCH", "DELETE", "OPTIONS"].includes(method) ? api[method] : null;
      if (!handler) return new Response(null, { status: 405, headers: SECURITY_HEADERS });
      const limited = method === "POST" && !isMaintainer(request);
      if (limited) {
        if (!perIp.hit(info.clientIp ?? "unknown")) return tooMany();
        if (perHour.full("all")) return tooMany();
      }
      const response = await handler(request);
      if (limited && response.status === 201) perHour.hit("all");
      for (const [name, value] of Object.entries(SECURITY_HEADERS)) response.headers.set(name, value);
      if (method === "POST" && response.status === 201) return withIssueState(response);
      return response;
    }
    // The Gitea issue of a report, polled by the widget after a submit.
    const issuePath = /^\/issue\/([^/]+)$/.exec(path);
    if (issuePath && method === "GET") {
      if (!isReporter(request) && !isMaintainer(request)) {
        return new Response(null, { status: 403, headers: SECURITY_HEADERS });
      }
      const id = issuePath[1];
      const state = UUID.test(id) ? issueState(id) : null;
      const known = state && (state.number !== null || state.pending || state.failed || reportIds.has(id));
      if (!known) return new Response(null, { status: 404, headers: SECURITY_HEADERS });
      return Response.json(state, { headers: SECURITY_HEADERS });
    }
    if (path === "/login" && method === "POST") {
      if (!isSameOrigin(request)) return new Response(null, { status: 403, headers: SECURITY_HEADERS });
      const text = await request.text();
      if (text.length > 1024) return new Response(null, { status: 413, headers: SECURITY_HEADERS });
      const key = new URLSearchParams(text).get("key") ?? "";
      if (!equal(key, inboxKey)) {
        const page = html(loginPage(true));
        return new Response(page.body, { status: 401, headers: page.headers });
      }
      return new Response(null, {
        status: 303,
        headers: {
          ...SECURITY_HEADERS,
          Location: `${basePath}/`,
          "Set-Cookie": `${COOKIE}=${session}; Path=${basePath}; HttpOnly; Secure; SameSite=Strict; Max-Age=2592000`,
        },
      });
    }
    if (path === "/" && method === "GET") return html(isMaintainer(request) ? inboxPage : loginPage(false));
    const asset = { "/widget.js": "widget-entry.js", "/inbox.js": "inbox.js" }[path];
    if (asset && method === "GET") {
      return new Response(readFileSync(join(assetsDir, asset)), {
        headers: { ...SECURITY_HEADERS, "Cache-Control": "no-cache", "Content-Type": "text/javascript; charset=utf-8" },
      });
    }
    return new Response(null, { status: 404, headers: SECURITY_HEADERS });
  };
}

/**
 * The browser's address: the gateway's X-Forwarded-For hop (Caddy replaces
 * the header for untrusted clients), else the socket peer.
 */
export function clientAddress(forwarded, remoteAddress) {
  const hop = typeof forwarded === "string" ? forwarded.split(",").pop().trim() : "";
  return hop || remoteAddress || "unknown";
}

/** Node http server around the Fetch-style app. */
export function serve(app, port, host = "0.0.0.0") {
  const server = createServer(async (req, res) => {
    try {
      const method = req.method ?? "GET";
      const headers = new Headers();
      for (const [name, value] of Object.entries(req.headers)) {
        if (typeof value === "string") headers.set(name, value);
      }
      const request = new Request(`http://${req.headers.host ?? "localhost"}${req.url}`, {
        method,
        headers,
        ...(["GET", "HEAD"].includes(method) ? {} : { body: Readable.toWeb(req), duplex: "half" }),
      });
      const clientIp = clientAddress(req.headers["x-forwarded-for"], req.socket.remoteAddress);
      const response = await app(request, { clientIp });
      const out = {};
      response.headers.forEach((value, name) => {
        out[name] = value;
      });
      res.writeHead(response.status, out);
      res.end(Buffer.from(await response.arrayBuffer()));
    } catch {
      res.writeHead(500).end("feedback request failed");
    }
  });
  server.listen(port, host);
  return server;
}

function main() {
  const env = process.env;
  const dataDir = env.SITEPING_DATA_DIR ?? "/data";
  const publicOrigin = env.SITEPING_PUBLIC_ORIGIN;
  if (!publicOrigin) throw new Error("SITEPING_PUBLIC_ORIGIN is required");
  const tokenFile = env.GITEA_TOKEN_FILE;
  const token = tokenFile && existsSync(tokenFile) ? readFileSync(tokenFile, "utf8").trim() : "";
  const tracker =
    token && env.GITEA_API_URL && env.GITEA_REPOSITORY
      ? createGiteaTracker({
          repository: env.GITEA_REPOSITORY,
          token,
          apiBaseUrl: env.GITEA_API_URL,
          timeoutMs: 10_000,
          labelColors: { feedback: "#1d76db", triage: "#d93f0b", siteping: "#bfdadc" },
        })
      : null;
  if (!tracker) console.error("siteping: Gitea not configured; reports are stored only");
  const reporterFile = env.SITEPING_REPORTER_TOKEN_FILE ?? "/run/secrets/siteping_reporter_token";
  const reporterToken = existsSync(reporterFile) ? readFileSync(reporterFile, "utf8").trim() : "";
  if (!reporterToken) console.error("siteping: no reporter token; reports are refused");
  const app = createApp({
    dataDir,
    publicOrigin,
    basePath: env.SITEPING_BASE_PATH ?? "/feedback",
    inboxKey: readSecret(env.SITEPING_INBOX_KEY_FILE ?? "/run/secrets/siteping_inbox_key"),
    reporterToken,
    limits: {
      perIpPerMinute: Number(env.SITEPING_REPORTS_PER_IP_PER_MINUTE) || 10,
      globalPerHour: Number(env.SITEPING_REPORTS_PER_HOUR) || 30,
    },
    tracker,
    release: env.OPENBB_RELEASE ?? "",
  });
  const port = Number(env.PORT ?? 6150);
  serve(app, port);
  console.log(`siteping: listening on ${port}`);
}

if (process.argv[1] && fileURLToPath(import.meta.url) === process.argv[1]) main();
