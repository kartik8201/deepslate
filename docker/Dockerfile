# DEEPSLATE MVP Sandbox Image
# Supports isolated execution for Python, JavaScript, and React projects.
#
# Build:
#   docker build -t deepslate-sandbox:latest -f docker/Dockerfile .
#
# Update (rebuild without stale base layers):
#   docker build --pull --no-cache -t deepslate-sandbox:latest -f docker/Dockerfile .

FROM node:20.18.1-bookworm-slim AS node-runtime

FROM python:3.11.11-slim-bookworm

LABEL org.opencontainers.image.title="deepslate-sandbox" \
      org.opencontainers.image.description="Isolated non-root execution sandbox for DEEPSLATE MVP" \
      org.opencontainers.image.version="1.0.0"

# Copy pinned Node.js 20 runtime (node, npm, npx) from official Node slim stage
COPY --from=node-runtime /usr/local/bin/node /usr/local/bin/node
COPY --from=node-runtime /usr/local/lib/node_modules /usr/local/lib/node_modules
RUN ln -sf /usr/local/lib/node_modules/npm/bin/npm-cli.js /usr/local/bin/npm \
    && ln -sf /usr/local/lib/node_modules/npm/bin/npx-cli.js /usr/local/bin/npx

# Preinstall pinned Python MVP runtime and test dependencies (no runtime network installs)
RUN pip install --no-cache-dir --upgrade "pip==25.0.1" \
    && pip install --no-cache-dir \
        "pytest==8.3.5" \
        "pytest-asyncio==0.25.3" \
        "fastapi==0.115.12" \
        "uvicorn==0.34.0" \
        "pydantic==2.10.6" \
        "sqlalchemy==2.0.38" \
        "httpx==0.28.1"

# Create non-root sandbox user (UID/GID 1000) and workspace mount point
RUN groupadd --gid 1000 deepslate \
    && useradd --uid 1000 --gid 1000 --create-home --home-dir /home/deepslate --shell /bin/sh deepslate \
    && mkdir -p /workspace \
    && chown -R 1000:1000 /workspace /home/deepslate

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    HOME=/tmp \
    PIP_NO_INDEX=1 \
    NPM_CONFIG_OFFLINE=true \
    NPM_CONFIG_CACHE=/tmp/.npm

WORKDIR /workspace

USER 1000:1000

# Keep container alive for controlled exec sessions in Phase 3
CMD ["sleep", "infinity"]
