// advisor-demo overlay (deploy/docker/workspace-patches). Not upstream code.
//
// Context header for the Personal Financial Advisor app. It renders only on
// dashboards whose parameter groups include `household_id`, and:
//   * sets household, account scope, as-of date, scenario and symbol ONCE for
//     the whole app by writing the app's linked parameter groups (the same
//     store action a widget's own param control uses);
//   * hides the numbered parameter-group badges in every widget header;
//   * holds the Advanced switch that shows or hides tabs whose id starts with
//     ADVANCED_TAB_PREFIX;
//   * holds the privacy display controls: hide-amounts (a per-device
//     preference in localStorage, see amounts.ts; ON by default below 1024 px)
//     and an inactivity lock (default 15 minutes) that blurs the screen until
//     unlocked;
//   * drives the REAL widgets' own params through REAL_TARGETS: household ->
//     owner, account scope -> account, as-of -> snapshot_date, symbol ->
//     symbol. Owner and account options come from the real backend's options
//     endpoints at runtime (never stored in the app); the default owner is the
//     first one that endpoint returns;
//   * defaults the as-of date to the latest position snapshot
//     (/portfolio/get_snapshot_dates) when the current as-of has none.
// Requests to a real backend carry the headers of the connection whose URL is
// the longest prefix of the request URL (gateway backends share one origin).
// Hide-amounts and the lock are display controls, not authorization.
import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { useSearchParams } from "react-router-dom";
import { useAppStore } from "~/lib/state/app";
import { useBackendConnectorStore } from "~/lib/state/backendConnector";
import { currentHidden, applyHidden, setChoice } from "./amounts";
import AppSwitcher from "./AppSwitcher";
import FeedbackButton from "./feedback";
import { ADVANCED_TAB_PREFIX, isAdvancedTab, useAdvisorUi } from "./store";

const MARKER_PARAM = "household_id";
const CONTROLS: { param: string; label: string }[] = [
  { param: "household_id", label: "Household" },
  { param: "account_scope", label: "Accounts" },
  { param: "as_of", label: "As of" },
  { param: "scenario", label: "Scenario" },
  { param: "symbol", label: "Symbol" },
  // Portfolio Manager only (#1487): rendered where the app links a group_by group.
  { param: "group_by", label: "Group by" },
];
// Header param -> the real widgets' own param name (Portfolio backend :6902).
const REAL_TARGETS: Record<string, string> = {
  household_id: "owner",
  account_scope: "account",
  as_of: "snapshot_date",
  symbol: "symbol",
};
// The Workspace keys an endpoint-param group by its options endpoint's last
// path segment (e.g. /portfolio/get_owners -> "get_owners"), not by the param
// name, so match either form (#1486).
const REAL_GROUP_IDS: Record<string, string[]> = {
  owner: ["owner", "get_owners"],
  account: ["account", "get_accounts"],
  symbol: ["symbol", "get_symbols"],
};
function isRealGroupId(groupById: unknown, target: string): boolean {
  return (REAL_GROUP_IDS[target] ?? [target]).includes(String(groupById ?? ""));
}
// Account scope -> words that identify such an account in its option label.
const SCOPE_WORDS: Record<string, RegExp> = {
  taxable: /individual|joint|brokerage|taxable/i,
  retirement: /ira|401|403|roth|retire|pension/i,
  cash: /cash|checking|savings|money market/i,
};
const ACTIVITY_EVENTS = ["pointerdown", "pointermove", "keydown", "wheel", "touchstart"];
// Portfolio backend route listing position snapshot dates, newest first.
const SNAPSHOT_DATES_ENDPOINT = "/portfolio/get_snapshot_dates";
const BADGE_CSS =
  "#workarea ._group-dropdown-trigger{display:none!important}" +
  "#workarea .advisor-context-header ._group-dropdown-trigger{display:flex!important}";

type Option = { label: string; value: string };
type ParamGroup = { id: string; type: string; groupById: string; value: unknown };

function toOptions(body: unknown): Option[] {
  if (!Array.isArray(body)) return [];
  return body
    .map((o: any) =>
      o && typeof o === "object"
        ? { label: String(o.label ?? o.value ?? ""), value: String(o.value ?? "") }
        : { label: String(o), value: String(o) },
    )
    .filter((o) => o.value !== "");
}

