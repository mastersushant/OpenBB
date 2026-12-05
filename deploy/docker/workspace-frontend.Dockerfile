# OpenBB Workspace frontend, built from the pinned third_party/workspace
# submodule as checked in plus the workspace-patches overlay (applied in the
# build stage; the submodule itself is never edited). Mirrors the upstream
# terminalpro/Dockerfile (bun build + nginx) and the VITE_* settings that
# scripts/setup_self_hosted_workspace.ps1 writes for local development
# (#1261), but uses the on-prem "runtime" build so the backend URL is set in
# config.js at container start instead of being baked into the bundle.
#
# Build contexts: default = deploy/docker, `terminalpro` = the submodule's
# terminalpro directory (compose `additional_contexts`).

FROM node:22 AS builder

ENV NODE_OPTIONS="--max-old-space-size=4608"
RUN npm install -g bun

WORKDIR /app
COPY --from=terminalpro package.json bun.lock ./
RUN bun install --frozen-lockfile
COPY --from=terminalpro . .

# Advisor-demo overlay: a small, pinned build-time patch (context header,
# Advanced tab switch, privacy display controls, PDF page/highlight anchor,
# cross-backend widgets in apps). See workspace-patches/README.md. The
# submodule itself is never edited; apply.sh fails the build if the pinned
# files differ or the patch does not apply cleanly.
COPY workspace-patches /patches
RUN sh /patches/apply.sh /app

# Same feature flags as setup_self_hosted_workspace.ps1. The backend URL is
# a placeholder that 40-openbb-config.sh replaces at container start.
# The copilot panel is ON (right-side agent bar) but OpenBB's hosted copilot,
# web search, Jina and doc links stay OFF: only custom agents registered for
# the user (e.g. the advisor demo agent) are offered.
ENV VITE_PAYMENTS_URL=__OPENBB_WORKSPACE_BACKEND_URL__ \
    VITE_AI_API_URL="" \
    VITE_PLATFORM_URL="" \
    VITE_DATABASE_API_URL="" \
    VITE_AUTHENTICATION_ALLOW_EMAIL_LOGIN=true \
    VITE_AUTHENTICATION_ALLOW_REGISTRATION=false \
    VITE_AUTHENTICATION_ALLOW_FORGOT_PASSWORD=false \
    VITE_AUTHENTICATION_IDENTITY_PROVIDERS="" \
    VITE_AUTHENTICATION_SEND_USER_EMAIL_AS_HEADER=false \
    VITE_AI_COPILOT_ENABLED=true \
    VITE_UI_SHOW_COPILOT_SWITCHER=true \
    VITE_AI_COPILOT_OPENBB_COPILOT=false \
    VITE_AI_COPILOT_DOCUMENTATION_LINKS=false \
    VITE_AI_COPILOT_WEB_SEARCH=false \
    VITE_AI_COPILOT_JINA_AI=false \
    VITE_AI_COPILOT_AI_ENHANCEMENTS=false \
    VITE_SERVICES_POSTHOG=false \
    VITE_SERVICES_HUBSPOT_FORMS=false \
    VITE_SERVICES_EMAIL=false \
    VITE_POSTHOG_KEY="" \
    VITE_POSTHOG_URL="" \
    VITE_MCP_DEFAULT_SERVER_ENABLED=false \
    VITE_UI_SHOW_COMPANION_MCP_MODE=true

RUN bun run build:runtime \
    && grep -q "__OPENBB_WORKSPACE_BACKEND_URL__" dist/config.js

FROM nginx:stable

ENV NGINX_PORT=80 \
    WORKSPACE_BACKEND_URL=http://127.0.0.1:1421

COPY --from=builder /app/dist /usr/share/nginx/html
COPY --from=builder /app/dist/config.js /usr/share/nginx/config.js.template
COPY --from=terminalpro nginx.conf /etc/nginx/templates/default.conf.template
COPY workspace-config.sh /docker-entrypoint.d/40-openbb-config.sh
RUN chmod 0755 /docker-entrypoint.d/40-openbb-config.sh

EXPOSE 80
CMD ["nginx", "-g", "daemon off;"]
