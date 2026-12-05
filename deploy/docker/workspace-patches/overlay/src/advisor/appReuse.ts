// advisor-demo overlay (deploy/docker/workspace-patches). Not upstream code.
// Which saved dashboard opening an app should reuse (Gitea openbb-feedback#2).
//
// Workspace's Apps page creates a NEW dashboard for an app ("<App> (N)")
// whenever every saved dashboard of that app has been changed, and the
// advisor context header changes a dashboard as soon as it sets its
// parameters. So each open from the Apps page, the app switcher or an
// "open app" link left one more copy in the sidebar. Opening an app now
// reuses the newest saved dashboard made from that app's template whose
// tabs match the template's CURRENT tabs; a new dashboard is created only
// when none exists. A dashboard made from an older layout is never reused.
//
// Pure functions only (no imports), so node's test runner can load this
// file directly: deploy/docker/workspace-patches/tests/appReuse.test.mjs.

export type DashItem = {
  index?: string;
  isFolder?: boolean;
  created_date?: string;
  updated_date?: string;
  data?: {
    name?: string;
    templateId?: string;
    currentTab?: string;
    lastUpdated?: number;
    widgets?: any[];
  };
};

/** Workspace's `slugify` (src/lib/utils/utils.ts) for an app name. */
export function appSlug(name: string): string {
  return String(name ?? "")
    .toLowerCase()
    .trim()
    .replace(/\s/g, "-")
    .replace(/\n/g, "-")
    .replace(/[^\w-]+/g, "");
}

/** True when a dashboard was created from the named app's template (any backend). */
export function isFromApp(item: DashItem | undefined, appName: string): boolean {
  const templateId = item?.data?.templateId;
  return (
    typeof templateId === "string" &&
    templateId.startsWith("custom-") &&
    templateId.endsWith(`-${appSlug(appName)}`)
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

/** Sort key: server creation time, else the client's last-update stamp. */
function age(item: DashItem): string {
  if (item.created_date) return String(item.created_date);
  const stamp = item.data?.lastUpdated;
  return typeof stamp === "number" && Number.isFinite(stamp) ? new Date(stamp).toISOString() : "";
}

/**
 * Index of the newest saved dashboard for which `matches` holds and whose
 * tabs equal `wanted` (when given), or undefined when there is none.
 */
export function newestDashboard(
  items: Record<string, DashItem> | undefined,
  matches: (item: DashItem) => boolean,
  wanted?: string,
): string | undefined {
  const hits = Object.values(items ?? {}).filter(
    (it) =>
      !!it &&
      !it.isFolder &&
      !!it.index &&
      !!it.data &&
      matches(it) &&
      (wanted === undefined || dashboardTabs(it) === wanted),
  );
  hits.sort((a, b) => age(b).localeCompare(age(a)));
  return hits[0]?.index;
}

/** Newest dashboard of a named advisor app with the given tabs (the switcher). */
export function newestAppDashboard(
  items: Record<string, DashItem> | undefined,
  appName: string,
  wanted?: string,
): string | undefined {
  return newestDashboard(items, (it) => isFromApp(it, appName), wanted);
}

/**
 * What the app switcher does for a click on `appName`:
 * - "open" the newest dashboard of the app holding the template's current
 *   tabs (any dashboard of the app when the template is not connected);
 * - "create" one from the template only when the app has none;
 * - "apps" (the Apps page) when the app has none and its backend is not
 *   connected;
 * - "wait" while the saved dashboards have not loaded yet or a create for
 *   this app is still in flight, so a click never makes a duplicate.
 */
export function switchTarget(
  items: Record<string, DashItem> | undefined,
  appName: string,
  template: any | undefined,
  creating = false,
):
  | { kind: "open"; index: string }
  | { kind: "create" }
  | { kind: "apps" }
  | { kind: "wait" } {
  if (creating || !items || Object.keys(items).length === 0) return { kind: "wait" };
  const index = newestAppDashboard(items, appName, template ? templateTabs(template) : undefined);
  if (index) return { kind: "open", index };
  return template ? { kind: "create" } : { kind: "apps" };
}

/**
 * The dashboard `createCustomTemplateTab` should open instead of creating
 * one, for an exact template id ("custom-<source>-<slug>"): the newest
 * dashboard made from it that holds the template's current tabs.
 */
export function reusableTemplateDashboard(
  items: Record<string, DashItem> | undefined,
  templateId: string,
  template: any,
): { index: string; navigateTo: string } | undefined {
  const index = newestDashboard(
    items,
    (it) => it.data?.templateId === templateId,
    templateTabs(template),
  );
  if (!index) return undefined;
  const tab = items?.[index]?.data?.currentTab;
  return { index, navigateTo: `/app/${index}${tab ? `?tab=${encodeURIComponent(tab)}` : ""}` };
}
