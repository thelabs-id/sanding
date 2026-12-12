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

# Robot-accessible capabilities frozen into sanding_robot_capability_admit().
ROBOT_CAPABILITIES = ("weather.forecast",)

_ROBOT_CAPABILITY_ADMIT = """
CREATE OR REPLACE FUNCTION public.sanding_robot_capability_admit(
  p_owner uuid, p_workspace uuid, p_capability text
) RETURNS TABLE(status text, execution_id uuid, grant_level text, allowed_providers jsonb, config jsonb, grant_revision uuid)
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $fn$
-- Narrow reservation interface for the robot tools role: only weather.forecast in the owner's
-- personal workspace, server-assigned clock_timestamp(), strict lock order (owners -> grant),
-- and hourly quota across all admitted attempts (never refunded by a caller-supplied outcome).
DECLARE
  g public.capability_grants%ROWTYPE;
  used integer;
  stamp timestamptz;
  eid uuid;
BEGIN
  IF p_capability <> 'weather.forecast' THEN
    RETURN QUERY SELECT 'denied'::text, NULL::uuid, 'L0'::text, '[]'::jsonb, '{}'::jsonb, NULL::uuid;
    RETURN;
  END IF;
  PERFORM 1 FROM public.owners o WHERE o.id = p_owner FOR KEY SHARE;
  IF NOT FOUND THEN
    RETURN QUERY SELECT 'denied'::text, NULL::uuid, 'L0'::text, '[]'::jsonb, '{}'::jsonb, NULL::uuid;
    RETURN;
  END IF;
  PERFORM 1 FROM public.workspaces w WHERE w.id = p_workspace AND w.owner_id = p_owner AND w.kind = 'personal';
  IF NOT FOUND THEN
    RETURN QUERY SELECT 'denied'::text, NULL::uuid, 'L0'::text, '[]'::jsonb, '{}'::jsonb, NULL::uuid;
    RETURN;
  END IF;
  -- A no-op update, not just a row lock: a concurrent call in a REPEATABLE READ snapshot fails
  -- with a serialization error instead of counting against a stale snapshot.
  UPDATE public.capability_grants cg SET updated_at = cg.updated_at
    WHERE cg.owner_id = p_owner AND cg.workspace_id = p_workspace AND cg.capability = p_capability
      AND cg.enabled AND cg.approved_at IS NOT NULL AND cg.grant_level <> 'L0'
    RETURNING * INTO g;
  IF NOT FOUND THEN
    RETURN QUERY SELECT 'denied'::text, NULL::uuid, 'L0'::text, '[]'::jsonb, '{}'::jsonb, NULL::uuid;
    RETURN;
  END IF;
  stamp := clock_timestamp();
  SELECT count(*) INTO used FROM public.capability_executions e
    WHERE e.owner_id = p_owner AND e.workspace_id = p_workspace
      AND e.capability = p_capability
      AND (e.outcome IN ('pending', 'ok', 'error') OR (e.outcome = 'denied' AND e.reason = 'revoked_in_flight'))
      AND e.created_at >= stamp - interval '1 hour';
  IF used >= g.max_calls_per_hour THEN
    RETURN QUERY SELECT 'rate_limited'::text, NULL::uuid, g.grant_level::text, g.allowed_providers, g.config, g.revision;
    RETURN;
  END IF;
  eid := gen_random_uuid();
  INSERT INTO public.capability_executions
    (id, owner_id, workspace_id, capability, actor, grant_level, provider, outcome, reason, duration_ms, created_at)
  VALUES
    (eid, p_owner, p_workspace, p_capability, 'robot_tool', g.grant_level, '', 'pending', 'in_flight', 0, stamp);
  RETURN QUERY SELECT 'admitted'::text, eid, g.grant_level::text, g.allowed_providers, g.config, g.revision;
END
$fn$"""

