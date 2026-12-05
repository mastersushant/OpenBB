// OpenBB stack glue for SitePing feedback (#1490). Pure functions, no
// dependencies: the server (server.mjs) and the browser entry
// (widget-entry.js) share them, and `node --test` covers them.
//
// Privacy: reports carry ids and labels, never table contents or amounts.
// Text the widget would capture around the annotated element is dropped,
// screenshots and console/network diagnostics are refused, and every
// context string is bounded and stripped of control characters.

export const PROJECT = "openbb-workspace";
export const CONTEXT_HEADER = "x-openbb-feedback-context";

/** Workspace app (template) name -> `app/<label>` issue label. */
export const APP_LABELS = Object.freeze({
  "Personal Financial Advisor": "advisor",
  "Trading Intelligence": "trading",
  "Portfolio Manager": "portfolio-manager",
});

/** Context-header params copied into a report (ids and choices, not amounts). */
export const HEADER_PARAMS = Object.freeze(["household_id", "account_scope", "as_of", "scenario", "symbol", "group_by"]);

export const BASE_LABELS = Object.freeze(["feedback", "triage"]);

const MAX = { short: 120, label: 120, selector: 400, id: 120 };

/** A bounded single-line string, or null. */
export function clean(value, max = MAX.short) {
  if (typeof value !== "string" && typeof value !== "number") return null;
  // biome-ignore lint/suspicious/noControlCharactersInRegex: stripping them is the point
  const text = String(value).replace(/[\u0000-\u001f\u007f\u2028\u2029]+/g, " ").trim();
  if (!text) return null;
  return text.length > max ? `${text.slice(0, max - 1)}…` : text;
}

/**
 * Hide anything in a label that looks like an amount or a long number
 * (prices, balances, quantities, account numbers): labels name things.
 */
export function redactAmounts(text) {
  if (text == null) return null;
  return text
    .replace(/[$€£¥]\s?-?[\d.,]+\s?[kKmMbB]?/g, "[amount]")
    .replace(/-?\d[\d,]*\.\d+%?/g, "[number]")
    .replace(/-?\d{1,3}(?:,\d{3})+/g, "[number]")
    .replace(/\d{5,}/g, "[number]");
}

function base64UrlDecode(text) {
  const normal = text.replace(/-/g, "+").replace(/_/g, "/");
  const padded = normal + "=".repeat((4 - (normal.length % 4)) % 4);
  if (typeof Buffer !== "undefined") return Buffer.from(padded, "base64").toString("utf8");
  const bytes = Uint8Array.from(atob(padded), (c) => c.charCodeAt(0));
  return new TextDecoder().decode(bytes);
}

