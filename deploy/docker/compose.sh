#!/usr/bin/env bash
# Thin wrapper: run docker compose for the `openbb` project of this release.
#   ~/openbb-env/current/deploy/docker/compose.sh ps
set -euo pipefail
here=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd -P)
release_dir=$(cd "$here/../.." && pwd -P)
export OPENBB_ENV_DIR=${OPENBB_ENV_DIR:-$HOME/openbb-env}
export OPENBB_CI_DIR=${OPENBB_CI_DIR:-/mnt/data1/openbb-ci}
# Public host name/IP come from the env file on this host (never committed).
_envval() { grep -s "^$1=" "$OPENBB_ENV_DIR/generated.env" | tail -n1 | cut -d= -f2-; }
export OPENBB_PUBLIC_HOST=${OPENBB_PUBLIC_HOST:-$(_envval OPENBB_PUBLIC_HOST)}
export OPENBB_PUBLIC_HOST=${OPENBB_PUBLIC_HOST:-docker-host.example}
export OPENBB_PUBLIC_IP=${OPENBB_PUBLIC_IP:-$(_envval OPENBB_PUBLIC_IP)}
export OPENBB_PUBLIC_IP=${OPENBB_PUBLIC_IP:-127.0.0.1}
# Feedback issues: the LAN Gitea and repository (PR #1491 F4: host values,
# never committed; compose.yaml has placeholders only).
export OPENBB_GITEA_URL=${OPENBB_GITEA_URL:-$(_envval OPENBB_GITEA_URL)}
export OPENBB_GITEA_FEEDBACK_REPO=${OPENBB_GITEA_FEEDBACK_REPO:-$(_envval OPENBB_GITEA_FEEDBACK_REPO)}
# Plain-HTTP service ports bind 127.0.0.1; the HTTPS gateway is the only LAN
# entry point (#1486 F1). OPENBB_EXPOSE_HTTP=1 (env or generated.env) is the
# escape hatch that publishes them on the LAN again.
export OPENBB_EXPOSE_HTTP=${OPENBB_EXPOSE_HTTP:-$(_envval OPENBB_EXPOSE_HTTP)}
if [ "${OPENBB_EXPOSE_HTTP:-}" = "1" ]; then
  export OPENBB_HTTP_BIND=0.0.0.0
else
  export OPENBB_HTTP_BIND=127.0.0.1
fi
if [ -z "${OPENBB_RELEASE:-}" ]; then
  OPENBB_RELEASE=$(cat "$release_dir/REVISION")
  export OPENBB_RELEASE
fi
exec docker compose -p openbb -f "$here/compose.yaml" "$@"