_ROBOT_CAPABILITY_FINISH = """
CREATE OR REPLACE FUNCTION public.sanding_robot_capability_finish(
  p_execution_id uuid, p_grant_revision uuid, p_outcome text, p_provider text, p_reason text, p_duration_ms integer
) RETURNS text LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $fn$
-- Finalize a robot execution reserved by sanding_robot_capability_admit(): returns
-- 'ok' | 'error' | 'revoked' | 'interrupted'. Serializes with grant revocation/edits using
-- strict global lock order (owners -> capability_grants -> capability_executions).
DECLARE
  ex public.capability_executions%ROWTYPE;
  g public.capability_grants%ROWTYPE;
  prov text;
  final_outcome text;
  final_reason text;
BEGIN
  IF p_outcome NOT IN ('ok', 'error', 'denied') THEN
    RETURN 'interrupted';
  END IF;
  SELECT * INTO ex FROM public.capability_executions WHERE id = p_execution_id AND actor = 'robot_tool';
  IF NOT FOUND OR ex.outcome <> 'pending' THEN
    RETURN 'interrupted';
  END IF;
  PERFORM 1 FROM public.owners o WHERE o.id = ex.owner_id FOR KEY SHARE;
  SELECT * INTO g FROM public.capability_grants cg
    WHERE cg.owner_id = ex.owner_id AND cg.workspace_id = ex.workspace_id AND cg.capability = ex.capability
    FOR SHARE;
  prov := left(coalesce(p_provider, ''), 32);
  IF NOT FOUND OR NOT g.enabled OR g.approved_at IS NULL OR g.grant_level = 'L0'
     OR g.revision IS DISTINCT FROM p_grant_revision
     OR (p_outcome = 'ok' AND NOT (g.allowed_providers ? prov))
     OR p_outcome = 'denied' THEN
    final_outcome := 'denied';
    final_reason := 'revoked_in_flight';
  ELSE
    final_outcome := p_outcome;
    final_reason := left(coalesce(p_reason, ''), 64);
  END IF;
  UPDATE public.capability_executions
    SET outcome = final_outcome,
        provider = prov,
        reason = final_reason,
        duration_ms = greatest(0, coalesce(p_duration_ms, 0))
    WHERE id = p_execution_id AND actor = 'robot_tool' AND outcome = 'pending';
  IF NOT FOUND THEN
    RETURN 'interrupted';
  END IF;
  IF final_outcome = 'denied' THEN
    RETURN 'revoked';
  END IF;
  RETURN final_outcome;
END
$fn$"""

_APP_CAPABILITY_ADMIT = """
CREATE OR REPLACE FUNCTION public.sanding_app_capability_admit(
  p_owner uuid, p_workspace uuid, p_capability text, p_reserve boolean DEFAULT true
) RETURNS TABLE(status text, execution_id uuid, grant_level text, allowed_providers jsonb, config jsonb, grant_revision uuid)
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $fn$
-- Serializes owner-initiated capability execution in strict lock order (owners -> grant) and checks
-- the shared hourly quota across all actors using clock_timestamp().
DECLARE
  g public.capability_grants%ROWTYPE;
  used integer;
  stamp timestamptz;
  eid uuid;
BEGIN
  PERFORM 1 FROM public.owners o WHERE o.id = p_owner FOR KEY SHARE;
  IF NOT FOUND THEN
    RETURN QUERY SELECT 'denied'::text, NULL::uuid, 'L0'::text, '[]'::jsonb, '{}'::jsonb, NULL::uuid;
    RETURN;
  END IF;
  -- A no-op update, not just a row lock: a concurrent call in a REPEATABLE READ snapshot fails
  -- with a serialization error instead of counting against a stale snapshot.
  UPDATE public.capability_grants cg SET updated_at = cg.updated_at
    WHERE cg.owner_id = p_owner AND cg.workspace_id = p_workspace AND cg.capability = p_capability
      AND cg.enabled AND cg.approved_at IS NOT NULL AND cg.grant_level <> 'L0'
    RETURNING * INTO g;
  IF NOT FOUND THEN
    RETURN QUERY SELECT 'denied'::text, NULL::uuid, 'L0'::text, '[]'::jsonb, '{}'::jsonb, NULL::uuid;
    RETURN;
  END IF;
  stamp := clock_timestamp();
  SELECT count(*) INTO used FROM public.capability_executions e
    WHERE e.owner_id = p_owner AND e.workspace_id = p_workspace
      AND e.capability = p_capability
      AND (e.outcome IN ('pending', 'ok', 'error') OR (e.outcome = 'denied' AND e.reason = 'revoked_in_flight'))
      AND e.created_at >= stamp - interval '1 hour';
  IF used >= g.max_calls_per_hour THEN
    RETURN QUERY SELECT 'rate_limited'::text, NULL::uuid, g.grant_level::text, g.allowed_providers, g.config, g.revision;
    RETURN;
  END IF;
  IF p_reserve THEN
    eid := gen_random_uuid();
    INSERT INTO public.capability_executions
      (id, owner_id, workspace_id, capability, actor, grant_level, provider, outcome, reason, duration_ms, created_at)
    VALUES
      (eid, p_owner, p_workspace, p_capability, 'owner', g.grant_level, '', 'pending', 'in_flight', 0, stamp);
    RETURN QUERY SELECT 'admitted'::text, eid, g.grant_level::text, g.allowed_providers, g.config, g.revision;
  ELSE
    RETURN QUERY SELECT 'admitted'::text, NULL::uuid, g.grant_level::text, g.allowed_providers, g.config, g.revision;
  END IF;
END
$fn$"""

