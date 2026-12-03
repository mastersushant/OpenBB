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

# openbb_portfolio/db.py (portfolio-api) reads MYSQL_*, while the stack
# provides DB_* (#1486). compose opts that one service in; values already set
# as MYSQL_* win. The password comes from the db_password secret loaded above.
if [ "${OPENBB_MAP_DB_TO_MYSQL:-}" = "1" ]; then
  for pair in HOST:DB_HOST PORT:DB_PORT USER:DB_USER PASSWORD:DB_PASSWORD DATABASE:DB_NAME; do
    target="MYSQL_${pair%%:*}"
    src="${pair#*:}"
    eval "current=\${${target}:-}"
    eval "value=\${${src}:-}"
    if [ -z "$current" ] && [ -n "$value" ]; then
      export "$target=$value"
    fi
  done
fi

exec "$@"
