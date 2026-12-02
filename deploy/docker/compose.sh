#!/usr/bin/env bash
# Thin wrapper: run docker compose for the `openbb` project of this release.
#   ~/openbb-env/current/deploy/docker/compose.sh ps
set -euo pipefail
here=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd -P)
release_dir=$(cd "$here/../.." && pwd -P)
export OPENBB_ENV_DIR=${OPENBB_ENV_DIR:-$HOME/openbb-env}
export OPENBB_CI_DIR=${OPENBB_CI_DIR:-/mnt/data1/openbb-ci}
export OPENBB_PUBLIC_HOST=${OPENBB_PUBLIC_HOST:-masterslab.lan}
if [ -z "${OPENBB_RELEASE:-}" ]; then
  OPENBB_RELEASE=$(cat "$release_dir/REVISION")
  export OPENBB_RELEASE
fi
exec docker compose -p openbb -f "$here/compose.yaml" "$@"