_ROBOT_CAPABILITY_LOCK_DISPATCH = """
CREATE OR REPLACE FUNCTION public.sanding_robot_capability_lock_dispatch(
  p_owner uuid, p_workspace uuid, p_grant_revision uuid, p_provider text
) RETURNS boolean LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $fn$
-- Acquires owners (FOR KEY SHARE) -> capability_grants (FOR SHARE) in the caller's short dispatch
-- transaction so grant revocation cannot commit between authorization and sending request bytes.
DECLARE
  g public.capability_grants%ROWTYPE;
BEGIN
  PERFORM 1 FROM public.owners o WHERE o.id = p_owner FOR KEY SHARE;
  IF NOT FOUND THEN RETURN false; END IF;
  SELECT * INTO g FROM public.capability_grants cg
    WHERE cg.owner_id = p_owner AND cg.workspace_id = p_workspace
      AND cg.capability = 'weather.forecast'
    FOR SHARE;
  IF NOT FOUND OR NOT g.enabled OR g.approved_at IS NULL OR g.grant_level = 'L0'
     OR g.revision IS DISTINCT FROM p_grant_revision
     OR NOT (g.allowed_providers ? coalesce(p_provider, '')) THEN
    RETURN false;
  END IF;
  RETURN true;
END
$fn$"""

_APP_CAPABILITY_LOCK_DISPATCH = """
CREATE OR REPLACE FUNCTION public.sanding_app_capability_lock_dispatch(
  p_owner uuid, p_workspace uuid, p_grant_revision uuid, p_provider text, p_expected_epoch integer DEFAULT NULL
) RETURNS boolean LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $fn$
DECLARE
  cur_epoch integer;
  g public.capability_grants%ROWTYPE;
BEGIN
  SELECT o.session_epoch INTO cur_epoch FROM public.owners o WHERE o.id = p_owner FOR SHARE;
  IF NOT FOUND THEN RETURN false; END IF;
  IF p_expected_epoch IS NOT NULL AND cur_epoch IS DISTINCT FROM p_expected_epoch THEN
    RETURN false;
  END IF;
  SELECT * INTO g FROM public.capability_grants cg
    WHERE cg.owner_id = p_owner AND cg.workspace_id = p_workspace
      AND cg.capability = 'weather.forecast'
    FOR SHARE;
  IF NOT FOUND OR NOT g.enabled OR g.approved_at IS NULL OR g.grant_level = 'L0'
     OR g.revision IS DISTINCT FROM p_grant_revision
     OR NOT (g.allowed_providers ? coalesce(p_provider, '')) THEN
    RETURN false;
  END IF;
  RETURN true;
END
$fn$"""

