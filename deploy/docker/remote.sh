#!/usr/bin/env bash
# Docker-host side of the deploy. deploy.sh pipes this file over ssh for
# `install`; afterwards run it from the release:
#
#   remote.sh install <sha> <workspace-sha>  # used by deploy.sh
#   remote.sh rollback <sha>                 # flip `current` back and restart
#   remote.sh up                             # (re)start after editing secrets.env
#   remote.sh health [seconds]               # wait for settled health, print table
#   remote.sh seed                           # register the backends in the Workspace
#   remote.sh ci-up                          # start the ci-runner profile
#
# Touches only ~/openbb-env, /mnt/data1/openbb-{backups,releases,ci},
# /mnt/data2/openbb-evidence (import wizard, #1488),
# /mnt/data1/openbb-feedback (feedback service, #1490) and
# Docker objects named openbb-* (compose project `openbb`). It never prunes,
# stops or removes anything else on this shared host.
set -Eeuo pipefail

ENV_DIR=${OPENBB_ENV_DIR:-$HOME/openbb-env}
RELEASES=${OPENBB_RELEASES_DIR:-/mnt/data1/openbb-releases}
BACKUPS=${OPENBB_BACKUP_DIR:-/mnt/data1/openbb-backups}
CI_DIR=${OPENBB_CI_DIR:-/mnt/data1/openbb-ci}
EVIDENCE=${OPENBB_EVIDENCE_DIR:-/mnt/data2/openbb-evidence}
FEEDBACK=${OPENBB_FEEDBACK_DIR:-/mnt/data1/openbb-feedback}
INCOMING="$ENV_DIR/incoming"
KEEP_SRC=3
KEEP_RELEASES=10
export OPENBB_ENV_DIR=$ENV_DIR

log() { printf 'remote: %s\n' "$*"; }
die() { printf 'remote: ERROR: %s\n' "$*" >&2; exit 1; }

check_sha() { [[ "$1" =~ ^[0-9a-f]{7,40}$ ]] || die "not a sha: $1"; }

release_tool() { echo "$ENV_DIR/src/$1/deploy/docker/$2"; }

ensure_dirs() {
  mkdir -p "$ENV_DIR/src" "$INCOMING" "$ENV_DIR/logs" "$RELEASES" "$BACKUPS" \
    "$CI_DIR/trees" "$CI_DIR/work" "$CI_DIR/logs" "$CI_DIR/cache" "$CI_DIR/home"
  chmod 700 "$ENV_DIR" "$BACKUPS"
  # backup.sh status log folder (#1515): create it as this user before
  # compose bind-mounts it into advisor-demo, or Docker creates it as root
  # and backup.sh can no longer write its status line.
  mkdir -p -m 755 "$BACKUPS/status"
  chmod 755 "$BACKUPS/status" 2>/dev/null ||
    log "WARNING: $BACKUPS/status is not owned by $(id -un); backup.sh cannot record status" >&2
  [ -w "$BACKUPS/status" ] ||
    log "WARNING: $BACKUPS/status is not writable; fix with: sudo chown $(id -un) $BACKUPS/status" >&2
  # Import wizard evidence store (#1488): created as this user, no sudo,
  # every directory mode 700. Bind-mounted into import-wizard only.
  local sub
  mkdir -p -m 700 "$EVIDENCE"
  chmod 700 "$EVIDENCE"
  for sub in inbox quarantine originals receipts staging; do
    mkdir -p -m 700 "$EVIDENCE/$sub"
    chmod 700 "$EVIDENCE/$sub"
  done
  # Feedback store (#1490): bind-mounted into siteping only (runs as 1000).
  mkdir -p -m 700 "$FEEDBACK"
  chmod 700 "$FEEDBACK"
}

# Extract a release (from incoming/ or the data1 archive) into src/<sha>.
materialize() {
  local sha=$1 ws_sha=${2:-}
  local target="$ENV_DIR/src/$sha"
  [ -d "$target" ] && { log "src/$sha already present"; return; }
  local tarball="$INCOMING/openbb-$sha.tar.gz"
  [ -f "$tarball" ] || tarball="$RELEASES/openbb-$sha.tar.gz"
  [ -f "$tarball" ] || die "no release tarball for $sha"
  local tmp="$target.partial"
  rm -rf "$tmp"
  mkdir -p "$tmp"
  tar -xzf "$tarball" -C "$tmp" --strip-components=1
  if [ -z "$ws_sha" ]; then
    ws_sha=$(cat "$RELEASES/openbb-$sha.workspace-rev" 2>/dev/null || true)
  fi
  [ -n "$ws_sha" ] || die "unknown Workspace revision for $sha"
  local ws_tar="$INCOMING/workspace-$ws_sha.tar.gz"
  [ -f "$ws_tar" ] || ws_tar="$RELEASES/workspace-$ws_sha.tar.gz"
  [ -f "$ws_tar" ] || die "no Workspace tarball for $ws_sha"
  rm -rf "$tmp/third_party/workspace"
  mkdir -p "$tmp/third_party/workspace"
  tar -xzf "$ws_tar" -C "$tmp/third_party/workspace" --strip-components=1
  echo "$sha" > "$tmp/REVISION"
  echo "$ws_sha" > "$tmp/WORKSPACE_REVISION"
  mv "$tmp" "$target"
  echo "$ws_sha" > "$RELEASES/openbb-$sha.workspace-rev"
  log "extracted release $sha (Workspace $ws_sha) to src/$sha"
}