export function encodeContext(context) {
  const json = JSON.stringify(context);
  const b64 =
    typeof Buffer !== "undefined"
      ? Buffer.from(json, "utf8").toString("base64")
      : btoa(String.fromCharCode(...new TextEncoder().encode(json)));
  return b64.replace(/\+/g, "-").replace(/\//g, "_").replace(/=+$/, "");
}

/**
 * The context a browser sent, whitelisted and bounded, or null. Unknown keys
 * are dropped, so a client cannot smuggle table contents into an issue.
 */
export function sanitizeContext(raw) {
  if (!raw || typeof raw !== "object") return null;
  const widget = raw.widget && typeof raw.widget === "object" ? raw.widget : {};
  const element = raw.element && typeof raw.element === "object" ? raw.element : {};
  const header = raw.header && typeof raw.header === "object" ? raw.header : {};
  const app = Object.hasOwn(APP_LABELS, raw.app) ? raw.app : null;
  const values = {};
  for (const name of HEADER_PARAMS) {
    const value = clean(header[name], MAX.id);
    if (value !== null) values[name] = value;
  }
  const timestamp = clean(raw.timestamp, 40);
  return {
    app,
    dashboardId: clean(raw.dashboardId, MAX.id),
    tabId: clean(raw.tabId, MAX.id),
    widget: {
      id: clean(widget.id, MAX.id),
      widgetId: clean(widget.widgetId, MAX.id),
      name: redactAmounts(clean(widget.name, MAX.label)),
    },
    element: {
      selector: clean(element.selector, MAX.selector),
      testid: clean(element.testid, MAX.id),
      label: redactAmounts(clean(element.label, MAX.label)),
      tag: clean(element.tag, 20),
    },
    header: values,
    viewport: clean(raw.viewport, 20),
    timestamp: timestamp && !Number.isNaN(Date.parse(timestamp)) ? timestamp : null,
    release: clean(raw.release, 40),
  };
}

/** Parse the context header value (base64url JSON); null when absent or malformed. */
export function parseContextHeader(value) {
  if (typeof value !== "string" || !value || value.length > 8192) return null;
  try {
    return sanitizeContext(JSON.parse(base64UrlDecode(value)));
  } catch {
    return null;
  }
}

/**
 * The feedback as stored: page path only, no screenshot, no diagnostics, no
 * text captured around the annotated element, a generic author.
 */
export function sanitizeFeedbackInput(input) {
  let path = "/";
  try {
    path = new URL(input.url, "https://workspace.invalid").pathname;
  } catch {
    // keep "/"
  }
  return {
    ...input,
    url: path,
    urlPattern: null,
    authorName: "Advisor Workspace user",
    authorEmail: "feedback@openbb.invalid",
    screenshotDataUrl: null,
    screenshotRegion: null,
    diagnostics: null,
    annotations: (input.annotations ?? []).map((annotation) => ({
      ...annotation,
      textSnippet: "",
      textPrefix: "",
      textSuffix: "",
      neighborText: "",
    })),
  };
}

/** Issue labels: feedback, app/<app> when known, triage. */
export function issueLabels(context) {
  const app = context?.app ? APP_LABELS[context.app] : null;
  return app ? ["feedback", `app/${app}`, "triage"] : [...BASE_LABELS];
}

/** Inline code that survives any backticks inside. */
export function code(value) {
  if (value === null || value === undefined || value === "") return "_none_";
  const text = String(value);
  const longest = Math.max(0, ...(text.match(/`+/g) ?? []).map((run) => run.length));
  const fence = "`".repeat(longest + 1);
  const pad = text.startsWith("`") || text.endsWith("`") ? " " : "";
  return `${fence}${pad}${text}${pad}${fence}`;
}

/** A fenced block that the note cannot break out of. */
function fenced(text) {
  const longest = Math.max(2, ...(text.match(/`+/g) ?? []).map((run) => run.length));
  const fence = "`".repeat(longest + 1);
  return `${fence}text\n${text}\n${fence}`;
}

/** Short title: `[Feedback] <app>: <first line of the note>`. */
export function issueTitle(feedback, context) {
  const app = context?.app ? APP_LABELS[context.app] : "workspace";
  const first = clean(String(feedback.message ?? "").split("\n")[0], 72) ?? "(no note)";
  return `[Feedback] ${app}: ${first}`;
}

/** The issue body (Markdown). The hooks prepend their linking marker. */
export function issueBody(feedback, context, { inboxUrl } = {}) {
  const ctx = context ?? sanitizeContext({});
  const annotation = feedback.annotations?.[0];
  const lines = [
    "### Note",
    "",
    fenced(String(feedback.message ?? "")),
    "",
    `Type: ${code(feedback.type)}`,
    "",
    "### Element",
    "",
    `- Widget instance id: ${code(ctx.widget.id)}`,
    `- Widget id: ${code(ctx.widget.widgetId)}`,
    `- Widget name: ${code(ctx.widget.name)}`,
    `- Selector: ${code(ctx.element.selector)}`,
    `- data-testid: ${code(ctx.element.testid)}`,
    `- Element label: ${code(ctx.element.label)}`,
    `- Element tag: ${code(ctx.element.tag)}`,
  ];
  if (annotation) {
    lines.push(`- SitePing anchor: ${code(annotation.anchorKey ?? null)}, CSS ${code(clean(annotation.cssSelector, 400))}`);
  }
  lines.push(
    "",
    "### Location",
    "",
    `- App: ${code(ctx.app)}`,
    `- Dashboard id: ${code(ctx.dashboardId)}`,
    `- Tab id: ${code(ctx.tabId)}`,
    `- Page: ${code(feedback.url)}`,
    "",
    "### Context header",
    "",
  );
  const params = Object.entries(ctx.header);
  if (params.length) for (const [name, value] of params) lines.push(`- ${name}: ${code(value)}`);
  else lines.push("- _none_");
  lines.push(
    "",
    "### Environment",
    "",
    `- Viewport: ${code(ctx.viewport ?? feedback.viewport)}`,
    `- Reported at: ${code(ctx.timestamp ?? toIso(feedback.createdAt))}`,
    `- Release: ${code(ctx.release)}`,
    `- SitePing report: ${code(feedback.id)}${inboxUrl ? ` ([inbox](${inboxUrl}))` : ""}`,
    "",
    "_No screenshot, console or network capture. Values shown on screen are not included._",
  );
  return lines.join("\n");
}

function toIso(value) {
  if (value instanceof Date) return value.toISOString();
  return value ? String(value) : null;
}

/** The comment stored on the SitePing report once its Gitea issue exists. */
export function linkComment(issue) {
  return `Gitea issue #${issue.key}: ${issue.url}`;
}

/**
 * What the widget shows after a submit (Gitea openbb-feedback#2): `done`
 * false only while the Gitea issue is still being filed and the widget keeps
 * polling; `final` ends that wait with an answer instead of a spinner.
 * @param {{giteaIssue?: {number: number|null, pending?: boolean, failed?: boolean}|null}|null} response
 * @param {{final?: boolean, error?: Error|null}} [options]
 */
export function submitStatus(response, { final = false, error = null } = {}) {
  if (error) {
    const reason = clean(error.message || String(error), 160) || "unknown error";
    return { done: true, error: true, text: `Feedback not sent: ${reason}` };
  }
  const issue = response?.giteaIssue;
  if (!issue) return { done: true, error: false, text: "Feedback sent" };
  if (Number.isFinite(issue.number)) {
    return { done: true, error: false, text: `Feedback sent: Gitea issue #${issue.number}` };
  }
  if (issue.failed) {
    return {
      done: true,
      error: true,
      text: "Feedback saved, but its Gitea issue could not be filed. It is in the feedback inbox.",
    };
  }
  if (final) {
    return { done: true, error: false, text: "Feedback sent. Its Gitea issue will appear in the feedback inbox." };
  }
  return { done: false, error: false, text: "Feedback sent. Filing the Gitea issue..." };
}
