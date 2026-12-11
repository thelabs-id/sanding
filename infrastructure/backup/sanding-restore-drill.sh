#!/usr/bin/env bash
# Restore an encrypted backup into a throwaway PostgreSQL container and report row counts,
# without touching the live database (OPS-02, NFR-04).
#   sanding-restore-drill.sh IDENTITY_FILE [BACKUP.dump.age]
# IDENTITY_FILE is the age private key, brought in from offline storage for the drill.
set -euo pipefail

identity=${1:?usage: sanding-restore-drill.sh IDENTITY_FILE [BACKUP.dump.age]}
BACKUP_DIR=${BACKUP_DIR:-/var/backups/sanding}
dump=${2:-$(ls -1t "$BACKUP_DIR"/sanding-*.dump.age | head -1)}
# Compare against the recorded hash of this exact file, wherever it was downloaded to.
expected=$(cut -d' ' -f1 "$dump.sha256")
actual=$(sha256sum "$dump" | cut -d' ' -f1)
[ -n "$expected" ] && [ "$expected" = "$actual" ] || { echo "checksum mismatch for $dump" >&2; exit 1; }
name="sanding-restore-drill-$$"
cleanup() { docker rm -f "$name" > /dev/null 2>&1 || true; }
trap cleanup EXIT

docker run -d --name "$name" -e POSTGRES_PASSWORD=drill -e POSTGRES_USER=sanding -e POSTGRES_DB=sanding \
  postgres:17-alpine > /dev/null
# Wait for the final server on TCP: during first-run init a temporary server answers on the socket only.
for _ in $(seq 1 60); do
  docker exec "$name" psql -h 127.0.0.1 -U sanding -d sanding -Atc 'select 1' > /dev/null 2>&1 && break
  sleep 1
done
age --decrypt --identity "$identity" "$dump" \
  | docker exec -i "$name" pg_restore -h 127.0.0.1 -U sanding -d sanding --no-owner --exit-on-error
docker exec "$name" psql -h 127.0.0.1 -U sanding -d sanding -At -c \
  "select 'owners', count(*)::text from owners union all select 'companion_profiles', count(*)::text from companion_profiles
   union all select 'reminders', count(*)::text from reminders union all select 'occurrences', count(*)::text from reminder_occurrences
   union all select 'audit_events', count(*)::text from audit_events union all select 'alembic', version_num from alembic_version"
echo "restore drill passed: $dump"
