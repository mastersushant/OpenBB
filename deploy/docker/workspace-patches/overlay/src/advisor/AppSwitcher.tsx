// advisor-demo overlay (deploy/docker/workspace-patches). Not upstream code.
// App switcher for the three advisor apps (#1487). Workspace has no native
// link between apps: the Apps page creates a dashboard from an app template,
// or reuses one. This switcher opens the newest dashboard made from the
// target app whose tabs match the app's CURRENT template; only when none
// exists does it create one from that template (the Apps page's own
// createCustomTemplateTab path, which the overlay patch also makes reuse a
// current-layout dashboard: Gitea openbb-feedback#2), so repeated clicks
// never add copies and an older saved layout is never reused.
// Saved dashboards are never modified or deleted.
import { useMemo, useRef } from "react";
import { useNavigate } from "react-router-dom";
import { useAppStore } from "~/lib/state/app";
import { useBackendConnectorStore } from "~/lib/state/backendConnector";
import { createCustomTemplateTab } from "~/lib/utils/createTemplates";
import {
  type DashItem,
  dashboardTabs,
  isFromApp,
  newestAppDashboard,
  switchTarget,
  templateTabs,
} from "./appReuse";

export { dashboardTabs, isFromApp, newestAppDashboard, templateTabs };

export const ADVISOR_APPS = [
  "Personal Financial Advisor",
  "Trading Intelligence",
  "Portfolio Manager",
] as const;

/** The connected backend source and template that publish the named app. */
function findTemplate(sources: any[], name: string): { source: any; template: any } | undefined {
  for (const source of sources ?? []) {
    const template = (source?.templates ?? []).find((t: any) => t?.name === name);
    if (template) return { source, template };
  }
  return undefined;
}

export default function AppSwitcher({ dashboardId }: { dashboardId: string }) {
  const items = useAppStore((s) => s.items) as Record<string, DashItem> | undefined;
  const addTab = useAppStore((s) => (s as any).addTab);
  const sources = useBackendConnectorStore((s) => s.apiSources) as any[];
  const navigate = useNavigate();
  const current = useMemo(
    () => ADVISOR_APPS.find((name) => isFromApp(items?.[dashboardId], name)),
    [items, dashboardId],
  );
  const currentFound = current ? findTemplate(sources, current) : undefined;
  const outdated =
    !!currentFound &&
    dashboardTabs(items?.[dashboardId]) !== templateTabs(currentFound.template);

  // A create runs async (it saves, then navigates): a second click meanwhile
  // must not start another one.
  const creating = useRef(new Set<string>());

  const open = (name: string) => {
    const found = findTemplate(sources, name);
    const target = switchTarget(items, name, found?.template, creating.current.has(name));
    if (target.kind === "open") {
      navigate(`/app/${target.index}`);
      return;
    }
    if (target.kind === "apps") {
      navigate("/app");
      return;
    }
    if (target.kind !== "create" || !found) return;
    creating.current.add(name);
    void createCustomTemplateTab({
      addTab,
      navigate,
      items: items as any,
      template: found.template,
      source: found.source,
      currentDashboard: dashboardId,
      dashboardBehavior: "new",
    }).finally(() => creating.current.delete(name));
  };

  return (
    <div
      className="flex flex-wrap items-center gap-1 text-xs"
      role="group"
      aria-label="Advisor apps"
      data-advisor-overlay="app-switcher"
    >
      <span className="text-light-600 dark:text-light-400">App</span>
      {ADVISOR_APPS.map((name) => (
        <button
          key={name}
          type="button"
          aria-current={current === name ? "page" : undefined}
          data-advisor-app={name}
          className={`h-7 rounded border px-2 ${
            current === name
              ? "border-brand-main bg-brand-main text-white"
              : "border-light-300 dark:border-dark-500"
          }`}
          onClick={() => (current !== name || outdated) && open(name)}
        >
          {name}
        </button>
      ))}
      {outdated && current && (
        <button
          type="button"
          data-advisor-overlay="outdated-layout"
          className="h-7 rounded border border-amber-500 bg-amber-500/20 px-2 font-semibold text-amber-600"
          title="This saved dashboard was made from an older layout of this app. It is kept as is."
          onClick={() => open(current)}
        >
          Older layout: open current
        </button>
      )}
    </div>
  );
}