_APP_CAPABILITY_FINISH = """
CREATE OR REPLACE FUNCTION public.sanding_app_capability_finish(
  p_execution_id uuid, p_grant_revision uuid, p_outcome text, p_provider text, p_reason text,
  p_duration_ms integer, p_expected_epoch integer DEFAULT NULL
) RETURNS text LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $fn$
DECLARE
  ex public.capability_executions%ROWTYPE;
  cur_epoch integer;
  g public.capability_grants%ROWTYPE;
  prov text;
  final_outcome text;
  final_reason text;
BEGIN
  IF p_outcome NOT IN ('ok', 'error', 'denied') THEN
    RETURN 'interrupted';
  END IF;
  SELECT * INTO ex FROM public.capability_executions WHERE id = p_execution_id AND actor = 'owner';
  IF NOT FOUND OR ex.outcome <> 'pending' THEN
    RETURN 'interrupted';
  END IF;
  SELECT o.session_epoch INTO cur_epoch FROM public.owners o WHERE o.id = ex.owner_id FOR SHARE;
  SELECT * INTO g FROM public.capability_grants cg
    WHERE cg.owner_id = ex.owner_id AND cg.workspace_id = ex.workspace_id AND cg.capability = ex.capability
    FOR SHARE;
  prov := left(coalesce(p_provider, ''), 32);
  IF NOT FOUND OR NOT g.enabled OR g.approved_at IS NULL OR g.grant_level = 'L0'
     OR g.revision IS DISTINCT FROM p_grant_revision
     OR (p_expected_epoch IS NOT NULL AND cur_epoch IS DISTINCT FROM p_expected_epoch)
     OR (p_outcome = 'ok' AND NOT (g.allowed_providers ? prov))
     OR p_outcome = 'denied' THEN
    final_outcome := 'denied';
    final_reason := 'revoked_in_flight';
  ELSE
    final_outcome := p_outcome;
    final_reason := left(coalesce(p_reason, ''), 64);
  END IF;
  UPDATE public.capability_executions
    SET outcome = final_outcome,
        provider = prov,
        reason = final_reason,
        duration_ms = greatest(0, coalesce(p_duration_ms, 0))
    WHERE id = p_execution_id AND actor = 'owner' AND outcome = 'pending';
  IF NOT FOUND THEN
    RETURN 'interrupted';
  END IF;
  IF final_outcome = 'denied' THEN
    RETURN 'revoked';
  END IF;
  RETURN final_outcome;
END
$fn$"""

_SWEEP_STALE_EXECUTIONS = """
CREATE OR REPLACE FUNCTION public.sanding_sweep_stale_executions(
  p_max_age_seconds integer DEFAULT 60
) RETURNS integer LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $fn$
-- Reconciles interrupted in-flight reservations to a terminal outcome after their deadline passes.
DECLARE
  updated_count integer;
BEGIN
  IF p_max_age_seconds < 0 THEN
    RETURN 0;
  END IF;
  UPDATE public.capability_executions
    SET outcome = 'error', reason = 'interrupted'
    WHERE outcome = 'pending'
      AND created_at <= clock_timestamp() - make_interval(secs => p_max_age_seconds);
  GET DIAGNOSTICS updated_count = ROW_COUNT;
  RETURN updated_count;
END
$fn$"""

GRANTS_V2 = (
    # Append-only capability execution log for the application; robot has zero direct writes to
    # capability_executions, capability_grants or capability_approvals.
    f"GRANT SELECT, INSERT, UPDATE, DELETE ON capability_grants, capability_approvals TO {APP}",
    f"GRANT SELECT, INSERT ON capability_executions TO {APP}",
    f"REVOKE UPDATE, DELETE, TRUNCATE ON capability_executions FROM {APP}",
    f"GRANT SELECT ON capability_grants TO {TOOLS}",
    f"REVOKE ALL ON capability_executions, capability_approvals FROM {TOOLS}",
    *(f"ALTER TABLE {t} ENABLE ROW LEVEL SECURITY" for t in _RLS_TABLES_V2),
    *(s for t in _RLS_TABLES_V2 for s in _policy("app_all", t, f"TO {APP} USING (true) WITH CHECK (true)")),
    *_policy("robot_capability_grants", "capability_grants",
             f"FOR SELECT TO {TOOLS} USING (capability = 'weather.forecast' AND enabled "
             "AND approved_at IS NOT NULL AND grant_level <> 'L0')"),
    _ROBOT_CAPABILITY_ADMIT,
    _ROBOT_CAPABILITY_LOCK_DISPATCH,
    _ROBOT_CAPABILITY_FINISH,
    _APP_CAPABILITY_ADMIT,
    _APP_CAPABILITY_LOCK_DISPATCH,
    _APP_CAPABILITY_FINISH,
    _SWEEP_STALE_EXECUTIONS,
    "REVOKE ALL ON FUNCTION public.sanding_robot_capability_admit(uuid, uuid, text) FROM PUBLIC",
    "REVOKE ALL ON FUNCTION public.sanding_robot_capability_lock_dispatch(uuid, uuid, uuid, text) FROM PUBLIC",
    "REVOKE ALL ON FUNCTION public.sanding_robot_capability_finish(uuid, uuid, text, text, text, integer) FROM PUBLIC",
    "REVOKE ALL ON FUNCTION public.sanding_app_capability_admit(uuid, uuid, text, boolean) FROM PUBLIC",
    "REVOKE ALL ON FUNCTION public.sanding_app_capability_lock_dispatch(uuid, uuid, uuid, text, integer) FROM PUBLIC",
    "REVOKE ALL ON FUNCTION public.sanding_app_capability_finish(uuid, uuid, text, text, text, integer, integer) FROM PUBLIC",
    "REVOKE ALL ON FUNCTION public.sanding_sweep_stale_executions(integer) FROM PUBLIC",
    f"GRANT EXECUTE ON FUNCTION public.sanding_robot_capability_admit(uuid, uuid, text) TO {APP}, {TOOLS}",
    f"GRANT EXECUTE ON FUNCTION public.sanding_robot_capability_lock_dispatch(uuid, uuid, uuid, text) TO {APP}, {TOOLS}",
    f"GRANT EXECUTE ON FUNCTION public.sanding_robot_capability_finish(uuid, uuid, text, text, text, integer) TO {APP}, {TOOLS}",
    f"GRANT EXECUTE ON FUNCTION public.sanding_app_capability_admit(uuid, uuid, text, boolean) TO {APP}",
    f"GRANT EXECUTE ON FUNCTION public.sanding_app_capability_lock_dispatch(uuid, uuid, uuid, text, integer) TO {APP}",
    f"GRANT EXECUTE ON FUNCTION public.sanding_app_capability_finish(uuid, uuid, text, text, text, integer, integer) TO {APP}",
    f"GRANT EXECUTE ON FUNCTION public.sanding_sweep_stale_executions(integer) TO {APP}",
)

