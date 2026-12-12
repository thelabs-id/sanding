"""Database roles with least privilege (SECURITY-REVIEW.md #4b).

- sanding (the PostgreSQL bootstrap superuser) runs migrations, post-restore, credential resets and
  backups only.
- sanding_app (console, worker, CLI) reads and writes data. It can add audit events but never change
  or delete them, cannot delete owners or workspaces (which would blank the audit trail's
  attribution), and cannot alter the schema or the migration version.
- sanding_tools (the vendor-facing robot connector and its tool process) is limited by the database
  itself, not only by the application's queries (the worker files its queued suggestions):
  - row-level security shows it only robot-visible reminders, and only confirmed, robot-visible
    memories, of owners whose matching robot consent is on;
  - it never reads the owner's password hash or authenticator secret, or any audit detail;
  - its only memory write is sanding_robot_suggest(), which queues a suggestion for the owner's review
    and itself checks consent and the daily allowance;
  - it writes only its own heartbeat, and audit events as the robot tool.

Migrations apply a frozen version of these statements; the roles are created without a login, and
infrastructure/deployment/sanding-db-roles.py gives them passwords on the server. Every statement can
run again (the tests apply them before each test). A later change to the grants adds GRANTS_V2 and a
migration that applies it: never edit a released version.

Known limit: the robot role can read every owner's non-secret settings (username, time zone, quiet
hours, consent flags), and the data of any owner who turned robot access on. R1 serves one owner per
installation; binding the role to one owner in the database comes with a second owner.
"""

from sqlalchemy.engine import Connection

APP, TOOLS = "sanding_app", "sanding_tools"

# Frozen into sanding_robot_suggest(); tests/test_dbroles.py checks they still match memory.py.
SUGGEST_MAX_TEXT = 280
SUGGEST_PER_DAY = 20
SUGGEST_ACTION = "tool.sanding_remember"

# Reminder columns the robot tools may read: not the notes, which the robot never reads aloud.
TOOLS_REMINDER_COLUMNS = ("id", "owner_id", "workspace_id", "title", "timezone", "first_due_at", "anchor_time",
                          "recurrence", "next_due_at", "status", "speak_in_quiet_hours", "robot_visible",
                          "schedule_since", "created_at", "updated_at")

# Owner columns the robot tools may read: everything except the two credentials, which the Owner
# model defers so that ordinary owner queries never select them.
TOOLS_OWNER_COLUMNS = ("id", "username", "totp_last_step", "timezone", "quiet_start", "quiet_end",
                       "robot_reminder_access", "robot_access_approved_at", "robot_memory_access",
                       "robot_memory_approved_at", "session_epoch", "failed_logins", "locked_until",
                       "created_at", "updated_at")

_REMINDER_CONSENT = """EXISTS (SELECT 1 FROM owners o WHERE o.id = owner_id
                          AND o.robot_reminder_access AND o.robot_access_approved_at IS NOT NULL)"""
_MEMORY_CONSENT = """EXISTS (SELECT 1 FROM owners o WHERE o.id = owner_id
                        AND o.robot_memory_access AND o.robot_memory_approved_at IS NOT NULL)"""


def _policy(name: str, table: str, rest: str) -> tuple[str, str]:
    return f"DROP POLICY IF EXISTS {name} ON {table}", f"CREATE POLICY {name} ON {table} {rest}"


_RLS_TABLES = ("reminders", "reminder_occurrences", "memories", "heartbeats", "audit_events")

