// advisor-demo overlay (deploy/docker/workspace-patches). Not upstream code.
// UI state for the advisor context header: Advanced switch, inactivity lock.
import { create } from "zustand";
import { persist } from "zustand/middleware";

/** Tabs whose id starts with this prefix are hidden until Advanced is on. */
export const ADVANCED_TAB_PREFIX = "pfa-adv-";

export const isAdvancedTab = (tabId?: string | null) =>
  typeof tabId === "string" && tabId.startsWith(ADVANCED_TAB_PREFIX);

export const DEFAULT_LOCK_MINUTES = 15;

type AdvisorUi = {
  advanced: boolean;
  lockMinutes: number;
  locked: boolean;
  setAdvanced: (advanced: boolean) => void;
  setLockMinutes: (minutes: number) => void;
  setLocked: (locked: boolean) => void;
};

export const useAdvisorUi = create<AdvisorUi>()(
  persist(
    (set) => ({
      advanced: false,
      lockMinutes: DEFAULT_LOCK_MINUTES,
      locked: false,
      setAdvanced: (advanced) => set({ advanced }),
      setLockMinutes: (minutes) =>
        set({
          lockMinutes: Number.isFinite(minutes)
            ? Math.min(Math.max(minutes, 0.1), 240)
            : DEFAULT_LOCK_MINUTES,
        }),
      setLocked: (locked) => set({ locked }),
    }),
    { name: "advisor-ui", version: 1 },
  ),
);
