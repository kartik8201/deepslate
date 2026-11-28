# DEEPSLATE Production Backend Image
# Multi-stage build with reproducible lockfile dependencies and non-root execution.
#
# Build:
#   docker build -t deepslate-backend:latest -f docker/backend.Dockerfile .

FROM python:3.11.11-slim-bookworm AS builder

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy

WORKDIR /app

RUN pip install --no-cache-dir "uv==0.6.3"

COPY pyproject.toml uv.lock ./
RUN uv sync --frozen --no-dev --no-install-project


FROM python:3.11.11-slim-bookworm AS runtime

LABEL org.opencontainers.image.title="deepslate-backend" \
      org.opencontainers.image.description="Production FastAPI + Worker image for DEEPSLATE" \
      org.opencontainers.image.version="1.0.0"

# Minimal runtime tools required by GitManager, SQLite consistency checks, and TLS roots.
# Never embed API keys, .env files, or host credentials in image layers.
RUN apt-get update \
    && apt-get install -y --no-install-recommends git sqlite3 ca-certificates \
    && rm -rf /var/lib/apt/lists/* \
    && groupadd --gid 1000 deepslate \
    && useradd --uid 1000 --gid 1000 --create-home --home-dir /home/deepslate --shell /bin/sh deepslate \
    && mkdir -p /app /data/db /data/workspaces /data/artifacts /data/backups /data/logs \
    && chown -R 1000:1000 /app /data /home/deepslate

WORKDIR /app

COPY --from=builder --chown=1000:1000 /app/.venv /app/.venv
COPY --chown=1000:1000 alembic.ini pyproject.toml ./
COPY --chown=1000:1000 backend ./backend
COPY --chown=1000:1000 docker/backend-entrypoint.sh /app/docker/backend-entrypoint.sh

RUN sed -i 's/\r$//' /app/docker/backend-entrypoint.sh \
    && chmod 0755 /app/docker/backend-entrypoint.sh

ENV PATH="/app/.venv/bin:${PATH}" \
    PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PYTHONPATH=/app \
    HOST=0.0.0.0 \
    PORT=8000 \
    WORKSPACES_DIR=/data/workspaces \
    ARTIFACTS_DIR=/data/artifacts \
    BACKUPS_DIR=/data/backups \
    LOGS_DIR=/data/logs \
    DATABASE_URL=sqlite:////data/db/deepslate.db

EXPOSE 8000

HEALTHCHECK --interval=30s --timeout=5s --start-period=20s --retries=3 \
    CMD python -c "import sys, urllib.request; urllib.request.urlopen('http://127.0.0.1:8000/api/v1/health/live', timeout=3)" || exit 1

STOPSIGNAL SIGTERM

USER 1000:1000

ENTRYPOINT ["/app/docker/backend-entrypoint.sh"]
