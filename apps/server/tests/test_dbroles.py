"""Least-privilege database roles (dbroles.py, SECURITY-REVIEW.md #4b).

The rest of the suite already runs as the application role; these tests run the robot tools as
their own role with real data, and check that each role is refused what it must never do.
"""

import json
import uuid
from datetime import timedelta
from functools import lru_cache

import pytest
from psycopg.errors import InsufficientPrivilege
from sqlalchemy import create_engine, select, text
from sqlalchemy.exc import ProgrammingError

import sanding.db
from sanding import dbroles, mcp_connector, mcp_tools, memory, services
from sanding.models import Memory
from sanding.scheduling import utcnow

from .conftest import _test_url, admin_engine, make_owner
from .test_mcp_stdio import StdioServer


def role_engine(role):
    return create_engine(_test_url, connect_args={"options": f"-c role={role}"})


@pytest.fixture
def as_tools(monkeypatch):
    @lru_cache
    def engine():
        return role_engine(dbroles.TOOLS)

    monkeypatch.setattr(sanding.db, "engine", engine)
    sanding.db.session_factory.cache_clear()
    yield
    sanding.db.session_factory.cache_clear()


def with_data(session):
    owner = make_owner(session, robot_access=True, memory_access=True)
    services.create_reminder(session, owner, title="Take vitamins", notes="", due_at=utcnow() + timedelta(hours=2),
                             recurrence="daily", speak_in_quiet_hours=True)
    memory.create_memory(session, owner, "I take my coffee without sugar")
    session.commit()
    return owner


def test_the_robot_tools_work_as_their_role_with_real_data(session):
    with_data(session)
    server = StdioServer()
    try:
        server.request("initialize", {"protocolVersion": "2025-06-18", "capabilities": {},
                                      "clientInfo": {"name": "sanding-test", "version": "0"}})
        server.send({"jsonrpc": "2.0", "method": "notifications/initialized"})
        error, reply = server.call("sanding_reminders", {})
        assert not error and [r["title"] for r in json.loads(reply)["upcoming"]] == ["Take vitamins"]
        error, reply = server.call("sanding_preferences", {"topic": "coffee"})
        assert not error and json.loads(reply)["preferences"][0]["preference"] == "I take my coffee without sugar"
        error, reply = server.call("sanding_remember", {"preference": "I like walking after dinner"})
        assert not error and json.loads(reply)["saved"] is True
    finally:
        server.close()


def test_the_connector_records_its_state_and_refusals_as_the_tools_role(session, as_tools):
    make_owner(session)
    session.commit()
    mcp_connector.report(True, mcp_connector._generation, since="test")  # the current session's generation
    mcp_tools.audit_call("owner", "rejected", "over_budget", {"dropped_calls": 3})
    with admin_engine.connect() as conn:
        assert conn.execute(text("SELECT info->>'since' FROM heartbeats WHERE name = 'mcp_connector'")).scalar() == "test"
        assert conn.execute(text("SELECT count(*) FROM audit_events WHERE detail->>'reason' = 'over_budget'")).scalar() == 1


def tools_sees(sql):
    with role_engine(dbroles.TOOLS).connect() as conn:
        return sorted(conn.execute(text(sql)).scalars())


def test_the_robot_role_sees_only_what_the_owner_allowed(session):
    owner = with_data(session)
    services.create_reminder(session, owner, title="Private one", notes="", due_at=utcnow() + timedelta(hours=3),
                             recurrence="none", robot_visible=False)
    memory.create_memory(session, owner, "My doctor is on Thursdays", robot_visible=False)
    memory.create_memory(session, owner, "I like jazz", source="robot")  # a candidate, not yet confirmed
    other = make_owner(session, username="other")  # no robot consent at all
    services.create_reminder(session, other, title="Other owner's", notes="", due_at=utcnow() + timedelta(hours=1),
                             recurrence="none")
    memory.create_memory(session, other, "Other owner's preference")
    session.commit()

    with admin_engine.begin() as conn:  # one due occurrence for each reminder
        conn.execute(text("""INSERT INTO reminder_occurrences (id, reminder_id, owner_id, workspace_id, scheduled_at,
                                 recorded_at, expires_at, state, in_quiet_hours, dispatch_state, playback_state)
                             SELECT gen_random_uuid(), id, owner_id, workspace_id, now(), now(), now() + interval '1 hour',
                                    'due', false, 'none', 'none' FROM reminders"""))
        visible_occurrence = conn.execute(text("SELECT o.id::text FROM reminder_occurrences o JOIN reminders r "
                                               "ON r.id = o.reminder_id WHERE r.title = 'Take vitamins'")).scalars().all()
        assert conn.execute(text("SELECT count(*) FROM reminder_occurrences")).scalar() == 3

    assert tools_sees("SELECT title FROM reminders") == ["Take vitamins"]
    assert tools_sees("SELECT text FROM memories") == ["I take my coffee without sugar"]
    assert tools_sees("SELECT id::text FROM reminder_occurrences") == visible_occurrence

    # Turning consent off hides the data at once, whatever the query.
    owner.robot_reminder_access = False
    owner.robot_memory_access = False
    session.commit()
    assert tools_sees("SELECT title FROM reminders") == []
    assert tools_sees("SELECT text FROM memories") == []
    assert tools_sees("SELECT id FROM reminder_occurrences") == []


