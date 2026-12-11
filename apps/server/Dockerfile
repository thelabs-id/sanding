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
CMD ["uvicorn", "sanding.web.app:app", "--host", "0.0.0.0", "--port", "8000", "--proxy-headers", "--forwarded-allow-ips", "*", "--no-server-header"]
