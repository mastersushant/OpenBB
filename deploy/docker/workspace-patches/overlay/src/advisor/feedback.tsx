// advisor-demo overlay (deploy/docker/workspace-patches). Not upstream code.
//
// In-app feedback (#1490). The "Feedback" button in the context header
// loads the SitePing widget from the feedback service (same origin,
// /feedback/widget.js, built in deploy/docker/siteping) and enters its
// annotation mode: the user points at an element and writes a note, then
// reviews exactly what will be sent before it goes.
//
// This file only gives the widget stable identifiers to work with:
//   * every widget root ([data-widget-id], the grid item Workspace renders)
//     gets data-feedback-anchor="widget:<id>" (SitePing anchors on it) and
//     data-siteping-ignore="true" (SitePing then keeps no text from inside
//     widgets: table contents and amounts never enter a report);
//   * window.__openbbFeedbackHost answers which app, dashboard, tab and
//     context-header values the page shows, and a widget's definition id and
//     name, from the Workspace store (ids and labels only), and the
//     feedback reporter token (PR #1491 F2): seed_workspace.py saves it as
//     the X-OpenBB-Feedback-Token header of the Advisor Demo connection, so
//     only a logged-in Workspace session can read it. The gateway strips that
//     header before the advisor-demo backend.
import { useEffect } from "react";
import { useAppStore } from "~/lib/state/app";
import { useBackendConnectorStore } from "~/lib/state/backendConnector";
import { ADVISOR_APPS, isFromApp } from "./AppSwitcher";

export const FEEDBACK_SCRIPT = "/feedback/widget.js";
export const REPORTER_HEADER = "X-OpenBB-Feedback-Token";
const HEADER_PARAMS = ["household_id", "account_scope", "as_of", "scenario", "symbol", "group_by"];

/** Mark every widget root so annotations anchor on it and keep no text from it. */
export function tagWidgetRoots(root: ParentNode = document): void {
  for (const el of Array.from(root.querySelectorAll<HTMLElement>("[data-widget-id]"))) {
    const id = el.getAttribute("data-widget-id");
    if (!id) continue;
    if (el.getAttribute("data-feedback-anchor") !== `widget:${id}`) {
      el.setAttribute("data-feedback-anchor", `widget:${id}`);
    }
    if (el.getAttribute("data-siteping-ignore") !== "true") el.setAttribute("data-siteping-ignore", "true");
  }
}

let loading: Promise<void> | null = null;

/** Load the feedback widget once (a module script from the feedback service). */
export function loadFeedbackWidget(): Promise<void> {
  if ((window as any).OpenBBFeedback) return Promise.resolve();
  loading ??= new Promise<void>((resolve, reject) => {
    const script = document.createElement("script");
    script.type = "module";
    script.src = FEEDBACK_SCRIPT;
    script.onload = () => resolve();
    script.onerror = () => {
      loading = null;
      script.remove();
      reject(new Error("feedback service unavailable"));
    };
    document.head.append(script);
  });
  return loading;
}

function pageInfo(dashboardId: string) {
  const item = (useAppStore.getState().items as any)?.[dashboardId];
  const header: Record<string, string> = {};
  for (const g of (item?.data?.groups ?? []) as any[]) {
    if (g?.type === "param" && HEADER_PARAMS.includes(g.groupById) && g.value != null) {
      header[g.groupById] = String(g.value);
    }
  }
  return {
    app: ADVISOR_APPS.find((name) => isFromApp(item, name)) ?? null,
    dashboardId,
    tabId: new URLSearchParams(window.location.search).get("tab"),
    header,
  };
}

/** The reporter token from the saved connections (never logged or shown). */
export function reporterToken(): string | null {
  const sources = (useBackendConnectorStore.getState().apiSources ?? []) as any[];
  for (const source of sources) {
    for (const h of (source?.endpointHeaders ?? []) as any[]) {
      if (h?.key === REPORTER_HEADER && typeof h.value === "string" && h.value) return h.value;
    }
  }
  return null;
}

function widgetInfo(dashboardId: string, uuid: string) {
  const item = (useAppStore.getState().items as any)?.[dashboardId];
  const widget = ((item?.data?.widgets ?? []) as any[]).find((w) => w?.id === uuid);
  return widget ? { widgetId: widget.widgetId ?? null, name: widget.name ?? null } : null;
}

export default function FeedbackButton({ dashboardId }: { dashboardId: string }) {
  useEffect(() => {
    (window as any).__openbbFeedbackHost = {
      page: () => pageInfo(dashboardId),
      widget: (uuid: string) => widgetInfo(dashboardId, uuid),
      reporterToken,
    };
    tagWidgetRoots();
    let queued = false;
    const observer = new MutationObserver(() => {
      if (queued) return;
      queued = true;
      requestAnimationFrame(() => {
        queued = false;
        tagWidgetRoots();
      });
    });
    observer.observe(document.body, { childList: true, subtree: true });
    // Load early so the first click annotates at once; failures are quiet
    // (the button retries and says so). Reporters cannot list earlier
    // reports (PR #1491 F2), so the widget shows no markers.
    void loadFeedbackWidget().catch(() => {});
    return () => observer.disconnect();
  }, [dashboardId]);

  return (
    <button
      type="button"
      className="h-7 rounded border border-brand-main px-2 font-medium text-brand-main"
      data-advisor-overlay="feedback"
      title="Point at the part of the screen your feedback is about. You review what is sent before it goes."
      onClick={() =>
        loadFeedbackWidget().then(
          () => (window as any).OpenBBFeedback?.annotate(),
          () => window.alert("The feedback service is not reachable right now."),
        )
      }
    >
      Feedback
    </button>
  );
}
