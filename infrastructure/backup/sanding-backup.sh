#!/usr/bin/env bash
# Nightly PostgreSQL backup for Sanding (OPS-02). Run as root on the VPS.
# Writes a custom-format pg_dump to $BACKUP_DIR and keeps $RETENTION_DAYS days.
set -euo pipefail

APP_DIR=${APP_DIR:-/opt/sanding/app}
BACKUP_DIR=${BACKUP_DIR:-/var/backups/sanding}
RETENTION_DAYS=${RETENTION_DAYS:-30}

umask 077
mkdir -p "$BACKUP_DIR"
stamp=$(date -u +%Y%m%dT%H%M%SZ)
target="$BACKUP_DIR/sanding-$stamp.dump"

docker compose --project-directory "$APP_DIR" exec -T postgres \
  pg_dump -U sanding -d sanding --format=custom --no-owner > "$target.partial"
# A dump that cannot be listed is not a backup.
docker compose --project-directory "$APP_DIR" exec -T postgres pg_restore --list < "$target.partial" > /dev/null
mv "$target.partial" "$target"
sha256sum "$target" > "$target.sha256"

find "$BACKUP_DIR" -maxdepth 1 -name 'sanding-*.dump*' -mtime +"$RETENTION_DAYS" -delete
echo "backup written: $target ($(du -h "$target" | cut -f1))"
