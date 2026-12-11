#!/usr/bin/env bash
# Nightly PostgreSQL backup for Sanding (OPS-02, SECURITY.md). Run as root on the VPS.
#
# 1. pg_dump (custom format) and check that the dump can be listed.
# 2. Encrypt it with age to the public key(s) in $RECIPIENTS. Plaintext never touches disk;
#    the matching private key is kept offline, not on this VPS.
# 3. Keep $RETENTION_DAYS days locally and, when $OFFSITE_REMOTE is set (an rclone remote
#    path such as "b2:sanding-backups"), copy the encrypted file offsite with the same retention.
# Exits 3 after a good local backup when no offsite remote is configured, so the unit
# shows as failed until the offsite copy exists.
set -euo pipefail

APP_DIR=${APP_DIR:-/opt/sanding/app}
BACKUP_DIR=${BACKUP_DIR:-/var/backups/sanding}
RETENTION_DAYS=${RETENTION_DAYS:-30}
RECIPIENTS=${RECIPIENTS:-/etc/sanding/backup-recipients.txt}
OFFSITE_REMOTE=${OFFSITE_REMOTE:-}
[ -f /etc/sanding/backup.env ] && . /etc/sanding/backup.env

[ -s "$RECIPIENTS" ] || { echo "no age recipients in $RECIPIENTS; refusing to write an unencrypted backup" >&2; exit 2; }
umask 077
mkdir -p "$BACKUP_DIR"
stamp=$(date -u +%Y%m%dT%H%M%SZ)
target="$BACKUP_DIR/sanding-$stamp.dump.age"
compose=(docker compose --project-directory "$APP_DIR")

# Stream: pg_dump -> (listed by pg_restore as a check) -> age. A dump that cannot be listed is not a backup.
listing=$(mktemp)
trap 'rm -f "$listing" "$target.partial"' EXIT
"${compose[@]}" exec -T postgres pg_dump -U sanding -d sanding --format=custom --no-owner \
  | tee >("${compose[@]}" exec -T postgres pg_restore --list > "$listing") \
  | age --encrypt --recipients-file "$RECIPIENTS" > "$target.partial"
wait
grep -q 'TABLE DATA public alembic_version' "$listing" || { echo "dump failed its listing check" >&2; exit 1; }
mv "$target.partial" "$target"
sha256sum "$target" > "$target.sha256"
find "$BACKUP_DIR" -maxdepth 1 -name 'sanding-*.dump*' -mtime +"$RETENTION_DAYS" -delete
echo "encrypted backup written: $target ($(du -h "$target" | cut -f1))"

if [ -z "$OFFSITE_REMOTE" ]; then
  echo "WARNING: no offsite remote configured (OFFSITE_REMOTE); this backup exists only on this VPS" >&2
  exit 3
fi
rclone copy --config /etc/sanding/rclone.conf "$target" "$OFFSITE_REMOTE/"
rclone copy --config /etc/sanding/rclone.conf "$target.sha256" "$OFFSITE_REMOTE/"
rclone delete --config /etc/sanding/rclone.conf --min-age "${RETENTION_DAYS}d" --include 'sanding-*' "$OFFSITE_REMOTE/"
echo "offsite copy written to $OFFSITE_REMOTE"
