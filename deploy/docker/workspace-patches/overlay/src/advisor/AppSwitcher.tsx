// advisor-demo overlay (deploy/docker/workspace-patches). Not upstream code.
// App switcher for the three advisor apps (#1487). Workspace has no native
// link between apps: the Apps page creates a dashboard from an app template,
// or reuses one. This switcher opens the newest dashboard made from the
// target app whose tabs match the app's CURRENT template; when none exists it
// creates one from that template (the Apps page's own createCustomTemplateTab
// path, always as a new dashboard), so an older saved layout is never reused.
// Saved dashboards are never modified or deleted.
import { useMemo } from "react";
import { useNavigate } from "react-router-dom";
import { useAppStore } from "~/lib/state/app";
import { useBackendConnectorStore } from "~/lib/state/backendConnector";
import { createCustomTemplateTab } from "~/lib/utils/createTemplates";
import { slugify } from "~/lib/utils/utils";

export const ADVISOR_APPS = [
  "Personal Financial Advisor",
  "Trading Intelligence",
  "Portfolio Manager",
] as const;

type DashItem = {
  index?: string;
  isFolder?: boolean;
  created_date?: string;
  data?: { templateId?: string; widgets?: any[] };
};

/** True when a dashboard was created from the named app's template. */
export function isFromApp(item: DashItem | undefined, appName: string): boolean {
  const templateId = item?.data?.templateId;
  return (
    typeof templateId === "string" &&
    templateId.startsWith("custom-") &&
    templateId.endsWith(`-${slugify(appName)}`)
  );
}

/** Sorted tab ids a saved dashboard holds (navigation widget storage). */
export function dashboardTabs(item: DashItem | undefined): string {
  const ids = new Set<string>();
  for (const w of item?.data?.widgets ?? []) {
    for (const t of w?.storage?.tabs ?? []) if (t?.id) ids.add(String(t.id));
  }
  return [...ids].sort().join("|");
}

/** Sorted tab ids of an app template from apps.json. */
export function templateTabs(template: any): string {
  return Object.keys(template?.tabs ?? {}).sort().join("|");
}

/** The connected backend source and template that publish the named app. */
function findTemplate(sources: any[], name: string): { source: any; template: any } | undefined {
  for (const source of sources ?? []) {
    const template = (source?.templates ?? []).find((t: any) => t?.name === name);
    if (template) return { source, template };
  }
  return undefined;
}

/** Index of the newest dashboard of the app whose tabs match `wanted`. */
export function newestAppDashboard(
  items: Record<string, DashItem> | undefined,
  appName: string,
  wanted?: string,
): string | undefined {
  const hits = Object.values(items ?? {}).filter(
    (it) =>
      !it?.isFolder &&
      it?.index &&
      isFromApp(it, appName) &&
      (!wanted || dashboardTabs(it) === wanted),
  );
  hits.sort((a, b) => String(b.created_date ?? "").localeCompare(String(a.created_date ?? "")));
  return hits[0]?.index;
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

  const open = (name: string) => {
    const found = findTemplate(sources, name);
    const index = newestAppDashboard(items, name, found ? templateTabs(found.template) : undefined);
    if (index) {
      navigate(`/app/${index}`);
      return;
    }
    if (!found) {
      navigate("/app");
      return;
    }
    void createCustomTemplateTab({
      addTab,
      navigate,
      items: items as any,
      template: found.template,
      source: found.source,
      currentDashboard: dashboardId,
      dashboardBehavior: "new",
    });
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
