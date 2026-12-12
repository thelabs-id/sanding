"""Tests run against a disposable PostgreSQL database and erase it before every test.

They refuse to start unless SANDING_TEST_DATABASE_URL names a database whose
name ends in "_test"; the application's DATABASE_URL is never used.
"""

import os

from sqlalchemy.engine import make_url

_test_url = os.environ.get("SANDING_TEST_DATABASE_URL", "")
if not _test_url or not (make_url(_test_url).database or "").endswith("_test"):
    raise SystemExit("Refusing to run: set SANDING_TEST_DATABASE_URL to a disposable database named *_test. "
                     "The tests truncate every table.")
os.environ["DATABASE_URL"] = _test_url
os.environ["SANDING_SECRET_KEY"] = "test-secret-key-0123456789"
os.environ["SANDING_DATA_KEY"] = "tKJhW6aJm1Ue0yF3zTq8nJ0yJ0vZ1x2ZcGx1bV8o3Pk="
os.environ["SANDING_COOKIE_SECURE"] = "false"
os.environ["SANDING_MCP_OWNER"] = "owner"

from functools import lru_cache

import pytest
from sqlalchemy import create_engine, text

import sanding.db
from sanding import dbroles, scheduling, security, services
from sanding.models import Base

# The tests connect as the test database's superuser only to create, grant and wipe tables. The
# code under test runs as the least-privileged application role, as in production (dbroles.py).
admin_engine = create_engine(_test_url)


@lru_cache
def _app_engine():
    return create_engine(_test_url, connect_args={"options": f"-c role={dbroles.APP}"}, hide_parameters=True)


sanding.db.engine = _app_engine
sanding.db.session_factory.cache_clear()
session_factory = sanding.db.session_factory


@pytest.fixture(scope="session")
def schema():
    """Tables, roles, policies and the suggestion function, once per run: re-creating policies takes
    strong table locks, so doing it before every test would contend with the previous test's leftovers."""
    Base.metadata.create_all(admin_engine)
    with admin_engine.begin() as conn:
        dbroles.apply(conn)


@pytest.fixture(autouse=True)
def clean_db(schema):
    with admin_engine.begin() as conn:
        conn.execute(text("TRUNCATE " + ", ".join(t.name for t in reversed(Base.metadata.sorted_tables)) + " CASCADE"))
    yield


@pytest.fixture(autouse=True)
def ledger(tmp_path, monkeypatch):
    path = tmp_path / "memory-ledger.jsonl"
    path.touch()
    monkeypatch.setenv("SANDING_LEDGER_PATH", str(path))
    return path


@pytest.fixture
def session():
    s = session_factory()()
    try:
        yield s
        s.commit()
    finally:
        s.close()


TOTP_SECRET = "JBSWY3DPEHPK3PXPJBSWY3DPEHPK3PXP"
PASSWORD = "correct horse battery staple"


def make_owner(session, username="owner", tz="Asia/Jakarta", robot_access=False, memory_access=False):
    owner = services.create_owner(session, username, security.hash_password(PASSWORD),
                                  security.encrypt_secret(TOTP_SECRET), tz)
    if robot_access:
        owner.robot_reminder_access = True
        owner.robot_access_approved_at = scheduling.utcnow()
    if memory_access:
        owner.robot_memory_access = True
        owner.robot_memory_approved_at = scheduling.utcnow()
    session.commit()
    return owner
