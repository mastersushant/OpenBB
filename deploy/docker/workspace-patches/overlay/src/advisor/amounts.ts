// advisor-demo overlay (deploy/docker/workspace-patches). Not upstream code.
//
// Hide-amounts is a per-device, per-browser DISPLAY preference, never shared
// dashboard state (a dashboard param group would sync a tablet's choice to the
// desktop). It lives in localStorage keyed by the signed-in user:
//   * no explicit choice on this device: hidden below 1024 px, shown at or
//     above 1024 px (re-evaluated on resize);
//   * an explicit toggle on this device overrides that default here only.
// The mock widgets mask amounts server-side from their `hide_amounts` query
// param. That param is no longer linked to any group, so the overlay rewrites
// it on the way out (window.fetch) and asks Workspace to refetch on change.
// This is a display control, not authorization.
import { useAuthStore } from "~/lib/state/auth";
import { triggerCustomEvent } from "~/lib/utils/utils";

export const NARROW_MAX_WIDTH = 1024; // tablet and phone
export const AMOUNTS_PARAM = "hide_amounts";
const KEY_PREFIX = "advisor-hide-amounts:";

type Choice = "hide" | "show";

export const defaultHidden = (width: number) => width < NARROW_MAX_WIDTH;

export const resolveHidden = (choice: Choice | null, width: number) =>
  choice ? choice === "hide" : defaultHidden(width);

function userKey(): string {
  let id = "";
  try {
    const user = (useAuthStore.getState() as any)?.user;
    id = String(user?.uuid || user?.email || "");
  } catch {
    /* auth store not ready: fall back to a per-browser key */
  }
  return KEY_PREFIX + (id || "anonymous");
}

export function readChoice(): Choice | null {
  try {
    const value = window.localStorage.getItem(userKey());
    return value === "hide" || value === "show" ? value : null;
  } catch {
    return null; // private mode or blocked storage: the default applies
  }
}

export function writeChoice(choice: Choice) {
  try {
    window.localStorage.setItem(userKey(), choice);
  } catch {
    /* private mode or blocked storage: the choice lasts for this page only */
  }
}

let hidden = false;
let sessionChoice: Choice | null = null;

/** Current effective value on this device (choice, else width default). */
export function currentHidden(): boolean {
  const choice = readChoice() ?? sessionChoice;
  return resolveHidden(choice, window.innerWidth);
}

/** Rewrites `hide_amounts` in a widget request URL to this device's value. */
export function rewriteAmountsUrl(url: string, hide: boolean): string {
  if (!url.includes(`${AMOUNTS_PARAM}=`)) return url;
  try {
    const parsed = new URL(url, window.location.href);
    parsed.searchParams.set(AMOUNTS_PARAM, hide ? "hide" : "show");
    return parsed.toString();
  } catch {
    return url;
  }
}

/** Apply a new effective value; refetch widgets only when it changed. */
export function applyHidden(next: boolean) {
  if (next === hidden) return;
  hidden = next;
  triggerCustomEvent("refreshQuery" as any);
}

/** An explicit toggle on this device: stored for this user and browser only. */
export function setChoice(hide: boolean) {
  const choice: Choice = hide ? "hide" : "show";
  sessionChoice = choice;
  writeChoice(choice);
  applyHidden(hide);
}

function install() {
  if (typeof window === "undefined" || (window as any).__advisorAmountsFetch) return;
  (window as any).__advisorAmountsFetch = true;
  hidden = currentHidden();
  const original = window.fetch.bind(window);
  window.fetch = (input: RequestInfo | URL, init?: RequestInit) => {
    if (typeof input === "string" || input instanceof URL) {
      const rewritten = rewriteAmountsUrl(String(input), hidden);
      if (rewritten !== String(input)) return original(rewritten, init);
    }
    return original(input, init);
  };
}

// Installed at import time so the first widget fetches already carry this
// device's value (the header mounts in the same render as the grid).
install();
