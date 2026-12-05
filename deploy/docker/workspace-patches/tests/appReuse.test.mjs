// node --test deploy/docker/workspace-patches/tests/appReuse.test.mjs
//
// Reuse rules for opening an advisor app (Gitea openbb-feedback#2): the app
// switcher and createCustomTemplateTab (0004-reuse-app-dashboard.patch) open
// the newest current-layout dashboard of an app and create one only when
// none exists. Node >= 22.18 loads the .ts module by stripping its types.
import assert from "node:assert/strict";
import { describe, it } from "node:test";
import {
  appSlug,
  dashboardTabs,
  isFromApp,
  newestAppDashboard,
  reusableTemplateDashboard,
  switchTarget,
  templateTabs,
} from "../overlay/src/advisor/appReuse.ts";

const SOURCE = "0f7519f8-474d-5827-b254-95f48c33cd94";
const PFA = "Personal Financial Advisor";
const TEMPLATE = { name: PFA, tabs: { overview: {}, accounts: {}, tax: {} } };
const TEMPLATE_ID = `custom-${SOURCE}-personal-financial-advisor`;

function dash(index, { created, tabs, templateId = TEMPLATE_ID, name = PFA, currentTab } = {}) {
  return {
    index,
    isFolder: false,
    created_date: created,
    data: {
      name,
      templateId,
      currentTab,
      widgets: [{ i: "navigation_bar", storage: { tabs: tabs.map((id) => ({ id })) } }],
    },
  };
}

// The live state the owner reported: one older layout and three copies.
const ITEMS = {
  root: { index: "root", isFolder: true, children: ["old", "c2", "c3", "c4", "ti"] },
  old: dash("old", { created: "2026-12-03T22:11:52Z", tabs: ["overview", "accounts", "tax", "pfa-adv-x"] }),
  c2: dash("c2", { created: "2026-12-04T06:53:45Z", tabs: ["tax", "overview", "accounts"], name: `${PFA} (2)` }),
  c4: dash("c4", { created: "2026-12-04T07:16:27Z", tabs: ["accounts", "overview", "tax"], name: `${PFA} (4)`, currentTab: "tax" }),
  c3: dash("c3", { created: "2026-12-04T07:15:39Z", tabs: ["overview", "tax", "accounts"], name: `${PFA} (3)` }),
  ti: dash("ti", {
    created: "2026-12-05T00:00:00Z",
    tabs: ["overview", "accounts", "tax"],
    templateId: `custom-${SOURCE}-trading-intelligence`,
    name: "Trading Intelligence",
  }),
};

describe("app dashboard reuse", () => {
  it("matches Workspace's slugify and the template id suffix", () => {
    assert.equal(appSlug(PFA), "personal-financial-advisor");
    assert.equal(isFromApp(ITEMS.c2, PFA), true);
    assert.equal(isFromApp(ITEMS.ti, PFA), false);
    assert.equal(isFromApp({ data: { templateId: "personal-financial-advisor" } }, PFA), false);
  });

  it("compares tab sets independent of order", () => {
    assert.equal(dashboardTabs(ITEMS.c2), templateTabs(TEMPLATE));
    assert.notEqual(dashboardTabs(ITEMS.old), templateTabs(TEMPLATE));
  });

  it("picks the newest dashboard with the current layout, never the older layout", () => {
    assert.equal(newestAppDashboard(ITEMS, PFA, templateTabs(TEMPLATE)), "c4");
    const onlyOld = { root: ITEMS.root, old: ITEMS.old };
    assert.equal(newestAppDashboard(onlyOld, PFA, templateTabs(TEMPLATE)), undefined);
  });

  it("switcher opens the existing dashboard on every click and never creates a copy", () => {
    for (let click = 0; click < 3; click++) {
      assert.deepEqual(switchTarget(ITEMS, PFA, TEMPLATE), { kind: "open", index: "c4" });
    }
  });

  it("switcher creates only when the app has no current-layout dashboard", () => {
    const onlyOld = { root: ITEMS.root, old: ITEMS.old };
    assert.deepEqual(switchTarget(onlyOld, PFA, TEMPLATE), { kind: "create" });
    assert.deepEqual(switchTarget(onlyOld, "Portfolio Manager", undefined), { kind: "apps" });
  });

  it("switcher waits while dashboards load or a create is in flight", () => {
    assert.deepEqual(switchTarget(undefined, PFA, TEMPLATE), { kind: "wait" });
    assert.deepEqual(switchTarget({}, PFA, TEMPLATE), { kind: "wait" });
    const onlyOld = { root: ITEMS.root, old: ITEMS.old };
    assert.deepEqual(switchTarget(onlyOld, PFA, TEMPLATE, true), { kind: "wait" });
  });

  it("Apps page (createCustomTemplateTab auto) reuses the exact template's newest current dashboard", () => {
    assert.deepEqual(reusableTemplateDashboard(ITEMS, TEMPLATE_ID, TEMPLATE), {
      index: "c4",
      navigateTo: "/app/c4?tab=tax",
    });
    // Another backend's template with the same app name is a different template.
    assert.equal(reusableTemplateDashboard(ITEMS, "custom-other-personal-financial-advisor", TEMPLATE), undefined);
    // A template whose layout changed: nothing current to reuse, so create.
    const changed = { ...TEMPLATE, tabs: { ...TEMPLATE.tabs, plans: {} } };
    assert.equal(reusableTemplateDashboard(ITEMS, TEMPLATE_ID, changed), undefined);
  });

  it("orders by server creation time, falling back to lastUpdated for unsynced items", () => {
    const fresh = dash("fresh", { tabs: ["overview", "accounts", "tax"] });
    fresh.data.lastUpdated = Date.parse("2026-12-06T00:00:00Z");
    assert.equal(newestAppDashboard({ ...ITEMS, fresh }, PFA, templateTabs(TEMPLATE)), "fresh");
  });
});
