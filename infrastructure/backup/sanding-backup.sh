#!/usr/bin/env bash
# Nightly PostgreSQL backup for Sanding (OPS-02, SECURITY.md). Run as root on the VPS.
#
# 1. pg_dump (custom format) and check that the dump can be listed.
# 2. Encrypt it with age to the public key(s) in $RECIPIENTS. Plaintext never touches disk;
#    the matching private key is kept offline, not on this VPS.
# 3. Keep $RETENTION_DAYS days locally and, when $OFFSITE_REMOTE is set (an rclone remote
#    path such as "b2:sanding-backups"), copy the encrypted file offsite with the same retention.
# 4. Encrypt a copy of the memory deletion ledger next to it. On restore use the NEWEST ledger
#    copy, not the one from the snapshot's night: post-restore reapplies it (docs/MEMORY.md).
# Exits 3 after a good local backup when no offsite remote is configured, so the unit
# shows as failed until the offsite copy exists.
set -euo pipefail

APP_DIR=${APP_DIR:-/opt/sanding/app}
BACKUP_DIR=${BACKUP_DIR:-/var/backups/sanding}
RETENTION_DAYS=${RETENTION_DAYS:-30}
RECIPIENTS=${RECIPIENTS:-/etc/sanding/backup-recipients.txt}
LEDGER=${LEDGER:-/var/lib/sanding/ledger/memory-ledger.jsonl}
OFFSITE_REMOTE=${OFFSITE_REMOTE:-}
[ -f /etc/sanding/backup.env ] && . /etc/sanding/backup.env

[ -s "$RECIPIENTS" ] || { echo "no age recipients in $RECIPIENTS; refusing to write an unencrypted backup" >&2; exit 2; }
umask 077
mkdir -p "$BACKUP_DIR"
stamp=$(date -u +%Y%m%dT%H%M%SZ)
target="$BACKUP_DIR/sanding-$stamp.dump.age"
compose=(docker compose --project-directory "$APP_DIR")

# Stream: pg_dump -> tee -> age, while a full pg_restore to /dev/null reads the whole archive as a check.
# Plaintext never touches disk. The check consumes everything tee sends (no early-exit broken pipe),
# and its exit status is recorded and verified explicitly.
check_status=$(mktemp)
trap 'rm -f "$check_status" "$target.partial"' EXIT
# The robot's suggestion queue holds unchecked text for seconds: its rows stay out of backups.
"${compose[@]}" exec -T postgres pg_dump -U sanding -d sanding --format=custom --no-owner \
  --exclude-table-data=memory_suggestions \
  | tee >("${compose[@]}" exec -T postgres pg_restore -f /dev/null > /dev/null 2>&1; echo $? > "$check_status") \
  | age --encrypt --recipients-file "$RECIPIENTS" > "$target.partial"
for _ in $(seq 1 120); do [ -s "$check_status" ] && break; sleep 1; done  # wait for the check to finish
[ "$(cat "$check_status" 2>/dev/null)" = "0" ] || { echo "dump failed its full-read check" >&2; exit 1; }
mv "$target.partial" "$target"
# Checksum by file name only, so the pair can be verified wherever it is downloaded.
(cd "$BACKUP_DIR" && sha256sum "$(basename "$target")" > "$(basename "$target").sha256")
ledger_copy="$BACKUP_DIR/sanding-$(date -u +%Y%m%dT%H%M%S%NZ).ledger.age"  # same format as the sync copies
if [ -f "$LEDGER" ]; then
  flock -s "$LEDGER" cat "$LEDGER" | age --encrypt --recipients-file "$RECIPIENTS" > "$ledger_copy"  # record boundary
  (cd "$BACKUP_DIR" && sha256sum "$(basename "$ledger_copy")" > "$(basename "$ledger_copy").sha256")
else
  echo "WARNING: no memory deletion ledger at $LEDGER" >&2
  ledger_copy=""
fi
find "$BACKUP_DIR" -maxdepth 1 -name 'sanding-*' -mtime +"$RETENTION_DAYS" -delete
echo "encrypted backup written: $target ($(du -h "$target" | cut -f1))"

if [ -z "$OFFSITE_REMOTE" ]; then
  echo "WARNING: no offsite remote configured (OFFSITE_REMOTE); this backup exists only on this VPS" >&2
  exit 3
fi
rclone copy --config /etc/sanding/rclone.conf "$target" "$OFFSITE_REMOTE/"
rclone copy --config /etc/sanding/rclone.conf "$target.sha256" "$OFFSITE_REMOTE/"
if [ -n "$ledger_copy" ]; then
  rclone copy --config /etc/sanding/rclone.conf "$ledger_copy" "$OFFSITE_REMOTE/"
  rclone copy --config /etc/sanding/rclone.conf "$ledger_copy.sha256" "$OFFSITE_REMOTE/"
fi
rclone delete --config /etc/sanding/rclone.conf --min-age "${RETENTION_DAYS}d" --include 'sanding-*' "$OFFSITE_REMOTE/"
echo "offsite copy written to $OFFSITE_REMOTE"
