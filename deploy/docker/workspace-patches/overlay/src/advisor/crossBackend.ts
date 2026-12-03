// advisor-demo overlay (deploy/docker/workspace-patches). Not upstream code.
// Lets an apps.json app place widgets served by ANOTHER connected backend.
// Upstream only supports multi-origin apps for AI app artifacts; for apps
// opened from the gallery every layout id is looked up in the app's own
// backend and unknown ids are silently dropped. This resolver keeps the app's
// own backend first and falls back to the first connected backend that serves
// the id, so the widget keeps that backend's own URL and auth headers.
import { type Source, useBackendConnectorStore } from "~/lib/state/backendConnector";

export function resolveCrossBackendSource(source: Source, widgetId: string): Source {
  if (!source || source.widgets?.[widgetId]) return source;
  const sources = useBackendConnectorStore.getState().apiSources ?? [];
  return sources.find((s) => Boolean(s?.widgets?.[widgetId])) ?? source;
}