_SUGGEST = f"""
CREATE OR REPLACE FUNCTION public.sanding_robot_suggest(p_owner uuid, p_text text)
RETURNS text LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $fn$
-- The robot's only way to write a memory. Returns denied | invalid | limit | saved. "saved" only
-- queues the text: the worker files it as a candidate for the owner's review in its own transaction,
-- where it checks for duplicates, including memories the robot may not see. This function never
-- reads memories, so its work and statistics are the same whatever the text matches. Every accepted
-- call is audited and counts toward the allowance.
DECLARE
  allowed boolean; approved timestamptz; ws uuid; used integer; stamp timestamptz;
BEGIN
  -- A no-op update, not just a row lock: it serializes with revocation and console saves, and a
  -- concurrent call in a REPEATABLE READ snapshot fails instead of counting from a stale snapshot.
  UPDATE public.owners o SET updated_at = o.updated_at WHERE o.id = p_owner
    RETURNING o.robot_memory_access AND o.robot_memory_approved_at IS NOT NULL, o.robot_memory_approved_at
    INTO allowed, approved;
  IF allowed IS NOT TRUE THEN RETURN 'denied'; END IF;
  SELECT w.id INTO ws FROM public.workspaces w WHERE w.owner_id = p_owner AND w.kind = 'personal';
  IF ws IS NULL THEN RETURN 'denied'; END IF;
  IF p_text IS NULL OR char_length(p_text) NOT BETWEEN 1 AND {SUGGEST_MAX_TEXT} OR p_text ~ '[[:cntrl:]]' THEN
    RETURN 'invalid';
  END IF;
  -- The clock now, after the lock: a transaction opened long ago cannot backdate its calls out of
  -- the allowance window.
  stamp := clock_timestamp();
  SELECT count(*) INTO used FROM public.audit_events a WHERE a.owner_id = p_owner
    AND a.action = '{SUGGEST_ACTION}' AND a.outcome = 'ok' AND a.at > stamp - interval '24 hours';
  IF used >= {SUGGEST_PER_DAY} THEN RETURN 'limit'; END IF;
  -- Bound to the approval in force now: the worker drops it if consent was withdrawn meanwhile,
  -- even if it was turned on again.
  INSERT INTO public.memory_suggestions (id, owner_id, workspace_id, text, consent_at, created_at)
    VALUES (gen_random_uuid(), p_owner, ws, p_text, approved, stamp);
  INSERT INTO public.audit_events (id, at, actor, action, outcome, owner_id, workspace_id, target_type, target_id, detail)
    VALUES (gen_random_uuid(), stamp, 'robot_tool', '{SUGGEST_ACTION}', 'ok', p_owner, ws, '', '',
            jsonb_build_object('reason', 'queued'));
  RETURN 'saved';
END
$fn$"""

