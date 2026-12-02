#!/usr/bin/env bash
# Deploy a commit of this repository to the Docker host (run from Git Bash on
# the owner's PC, at the repository root or anywhere inside it).
#
#   deploy/docker/deploy.sh            # deploy HEAD
#   deploy/docker/deploy.sh <rev>      # deploy a branch, tag or sha
#
# Steps: git archive the commit (tracked files only: no .env, no
# user_settings, no notebooks_local) plus the pinned third_party/workspace
# submodule; scp both to the Docker host; then remote.sh extracts the release to
# ~/openbb-env/src/<sha>, archives the tarballs to /mnt/data1/openbb-releases
# (last 10), snapshots the volumes to /mnt/data1/openbb-backups, flips the
# `current` symlink, builds, starts, health-checks and prints the rollback
# command. Secrets are never transferred; they live only on the Docker host.
set -euo pipefail

host=${OPENBB_DEPLOY_HOST:-${OPENBB_SSH_HOST:-openbb-host}}
rev=${1:-HEAD}
ssh_opts=(-o BatchMode=yes -o ConnectTimeout=15)

repo=$(git rev-parse --show-toplevel)
cd "$repo"
full_sha=$(git rev-parse --verify "${rev}^{commit}")
sha=${full_sha:0:12}
ws_full=$(git rev-parse "${full_sha}:third_party/workspace")
ws_sha=${ws_full:0:12}
if [ -n "$(git status --porcelain --untracked-files=no)" ] && [ "$rev" = "HEAD" ]; then
  echo "deploy: note: uncommitted changes are NOT deployed (only commit $sha)"
fi

tmp=$(mktemp -d)
trap 'rm -rf "$tmp"' EXIT

echo "deploy: archiving $sha"
git -c core.autocrlf=false archive --format=tar.gz --prefix="openbb-$sha/" -o "$tmp/openbb-$sha.tar.gz" "$full_sha"

# shellcheck disable=SC2029  # client-side expansion is intended
remote_has() { ssh "${ssh_opts[@]}" "$host" "test -f /mnt/data1/openbb-releases/$1"; }

if remote_has "workspace-$ws_sha.tar.gz"; then
  echo "deploy: Workspace $ws_sha already archived on $host"
else
  echo "deploy: archiving pinned Workspace submodule $ws_sha"
  if git -C third_party/workspace cat-file -e "${ws_full}^{commit}" 2>/dev/null; then
    git -C third_party/workspace -c core.autocrlf=false archive --format=tar.gz --prefix="workspace-$ws_sha/" \
      -o "$tmp/workspace-$ws_sha.tar.gz" "$ws_full"
  else
    # Submodule not checked out here: fetch the same commit's tree from the fork.
    gh api "repos/rashmijain02/workspace/tarball/$ws_full" > "$tmp/workspace-$ws_sha.tar.gz"
  fi
fi

echo "deploy: copying to $host"
# remote.sh comes from the commit being deployed, not the working tree.
git show "${full_sha}:deploy/docker/remote.sh" | tr -d '\r' > "$tmp/remote-$sha.sh"
ssh "${ssh_opts[@]}" "$host" 'mkdir -p ~/openbb-env/incoming && chmod 700 ~/openbb-env'
scp "${ssh_opts[@]}" -q "$tmp"/*.tar.gz "$tmp/remote-$sha.sh" "$host:openbb-env/incoming/"

echo "deploy: installing on $host"
# shellcheck disable=SC2029  # shas are hex, expanded locally on purpose
ssh "${ssh_opts[@]}" "$host" \
  "bash ~/openbb-env/incoming/remote-$sha.sh install $sha $ws_sha; rc=\$?; rm -f ~/openbb-env/incoming/remote-$sha.sh; exit \$rc"
