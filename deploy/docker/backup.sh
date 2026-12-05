#!/usr/bin/env bash
# Snapshot the stack's named volumes, the import wizard's evidence store
# (/mnt/data2/openbb-evidence, #1488) and the feedback store
# (/mnt/data1/openbb-feedback, #1490) to /mnt/data1/openbb-backups.
#
#   backup.sh nightly            # cron; keeps the newest 7 nightly snapshots
#   backup.sh pre-deploy-<sha>   # deploy; keeps the newest 10 pre-deploy ones
#
# Each snapshot is a directory <label>-<UTC stamp>/ holding one tar.gz per
# `openbb-*` volume plus the generated (non-owner) stack secrets. The
# owner's secrets.env is never copied. Volumes are read-only mounted into a
# throwaway container; running services are not stopped (SQLite files are
# copied live; jobs.db uses WAL, restore after stopping the stack).
#
# Every run appends "<UTC time> <ok|failed> <kind>" to
# $backup_root/status/backup-status.log (kind: nightly, pre-deploy or manual;
# no paths or secrets). advisor-demo mounts that folder read-only for the
# Recovery & Backup widget (#1515). A restore drill is recorded by hand:
#   echo "$(date -u +%Y-%m-%dT%H:%M:%SZ) ok restore-drill" >> .../backup-status.log
set -euo pipefail

label=${1:-nightly}
backup_root=${OPENBB_BACKUP_DIR:-/mnt/data1/openbb-backups}
env_dir=${OPENBB_ENV_DIR:-$HOME/openbb-env}
volumes=(openbb-data openbb-workspace-data openbb-workspace-redis openbb-gateway-data)
helper_image=${OPENBB_BACKUP_IMAGE:-python:3.12-slim}

case "$label" in
  nightly) keep=7; prefix=nightly ;;
  pre-deploy-*) keep=10; prefix=pre-deploy ;;
  *) keep=10; prefix=$label ;;
esac
[[ "$label" =~ ^[A-Za-z0-9._-]+$ ]] || { echo "bad label" >&2; exit 2; }

mkdir -p "$backup_root"
chmod 700 "$backup_root"
status_dir="$backup_root/status"
# remote.sh pre-creates status/ as this user; if Docker got there first it
# is root-owned and the status line below cannot be written (warned loudly).
mkdir -p "$status_dir" && chmod 755 "$status_dir" || true
case "$prefix" in nightly | pre-deploy) kind=$prefix ;; *) kind=manual ;; esac
record_status() {
  # Never fails the backup itself, but never fails silently either: an
  # unwritable status log leaves the Recovery & Backup widget stale (#1515).
  if ! (umask 022 && echo "$(date -u +%Y-%m-%dT%H:%M:%SZ) $1 $kind" >>"$status_dir/backup-status.log") 2>/dev/null; then
    echo "backup: WARNING: cannot write $status_dir/backup-status.log (owner/permissions?); status line '$1 $kind' lost" >&2
  fi
}
trap 'record_status failed' ERR
stamp=$(date -u +%Y%m%dT%H%M%SZ)
dest="$backup_root/${label}-${stamp}"
mkdir -m 700 "$dest"

uid=$(id -u)
gid=$(id -g)
saved=0
for volume in "${volumes[@]}"; do
  if ! docker volume inspect "$volume" >/dev/null 2>&1; then
    echo "backup: volume $volume does not exist yet, skipped"
    continue
  fi
  docker run --rm --network none \
    -v "$volume:/source:ro" -v "$dest:/out" \
    "$helper_image" \
    sh -c "tar -czf /out/${volume}.tar.gz -C /source . && chown ${uid}:${gid} /out/${volume}.tar.gz && chmod 600 /out/${volume}.tar.gz"
  saved=$((saved + 1))
done

# Generated stack secrets (widget token, Workspace JWT/AES keys, admin login):
# without them restored Workspace data cannot be decrypted. Not secrets.env.
if [ -d "$env_dir/workspace" ] || [ -f "$env_dir/generated.env" ]; then
  (cd "$env_dir" && umask 077 && tar -czf "$dest/stack-generated-secrets.tar.gz" \
    $( [ -f generated.env ] && echo generated.env ) \
    $( [ -d workspace ] && echo workspace ))
fi

# Import wizard evidence store (#1488): inbox, quarantine, originals,
# receipts and staging (incl. the publish sandbox). Owned by this user, so a
# plain tar reads it, including the read-only originals and receipts.
evidence_dir=${OPENBB_EVIDENCE_DIR:-/mnt/data2/openbb-evidence}
if [ -d "$evidence_dir" ]; then
  (umask 077 && tar -czf "$dest/openbb-evidence.tar.gz" -C "$evidence_dir" .)
  echo "backup: evidence store -> $dest/openbb-evidence.tar.gz"
else
  echo "backup: evidence store $evidence_dir does not exist yet, skipped"
fi

# Feedback service store (#1490): reports, comments and Gitea issue links.
feedback_dir=${OPENBB_FEEDBACK_DIR:-/mnt/data1/openbb-feedback}
if [ -d "$feedback_dir" ]; then
  (umask 077 && tar -czf "$dest/openbb-feedback.tar.gz" -C "$feedback_dir" .)
  echo "backup: feedback store -> $dest/openbb-feedback.tar.gz"
else
  echo "backup: feedback store $feedback_dir does not exist yet, skipped"
fi

echo "backup: $saved volume(s) -> $dest ($(du -sh "$dest" | cut -f1))"
record_status ok
trap - ERR

# Retention: newest $keep snapshots of this kind.
ls -1dt "$backup_root/${prefix}"-*/ 2>/dev/null | tail -n +$((keep + 1)) | while read -r old; do
  rm -rf -- "$old"
  echo "backup: pruned $old"
done