def suggest(owner_id, text_, role=dbroles.TOOLS):
    with role_engine(role).begin() as conn:
        return conn.execute(text("SELECT public.sanding_robot_suggest(:o, :t)"), {"o": owner_id, "t": text_}).scalar()


def test_the_suggestion_function_files_candidates_and_bounds_guesses(session):
    owner = with_data(session)
    memory.create_memory(session, owner, "My doctor is on Thursdays", robot_visible=False)
    session.commit()
    # A new preference and a match the robot may not see get the same answer.
    assert suggest(owner.id, "I like walking") == "saved"
    assert suggest(owner.id, "my doctor is on thursdays") == "saved"
    assert suggest(owner.id, "i take my coffee without sugar") == "saved"  # the worker merges duplicates
    assert suggest(owner.id, "x" * 281) == "invalid"
    assert suggest(owner.id, "bell\x07") == "invalid"
    file_queued()
    session.expire_all()
    created = session.scalars(select(Memory).where(Memory.text == "I like walking")).one()
    assert (created.status, created.source_type, created.review_reason) == ("candidate", "robot", "robot")
    # Every accepted call counts, whatever it matched; the allowance then refuses every guess.
    for i in range(dbroles.SUGGEST_PER_DAY - 3):
        assert suggest(owner.id, f"Guess number {i}") == "saved"
    assert suggest(owner.id, "my doctor is on thursdays") == "limit"
    assert suggest(owner.id, "Something new") == "limit"

    owner.robot_memory_access = False
    session.commit()
    assert suggest(uuid.uuid4(), "I like tea") == "denied"


def file_queued():
    filed = 0
    while True:
        with sanding.db.session_scope() as s:
            if not memory.file_next_suggestion(s):
                return filed
        filed += 1


def test_a_guess_leaves_the_same_trace_whether_or_not_it_matched_a_private_memory(session):
    owner = with_data(session)
    memory.create_memory(session, owner, "My doctor is on Thursdays", robot_visible=False)
    session.commit()

    def trace(guess):
        with role_engine(dbroles.TOOLS).connect() as conn:
            with conn.begin() as tx:
                answer = conn.execute(text("SELECT public.sanding_robot_suggest(:o, :t)"),
                                      {"o": owner.id, "t": guess}).scalar()
                stats = conn.execute(text("SELECT * FROM pg_stat_xact_user_tables ORDER BY relname")).all()
                tx.rollback()  # an attacker's trick: undo the call so it is never charged
        return answer, stats

    assert trace("My doctor is on Thursdays") == trace("Something never said")


def test_filing_rechecks_consent_and_the_text_rules(session):
    owner = with_data(session)
    session.commit()
    assert suggest(owner.id, "My password is hunter2") == "saved"  # a direct call skips the tool's text checks
    assert suggest(owner.id, "I like long walks") == "saved"
    file_queued()
    assert sorted(m.text for m in session.scalars(select(Memory).where(Memory.status == "candidate"))) == ["I like long walks"]

    # Withdrawn and approved again before the worker's next tick: made under the old approval, dropped.
    assert suggest(owner.id, "I like tea") == "saved"
    owner.robot_memory_access = False
    owner.robot_memory_approved_at = None
    session.commit()
    owner.robot_memory_access = True
    owner.robot_memory_approved_at = utcnow()
    session.commit()
    file_queued()
    session.expire_all()
    assert session.scalars(select(Memory).where(Memory.text == "I like tea")).all() == []
    with admin_engine.connect() as conn:
        assert conn.execute(text("SELECT count(*) FROM memory_suggestions")).scalar() == 0
        rejected = conn.execute(text("SELECT detail->>'reason' FROM audit_events WHERE action = 'memory.suggestion' "
                                     "ORDER BY at")).scalars().all()
    assert rejected == ["invalid", "consent_changed"]


