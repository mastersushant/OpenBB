# Workspace overlay patches (advisor demo)

Build-time overlay for the self-hosted OpenBB Workspace frontend. It is applied
by `../workspace-frontend.Dockerfile` in the build stage. The pinned submodule
`third_party/workspace` is never edited.

- **Pinned to** `third_party/workspace` `c373557b4b7ba6620f516085cdf675bb6a21921c`.
  `PINNED.sha256` holds the LF sha256 of every file the patch touches.
  `apply.sh` checks them, then runs `git apply --check` (no fuzz). If either
  check fails, the image build fails. When the submodule pin moves, rebuild the
  patch against the new sources and refresh `PINNED.sha256`.
- `0001-advisor-overlay.patch` touches four upstream files with one import plus
  a few lines each:

  | File | Change |
  |---|---|
  | `src/routes/tab.tsx` | Mounts `<AdvisorContextHeader>` above the dashboard grid. |
  | `src/components/Widgets/ui/NavigationBar.tsx` | Hides tabs whose id starts with `pfa-adv-` until the Advanced switch is on. |
  | `src/components/Widgets/PdfViewer.tsx` | Reads a `pdf_anchor` param (`DOC#page=N&box=x0,top,x1,bottom`), opens that page and highlights the box. |
  | `src/lib/utils/createTemplates.ts` | Lets a gallery app place widgets that another connected backend serves (`resolveCrossBackendSource`). |

- `0002-import-upload.patch` (#1488) touches
  `src/components/DraggableCard/FormParamDef.tsx` (one import, three small
  hunks): a form input with role `importFile` renders `ImportFileInput`
  (`overlay/src/advisor/importUpload.tsx`, a file picker that puts
  `{name, size, type, data(base64)}` into the JSON body), and a form with
  role `includeWidgetParams` also sends the widget's current params as
  `widget_params`. Forms without those roles behave as upstream. Native
  Workspace forms only POST JSON and have no file input.
- `0003-hide-shared-with-me.patch` (#1490) touches
  `src/components/LayoutAuth/AuthSidebar.tsx`: the "Shared with me" sidebar
  section is not rendered (`SHOW_SHARED_WITH_ME = false`); the self-hosted
  advisor stack has no sharing.
- `0004-reuse-app-dashboard.patch` (Gitea openbb-feedback#2) touches
  `src/lib/utils/createTemplates.ts` again (one import, one hunk): when an app
  is opened with the default "auto" behaviour (the Apps page, an "Open App"
  toast, the copilot bridge), `createCustomTemplateTab` opens the newest saved
  dashboard made from that template whose tabs match the template's current
  tabs (`overlay/src/advisor/appReuse.ts`) instead of creating another
  "<App> (N)" copy. Upstream reuses only dashboards with no changes, and the
  context header changes every advisor dashboard, so each open used to add a
  copy to the sidebar. A dashboard is created only when none of the current
  layout exists; older-layout dashboards are never reused or modified.
- `overlay/src/advisor/` holds new files that are copied into `src/advisor/`:
  - `feedback.tsx` (#1490): the **Feedback** button in the context header.
    It loads the SitePing widget from the feedback service
    (`/feedback/widget.js`, see `../siteping/`) and enters annotation mode.
    It marks every widget root (`[data-widget-id]`) with
    `data-feedback-anchor="widget:<id>"` and `data-siteping-ignore="true"`,
    and exposes `window.__openbbFeedbackHost` (app, dashboard, tab,
    context-header values; a widget's definition id and name) so a report
    names exact ids. No text from inside widgets is captured.
  - `AdvisorContextHeader.tsx`: the context header. It renders only on
    dashboards whose groups include `household_id`. It sets household, scope,
    as-of, scenario and symbol once by writing the app's linked parameter
    groups (the same `updateGroup` action a widget's own param control uses).
    While it is shown, it hides the per-widget numbered group badges
    (`._group-dropdown-trigger`). It holds the Advanced switch and the privacy
    display controls:
    - hide-amounts is a per-device, per-browser preference (`amounts.ts`):
      `localStorage` keyed by the signed-in user, never dashboard state. With
      no choice on this device it is ON below 1024 px and OFF at or above
      1024 px; an explicit toggle overrides that default on this device only.
      The mocks' `hide_amounts` query param is rewritten on the way out
      (`window.fetch`) and a change triggers Workspace's `refreshQuery`;
    - an inactivity lock blurs the screen, with a configurable timeout
      (default 15 minutes) and a "Lock now" button.

    Both privacy controls are labelled as display controls, not authorization.

    It also drives the real Portfolio (:6902) widgets' own params
    (`REAL_TARGETS`): household -> `owner`, account scope -> `account`,
    as-of -> `snapshot_date`, symbol -> `symbol` (endpoint groups from
    `apps.json`), plus the PI ticker group. Owner and account options are
    fetched at runtime from the backend's options endpoints with that
    backend's own headers; the default owner is the first one returned.
    Real values are never written into `apps.json`.
    The as-of date defaults to the latest position snapshot
    (`/portfolio/get_snapshot_dates`, token-gated) whenever the current as-of
    has no snapshot, checked once per dashboard open (#1486). Requests to a
    real backend send the headers of the connection whose URL is the longest
    prefix of the request URL: behind the HTTPS gateway every backend shares
    one origin, so matching by origin would hand one backend's token to
    another.
  - `amounts.ts`: the per-device hide-amounts preference.
  - `AppSwitcher.tsx` (#1487): App buttons in the header for the three
    advisor apps. It opens the newest dashboard made from the target app's
    template (matched by `templateId` suffix) whose tabs match the app's
    current template; only when the app has none does it create one from
    that template (`createCustomTemplateTab`, `dashboardBehavior: "new"`).
    While the saved dashboards are still loading, or a create for that app
    is in flight, a click does nothing, so repeated clicks never add copies
    (`switchTarget` in `appReuse.ts`, tested by `tests/appReuse.test.mjs`).
    On a saved
    dashboard with an older layout of the app it shows "Older layout: open
    current". Saved dashboards are never changed or deleted. The header also
    shows a "Group by" control on apps that link a `group_by` group (Portfolio
    Manager), and the Advanced switch only on apps with `pfa-adv-` tabs.
  - `appReuse.ts` (Gitea openbb-feedback#2): pure helpers that pick the
    dashboard to reuse (no imports, so `node --test` loads it directly).
  - `store.ts`: the persisted UI state (`advisor-ui` in localStorage).
  - `pdfAnchor.ts`: the `pdf_anchor` parser.
  - `crossBackend.ts`: the cross-backend widget resolver.

## Why patches

The pinned Workspace has none of these seams natively:
- no dashboard-level or global params;
- no app-level way to hide group badges (only the user's "Hide grouping" theme
  setting);
- no conditional tabs or app variants;
- no PDF page or highlight from params (page and highlight come only from AI
  citations);
- no multi-backend gallery apps (only AI app artifacts).

The PDF anchor is set natively: the Field Review table uses `cellOnClick`
`groupBy` to write `pdf_anchor` into the linked group.
