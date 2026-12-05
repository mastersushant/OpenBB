// Browser entry of the OpenBB feedback service (#1490), served as
// /feedback/widget.js and loaded on demand by the Workspace overlay
// (overlay/src/advisor/feedback.tsx). It starts the SitePing widget with
// screenshots and diagnostics OFF, and exposes `window.OpenBBFeedback`:
//
//   annotate()  enter SitePing's annotation mode (the overlay's Feedback button)
//
// Before anything is sent, `beforeSubmit` resolves the annotated element to
// exact identifiers (Workspace widget id, a stable selector / data-testid
// and a short label - never table contents), shows the user the exact
// payload and context, and sends only on "Send". The context travels in
// the X-OpenBB-Feedback-Context header. The Gitea token and the inbox key
// never reach the browser; the reporter token (PR #1491 F2) comes from the
// overlay (`__openbbFeedbackHost.reporterToken()`, read from the saved
// Advisor Demo connection) and travels in X-OpenBB-Feedback-Token. Without
// it the service refuses the report. Reporters cannot list reports, so the
// widget shows no markers of earlier reports (the inbox does).
import { initSiteping } from "@siteping/widget";
import {
  encodeContext,
  PROJECT,
  redactAmounts,
  sanitizeContext,
  sanitizeFeedbackInput,
  submitStatus,
} from "./feedback-core.mjs";

const BASE = "/feedback";
const LABELLED_TAGS = new Set(["BUTTON", "A", "H1", "H2", "H3", "H4", "H5", "H6", "LABEL", "TH", "LEGEND", "SUMMARY"]);
const LABELLED_ROLES = new Set(["button", "tab", "columnheader", "heading", "menuitem", "link", "switch", "checkbox"]);
const SKIP = '[data-siteping-ignore="true"]:not([data-widget-id]):not([data-widget-id] *), siteping-widget, #siteping-markers';

let release = "";

/** The overlay's reporter token header, or none (the service then refuses). */
function reporterHeaders() {
  const token = window.__openbbFeedbackHost?.reporterToken?.();
  return token ? { "X-OpenBB-Feedback-Token": token } : {};
}
let pendingContext = null;
let widget = null;

const cssString = (value) => `"${String(value).replace(/["\\]/g, "\\$&")}"`;

/** Short visible text of an element, or null. */
function ownText(el) {
  const text = (el.textContent ?? "").replace(/\s+/g, " ").trim();
  return text && text.length <= 80 ? text : null;
}

/**
 * A label for the element: its accessible name or, for headings, buttons,
 * tabs and column headers, its own short text. For a table cell, the
 * column's header text. Never a cell value.
 */
export function elementLabel(el) {
  for (let node = el; node && node.nodeType === 1; node = node.parentElement) {
    if (node.hasAttribute("data-widget-id")) break;
    const aria = node.getAttribute("aria-label") || node.getAttribute("title");
    if (aria) return redactAmounts(aria.trim().slice(0, 120));
    const role = node.getAttribute("role");
    if (LABELLED_TAGS.has(node.tagName) || (role && LABELLED_ROLES.has(role))) {
      const text = ownText(node);
      if (text) return redactAmounts(text);
    }
    // Table cells (HTML or ARIA grids such as AG Grid): the column's header.
    const colId = node.getAttribute("col-id");
    if (colId) {
      const grid = node.closest('[role="grid"], [role="treegrid"], .ag-root');
      const header = grid?.querySelector(`[role="columnheader"][col-id=${cssString(colId)}]`);
      return redactAmounts((header && ownText(header)) || `column ${colId}`);
    }
    if (node.tagName === "TD") {
      const row = node.parentElement;
      const table = node.closest("table");
      const index = row ? Array.prototype.indexOf.call(row.children, node) : -1;
      const th = table?.querySelectorAll("thead th")?.[index];
      return th ? redactAmounts(ownText(th)) : "table cell";
    }
  }
  return null;
}

/** A selector that survives re-renders: the widget root, then a data-testid or a short structural path. */
export function stableSelector(el, root) {
  const widgetPart = root ? `[data-widget-id=${cssString(root.getAttribute("data-widget-id"))}]` : "";
  const testNode = el.closest("[data-testid]");
  if (testNode && (!root || root.contains(testNode))) {
    const own = `[data-testid=${cssString(testNode.getAttribute("data-testid"))}]`;
    return widgetPart ? `${widgetPart} ${own}` : own;
  }
  if (!root) return el.id ? `#${CSS.escape(el.id)}` : el.tagName.toLowerCase();
  if (el === root) return widgetPart;
  const steps = [];
  for (let node = el; node && node !== root && steps.length < 6; node = node.parentElement) {
    const colId = node.getAttribute("col-id");
    const role = node.getAttribute("role");
    if (colId) {
      steps.unshift(`[col-id=${cssString(colId)}]`);
      continue;
    }
    if (role && role !== "presentation" && role !== "none" && role !== "row" && role !== "gridcell") {
      steps.unshift(`${node.tagName.toLowerCase()}[role=${cssString(role)}]`);
      continue;
    }
    const parent = node.parentElement;
    const same = parent ? Array.prototype.filter.call(parent.children, (c) => c.tagName === node.tagName) : [];
    const tag = node.tagName.toLowerCase();
    steps.unshift(same.length > 1 ? `${tag}:nth-of-type(${same.indexOf(node) + 1})` : tag);
  }
  return `${widgetPart} ${steps.join(" > ")}`.trim();
}

