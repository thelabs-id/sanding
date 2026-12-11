#!/usr/bin/env bash
# Ship the memory deletion ledger offsite when it changes (sanding-ledger-sync.path), retried on
# failure and reconciled every 15 minutes (sanding-ledger-sync.timer). The nightly backup covers
# the database only up to that night; without this, a deletion made after the last upload could
# be lost with the VPS and come back on restore (MEM-02).
#
# Every copy gets a new, never-overwritten name, sanding-<stamp>.ledger.age, with its checksum.
# The checksum goes up first and the ciphertext last, so a pair is complete or absent, and a
# failed upload never replaces an older good copy. Restore installs the newest verified pair.
set -euo pipefail

BACKUP_DIR=${BACKUP_DIR:-/var/backups/sanding}
RECIPIENTS=${RECIPIENTS:-/etc/sanding/backup-recipients.txt}
LEDGER=${LEDGER:-/var/lib/sanding/ledger/memory-ledger.jsonl}
OFFSITE_REMOTE=${OFFSITE_REMOTE:-}
STATE=${STATE:-/var/lib/sanding/ledger-sync.sha256}  # plaintext hash of the last uploaded ledger
LOCAL_STATE=${LOCAL_STATE:-/var/lib/sanding/ledger-local.sha256}  # ... and of the last local copy
[ -f /etc/sanding/backup.env ] && . /etc/sanding/backup.env

[ -s "$RECIPIENTS" ] || { echo "no age recipients in $RECIPIENTS; ledger not copied" >&2; exit 2; }
[ -f "$LEDGER" ] || { echo "no ledger at $LEDGER" >&2; exit 1; }
umask 077
mkdir -p "$BACKUP_DIR" "$(dirname "$STATE")"
name="sanding-$(date -u +%Y%m%dT%H%M%S%NZ).ledger.age"
snap=$(mktemp "$BACKUP_DIR/.snap.XXXXXX")
tmp=$(mktemp "$BACKUP_DIR/.ledger.XXXXXX")
trap 'rm -f "$tmp" "$snap"' EXIT
# A shared lock against the app's exclusive append lock: the snapshot ends on a record boundary
# and holds only fsynced records. The plaintext holds ids and times only.
flock -s "$LEDGER" cat "$LEDGER" > "$snap"
current=$(sha256sum "$snap" | cut -d' ' -f1)
if [ -n "$OFFSITE_REMOTE" ] && [ "$(cat "$STATE" 2>/dev/null)" = "$current" ]; then
  exit 0  # this exact ledger is already offsite (the trap removes the snapshot)
fi
if [ -z "$OFFSITE_REMOTE" ] && [ "$(cat "$LOCAL_STATE" 2>/dev/null)" = "$current" ]; then
  echo "WARNING: no offsite remote configured; the ledger copy exists only on this VPS" >&2
  exit 3  # unchanged since the last local copy: write nothing new
fi
age --encrypt --recipients-file "$RECIPIENTS" < "$snap" > "$tmp"
rm -f "$snap"  # plaintext gone as soon as it is encrypted; the trap still covers every other exit
(cd "$BACKUP_DIR" && sha256sum "$(basename "$tmp")" | sed "s/ .*/  $name/" > "$name.sha256")
mv "$tmp" "$BACKUP_DIR/$name"
echo "$current" > "$LOCAL_STATE"
if [ -z "$OFFSITE_REMOTE" ]; then
  echo "WARNING: no offsite remote configured; the ledger copy exists only on this VPS" >&2
  exit 3
fi
rclone copyto --config /etc/sanding/rclone.conf "$BACKUP_DIR/$name.sha256" "$OFFSITE_REMOTE/$name.sha256"
rclone copyto --config /etc/sanding/rclone.conf "$BACKUP_DIR/$name" "$OFFSITE_REMOTE/$name"
echo "$current" > "$STATE"
echo "ledger copied offsite as $name"
