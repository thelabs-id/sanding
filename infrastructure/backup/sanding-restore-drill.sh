#!/usr/bin/env bash
# Restore an encrypted backup into a throwaway PostgreSQL container and report row counts,
# without touching the live database (OPS-02, NFR-04).
#   sanding-restore-drill.sh IDENTITY_FILE [BACKUP.dump.age]
# IDENTITY_FILE is the age private key, brought in from offline storage for the drill.
# The result (pass or fail, restore seconds, backup age) is recorded in Sanding for the
# Measurements page (NFR-04) through the api container in SANDING_APP_DIR.
set -euo pipefail
SANDING_APP_DIR=${SANDING_APP_DIR:-/opt/sanding/app}
started=$(date +%s)
ended=""
backup_age=""     # seconds, only from a valid UTC stamp in the file name that is not in the future
source=local      # local: from the VPS backup folder; supplied: a copy brought in, e.g. from offsite
drilling=0        # a usage error is not a failed drill
created=0         # set once the drill database container may exist
name="sanding-restore-drill-$$"
record() {
  local finished=${ended:-$(date +%s)}
  local args=(--seconds "$(( finished - started ))" --finished-at "$finished" --source "$source")
  [ -n "$backup_age" ] && args+=(--backup-age-seconds "$backup_age")
  [ "$1" = failed ] && args+=(--failed)
  local command=(docker compose --project-directory "$SANDING_APP_DIR" exec -T api python -m sanding.cli record-drill
                 "${args[@]}")
  if ! "${command[@]}" > /dev/null 2>&1; then
    echo "ERROR: the drill result was not recorded in Sanding. When the api is up, record it with:" >&2
    printf '  ' >&2; printf '%q ' "${command[@]}" >&2; echo >&2
    return 1
  fi
}
cleanup() {
  status=$?
  ended=${ended:-$(date +%s)}   # the drill's time, not the cleanup's
  # -v: the restored data lives in an anonymous volume, which must not outlive the drill. Once the
  # container was created, any removal failure (including Docker itself being down) is reported.
  if [ "$created" -eq 1 ] && ! docker rm -fv "$name" > /dev/null 2>&1; then
    echo "ERROR: could not remove the drill database and its restored data; remove it with: docker rm -fv $name" >&2
    [ "$status" -eq 0 ] && status=4
  fi
  if [ "$status" -ne 0 ] && [ "$drilling" -eq 1 ]; then record failed || true; fi
  exit "$status"
}
trap cleanup EXIT

identity=${1:?usage: sanding-restore-drill.sh IDENTITY_FILE [BACKUP.dump.age]}
drilling=1
BACKUP_DIR=${BACKUP_DIR:-/var/backups/sanding}
dump=${2:-$(ls -1t "$BACKUP_DIR"/sanding-*.dump.age | head -1)}
[ "$(dirname "$(realpath "$dump")")" = "$(realpath "$BACKUP_DIR" 2>/dev/null)" ] || source=supplied
stamp=$(basename "$dump" | sed -n 's/^sanding-\([0-9]\{8\}\)T\([0-9]\{2\}\)\([0-9]\{2\}\)\([0-9]\{2\}\)[0-9]*Z\.dump\.age$/\1 \2:\3:\4/p')
if [ -n "$stamp" ] && taken=$(date -u -d "$stamp" +%s 2>/dev/null) && [ "$taken" -le "$started" ]; then
  backup_age=$(( started - taken ))
else
  echo "WARNING: no valid UTC time in the backup's file name; its age is recorded as unknown" >&2
fi
# Compare against the recorded hash of this exact file, wherever it was downloaded to.
expected=$(cut -d' ' -f1 "$dump.sha256")
actual=$(sha256sum "$dump" | cut -d' ' -f1)
[ -n "$expected" ] && [ "$expected" = "$actual" ] || { echo "checksum mismatch for $dump" >&2; exit 1; }

# No network at all (the checks below run inside the container) and a password used only by this run.
created=1   # from here on, cleanup must remove the container (set first: a failed run may still create it)
docker run -d --name "$name" --network none -e POSTGRES_PASSWORD="$(head -c 18 /dev/urandom | base64 | tr -d '/+=')" \
  -e POSTGRES_USER=sanding -e POSTGRES_DB=sanding \
  postgres:17-alpine@sha256:69bacad2d537e24ac7f3e54cf875c3f0c2e8a985a40db3f63d27ab777748cd67 > /dev/null
# Wait for the final server on TCP: during first-run init a temporary server answers on the socket only.
for _ in $(seq 1 60); do
  docker exec "$name" psql -h 127.0.0.1 -U sanding -d sanding -Atc 'select 1' > /dev/null 2>&1 && break
  sleep 1
done
# The dump grants to the least-privileged roles (dbroles.py); they are cluster-wide, so create them first.
docker exec -i "$name" psql -h 127.0.0.1 -U sanding -d sanding -q -v ON_ERROR_STOP=1 <<'SQL'
DO $$ BEGIN
  IF NOT EXISTS (SELECT FROM pg_roles WHERE rolname = 'sanding_app') THEN CREATE ROLE sanding_app NOLOGIN; END IF;
  IF NOT EXISTS (SELECT FROM pg_roles WHERE rolname = 'sanding_tools') THEN CREATE ROLE sanding_tools NOLOGIN; END IF;
END $$
SQL
age --decrypt --identity "$identity" "$dump" \
  | docker exec -i "$name" pg_restore -h 127.0.0.1 -U sanding -d sanding --no-owner --exit-on-error
docker exec "$name" psql -h 127.0.0.1 -U sanding -d sanding -At -c \
  "select 'owners', count(*)::text from owners union all select 'companion_profiles', count(*)::text from companion_profiles
   union all select 'reminders', count(*)::text from reminders union all select 'occurrences', count(*)::text from reminder_occurrences
   union all select 'audit_events', count(*)::text from audit_events union all select 'alembic', version_num from alembic_version"
ended=$(date +%s)
drilling=0   # the drill passed: a recording problem below must not be recorded as a failed drill
age_text=$( [ -n "$backup_age" ] && awk -v s="$backup_age" 'BEGIN { printf "%.1f h old", s / 3600 }' || echo "age unknown")
echo "restore drill passed in $(( ended - started )) s: $dump (backup $age_text, $source copy)"
record passed || exit 3
