"""Database engine and session factory."""

from collections.abc import Iterator
from contextlib import contextmanager
from functools import lru_cache

from sqlalchemy import create_engine
from sqlalchemy.orm import Session, sessionmaker

from .config import settings


@lru_cache
def engine():
    # hide_parameters: a failed statement's bound values (personal data) never reach a traceback or log.
    return create_engine(settings().database_url, pool_pre_ping=True, pool_size=5, max_overflow=5,
                         hide_parameters=True)


@lru_cache
def session_factory():
    return sessionmaker(engine(), expire_on_commit=False)


@contextmanager
def session_scope() -> Iterator[Session]:
    session = session_factory()()
    try:
        yield session
        session.commit()
    except Exception:
        session.rollback()
        raise
    finally:
        session.close()
