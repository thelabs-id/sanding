"""Least-privilege database roles (dbroles.py, SECURITY-REVIEW.md #4b).

The rest of the suite already runs as the application role; these tests run the robot tools as
their own role with real data, and check that each role is refused what it must never do.
"""

import json
from datetime import timedelta
from functools import lru_cache

import pytest
from psycopg.errors import InsufficientPrivilege
from sqlalchemy import create_engine, text
from sqlalchemy.exc import ProgrammingError

import sanding.db
from sanding import dbroles, mcp_connector, mcp_tools, memory, services
from sanding.scheduling import utcnow

from .conftest import _test_url, make_owner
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
                             recurrence="daily")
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
    mcp_connector.report(True, 1, since=utcnow().isoformat())
    mcp_tools.audit_call("owner", "rejected", "over_budget", {"dropped_calls": 3})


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
    "INSERT INTO reminders (id) VALUES (gen_random_uuid())",
    "DELETE FROM reminders",
    "SELECT * FROM companion_profiles",
    "SELECT * FROM voice_trials",
    "CREATE TABLE intruder (id int)",
]

APP_REFUSED = [
    "UPDATE audit_events SET outcome = 'ok'",
    "DELETE FROM audit_events",
    "TRUNCATE audit_events",
    "CREATE TABLE intruder (id int)",
    "DROP TABLE memories",
    "ALTER TABLE owners ADD COLUMN x int",
    "CREATE ROLE intruder",
]


@pytest.mark.parametrize(("role", "statement"), [(dbroles.TOOLS, s) for s in TOOLS_REFUSED]
                         + [(dbroles.APP, s) for s in APP_REFUSED])
def test_each_role_is_refused_what_it_must_never_do(session, role, statement):
    with_data(session)
    with role_engine(role).connect() as conn:
        with pytest.raises(ProgrammingError) as refused:
            conn.execute(text(statement))
        assert isinstance(refused.value.orig, InsufficientPrivilege)


def test_neither_role_is_a_superuser_or_can_create_roles():
    with role_engine(dbroles.APP).connect() as conn:
        rows = conn.execute(text("SELECT rolname, rolsuper, rolcreaterole, rolcreatedb, rolbypassrls FROM pg_roles "
                                 "WHERE rolname IN (:a, :t)"), {"a": dbroles.APP, "t": dbroles.TOOLS}).all()
    assert sorted(rows) == [(dbroles.APP, False, False, False, False), (dbroles.TOOLS, False, False, False, False)]
