"""Tests run against a disposable PostgreSQL given by DATABASE_URL."""

import os

os.environ.setdefault("SANDING_SECRET_KEY", "test-secret-key-0123456789")
os.environ.setdefault("SANDING_DATA_KEY", "tKJhW6aJm1Ue0yF3zTq8nJ0yJ0vZ1x2ZcGx1bV8o3Pk=")
os.environ.setdefault("SANDING_COOKIE_SECURE", "false")
os.environ.setdefault("SANDING_MCP_OWNER", "owner")

import pytest
from sqlalchemy import text

from sanding import security, services
from sanding.db import engine, session_factory
from sanding.models import Base


@pytest.fixture(autouse=True)
def clean_db():
    Base.metadata.create_all(engine())
    with engine().begin() as conn:
        conn.execute(text("TRUNCATE " + ", ".join(t.name for t in reversed(Base.metadata.sorted_tables)) + " CASCADE"))
    yield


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


def make_owner(session, username="owner", tz="Asia/Jakarta"):
    owner = services.create_owner(session, username, security.hash_password(PASSWORD),
                                  security.encrypt_secret(TOTP_SECRET), tz)
    session.commit()
    return owner
