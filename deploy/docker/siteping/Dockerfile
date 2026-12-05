# SitePing feedback service (#1490): the server, the browser widget entry and
# the triage inbox, built from the owner's SitePing fork at a pinned commit
# (Gitea provider, beforeSubmit and startAnnotation). Served by the gateway
# at https://$OPENBB_PUBLIC_HOST/feedback/.
#
# Build context: deploy/docker/siteping.

FROM node:22 AS builder

# rashmijain02/SitePing, branch feat/openbb-gitea-feedback.
ARG SITEPING_SHA=46a3569512e5f72e07548961967a26c2479647ac

ENV NODE_OPTIONS="--max-old-space-size=4096"
RUN npm install -g bun@1.3.11

WORKDIR /src
RUN curl -fsSL "https://codeload.github.com/rashmijain02/SitePing/tar.gz/${SITEPING_SHA}" \
      | tar -xz --strip-components=1 -C /src \
    && bun install --frozen-lockfile --linker=hoisted --ignore-scripts \
    && bun run build --filter=@siteping/widget --filter=@siteping/dashboard \
       --filter=@siteping/server --filter=@siteping/adapter-kit --filter=@siteping/integration-issues

COPY feedback-core.mjs server.mjs widget-entry.js inbox.jsx /src/integrations/openbb-stack/
RUN cd /src/integrations/openbb-stack \
    && bun build widget-entry.js inbox.jsx --outdir /out/assets --target browser --minify \
       --define 'process.env.NODE_ENV="production"' \
    && bun build server.mjs --outfile /out/server.mjs --target node \
    && test -s /out/assets/widget-entry.js && test -s /out/assets/inbox.js

FROM node:22-slim

COPY --from=builder /out /app
USER node
WORKDIR /app
ENV PORT=6150 \
    SITEPING_DATA_DIR=/data \
    SITEPING_BASE_PATH=/feedback
EXPOSE 6150
HEALTHCHECK --interval=30s --timeout=5s --retries=3 --start-period=10s \
  CMD ["node", "-e", "fetch('http://127.0.0.1:6150/health').then(r=>process.exit(r.ok?0:1),()=>process.exit(1))"]
CMD ["node", "/app/server.mjs"]
