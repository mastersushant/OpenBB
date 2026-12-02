#!/bin/sh
# Run scripts/local_ci.py inside the ci-runner container.
#
#   ci-run <head-sha> <base-sha> <head-branch> [local_ci.py args...]
#
# /ci/trees/<sha>.tar.gz are `git archive` exports copied by ci.sh. This
# script rebuilds a two-commit git repo (origin/portfolio = base tree,
# <head-branch> = head tree) under /ci/work, so local_ci sees exactly the
# head-vs-base diff without the full history or any remote access.
set -eu

head_sha=${1:?head sha}
base_sha=${2:?base sha}
branch=${3:?head branch}
shift 3

for sha in "$head_sha" "$base_sha"; do
  [ -f "/ci/trees/${sha}.tar.gz" ] || { echo "missing /ci/trees/${sha}.tar.gz" >&2; exit 2; }
done

mkdir -p /ci/work /ci/logs /ci/cache/local-ci "$HOME"
stamp=$(date -u +%Y%m%dT%H%M%SZ)
work="/ci/work/${head_sha}-${stamp}"
log="/ci/logs/${head_sha}-${stamp}.log"
mkdir -p "$work"
cd "$work"

g() { git -c user.name=openbb-ci -c user.email=ci@localhost.invalid "$@"; }

g init -q -b portfolio .
tar -xzf "/ci/trees/${base_sha}.tar.gz"
g add -A
g commit -q -m "base ${base_sha}"
g update-ref refs/remotes/origin/portfolio HEAD
g checkout -q -b "$branch"
g ls-files -z | xargs -0 rm -f
tar -xzf "/ci/trees/${head_sha}.tar.gz"
g add -A
g commit -q --allow-empty -m "head ${head_sha}"

echo "ci-run: ${branch} ${head_sha} vs origin/portfolio ${base_sha}; log ${log}"
rc_file="${log}.rc"
{
  rc=0
  python scripts/local_ci.py --base origin/portfolio --head-branch "$branch" \
    --cache-dir /ci/cache/local-ci "$@" 2>&1 || rc=$?
  echo "$rc" > "$rc_file"
} | tee "$log"
status=$(cat "$rc_file")
rm -f "$rc_file"

# Retention: keep the 10 newest work dirs and logs.
ls -1dt /ci/work/*/ 2>/dev/null | tail -n +11 | xargs -r rm -rf
ls -1t /ci/logs/*.log 2>/dev/null | tail -n +11 | xargs -r rm -f
exit "$status"
