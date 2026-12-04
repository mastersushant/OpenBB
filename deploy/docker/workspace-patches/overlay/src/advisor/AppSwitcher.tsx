// advisor-demo overlay (deploy/docker/workspace-patches). Not upstream code.
// App switcher for the three advisor apps (#1487). Workspace has no native
// link between apps: opening an app from the Apps page creates (or reuses an
// untouched) dashboard from its template. This switcher opens the newest
// dashboard already made from the target app's template, and otherwise uses
// the Apps page's own open action (the same createCustomTemplateTab path).
import { useMemo } from "react";
import { useNavigate } from "react-router-dom";
import { useAllTemplates } from "~/hooks/useAllTemplates";
import { useAppStore } from "~/lib/state/app";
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
  data?: { templateId?: string };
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

/** Index of the newest dashboard made from the named app, if any. */
export function newestAppDashboard(
  items: Record<string, DashItem> | undefined,
  appName: string,
): string | undefined {
  const hits = Object.values(items ?? {}).filter(
    (it) => !it?.isFolder && it?.index && isFromApp(it, appName),
  );
  hits.sort((a, b) => String(b.created_date ?? "").localeCompare(String(a.created_date ?? "")));
  return hits[0]?.index;
}

export default function AppSwitcher({ dashboardId }: { dashboardId: string }) {
  const items = useAppStore((s) => s.items) as Record<string, DashItem> | undefined;
  const navigate = useNavigate();
  const templates = useAllTemplates();
  const current = useMemo(
    () => ADVISOR_APPS.find((name) => isFromApp(items?.[dashboardId], name)),
    [items, dashboardId],
  );

  const open = (name: string) => {
    const index = newestAppDashboard(items, name);
    if (index) {
      navigate(`/app/${index}`);
      return;
    }
    const template = templates.find((t: any) => t?.name === name) as any;
    if (template?.onClick) template.onClick();
    else navigate("/app");
  };

  return (
    <div
      className="flex items-center gap-1 text-xs"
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
          onClick={() => current !== name && open(name)}
        >
          {name}
        </button>
      ))}
    </div>
  );
}