REVOKE_V2 = (
    "DROP FUNCTION IF EXISTS public.sanding_robot_capability_admit(uuid, uuid, text)",
    "DROP FUNCTION IF EXISTS public.sanding_robot_capability_lock_dispatch(uuid, uuid, uuid, text)",
    "DROP FUNCTION IF EXISTS public.sanding_robot_capability_finish(uuid, uuid, text, text, text, integer)",
    "DROP FUNCTION IF EXISTS public.sanding_app_capability_admit(uuid, uuid, text, boolean)",
    "DROP FUNCTION IF EXISTS public.sanding_app_capability_lock_dispatch(uuid, uuid, uuid, text, integer)",
    "DROP FUNCTION IF EXISTS public.sanding_app_capability_finish(uuid, uuid, text, text, text, integer, integer)",
    "DROP FUNCTION IF EXISTS public.sanding_sweep_stale_executions(integer)",
    *(f"DROP POLICY IF EXISTS {p} ON {t}" for t in _RLS_TABLES_V2
      for p in ("app_all", "robot_capability_grants")),
    *(f"ALTER TABLE {t} DISABLE ROW LEVEL SECURITY" for t in _RLS_TABLES_V2),
    f"""DO $$ BEGIN
          IF EXISTS (SELECT FROM pg_roles WHERE rolname = '{TOOLS}') THEN
            REVOKE ALL ON capability_grants, capability_executions, capability_approvals FROM {TOOLS};
          END IF;
          IF EXISTS (SELECT FROM pg_roles WHERE rolname = '{APP}') THEN
            REVOKE ALL ON capability_grants, capability_approvals, capability_executions FROM {APP};
          END IF;
        END $$""",
)

CURRENT_V2 = GRANTS_V1 + GRANTS_V2

# V3: expand robot-accessible read-only capabilities to include web.search (Jina AI) and generalize
# dispatch-lock functions across capabilities while keeping GRANTS_V1 and GRANTS_V2 frozen.
ROBOT_CAPABILITIES_V3 = ("weather.forecast", "web.search")

