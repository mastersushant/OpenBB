#!/usr/bin/env bash
# Run local CI for a commit on the Docker host ci-runner (Git Bash, this PC).
#
#   deploy/docker/ci.sh [<rev>] [-- <local_ci.py args>]
#   deploy/docker/ci.sh HEAD -- --jobs general-linting:code-linting
#
# Exports the head tree and its merge-base with origin/portfolio as
# `git archive` tarballs to /mnt/data1/openbb-ci/trees, makes sure the
# ci-runner container (compose profile `ci`) is up, and runs ci-run in it.
# Only tracked files leave this PC. The runner has no DB, LLM or provider
# secrets; local_ci.py scrubs its job environment as well.
set -euo pipefail

host=${OPENBB_DEPLOY_HOST:-${OPENBB_SSH_HOST:-openbb-host}}
ssh_opts=(-o BatchMode=yes -o ConnectTimeout=15)
rev=HEAD
if [ $# -gt 0 ] && [ "$1" != "--" ]; then rev=$1; shift; fi
[ "${1:-}" = "--" ] && shift

repo=$(git rev-parse --show-toplevel)
cd "$repo"
git fetch -q origin portfolio
head_full=$(git rev-parse --verify "${rev}^{commit}")
base_full=$(git merge-base origin/portfolio "$head_full")
head=${head_full:0:12}
base=${base_full:0:12}
branch=$(git rev-parse --abbrev-ref "$rev" 2>/dev/null || true)
{ [ -z "$branch" ] || [ "$branch" = "HEAD" ]; } && branch="ci/$head"

tmp=$(mktemp -d)
trap 'rm -rf "$tmp"' EXIT
for pair in "$head:$head_full" "$base:$base_full"; do
  short=${pair%%:*}; full=${pair#*:}
  if ! ssh "${ssh_opts[@]}" "$host" "test -f /mnt/data1/openbb-ci/trees/$short.tar.gz"; then
    git -c core.autocrlf=false archive --format=tar.gz -o "$tmp/$short.tar.gz" "$full"
  fi
done
if compgen -G "$tmp/*.tar.gz" >/dev/null; then
  scp "${ssh_opts[@]}" -q "$tmp"/*.tar.gz "$host:/mnt/data1/openbb-ci/trees/"
fi
# Keep the 20 newest trees.
ssh "${ssh_opts[@]}" "$host" \
  'ls -1t /mnt/data1/openbb-ci/trees/*.tar.gz 2>/dev/null | tail -n +21 | xargs -r rm -f'

ssh "${ssh_opts[@]}" "$host" '~/openbb-env/current/deploy/docker/remote.sh ci-up' >/dev/null
quoted=""
[ $# -gt 0 ] && quoted=$(printf ' %q' "$@")
ssh "${ssh_opts[@]}" "$host" \
  "docker exec openbb-ci-runner ci-run $head $base $(printf %q "$branch")$quoted"