GRANTS_V1 = (
    # Roles: create, or refuse one that already exists with more power than it should have.
    f"""DO $$
        DECLARE r text;
        BEGIN
          FOREACH r IN ARRAY ARRAY['{APP}', '{TOOLS}'] LOOP
            IF NOT EXISTS (SELECT FROM pg_roles WHERE rolname = r) THEN
              EXECUTE format('CREATE ROLE %I NOLOGIN', r);
            ELSIF EXISTS (SELECT FROM pg_roles WHERE rolname = r AND (rolsuper OR rolcreaterole OR rolcreatedb
                                                                      OR rolbypassrls OR rolreplication))
               OR EXISTS (SELECT FROM pg_auth_members m JOIN pg_roles g ON g.oid = m.roleid
                          JOIN pg_roles u ON u.oid = m.member WHERE u.rolname = r OR g.rolname = r)
               OR EXISTS (SELECT FROM pg_class WHERE relowner = (SELECT oid FROM pg_roles WHERE rolname = r))
               OR EXISTS (SELECT FROM pg_proc WHERE proowner = (SELECT oid FROM pg_roles WHERE rolname = r))
               OR EXISTS (SELECT FROM pg_namespace WHERE nspowner = (SELECT oid FROM pg_roles WHERE rolname = r)) THEN
              RAISE EXCEPTION 'role % already exists with extra rights, memberships or objects', r;
            END IF;
          END LOOP;
          EXECUTE format('GRANT CONNECT ON DATABASE %I TO {APP}, {TOOLS}', current_database());
        END $$""",
    # Start from nothing, so the direct grants below are exactly what each role has in this schema,
    # even for a reused role (one that owns objects is refused above).
    f"REVOKE ALL ON ALL TABLES IN SCHEMA public FROM {APP}, {TOOLS}",
    f"REVOKE ALL ON ALL SEQUENCES IN SCHEMA public FROM {APP}, {TOOLS}",
    f"REVOKE ALL ON ALL FUNCTIONS IN SCHEMA public FROM {APP}, {TOOLS}",
    f"REVOKE CREATE ON SCHEMA public FROM {APP}, {TOOLS}",
    "REVOKE CREATE ON SCHEMA public FROM PUBLIC",
    f"GRANT USAGE ON SCHEMA public TO {APP}, {TOOLS}",
    # The application: data, not schema; the audit trail is append-only; the version is read-only.
    f"GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES IN SCHEMA public TO {APP}",
    f"REVOKE UPDATE, DELETE, TRUNCATE ON audit_events FROM {APP}",
    f"REVOKE DELETE, TRUNCATE ON owners, workspaces FROM {APP}",
    # The robot has no rights on its suggestion queue: only sanding_robot_suggest() writes it.
    f"""DO $$ BEGIN
          IF to_regclass('alembic_version') IS NOT NULL THEN
            REVOKE INSERT, UPDATE, DELETE, TRUNCATE ON alembic_version FROM {APP};
          END IF;
        END $$""",
    f"GRANT USAGE, SELECT ON ALL SEQUENCES IN SCHEMA public TO {APP}",
    # Tables that later migrations create (as the migrating superuser) are the application's too,
    # but never the robot's: each robot grant is explicit. A table that must be restricted from the
    # application revokes in its own migration.
    f"ALTER DEFAULT PRIVILEGES IN SCHEMA public GRANT SELECT, INSERT, UPDATE, DELETE ON TABLES TO {APP}",
    f"ALTER DEFAULT PRIVILEGES IN SCHEMA public GRANT USAGE, SELECT ON SEQUENCES TO {APP}",
    # The robot tools: columns and tables.
    f"GRANT SELECT ({', '.join(TOOLS_OWNER_COLUMNS)}) ON owners TO {TOOLS}",
    f"GRANT SELECT ({', '.join(TOOLS_REMINDER_COLUMNS)}) ON reminders TO {TOOLS}",
    f"GRANT SELECT ON workspaces, reminder_occurrences, memories TO {TOOLS}",
    # Audit: append only; (id, at) because the insert returns its server-set timestamp.
    f"GRANT INSERT ON audit_events TO {TOOLS}",
    f"GRANT SELECT (id, at) ON audit_events TO {TOOLS}",
    f"GRANT SELECT, INSERT, UPDATE ON heartbeats TO {TOOLS}",
    # Row-level security: the application sees every row; the robot only what the owner allowed.
    *(f"ALTER TABLE {t} ENABLE ROW LEVEL SECURITY" for t in _RLS_TABLES),
    *(s for t in _RLS_TABLES for s in _policy("app_all", t, f"TO {APP} USING (true) WITH CHECK (true)")),
    *_policy("robot_reminders", "reminders", f"FOR SELECT TO {TOOLS} USING (robot_visible AND {_REMINDER_CONSENT})"),
    # The subquery on reminders is itself filtered by the policy above.
    *_policy("robot_occurrences", "reminder_occurrences",
             f"FOR SELECT TO {TOOLS} USING (EXISTS (SELECT 1 FROM reminders r WHERE r.id = reminder_id))"),
    *_policy("robot_memories", "memories",
             f"FOR SELECT TO {TOOLS} USING (status = 'active' AND robot_visible AND {_MEMORY_CONSENT})"),
    *_policy("robot_heartbeat", "heartbeats",
             f"TO {TOOLS} USING (name = 'mcp_connector') WITH CHECK (name = 'mcp_connector')"),
    # Audit rows the robot adds are its own, stamped now, and never the accepted suggestions that
    # sanding_robot_suggest() alone writes and counts: it cannot spend or forge the allowance.
    *_policy("robot_audit_read", "audit_events", f"FOR SELECT TO {TOOLS} USING (true)"),
    *_policy("robot_audit_add", "audit_events",
             f"""FOR INSERT TO {TOOLS} WITH CHECK (actor = 'robot_tool' AND action LIKE 'tool.%' AND at = now()
                 AND NOT (action = '{SUGGEST_ACTION}' AND outcome = 'ok'))"""),
    # The robot's single memory write.
    _SUGGEST,
    "REVOKE ALL ON FUNCTION public.sanding_robot_suggest(uuid, text) FROM PUBLIC",
    f"GRANT EXECUTE ON FUNCTION public.sanding_robot_suggest(uuid, text) TO {APP}, {TOOLS}",
)