_ROBOT_CAPABILITY_ADMIT_V3 = """
CREATE OR REPLACE FUNCTION public.sanding_robot_capability_admit(
  p_owner uuid, p_workspace uuid, p_capability text
) RETURNS TABLE(status text, execution_id uuid, grant_level text, allowed_providers jsonb, config jsonb, grant_revision uuid)
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $fn$
-- Narrow reservation interface for the robot tools role: only approved read-only capabilities
-- (weather.forecast, web.search) in the owner's personal workspace, server-assigned clock_timestamp(),
-- strict lock order (owners -> grant), and hourly quota across all admitted attempts.
DECLARE
  g public.capability_grants%ROWTYPE;
  used integer;
  stamp timestamptz;
  eid uuid;
BEGIN
  IF p_capability NOT IN ('weather.forecast', 'web.search') THEN
    RETURN QUERY SELECT 'denied'::text, NULL::uuid, 'L0'::text, '[]'::jsonb, '{}'::jsonb, NULL::uuid;
    RETURN;
  END IF;
  PERFORM 1 FROM public.owners o WHERE o.id = p_owner FOR KEY SHARE;
  IF NOT FOUND THEN
    RETURN QUERY SELECT 'denied'::text, NULL::uuid, 'L0'::text, '[]'::jsonb, '{}'::jsonb, NULL::uuid;
    RETURN;
  END IF;
  PERFORM 1 FROM public.workspaces w WHERE w.id = p_workspace AND w.owner_id = p_owner AND w.kind = 'personal';
  IF NOT FOUND THEN
    RETURN QUERY SELECT 'denied'::text, NULL::uuid, 'L0'::text, '[]'::jsonb, '{}'::jsonb, NULL::uuid;
    RETURN;
  END IF;
  UPDATE public.capability_grants cg SET updated_at = cg.updated_at
    WHERE cg.owner_id = p_owner AND cg.workspace_id = p_workspace AND cg.capability = p_capability
      AND cg.enabled AND cg.approved_at IS NOT NULL AND cg.grant_level <> 'L0'
    RETURNING * INTO g;
  IF NOT FOUND THEN
    RETURN QUERY SELECT 'denied'::text, NULL::uuid, 'L0'::text, '[]'::jsonb, '{}'::jsonb, NULL::uuid;
    RETURN;
  END IF;
  stamp := clock_timestamp();
  SELECT count(*) INTO used FROM public.capability_executions e
    WHERE e.owner_id = p_owner AND e.workspace_id = p_workspace
      AND e.capability = p_capability
      AND (e.outcome IN ('pending', 'ok', 'error') OR (e.outcome = 'denied' AND e.reason = 'revoked_in_flight'))
      AND e.created_at >= stamp - interval '1 hour';
  IF used >= g.max_calls_per_hour THEN
    RETURN QUERY SELECT 'rate_limited'::text, NULL::uuid, g.grant_level::text, g.allowed_providers, g.config, g.revision;
    RETURN;
  END IF;
  eid := gen_random_uuid();
  INSERT INTO public.capability_executions
    (id, owner_id, workspace_id, capability, actor, grant_level, provider, outcome, reason, duration_ms, created_at)
  VALUES
    (eid, p_owner, p_workspace, p_capability, 'robot_tool', g.grant_level, '', 'pending', 'in_flight', 0, stamp);
  RETURN QUERY SELECT 'admitted'::text, eid, g.grant_level::text, g.allowed_providers, g.config, g.revision;
END
$fn$"""

_ROBOT_CAPABILITY_LOCK_DISPATCH_V3 = """
CREATE OR REPLACE FUNCTION public.sanding_robot_capability_lock_dispatch(
  p_owner uuid, p_workspace uuid, p_capability text, p_grant_revision uuid, p_provider text
) RETURNS boolean LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $fn$
DECLARE
  g public.capability_grants%ROWTYPE;
BEGIN
  IF p_capability NOT IN ('weather.forecast', 'web.search') THEN RETURN false; END IF;
  PERFORM 1 FROM public.owners o WHERE o.id = p_owner FOR KEY SHARE;
  IF NOT FOUND THEN RETURN false; END IF;
  SELECT * INTO g FROM public.capability_grants cg
    WHERE cg.owner_id = p_owner AND cg.workspace_id = p_workspace
      AND cg.capability = p_capability
    FOR SHARE;
  IF NOT FOUND OR NOT g.enabled OR g.approved_at IS NULL OR g.grant_level = 'L0'
     OR g.revision IS DISTINCT FROM p_grant_revision
     OR NOT (g.allowed_providers ? coalesce(p_provider, '')) THEN
    RETURN false;
  END IF;
  RETURN true;
END
$fn$"""

