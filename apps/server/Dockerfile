FROM python:3.13-slim

ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 PIP_NO_CACHE_DIR=1 PIP_ROOT_USER_ACTION=ignore
RUN useradd --system --uid 10001 --home-dir /app --shell /usr/sbin/nologin sanding
WORKDIR /app

COPY requirements.lock .
RUN pip install --no-deps -r requirements.lock

COPY pyproject.toml alembic.ini ./
COPY migrations ./migrations
COPY sanding ./sanding
COPY tests ./tests
RUN pip install --no-deps .

USER sanding
EXPOSE 8000
# Forwarded client addresses are trusted only from the Docker gateway (the host's Caddy): see web/serve.py.
CMD ["python", "-m", "sanding.web.serve"]
