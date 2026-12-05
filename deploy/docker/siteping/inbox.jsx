// Triage inbox of the OpenBB feedback service (#1490), served as
// /feedback/inbox.js on the inbox page (maintainer session only).
import { SitepingInbox } from "@siteping/dashboard";
import { createRoot } from "react-dom/client";
import { PROJECT } from "./feedback-core.mjs";

createRoot(document.getElementById("root")).render(
  <SitepingInbox
    projects={PROJECT}
    endpoint="/feedback/api"
    siteUrl={window.location.origin}
    theme="dark"
    author={{ name: "Maintainer" }}
  />,
);