def test_deleting_or_rewording_a_memory_drops_queued_copies(session):
    owner = with_data(session)
    kept = memory.create_memory(session, owner, "I like rainy days")[0]
    session.commit()
    coffee = session.scalars(select(Memory).where(Memory.text == "I take my coffee without sugar")).one()
    assert suggest(owner.id, "i take my coffee without sugar") == "saved"   # queued, then the owner deletes it
    assert suggest(owner.id, "I like rainy days") == "saved"                  # queued, then the owner rewords it
    memory.delete_memory(session, owner, coffee.id)
    memory.update_memory(session, owner, kept.id, "I like sunny days", robot_visible=True)
    session.commit()
    file_queued()
    session.expire_all()
    assert sorted(m.text for m in session.scalars(select(Memory))) == ["I like sunny days"]


def test_an_expired_suggestion_is_dropped(session):
    owner = with_data(session)
    session.commit()
    assert suggest(owner.id, "I like old news") == "saved"
    with admin_engine.begin() as conn:
        conn.execute(text("UPDATE memory_suggestions SET created_at = now() - interval '2 hours'"))
    file_queued()
    assert session.scalars(select(Memory).where(Memory.text == "I like old news")).all() == []


def test_the_suggestion_function_refuses_without_consent(session):
    owner = make_owner(session)  # memory access off
    session.commit()
    assert suggest(owner.id, "I like tea") == "denied"
    assert session.scalars(select(Memory)).all() == []


def test_frozen_function_limits_match_the_application():
    assert dbroles.SUGGEST_MAX_TEXT == memory.MAX_TEXT
    assert dbroles.SUGGEST_PER_DAY == memory.MAX_ROBOT_SUGGESTIONS_PER_DAY
    assert dbroles.SUGGEST_ACTION == f"tool.{mcp_tools.REMEMBER}"


TOOLS_REFUSED = [
    "SELECT password_hash FROM owners",
    "SELECT totp_secret_enc FROM owners",
    "UPDATE owners SET robot_memory_access = true",
    "UPDATE owners SET username = 'x'",
    "SELECT detail FROM audit_events",
    "DELETE FROM audit_events",
    "UPDATE audit_events SET outcome = 'ok'",
    "UPDATE memories SET status = 'active'",
    "DELETE FROM memories",
    "INSERT INTO memories (id, owner_id, workspace_id, kind, text, source_type, status, version, revision) "
    "SELECT gen_random_uuid(), owner_id, id, 'preference', 'planted', 'console', 'active', 1, gen_random_uuid() "
    "FROM workspaces LIMIT 1",
    "INSERT INTO heartbeats (name, beat_at, info) VALUES ('worker', now(), '{}')",
    "SELECT at, detail FROM audit_events",
    "SELECT notes FROM reminders",
    # The allowance is counted only from what the suggestion function writes.
    "INSERT INTO audit_events (id, actor, action, outcome, target_type, target_id, detail) VALUES "
    "(gen_random_uuid(), 'robot_tool', 'tool.sanding_remember', 'ok', '', '', '{}')",
    "INSERT INTO audit_events (id, at, actor, action, outcome, target_type, target_id, detail) VALUES "
    "(gen_random_uuid(), now() + interval '1 day', 'robot_tool', 'tool.sanding_preferences', 'ok', '', '', '{}')",
    "INSERT INTO audit_events (id, actor, action, outcome, target_type, target_id, detail) VALUES "
    "(gen_random_uuid(), 'owner', 'memory.delete', 'ok', '', '', '{}')",
    "INSERT INTO reminders (id) VALUES (gen_random_uuid())",
    "DELETE FROM reminders",
    "SELECT * FROM companion_profiles",
    "SELECT * FROM voice_trials",
    "SELECT * FROM capability_approvals",
    "SELECT * FROM capability_executions",
    "UPDATE capability_grants SET enabled = true",
    "DELETE FROM capability_grants",
    "INSERT INTO capability_executions (id, owner_id, workspace_id, capability, actor, grant_level, provider, outcome, reason, duration_ms) "
    "SELECT gen_random_uuid(), owner_id, id, 'weather.forecast', 'robot_tool', 'L1', '', 'ok', 'ok', 0 FROM workspaces LIMIT 1",
    "INSERT INTO capability_executions (id, owner_id, workspace_id, capability, actor, grant_level, provider, outcome, reason, duration_ms) "
    "SELECT gen_random_uuid(), owner_id, id, 'reminders.create', 'robot_tool', 'L1', '', 'ok', 'ok', 0 FROM workspaces LIMIT 1",
    "SELECT * FROM public.sanding_app_capability_admit(gen_random_uuid(), gen_random_uuid(), 'weather.forecast', true)",
    "SELECT public.sanding_app_capability_lock_dispatch(gen_random_uuid(), gen_random_uuid(), gen_random_uuid(), 'open-meteo', 0)",
    "SELECT public.sanding_app_capability_lock_dispatch(gen_random_uuid(), gen_random_uuid(), 'weather.forecast', gen_random_uuid(), 'open-meteo', 0)",
    "SELECT public.sanding_sweep_stale_executions(0)",
    "CREATE TABLE intruder (id int)",
]