REVOKE_V1 = (
    "DROP FUNCTION IF EXISTS public.sanding_robot_suggest(uuid, text)",
    *(f"DROP POLICY IF EXISTS {p} ON {t}" for t in _RLS_TABLES
      for p in ("app_all", "robot_reminders", "robot_occurrences", "robot_memories", "robot_heartbeat",
                "robot_audit_read", "robot_audit_add")),
    *(f"ALTER TABLE {t} DISABLE ROW LEVEL SECURITY" for t in _RLS_TABLES),
    f"""DO $$ BEGIN
          IF EXISTS (SELECT FROM pg_roles WHERE rolname = '{APP}') THEN
            ALTER DEFAULT PRIVILEGES IN SCHEMA public REVOKE ALL ON TABLES FROM {APP};
            ALTER DEFAULT PRIVILEGES IN SCHEMA public REVOKE ALL ON SEQUENCES FROM {APP};
            REVOKE ALL ON ALL TABLES IN SCHEMA public FROM {APP};
            REVOKE ALL ON ALL SEQUENCES IN SCHEMA public FROM {APP};
            REVOKE USAGE ON SCHEMA public FROM {APP};
            EXECUTE format('REVOKE CONNECT ON DATABASE %I FROM {APP}', current_database());
          END IF;
          IF EXISTS (SELECT FROM pg_roles WHERE rolname = '{TOOLS}') THEN
            REVOKE ALL ON ALL TABLES IN SCHEMA public FROM {TOOLS};
            REVOKE USAGE ON SCHEMA public FROM {TOOLS};
            EXECUTE format('REVOKE CONNECT ON DATABASE %I FROM {TOOLS}', current_database());
          END IF;
        END $$""",
)

_RLS_TABLES_V2 = ("capability_grants", "capability_executions")

GRANTS_V2 = (
    # Append-only capability execution log for the application; no robot access to approvals or grant writes.
    f"GRANT SELECT, INSERT, UPDATE, DELETE ON capability_grants, capability_approvals TO {APP}",
    f"GRANT SELECT, INSERT ON capability_executions TO {APP}",
    f"REVOKE UPDATE, DELETE, TRUNCATE ON capability_executions FROM {APP}",
    f"GRANT SELECT ON capability_grants TO {TOOLS}",
    f"GRANT INSERT ON capability_executions TO {TOOLS}",
    f"GRANT SELECT (id, owner_id, workspace_id, capability, actor, outcome, created_at) ON capability_executions TO {TOOLS}",
    *(f"ALTER TABLE {t} ENABLE ROW LEVEL SECURITY" for t in _RLS_TABLES_V2),
    *(s for t in _RLS_TABLES_V2 for s in _policy("app_all", t, f"TO {APP} USING (true) WITH CHECK (true)")),
    *_policy("robot_capability_grants", "capability_grants",
             f"FOR SELECT TO {TOOLS} USING (enabled AND approved_at IS NOT NULL AND grant_level <> 'L0')"),
    *_policy("robot_capability_exec_read", "capability_executions",
             f"FOR SELECT TO {TOOLS} USING (actor = 'robot_tool')"),
    *_policy("robot_capability_exec_add", "capability_executions",
             f"FOR INSERT TO {TOOLS} WITH CHECK (actor = 'robot_tool')"),
)

REVOKE_V2 = (
    *(f"DROP POLICY IF EXISTS {p} ON {t}" for t in _RLS_TABLES_V2
      for p in ("app_all", "robot_capability_grants", "robot_capability_exec_read", "robot_capability_exec_add")),
    *(f"ALTER TABLE {t} DISABLE ROW LEVEL SECURITY" for t in _RLS_TABLES_V2),
    f"""DO $$ BEGIN
          IF EXISTS (SELECT FROM pg_roles WHERE rolname = '{TOOLS}') THEN
            REVOKE ALL ON capability_grants, capability_executions FROM {TOOLS};
          END IF;
          IF EXISTS (SELECT FROM pg_roles WHERE rolname = '{APP}') THEN
            REVOKE ALL ON capability_grants, capability_approvals, capability_executions FROM {APP};
          END IF;
        END $$""",
)

CURRENT = GRANTS_V1 + GRANTS_V2


def apply(conn: Connection, statements: tuple[str, ...] = CURRENT) -> None:
    """Sent to the driver, not through text(): the function body contains ':cntrl:', which text() would
    take for a bind parameter. The driver still formats '%', so it is doubled."""
    for statement in statements:
        conn.exec_driver_sql(statement.replace("%", "%%"))
