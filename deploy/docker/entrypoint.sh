#!/bin/sh
# Container entrypoint: load file-mounted secrets into the process environment.
#
# compose mounts each secret at /run/secrets/<name> and sets NAME_FILE to that
# path, so the value never appears in `docker inspect`. Apps read plain
# DB_PASSWORD / FMP_API_KEY / ... from the environment, so export them here
# (the value lives only in this process tree) and exec the real command.
set -eu

for name in DB_PASSWORD FMP_API_KEY FMP_CACHED_API_KEY LITELLM_API_KEY COPILOT_PROXY_API_KEY; do
  eval "file=\${${name}_FILE:-}"
  if [ -n "$file" ]; then
    if [ ! -r "$file" ]; then
      echo "openbb-entrypoint: cannot read secret file for $name" >&2
      exit 1
    fi
    value=$(cat "$file")
    export "$name=$value"
  fi
done

exec "$@"