APP_REFUSED = [
    "UPDATE audit_events SET outcome = 'ok'",
    "DELETE FROM audit_events",
    "TRUNCATE audit_events",
    "UPDATE capability_executions SET outcome = 'ok'",
    "DELETE FROM capability_executions",
    "TRUNCATE capability_executions",
    "CREATE TABLE intruder (id int)",
    "DROP TABLE memories",
    "ALTER TABLE owners ADD COLUMN x int",
    "CREATE ROLE intruder",
    "DELETE FROM owners",
    "DELETE FROM workspaces",
    "UPDATE alembic_version SET version_num = '0001'",
]


@pytest.mark.parametrize(("role", "statement"), [(dbroles.TOOLS, s) for s in TOOLS_REFUSED]
                         + [(dbroles.APP, s) for s in APP_REFUSED])
def test_each_role_is_refused_what_it_must_never_do(session, role, statement):
    with_data(session)
    with admin_engine.begin() as conn:  # alembic_version exists in a migrated database
        conn.execute(text("CREATE TABLE IF NOT EXISTS alembic_version (version_num varchar(32) PRIMARY KEY)"))
        dbroles.apply(conn)
    with role_engine(role).connect() as conn:
        with pytest.raises(ProgrammingError) as refused:
            conn.execute(text(statement))
        # Refused by a privilege, or by a row-level security check on a row it may not write.
        assert isinstance(refused.value.orig, InsufficientPrivilege)


def test_neither_role_is_a_superuser_or_can_create_roles():
    with role_engine(dbroles.APP).connect() as conn:
        rows = conn.execute(text("SELECT rolname, rolsuper, rolcreaterole, rolcreatedb, rolbypassrls FROM pg_roles "
                                 "WHERE rolname IN (:a, :t)"), {"a": dbroles.APP, "t": dbroles.TOOLS}).all()
    assert sorted(rows) == [(dbroles.APP, False, False, False, False), (dbroles.TOOLS, False, False, False, False)]


def test_robot_role_sees_only_enabled_approved_capability_grants(session):
    from sanding import capabilities

    owner = with_data(session)
    ws = services.personal_workspace(session, owner)
    capabilities.save_grant(session, owner, ws, capabilities.WEATHER, enabled=True, grant_level="L1",
                            allowed_providers=["open-meteo"], terms_reviewed=True, fresh_auth=True)
    capabilities.save_grant(session, owner, ws, capabilities.REMINDER_CREATE, enabled=False, grant_level="L0",
                            fresh_auth=True)
    session.commit()
    assert tools_sees("SELECT capability FROM capability_grants") == [capabilities.WEATHER]

    # Disabling hides it immediately at the database level.
    capabilities.save_grant(session, owner, ws, capabilities.WEATHER, enabled=False, grant_level="L0",
                            fresh_auth=True)
    session.commit()
    assert tools_sees("SELECT capability FROM capability_grants") == []