/**
 * Resolve an endpoint against a connection URL the way the Workspace does
 * (createURLString): absolute URLs stay, anything else is appended to the
 * connection URL, keeping its path prefix (the HTTPS gateway serves every
 * backend under a path such as /portfolio-api, #1486 F1).
 */
export function resolveEndpoint(endpoint: string, sourceUrl: string): URL {
  if (/^https?:\/\//i.test(endpoint)) return new URL(endpoint);
  const base = String(sourceUrl ?? "").replace(/\/+$/, "");
  return new URL(`${base}/${String(endpoint).replace(/^\/+/, "")}`);
}

/**
 * The connection that serves `url`: the one whose URL is the longest prefix
 * of it. All gateway backends share one origin, so matching by origin would
 * send one backend's bearer token to another (#1486 F1).
 */
export function sourceServing<T extends { url?: string }>(url: URL, sources: T[]): T | undefined {
  const target = url.href.replace(/\/+$/, "");
  let best: T | undefined;
  let bestLen = -1;
  for (const s of sources) {
    const prefix = String(s?.url ?? "").replace(/\/+$/, "");
    if (!prefix) continue;
    const hit = target === prefix || target.startsWith(`${prefix}/`) || target.startsWith(`${prefix}?`);
    if (hit && prefix.length > bestLen) {
      best = s;
      bestLen = prefix.length;
    }
  }
  return best;
}

/** GET `url` with the headers of the connection that serves it. */
async function fetchWithSourceAuth(url: URL, fallback: any): Promise<unknown> {
  const sources = useBackendConnectorStore.getState().apiSources ?? [];
  // A widget placed from another backend keeps its own backend's auth.
  const server: any = sourceServing(url, sources as any[]) ?? fallback;
  const headers: Record<string, string> = {};
  for (const h of server?.endpointHeaders ?? []) {
    if (h?.location === "query") url.searchParams.set(h.key, h.value);
    else if (h?.key) headers[h.key] = h.value;
  }
  try {
    const resp = await fetch(url.toString(), { headers });
    return resp.ok ? await resp.json() : null;
  } catch {
    return null;
  }
}

/** The connection whose widgets declare `paramName` as an endpoint param. */
function findRealParam(paramName: string): { source: any; def: any } | null {
  const sources = useBackendConnectorStore.getState().apiSources ?? [];
  for (const source of sources) {
    for (const widget of Object.values(source?.widgets ?? {}) as any[]) {
      const flat = ((widget?.params ?? []) as any[]).flat();
      const def = flat.find(
        (p: any) => p?.paramName === paramName && p?.type === "endpoint" && p?.optionsEndpoint,
      );
      if (def) return { source, def };
    }
  }
  return null;
}

/** Fetch a real endpoint param's options from the backend that serves it. */
async function fetchRealOptions(paramName: string): Promise<Option[]> {
  const found = findRealParam(paramName);
  if (!found) return [];
  // The Workspace stores optionsEndpoint as an absolute URL once the backend
  // is loaded; a relative one resolves against the source URL.
  const url = resolveEndpoint(String(found.def.optionsEndpoint), String(found.source.url ?? ""));
  return toOptions(await fetchWithSourceAuth(url, found.source));
}

/**
 * Position snapshot dates (newest first) from the connection that serves the
 * real owner param, i.e. the Portfolio backend (#1486).
 */
async function fetchSnapshotDates(): Promise<string[]> {
  const found = findRealParam("owner");
  if (!found) return [];
  const url = resolveEndpoint(SNAPSHOT_DATES_ENDPOINT, String(found.source.url ?? ""));
  return toOptions(await fetchWithSourceAuth(url, found.source)).map((o) => o.value);
}

/** Latest snapshot when the current as-of has none (else null: keep it). */
export function defaultAsOf(current: string, snapshots: string[]): string | null {
  if (!snapshots.length) return null;
  if (current && snapshots.includes(current)) return null;
  return snapshots[0] ?? null;
}

/** The real value a header value maps to (owners/accounts loaded at runtime). */
export function mapToReal(
  param: string,
  value: string,
  ctx: { households: Option[]; owners: Option[]; accounts: Option[] },
): string {
  if (param === "household_id") {
    const index = Math.max(
      0,
      ctx.households.findIndex((h) => h.value === value),
    );
    return (ctx.owners[index] ?? ctx.owners[0])?.value ?? "";
  }
  if (param === "account_scope") {
    const words = SCOPE_WORDS[value];
    if (!words) return ""; // "all": no account filter
    return ctx.accounts.find((a) => words.test(a.label))?.value ?? "";
  }
  return value;
}

export default function AdvisorContextHeader({ dashboardId }: { dashboardId: string }) {
  const data = useAppStore((s) => s.items?.[dashboardId]?.data) as any;
  const [searchParams, setSearchParams] = useSearchParams();
  const { advanced, setAdvanced, lockMinutes, setLockMinutes, locked, setLocked } =
    useAdvisorUi();

  const groups = useMemo(
    () =>
      ((data?.groups ?? []) as ParamGroup[]).filter((g) => g?.type === "param"),
    [data?.groups],
  );
  const groupOf = useCallback(
    (param: string) => groups.find((g) => g.groupById === param),
    [groups],
  );
  const active = Boolean(groupOf(MARKER_PARAM));

  const paramDefs = useMemo(() => {
    const defs: Record<string, any> = {};
    for (const widget of (data?.widgets ?? []) as any[]) {
      for (const p of widget?.params ?? []) {
        const name = p?.paramName;
        if (!name || (defs[name] && defs[name].options?.length)) continue;
        defs[name] = p;
      }
    }
    return defs;
  }, [data?.widgets]);

  const [owners, setOwners] = useState<Option[]>([]);
  const [accounts, setAccounts] = useState<Option[]>([]);
  const hasRealGroup = useCallback(
    (name: string) =>
      ((data?.groups ?? []) as any[]).some(
        (g) => g?.type === "endpointParam" && isRealGroupId(g.groupById, name),
      ),
    [data?.groups],
  );
  const wantsOwners = hasRealGroup("owner");
  const wantsAccounts = hasRealGroup("account");
  // Connections load before their widgets.json, so an early lookup finds no
  // options endpoint and returns []. Wait until the backend that serves the
  // owner/account params has its widgets (#1486), then fetch once.
  const realOptionsReady = useBackendConnectorStore((s) =>
    (s.apiSources ?? []).some((source: any) =>
      Object.values(source?.widgets ?? {}).some((widget: any) =>
        ((widget?.params ?? []) as any[])
          .flat()
          .some(
            (p: any) =>
              p?.type === "endpoint" && p?.optionsEndpoint && p?.paramName === "owner",
          ),
      ),
    ),
  );
  useEffect(() => {
    if (!active || !realOptionsReady) return;
    let live = true;
    if (wantsOwners) void fetchRealOptions("owner").then((o) => live && setOwners(o));
    if (wantsAccounts)
      void fetchRealOptions("account").then((o) => live && setAccounts(o));
    return () => {
      live = false;
    };
  }, [active, realOptionsReady, wantsOwners, wantsAccounts]);

  // Default the as-of date to the latest position snapshot when the current
  // one has no snapshot (the app's shipped default usually has none, so
  // Positions showed 0 rows). Checked once per dashboard open; a date the
  // user picks that has a snapshot is kept (#1486).
  const asOfChecked = useRef<string | null>(null);
  const hasAsOf = Boolean(groupOf("as_of"));
  useEffect(() => {
    if (!active || !realOptionsReady || !hasAsOf || asOfChecked.current === dashboardId) return;
    asOfChecked.current = dashboardId;
    void fetchSnapshotDates().then((dates) => {
      if (asOfChecked.current !== dashboardId) return;
      const groups = (useAppStore.getState().items?.[dashboardId]?.data as any)?.groups ?? [];
      const group = (groups as ParamGroup[]).find(
        (g) => g?.type === "param" && g.groupById === "as_of",
      );
      const next = defaultAsOf(String(group?.value ?? ""), dates);
      if (next) setParamRef.current("as_of", next);
    });
  }, [active, realOptionsReady, hasAsOf, dashboardId]);

  // Write the header value onto the real widgets' own params (REAL_TARGETS).
  const syncReal = useCallback(
    (param: string, value: string) => {
      const target = REAL_TARGETS[param];
      if (!target) return;
      const store = useAppStore.getState();
      const real = mapToReal(param, value, {
        households: (paramDefs.household_id?.options ?? []) as Option[],
        owners,
        accounts,
      });
      for (const g of (data?.groups ?? []) as any[]) {
        const isReal =
          isRealGroupId(g?.groupById, target) &&
          (g.type === "endpointParam" || (g.type === "param" && target !== param));
        if (isReal && g.value !== real) {
          store.updateGroup(dashboardId, g.id, { ...g, value: real });
        }
      }
    },
    [dashboardId, data?.groups, paramDefs, owners, accounts],
  );

  const setParam = useCallback(
    (param: string, value: string) => {
      const store = useAppStore.getState();
      const group = groupOf(param);
      if (group && group.value !== value) {
        store.updateGroup(dashboardId, group.id, { ...group, value } as any);
      }
      syncReal(param, value);
      if (param !== "symbol") return;
      // Real widgets with a ticker-type symbol param are linked through ticker
      // groups (value is a ticker object); keep them on the header's symbol.
      for (const g of (data?.groups ?? []) as any[]) {
        if (g?.type === "ticker" && g.value?.symbol !== value) {
          store.updateGroup(dashboardId, g.id, {
            ...g,
            value: { ...(g.value ?? {}), symbol: value, id: value },
          });
        }
      }
    },
    [dashboardId, groupOf, data?.groups, syncReal],
  );
  const setParamRef = useRef(setParam);
  setParamRef.current = setParam;

  // Align the real widgets with the header once the dashboard (and the real
  // owner/account options) load: the default owner is the first available.
  const headerValues = CONTROLS.map((c) => String(groupOf(c.param)?.value ?? "")).join(
    "|",
  );
  useEffect(() => {
    if (!active) return;
    for (const c of CONTROLS) {
      const value = groupOf(c.param)?.value;
      if (typeof value === "string" && value) setParam(c.param, value);
    }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [active, headerValues, owners, accounts]);

  // Hide the per-widget numbered group badges while the header is shown.
  useEffect(() => {
    if (!active) return;
    const style = document.createElement("style");
    style.dataset.advisorOverlay = "badges";
    style.textContent = BADGE_CSS;
    document.head.appendChild(style);
    return () => style.remove();
  }, [active]);

  // Hide amounts: a per-device preference (amounts.ts), never dashboard state.
  const [hidden, setHidden] = useState(currentHidden);
  useEffect(() => {
    if (!active) return;
    const apply = () => {
      const next = currentHidden();
      setHidden(next);
      applyHidden(next);
    };
    apply();
    window.addEventListener("resize", apply);
    return () => window.removeEventListener("resize", apply);
  }, [active]);

  // Leave an Advanced tab when the switch is turned off.
  const tabs = useMemo(() => {
    const nav = ((data?.widgets ?? []) as any[]).find(
      (w) => w?.widgetId === "navigation_bar",
    );
    return (nav?.storage?.tabs ?? []) as { id: string; name: string }[];
  }, [data?.widgets]);
  const currentTab = searchParams.get("tab");
  useEffect(() => {
    if (!active || advanced || !isAdvancedTab(currentTab)) return;
    const first = tabs.find((t) => !isAdvancedTab(t.id));
    if (first) setSearchParams({ tab: first.id });
  }, [active, advanced, currentTab, tabs, setSearchParams]);

  // Inactivity lock.
  const lastActivity = useRef(Date.now());
  useEffect(() => {
    if (!active) return;
    const touch = () => {
      lastActivity.current = Date.now();
    };
    for (const e of ACTIVITY_EVENTS) window.addEventListener(e, touch, { passive: true });
    const timer = window.setInterval(() => {
      const idleMs = Date.now() - lastActivity.current;
      if (!useAdvisorUi.getState().locked && idleMs >= lockMinutes * 60_000) {
        setLocked(true);
      }
    }, 5_000);
    return () => {
      for (const e of ACTIVITY_EVENTS) window.removeEventListener(e, touch);
      window.clearInterval(timer);
    };
  }, [active, lockMinutes, setLocked]);

  const [minutesDraft, setMinutesDraft] = useState(String(lockMinutes));
  useEffect(() => setMinutesDraft(String(lockMinutes)), [lockMinutes]);

  if (!active) return null;

  // The Advanced switch only matters on an app that has Advanced tabs (#1487);
  // tabs live in the dashboard's navigation-bar widget storage.
  const hasAdvancedTabs = ((data?.widgets ?? []) as any[]).some((w) =>
    ((w?.storage?.tabs ?? []) as any[]).some((t) => isAdvancedTab(t?.id)),
  );

  const scenario = String(groupOf("scenario")?.value ?? "baseline");
  const select = (param: string, label: string) => {
    const group = groupOf(param);
    if (!group) return null;
    const def = paramDefs[param] ?? {};
    const value = String(group.value ?? "");
    const options = (def.options ?? []) as Option[];
    const common =
      "h-7 rounded border border-light-300 dark:border-dark-500 bg-white dark:bg-[#212126] px-1.5 text-sm";
    return (
      <label key={param} className="flex items-center gap-1.5 text-xs">
        <span className="text-light-600 dark:text-light-400">{label}</span>
        {def.type === "date" ? (
          <input
            type="date"
            aria-label={label}
            className={common}
            value={value}
            onChange={(e) => setParam(param, e.target.value)}
          />
        ) : options.length ? (
          <select
            aria-label={label}
            className={common}
            value={value}
            onChange={(e) => setParam(param, e.target.value)}
          >
            {options.map((o) => (
              <option key={String(o.value)} value={String(o.value)}>
                {o.label}
              </option>
            ))}
          </select>
        ) : (
          <input
            aria-label={label}
            className={`${common} w-24`}
            defaultValue={value}
            onBlur={(e) => setParam(param, e.target.value)}
          />
        )}
      </label>
    );
  };

  const toggleAmounts = () => {
    const next = !hidden;
    setChoice(next); // this user, this browser only
    setHidden(next);
  };

  return (
    <>
      <div
        className="advisor-context-header lg:mx-3 mb-2 mt-1 flex flex-wrap items-center gap-x-4 gap-y-2 rounded dark:bg-[#151518] bg-white shadow-xs px-3 py-2"
        data-advisor-overlay="context-header"
      >
        <AppSwitcher dashboardId={dashboardId} />
        <FeedbackButton dashboardId={dashboardId} />
        <span className="text-sm font-semibold">Context</span>
        {CONTROLS.map((c) => select(c.param, c.label))}
        {scenario !== "baseline" && (
          <span className="rounded bg-amber-500/20 px-1.5 py-0.5 text-xs font-semibold text-amber-600">
            HYPOTHETICAL
          </span>
        )}
        <div className="ml-auto flex flex-wrap items-center gap-3 text-xs">
          <button
            type="button"
            className="h-7 rounded border border-light-300 dark:border-dark-500 px-2"
            aria-pressed={hidden}
            data-advisor-amounts={hidden ? "hidden" : "shown"}
            title="Display preference for this device and browser only"
            onClick={toggleAmounts}
          >
            {hidden ? "Amounts hidden" : "Amounts shown"}
          </button>
          <label className="flex items-center gap-1">
            Lock after
            <input
              aria-label="Inactivity lock minutes"
              className="h-7 w-12 rounded border border-light-300 dark:border-dark-500 bg-transparent px-1"
              value={minutesDraft}
              onChange={(e) => setMinutesDraft(e.target.value)}
              onBlur={() => setLockMinutes(Number(minutesDraft))}
            />
            min
          </label>
          <button
            type="button"
            className="h-7 rounded border border-light-300 dark:border-dark-500 px-2"
            onClick={() => setLocked(true)}
          >
            Lock now
          </button>
          {hasAdvancedTabs && (
            <label className="flex items-center gap-1.5 font-medium">
              <input
                type="checkbox"
                role="switch"
                aria-label="Advanced"
                checked={advanced}
                onChange={(e) => setAdvanced(e.target.checked)}
              />
              Advanced
            </label>
          )}
          <span
            className="text-light-600 dark:text-light-400"
            title={`Tabs with id prefix ${ADVANCED_TAB_PREFIX} are hidden until Advanced is on.`}
          >
            Hide-amounts and lock are display controls, not authorization.
          </span>
        </div>
      </div>
      {locked && (
        <div
          className="fixed inset-0 z-[9999] flex items-center justify-center bg-black/40 backdrop-blur-xl"
          data-advisor-overlay="lock"
          role="dialog"
          aria-modal="true"
          aria-label="Screen locked"
        >
          <div className="max-w-sm rounded-lg bg-white dark:bg-[#212126] p-6 text-center shadow-lg">
            <div className="mb-2 text-lg font-semibold">Locked</div>
            <p className="mb-4 text-sm text-light-600 dark:text-light-400">
              Amounts are blurred after {lockMinutes} min of inactivity. This is a
              display control, not authorization: anyone with this session can
              unlock it. Sign out to end the session.
            </p>
            <button
              type="button"
              className="rounded bg-brand-main px-4 py-1.5 text-sm font-medium text-white"
              onClick={() => {
                lastActivity.current = Date.now();
                setLocked(false);
              }}
            >
              Unlock
            </button>
          </div>
        </div>
      )}
    </>
  );
}