/** The page element under the annotation's center, skipping SitePing's own chrome. */
function annotatedElement(annotation) {
  const { anchor, rect } = annotation;
  let base = null;
  try {
    base = anchor.cssSelector.includes(" >>> ") ? null : document.querySelector(anchor.cssSelector);
  } catch {
    base = null;
  }
  if (!base) return null;
  const box = base.getBoundingClientRect();
  const x = box.left + box.width * (rect.xPct + rect.wPct / 2);
  const y = box.top + box.height * (rect.yPct + rect.hPct / 2);
  for (const el of document.elementsFromPoint(x, y)) {
    if (el.closest(SKIP) || el === document.documentElement || el === document.body) continue;
    return el;
  }
  return base;
}

/** Everything the report says about where it was made: ids and labels only. */
export function describe(annotation) {
  const el = annotation ? annotatedElement(annotation) : null;
  const root = el?.closest("[data-widget-id]") ?? null;
  const uuid = root?.getAttribute("data-widget-id") ?? null;
  const host = window.__openbbFeedbackHost;
  const page = host?.page?.() ?? {};
  const info = (uuid && host?.widget?.(uuid)) || {};
  const testNode = el?.closest("[data-testid]");
  return sanitizeContext({
    app: page.app,
    dashboardId: page.dashboardId,
    tabId: page.tabId,
    header: page.header,
    widget: { id: uuid, widgetId: info.widgetId, name: info.name },
    element: {
      selector: el ? stableSelector(el, root) : null,
      testid: testNode && (!root || root.contains(testNode)) ? testNode.getAttribute("data-testid") : null,
      label: el ? elementLabel(el) : null,
      tag: el?.tagName.toLowerCase() ?? null,
    },
    viewport: `${window.innerWidth}x${window.innerHeight}`,
    timestamp: new Date().toISOString(),
    release,
  });
}

/** Modal showing exactly what will be sent; resolves true on Send. */
function confirmSend(payload, context) {
  return new Promise((resolve) => {
    const dialog = document.createElement("div");
    dialog.setAttribute("role", "dialog");
    dialog.setAttribute("aria-modal", "true");
    dialog.setAttribute("aria-label", "Review feedback before sending");
    dialog.setAttribute("data-openbb-feedback", "preview");
    dialog.style.cssText =
      "position:fixed;inset:0;z-index:2147483647;display:flex;align-items:center;justify-content:center;background:rgba(0,0,0,.55);font:13px system-ui,sans-serif";
    const panel = document.createElement("div");
    panel.style.cssText =
      "width:min(720px,calc(100vw - 32px));max-height:calc(100vh - 32px);display:flex;flex-direction:column;gap:10px;padding:16px;border-radius:8px;background:#212126;color:#f5f5f5;box-shadow:0 10px 40px rgba(0,0,0,.5)";
    const title = document.createElement("h2");
    title.textContent = "Review your feedback";
    title.style.cssText = "margin:0;font-size:16px";
    const intro = document.createElement("p");
    intro.style.margin = "0";
    intro.textContent =
      "This is exactly what will be sent to the feedback service and filed as a Gitea issue. " +
      "No screenshot, console log, network log or on-screen values are included.";
    const pre = document.createElement("pre");
    pre.setAttribute("data-openbb-feedback", "payload");
    pre.style.cssText =
      "margin:0;overflow:auto;flex:1;min-height:120px;padding:10px;border-radius:6px;background:#151518;color:#d7e3ff;font:12px ui-monospace,monospace;white-space:pre-wrap;word-break:break-word";
    pre.textContent = JSON.stringify({ report: payload, context }, null, 2);
    const row = document.createElement("div");
    row.style.cssText = "display:flex;justify-content:flex-end;gap:8px";
    const button = (label, primary) => {
      const b = document.createElement("button");
      b.type = "button";
      b.textContent = label;
      b.style.cssText = `height:32px;padding:0 14px;border-radius:6px;border:1px solid #555;cursor:pointer;${
        primary ? "background:#3b82f6;border-color:#3b82f6;color:#fff" : "background:transparent;color:#f5f5f5"
      }`;
      return b;
    };
    const cancel = button("Back", false);
    const send = button("Send", true);
    send.setAttribute("data-openbb-feedback", "send");
    cancel.setAttribute("data-openbb-feedback", "cancel");
    const done = (value) => {
      document.removeEventListener("keydown", onKey, true);
      dialog.remove();
      resolve(value);
    };
    const onKey = (event) => {
      if (event.key === "Escape") {
        event.stopPropagation();
        done(false);
      }
    };
    cancel.addEventListener("click", () => done(false));
    send.addEventListener("click", () => done(true));
    document.addEventListener("keydown", onKey, true);
    row.append(cancel, send);
    panel.append(title, intro, pre, row);
    dialog.append(panel);
    document.body.append(dialog);
    send.focus();
  });
}