_APP_CAPABILITY_LOCK_DISPATCH_V3 = """
CREATE OR REPLACE FUNCTION public.sanding_app_capability_lock_dispatch(
  p_owner uuid, p_workspace uuid, p_capability text, p_grant_revision uuid, p_provider text,
  p_expected_epoch integer DEFAULT NULL
) RETURNS boolean LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $fn$
DECLARE
  cur_epoch integer;
  g public.capability_grants%ROWTYPE;
BEGIN
  IF p_capability NOT IN ('weather.forecast', 'web.search') THEN RETURN false; END IF;
  SELECT o.session_epoch INTO cur_epoch FROM public.owners o WHERE o.id = p_owner FOR SHARE;
  IF NOT FOUND THEN RETURN false; END IF;
  IF p_expected_epoch IS NOT NULL AND cur_epoch IS DISTINCT FROM p_expected_epoch THEN
    RETURN false;
  END IF;
  SELECT * INTO g FROM public.capability_grants cg
    WHERE cg.owner_id = p_owner AND cg.workspace_id = p_workspace
      AND cg.capability = p_capability
    FOR SHARE;
  IF NOT FOUND OR NOT g.enabled OR g.approved_at IS NULL OR g.grant_level = 'L0'
     OR g.revision IS DISTINCT FROM p_grant_revision
     OR NOT (g.allowed_providers ? coalesce(p_provider, '')) THEN
    RETURN false;
  END IF;
  RETURN true;
END
$fn$"""

GRANTS_V3 = (
    *_policy("robot_capability_grants", "capability_grants",
             f"FOR SELECT TO {TOOLS} USING (capability IN ('weather.forecast', 'web.search') AND enabled "
             "AND approved_at IS NOT NULL AND grant_level <> 'L0')"),
    _ROBOT_CAPABILITY_ADMIT_V3,
    # Keep V2 4-arg/5-arg weather-only lock_dispatch signatures intact so a code-only rollback
    # against schema 0008 continues dispatching weather without downtime.
    _ROBOT_CAPABILITY_LOCK_DISPATCH_V3,
    _APP_CAPABILITY_LOCK_DISPATCH_V3,
    "REVOKE ALL ON FUNCTION public.sanding_robot_capability_admit(uuid, uuid, text) FROM PUBLIC",
    "REVOKE ALL ON FUNCTION public.sanding_robot_capability_lock_dispatch(uuid, uuid, text, uuid, text) FROM PUBLIC",
    "REVOKE ALL ON FUNCTION public.sanding_app_capability_lock_dispatch(uuid, uuid, text, uuid, text, integer) FROM PUBLIC",
    f"GRANT EXECUTE ON FUNCTION public.sanding_robot_capability_admit(uuid, uuid, text) TO {APP}, {TOOLS}",
    f"GRANT EXECUTE ON FUNCTION public.sanding_robot_capability_lock_dispatch(uuid, uuid, text, uuid, text) TO {APP}, {TOOLS}",
    f"GRANT EXECUTE ON FUNCTION public.sanding_app_capability_lock_dispatch(uuid, uuid, text, uuid, text, integer) TO {APP}",
)

REVOKE_V3 = (
    "DROP FUNCTION IF EXISTS public.sanding_robot_capability_lock_dispatch(uuid, uuid, text, uuid, text)",
    "DROP FUNCTION IF EXISTS public.sanding_app_capability_lock_dispatch(uuid, uuid, text, uuid, text, integer)",
    _ROBOT_CAPABILITY_ADMIT,
    "REVOKE ALL ON FUNCTION public.sanding_robot_capability_admit(uuid, uuid, text) FROM PUBLIC",
    f"GRANT EXECUTE ON FUNCTION public.sanding_robot_capability_admit(uuid, uuid, text) TO {APP}, {TOOLS}",
    *_policy("robot_capability_grants", "capability_grants",
             f"FOR SELECT TO {TOOLS} USING (capability = 'weather.forecast' AND enabled "
             "AND approved_at IS NOT NULL AND grant_level <> 'L0')"),
)

CURRENT = GRANTS_V1 + GRANTS_V2 + GRANTS_V3


def apply(conn: Connection, statements: tuple[str, ...] = CURRENT) -> None:
    """Sent to the driver, not through text(): the function body contains ':cntrl:', which text() would
    take for a bind parameter. The driver still formats '%', so it is doubled."""
    for statement in statements:
        conn.exec_driver_sql(statement.replace("%", "%%"))
