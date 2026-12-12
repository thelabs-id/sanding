"""Database roles with least privilege (SECURITY-REVIEW.md #4b).

- sanding (the PostgreSQL bootstrap superuser) runs migrations, backups and restores only.
- sanding_app (console, worker, CLI) reads and writes data; it can add audit events but never
  change or delete them, and cannot alter the schema or the migration version.
- sanding_tools (the vendor-facing robot connector and its tool process) reads only what the
  three robot tools use, never the owner's password hash or second-factor secret, and writes only
  robot memory suggestions, audit events and its own heartbeat.

Migrations apply a frozen version of these statements; the roles are created without a login, and
infrastructure/deployment/sanding-db-roles.py gives them passwords on the server. A later change
to the grants adds GRANTS_V2 and a migration that applies it: never edit a released version.
"""

from sqlalchemy import text
from sqlalchemy.engine import Connection

APP, TOOLS = "sanding_app", "sanding_tools"

# Owner columns the robot tools may read: everything except the two credentials, which the Owner
# model defers so that ordinary owner queries never select them.
TOOLS_OWNER_COLUMNS = ("id", "username", "totp_last_step", "timezone", "quiet_start", "quiet_end",
                       "robot_reminder_access", "robot_access_approved_at", "robot_memory_access",
                       "robot_memory_approved_at", "session_epoch", "failed_logins", "locked_until",
                       "created_at", "updated_at")

GRANTS_V1 = (
    f"""DO $$ BEGIN
          IF NOT EXISTS (SELECT FROM pg_roles WHERE rolname = '{APP}') THEN CREATE ROLE {APP} NOLOGIN; END IF;
          IF NOT EXISTS (SELECT FROM pg_roles WHERE rolname = '{TOOLS}') THEN CREATE ROLE {TOOLS} NOLOGIN; END IF;
          EXECUTE format('GRANT CONNECT ON DATABASE %I TO {APP}, {TOOLS}', current_database());
        END $$""",
    f"GRANT USAGE ON SCHEMA public TO {APP}, {TOOLS}",
    # The application: data, not schema; the audit trail is append-only; the version is read-only.
    f"GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES IN SCHEMA public TO {APP}",
    f"REVOKE UPDATE, DELETE, TRUNCATE ON audit_events FROM {APP}",
    f"""DO $$ BEGIN
          IF to_regclass('alembic_version') IS NOT NULL THEN
            REVOKE INSERT, UPDATE, DELETE, TRUNCATE ON alembic_version FROM {APP};
          END IF;
        END $$""",
    f"GRANT USAGE, SELECT ON ALL SEQUENCES IN SCHEMA public TO {APP}",
    # Tables that later migrations create (as the migrating superuser) are the application's too,
    # but never the robot's: each robot grant is explicit.
    f"ALTER DEFAULT PRIVILEGES IN SCHEMA public GRANT SELECT, INSERT, UPDATE, DELETE ON TABLES TO {APP}",
    f"ALTER DEFAULT PRIVILEGES IN SCHEMA public GRANT USAGE, SELECT ON SEQUENCES TO {APP}",
    # The robot tools.
    f"GRANT SELECT ({', '.join(TOOLS_OWNER_COLUMNS)}) ON owners TO {TOOLS}",
    # Row locks (SELECT ... FOR UPDATE) need UPDATE on some column: only a timestamp, never a setting.
    f"GRANT UPDATE (updated_at) ON owners TO {TOOLS}",
    f"GRANT SELECT ON workspaces, reminders, reminder_occurrences TO {TOOLS}",
    f"GRANT SELECT, INSERT ON memories TO {TOOLS}",
    f"GRANT UPDATE (updated_at) ON memories TO {TOOLS}",
    # Audit: append, and read only what the daily suggestion allowance counts (never the details).
    f"GRANT INSERT ON audit_events TO {TOOLS}",
    f"GRANT SELECT (owner_id, action, outcome, at) ON audit_events TO {TOOLS}",
    f"GRANT SELECT, INSERT, UPDATE ON heartbeats TO {TOOLS}",
)

REVOKE_V1 = (
    f"""DO $$ BEGIN
          IF EXISTS (SELECT FROM pg_roles WHERE rolname = '{APP}') THEN
            ALTER DEFAULT PRIVILEGES IN SCHEMA public REVOKE ALL ON TABLES FROM {APP};
            ALTER DEFAULT PRIVILEGES IN SCHEMA public REVOKE ALL ON SEQUENCES FROM {APP};
            REVOKE ALL ON ALL TABLES IN SCHEMA public FROM {APP};
            REVOKE ALL ON ALL SEQUENCES IN SCHEMA public FROM {APP};
          END IF;
          IF EXISTS (SELECT FROM pg_roles WHERE rolname = '{TOOLS}') THEN
            REVOKE ALL ON ALL TABLES IN SCHEMA public FROM {TOOLS};
          END IF;
        END $$""",
)

CURRENT = GRANTS_V1


def apply(conn: Connection, statements: tuple[str, ...] = CURRENT) -> None:
    for statement in statements:
        conn.execute(text(statement))