async function beforeSubmit(payload) {
  const context = describe(payload.annotations?.[0]);
  // What leaves the browser: the server applies the same rules again.
  const report = sanitizeFeedbackInput(payload);
  if (!(await confirmSend(report, context))) return null;
  pendingContext = context;
  armWatchdog();
  return report;
}

// Terminal state of a submit (Gitea openbb-feedback#2): the report's Gitea
// issue number, or a clear error, always within a few seconds. The server
// answers within ~3 s and files a slow Gitea issue after the response; the
// number is then polled from /feedback/issue/<id>.
const ISSUE_POLL_MS = 1000;
const ISSUE_POLL_TRIES = 10;
const WATCHDOG_MS = 15_000;
let statusTimer = null;
let watchdog = null;

/** One status line at the bottom left, replaced by the next one. */
function showStatus({ text, error, done }) {
  let box = document.querySelector('[data-openbb-feedback="status"]');
  if (!box) {
    box = document.createElement("div");
    box.setAttribute("data-openbb-feedback", "status");
    box.setAttribute("data-siteping-ignore", "true");
    box.setAttribute("role", "status");
    box.setAttribute("aria-live", "polite");
    box.style.cssText =
      "position:fixed;left:16px;bottom:96px;z-index:2147483646;max-width:min(420px,calc(100vw - 32px));padding:10px 14px;border-radius:8px;font:13px system-ui,sans-serif;box-shadow:0 6px 24px rgba(0,0,0,.4);cursor:pointer";
    box.addEventListener("click", () => box.remove());
    document.body.append(box);
  }
  box.textContent = text;
  box.setAttribute("data-state", error ? "error" : done ? "done" : "pending");
  box.style.background = error ? "#7f1d1d" : "#14532d";
  box.style.color = "#fff";
  clearTimeout(statusTimer);
  if (done) statusTimer = setTimeout(() => box.remove(), error ? 20_000 : 10_000);
}

function armWatchdog() {
  clearTimeout(watchdog);
  watchdog = setTimeout(() => {
    watchdog = null;
    showStatus({
      done: true,
      error: true,
      text: "No answer from the feedback service yet. Your report may still arrive; check the feedback inbox before sending it again.",
    });
  }, WATCHDOG_MS);
}

function disarmWatchdog() {
  clearTimeout(watchdog);
  watchdog = null;
}

async function followIssue(response) {
  let status = submitStatus(response);
  showStatus(status);
  for (let attempt = 0; !status.done && attempt < ISSUE_POLL_TRIES; attempt++) {
    await new Promise((resolve) => setTimeout(resolve, ISSUE_POLL_MS));
    try {
      const reply = await fetch(`${BASE}/issue/${encodeURIComponent(response.id)}`, {
        cache: "no-store",
        headers: reporterHeaders(),
      });
      if (reply.ok) status = submitStatus({ giteaIssue: await reply.json() });
    } catch {
      // keep polling until the window ends
    }
    if (status.done) break;
  }
  if (!status.done) status = submitStatus(response, { final: true });
  showStatus(status);
}

function start() {
  if (widget) return widget;
  widget = initSiteping({
    endpoint: `${BASE}/api`,
    projectName: PROJECT,
    forceShow: true,
    position: "bottom-left",
    theme: "dark",
    enableScreenshot: false,
    captureDiagnostics: false,
    enableRightClickComment: false,
    defaultPanelScope: "page",
    deepLink: false,
    identity: { name: "Advisor Workspace user", email: "feedback@openbb.invalid" },
    panelActions: [{ id: "inbox", label: "Open feedback inbox", href: `${BASE}/` }],
    headers: () => ({
      ...reporterHeaders(),
      ...(pendingContext ? { "X-OpenBB-Feedback-Context": encodeContext(pendingContext) } : {}),
    }),
    beforeSubmit,
    onFeedbackSent: (response) => {
      pendingContext = null;
      disarmWatchdog();
      void followIssue(response);
    },
    onError: (error) => {
      pendingContext = null;
      disarmWatchdog();
      showStatus(submitStatus(null, { error }));
    },
  });
  return widget;
}

window.OpenBBFeedback = {
  annotate() {
    start().startAnnotation();
  },
  describe,
};

fetch(`${BASE}/meta`, { cache: "no-store" })
  .then((response) => (response.ok ? response.json() : {}))
  .then((meta) => {
    release = typeof meta.release === "string" ? meta.release : "";
  })
  .catch(() => {});
start();
