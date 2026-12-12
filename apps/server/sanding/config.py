"""Runtime settings, read once from the environment."""

import os
from dataclasses import dataclass, field
from functools import lru_cache


def _bool(name, default):
    value = os.getenv(name)
    return default if value is None else value.strip().lower() in {"1", "true", "yes", "on"}


@dataclass(frozen=True)
class Settings:
    database_url: str
    secret_key: str
    data_key: str
    timezone: str
    cookie_secure: bool
    session_hours: int
    worker_interval: float
    mcp_owner: str
    jina_api_key: str = field(default="", repr=False)
    searxng_url: str = ""


@lru_cache
def settings() -> Settings:
    return Settings(
        database_url=os.environ["DATABASE_URL"],
        secret_key=os.getenv("SANDING_SECRET_KEY", ""),
        data_key=os.getenv("SANDING_DATA_KEY", ""),
        timezone=os.getenv("SANDING_TIMEZONE", "Asia/Jakarta"),
        cookie_secure=_bool("SANDING_COOKIE_SECURE", True),
        session_hours=int(os.getenv("SANDING_SESSION_HOURS", "12")),
        worker_interval=float(os.getenv("SANDING_WORKER_INTERVAL", "15")),
        mcp_owner=os.getenv("SANDING_MCP_OWNER", ""),
        jina_api_key=os.getenv("JINA_PAYG_API_KEY", "").strip(),
        searxng_url=os.getenv("SANDING_SEARXNG_URL", "").strip(),
    )
