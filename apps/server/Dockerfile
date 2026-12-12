# Pinned by digest (Dependabot proposes updates). Two stages share the same base layers:
#   docker build --target test -t sanding-server:test .   adds test packages and tests/
#   docker build .                                       the production image: neither
FROM python:3.13-slim@sha256:168d3a5d10f2152f8e8d77b6843ac82c22a846cfefeef7afdf9aa630404e82a7 AS base

ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 PIP_NO_CACHE_DIR=1 PIP_ROOT_USER_ACTION=ignore \
    PIP_DISABLE_PIP_VERSION_CHECK=1 PYTHONPATH=/app
RUN useradd --system --uid 10001 --home-dir /app --shell /usr/sbin/nologin sanding
WORKDIR /app

# Every package and its hash are pinned (./lock.sh); pip refuses anything else, and wheels only,
# so no source build can fetch an unpinned build backend.
COPY requirements.lock .
RUN pip install --no-deps --require-hashes --only-binary=:all: -r requirements.lock

# The application runs from /app (PYTHONPATH), not installed: installing it would fetch an
# unpinned build backend from PyPI.
COPY pyproject.toml alembic.ini ./
COPY migrations ./migrations
COPY sanding ./sanding


FROM base AS test
COPY requirements-test.lock requirements-dev.lock ./
RUN pip install --no-deps --require-hashes --only-binary=:all: -r requirements-test.lock
COPY tests ./tests
USER sanding


FROM base AS runtime
USER sanding
EXPOSE 8000
# Forwarded client addresses are trusted only from the Docker gateway (the host's Caddy): see web/serve.py.
CMD ["python", "-m", "sanding.web.serve"]
