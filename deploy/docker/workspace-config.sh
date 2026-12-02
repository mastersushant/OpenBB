#!/bin/sh
# Write Workspace runtime config.js from the container environment.
# Runs from the nginx image's /docker-entrypoint.d on every start.
set -eu
: "${WORKSPACE_BACKEND_URL:?WORKSPACE_BACKEND_URL must be set}"
case "$WORKSPACE_BACKEND_URL" in
  http://*|https://*) ;;
  *) echo "WORKSPACE_BACKEND_URL must be an http(s) URL" >&2; exit 1 ;;
esac
escaped=$(printf '%s' "$WORKSPACE_BACKEND_URL" | sed 's/[&|\\]/\\&/g')
sed "s|__OPENBB_WORKSPACE_BACKEND_URL__|${escaped}|g" \
  /usr/share/nginx/config.js.template > /usr/share/nginx/html/config.js
echo "openbb: Workspace backend URL set to ${WORKSPACE_BACKEND_URL}"