archive_incoming() {
  local file
  for file in "$INCOMING"/*.tar.gz; do
    [ -e "$file" ] || continue
    mv -f "$file" "$RELEASES/"
  done
  local pattern
  for pattern in 'openbb-*.tar.gz' 'openbb-*.workspace-rev' 'workspace-*.tar.gz'; do
    # shellcheck disable=SC2012,SC2086
    ls -1t "$RELEASES"/$pattern 2>/dev/null | tail -n +$((KEEP_RELEASES + 1)) | while read -r old; do
      rm -f -- "$old"; log "pruned release archive $(basename "$old")"
    done
  done
}

flip_current() {
  local sha=$1 prev=""
  if [ -L "$ENV_DIR/current" ]; then
    prev=$(basename "$(readlink "$ENV_DIR/current")")
  fi
  if [ -n "$prev" ] && [ "$prev" != "$sha" ]; then
    echo "$prev" > "$ENV_DIR/PREVIOUS"
  fi
  ln -sfn "src/$sha" "$ENV_DIR/current.new"
  mv -Tf "$ENV_DIR/current.new" "$ENV_DIR/current"
  log "current -> src/$sha (previous: ${prev:-none})"
}

install_cron() {
  local line="17 3 * * * $ENV_DIR/current/deploy/docker/backup.sh nightly >> $ENV_DIR/logs/backup.log 2>&1 # openbb-backup"
  local existing
  existing=$(crontab -l 2>/dev/null || true)
  if ! grep -q '# openbb-backup$' <<<"$existing"; then
    printf '%s\n%s\n' "$existing" "$line" | sed '/^$/d' | crontab -
    log "installed nightly backup cron entry"
  fi
}

workspace_init_users() {
  local compose=$1
  for _ in $(seq 1 60); do
    if docker inspect -f '{{.State.Health.Status}}' openbb-workspace-backend 2>/dev/null | grep -q healthy; then
      if "$compose" exec -T -u 1000:1000 workspace-backend python -m scripts.init_users >/dev/null 2>&1; then
        log "Workspace users/entity initialized"
      else
        log "WARNING: Workspace init_users failed (see: compose.sh logs workspace-backend)"
      fi
      return
    fi
    sleep 5
  done
  log "WARNING: workspace-backend not healthy after 5 min; init_users skipped"
}

# Register the stack's widget backends in the Workspace for the admin user
# (idempotent). A failure is a warning: the stack itself is up.
seed_workspace() {
  if python3 "$ENV_DIR/current/deploy/docker/seed_workspace.py" --wait 120; then
    log "Workspace backends registered"
  else
    log "WARNING: Workspace seed failed; retry with: remote.sh seed"
  fi
}

prune_old() {
  local current prev keep=() dir name
  current=$(basename "$(readlink "$ENV_DIR/current")")
  prev=$(cat "$ENV_DIR/PREVIOUS" 2>/dev/null || true)
  # shellcheck disable=SC2012
  mapfile -t keep < <(ls -1dt "$ENV_DIR"/src/*/ 2>/dev/null | head -n "$KEEP_SRC" | xargs -r -n1 basename)
  keep+=("$current" "$prev")
  for dir in "$ENV_DIR"/src/*/; do
    [ -d "$dir" ] || continue
    name=$(basename "$dir")
    printf '%s\n' "${keep[@]}" | grep -qx "$name" && continue
    rm -rf -- "$dir"
    log "removed old source tree src/$name (archive stays on data1)"
  done
  # Our images only: openbb-* repositories whose tag is no longer kept.
  docker image ls --format '{{.Repository}}:{{.Tag}}' | grep -E '^openbb-[a-z-]+:[0-9a-f]{7,40}$' |
    while read -r ref; do
      printf '%s\n' "${keep[@]}" | grep -qx "${ref##*:}" && continue
      docker image rm "$ref" >/dev/null 2>&1 && log "removed old image $ref" || true
    done
}

# Derive secrets/*, runtime.env from secrets.env (creates missing files only).
prepare_secrets() {
  local sha=$1
  OPENBB_RELEASE_DIR="$ENV_DIR/src/$sha" python3 "$(release_tool "$sha" init_secrets.py)"
}

# Build every image of the release against ITS tree, before `current` moves.
build_release() {
  local sha=$1 compose
  compose=$(release_tool "$sha" compose.sh)
  log "building images (release $sha)"
  OPENBB_RELEASE=$sha "$compose" build
}

# Copy the gateway's PUBLIC root certificate (never its key) to
# ~/openbb-env/gateway/openbb-local-ca.crt so the owner can install it on
# devices (#1486 F1). Caddy creates its local CA shortly after start.
export_gateway_ca() {
  local out="$ENV_DIR/gateway/openbb-local-ca.crt"
  local src=/data/caddy/pki/authorities/local/root.crt
  mkdir -p "$ENV_DIR/gateway"
  for _ in $(seq 1 30); do
    if docker exec openbb-gateway test -s "$src" 2>/dev/null; then
      docker cp "openbb-gateway:$src" "$out.tmp" >/dev/null
      chmod 644 "$out.tmp"
      mv -f "$out.tmp" "$out"
      log "gateway CA root certificate: $out"
      return
    fi
    sleep 2
  done
  log "WARNING: gateway CA not found yet; rerun: remote.sh up"
}

start_stack() {
  local sha=$1 compose
  compose=$(release_tool "$sha" compose.sh)
  log "starting the stack (release $sha)"
  # jobs-worker may be mid-job and slow to stop; recreate it separately, last,
  # so a slow stop never keeps the other services in "Created".
  local others
  others=$(OPENBB_RELEASE=$sha "$compose" config --services | grep -vx jobs-worker | tr '
' ' ')
  # shellcheck disable=SC2086
  OPENBB_RELEASE=$sha "$compose" up -d $others
  OPENBB_RELEASE=$sha "$compose" up -d --no-deps jobs-worker
  workspace_init_users "$compose"
  export_gateway_ca
}

# ERR trap: say what state we are in and how to get back.
on_error() {
  local line=$1 cur="" prev
  cur=$(basename "$(readlink "$ENV_DIR/current" 2>/dev/null)" 2>/dev/null || true)
  prev=$(cat "$ENV_DIR/PREVIOUS" 2>/dev/null || true)
  printf 'remote: ERROR at line %s; the deploy did not complete.\n' "$line" >&2
  printf 'remote: current -> %s\n' "${cur:-none}" >&2
  if [ -n "$prev" ]; then
    printf 'remote: Rollback: ssh openbb-host ~/openbb-env/current/deploy/docker/remote.sh rollback %s\n' "$prev" >&2
  else
    printf 'remote: Rollback: none available (no previous release recorded)\n' >&2
  fi
}
trap 'on_error $LINENO' ERR

cmd_install() {
  local sha=$1 ws_sha=$2
  check_sha "$sha"; check_sha "$ws_sha"
  ensure_dirs
  materialize "$sha" "$ws_sha"
  archive_incoming
  if docker volume inspect openbb-data >/dev/null 2>&1; then
    "$(release_tool "$sha" backup.sh)" "pre-deploy-$sha"
  else
    log "first deploy: no volumes yet, pre-deploy snapshot skipped"
  fi
  prepare_secrets "$sha"
  # A failed build must leave `current` on the working release.
  build_release "$sha"
  flip_current "$sha"
  start_stack "$sha"
  install_cron
  local health=0
  cmd_health 600 || health=$?
  seed_workspace
  prune_old
  local prev
  prev=$(cat "$ENV_DIR/PREVIOUS" 2>/dev/null || true)
  echo
  if [ -n "$prev" ]; then
    echo "Rollback: ssh openbb-host ~/openbb-env/current/deploy/docker/remote.sh rollback $prev"
  else
    echo "Rollback: none available (first release)"
  fi
  return "$health"
}

cmd_rollback() {
  local sha=$1
  check_sha "$sha"
  ensure_dirs
  materialize "$sha"
  "$(release_tool "$sha" backup.sh)" "pre-deploy-$sha"
  prepare_secrets "$sha"
  build_release "$sha"
  flip_current "$sha"
  start_stack "$sha"
  local health=0
  cmd_health 600 || health=$?
  seed_workspace
  return "$health"
}

cmd_up() {
  local sha
  ensure_dirs
  sha=$(basename "$(readlink "$ENV_DIR/current")")
  prepare_secrets "$sha"
  start_stack "$sha"
  local health=0
  cmd_health 600 || health=$?
  seed_workspace
  return "$health"
}

cmd_health() {
  python3 "$ENV_DIR/current/deploy/docker/stack_status.py" --wait "${1:-300}"
}

cmd_ci_up() {
  ensure_dirs
  "$ENV_DIR/current/deploy/docker/compose.sh" --profile ci up -d --build ci-runner
}

case "${1:-}" in
  install) cmd_install "${2:?sha}" "${3:?workspace sha}" ;;
  rollback) cmd_rollback "${2:?sha}" ;;
  up) cmd_up ;;
  health) cmd_health "${2:-300}" ;;
  seed) seed_workspace ;;
  ci-up) cmd_ci_up ;;
  *) sed -n '2,13p' "${BASH_SOURCE[0]:-/dev/null}" 2>/dev/null; exit 2 ;;
esac
