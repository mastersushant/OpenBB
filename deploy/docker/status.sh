#!/usr/bin/env bash
# Show the openbb stack: release, container health, images and disk use.
#   ~/openbb-env/current/deploy/docker/status.sh
set -euo pipefail
here=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd -P)
env_dir=${OPENBB_ENV_DIR:-$HOME/openbb-env}

echo "== release"
echo "current:  $(readlink "$env_dir/current" 2>/dev/null || echo none)"
echo "previous: $(cat "$env_dir/PREVIOUS" 2>/dev/null || echo none)"
if grep -q CHANGE_ME "$env_dir/secrets.env" 2>/dev/null; then
  echo "secrets.env: still has CHANGE_ME placeholders (owner action pending)"
fi

echo
echo "== containers"
python3 "$here/stack_status.py" || true

echo
echo "== images"
docker image ls --format '{{.Repository}}:{{.Tag}}  {{.Size}}' \
  | grep -E '^openbb-' | sort || true

echo
echo "== disk"
du -sh "$env_dir" 2>/dev/null | sed 's/^/ssd  /'
for dir in /mnt/data1/openbb-backups /mnt/data1/openbb-releases /mnt/data1/openbb-ci; do
  [ -d "$dir" ] && du -sh "$dir" 2>/dev/null | sed 's/^/data1 /'
done
for volume in openbb-data openbb-workspace-data openbb-workspace-redis; do
  docker volume inspect "$volume" >/dev/null 2>&1 || continue
  size=$(docker run --rm --network none -v "$volume:/v:ro" python:3.12-slim du -sh /v 2>/dev/null | cut -f1)
  echo "ssd  volume $volume: ${size:-?}"
done
df -h / /mnt/data1 | sed 's/^/  /'

echo
echo "== cron"
crontab -l 2>/dev/null | grep 'openbb-backup' || echo "no openbb backup cron entry"
