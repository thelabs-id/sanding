#!/usr/bin/env bash
# Ship the memory deletion ledger offsite on every change (run by sanding-ledger-sync.path).
# The nightly backup only covers the database up to that night; without this, a deletion made
# after the last upload could be lost with the VPS and come back on restore (MEM-02).
# Writes an encrypted "latest" copy plus checksum, locally and (when configured) offsite.
set -euo pipefail

BACKUP_DIR=${BACKUP_DIR:-/var/backups/sanding}
RECIPIENTS=${RECIPIENTS:-/etc/sanding/backup-recipients.txt}
LEDGER=${LEDGER:-/var/lib/sanding/ledger/memory-ledger.jsonl}
OFFSITE_REMOTE=${OFFSITE_REMOTE:-}
[ -f /etc/sanding/backup.env ] && . /etc/sanding/backup.env

[ -s "$RECIPIENTS" ] || { echo "no age recipients in $RECIPIENTS; ledger not copied" >&2; exit 2; }
[ -f "$LEDGER" ] || { echo "no ledger at $LEDGER" >&2; exit 1; }
umask 077
mkdir -p "$BACKUP_DIR"
name=sanding-ledger-latest.age
tmp=$(mktemp "$BACKUP_DIR/.ledger.XXXXXX")
trap 'rm -f "$tmp"' EXIT
age --encrypt --recipients-file "$RECIPIENTS" < "$LEDGER" > "$tmp"
mv "$tmp" "$BACKUP_DIR/$name"
(cd "$BACKUP_DIR" && sha256sum "$name" > "$name.sha256")
if [ -z "$OFFSITE_REMOTE" ]; then
  echo "WARNING: no offsite remote configured; the ledger copy exists only on this VPS" >&2
  exit 3
fi
rclone copyto --config /etc/sanding/rclone.conf "$BACKUP_DIR/$name" "$OFFSITE_REMOTE/$name"
rclone copyto --config /etc/sanding/rclone.conf "$BACKUP_DIR/$name.sha256" "$OFFSITE_REMOTE/$name.sha256"
echo "ledger copied offsite ($(wc -l < "$LEDGER") entries)"
