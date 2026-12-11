#!/usr/bin/env bash
# Restore the newest (or given) backup into a throwaway PostgreSQL container and
# report row counts, without touching the live database (OPS-02, NFR-04).
set -euo pipefail

BACKUP_DIR=${BACKUP_DIR:-/var/backups/sanding}
dump=${1:-$(ls -1t "$BACKUP_DIR"/sanding-*.dump | head -1)}
sha256sum --check --quiet "$dump.sha256"
name="sanding-restore-drill-$$"
cleanup() { docker rm -f "$name" > /dev/null 2>&1 || true; }
trap cleanup EXIT

docker run -d --name "$name" -e POSTGRES_PASSWORD=drill -e POSTGRES_USER=sanding -e POSTGRES_DB=sanding \
  postgres:17-alpine > /dev/null
for _ in $(seq 1 30); do docker exec "$name" pg_isready -U sanding -q && break; sleep 1; done
docker exec -i "$name" pg_restore -U sanding -d sanding --no-owner --exit-on-error < "$dump"
docker exec "$name" psql -U sanding -d sanding -At -c \
  "select 'owners', count(*)::text from owners union all select 'companion_profiles', count(*)::text from companion_profiles
   union all select 'reminders', count(*)::text from reminders union all select 'occurrences', count(*)::text from reminder_occurrences
   union all select 'audit_events', count(*)::text from audit_events union all select 'alembic', version_num from alembic_version"
echo "restore drill passed: $dump"
