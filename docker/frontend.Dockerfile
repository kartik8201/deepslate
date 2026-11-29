# DEEPSLATE Frontend Image (React/Vite + Unprivileged Nginx)
# NOTE: Activate after merging Aditya's frontend/ sources from main or integration branch.
#
# Build:
#   docker build -t deepslate-frontend:latest -f docker/frontend.Dockerfile .

FROM node:22.14.0-bookworm-slim AS builder

WORKDIR /frontend

COPY frontend/package.json frontend/package-lock.json ./
RUN npm ci --include=optional --no-audit --no-fund

COPY frontend/ ./

ARG VITE_API_BASE_URL=/api/v1
ARG VITE_WS_BASE_URL=
ENV VITE_API_BASE_URL=${VITE_API_BASE_URL} \
    VITE_WS_BASE_URL=${VITE_WS_BASE_URL}

RUN npm run lint && npm run build


FROM nginxinc/nginx-unprivileged:1.27-alpine AS runtime

LABEL org.opencontainers.image.title="deepslate-frontend" \
      org.opencontainers.image.description="DEEPSLATE Web UI served via unprivileged Nginx" \
      org.opencontainers.image.version="1.0.0"

COPY docker/nginx/frontend.conf /etc/nginx/conf.d/default.conf
COPY --from=builder /frontend/dist /usr/share/nginx/html

EXPOSE 8080

HEALTHCHECK --interval=30s --timeout=5s --start-period=10s --retries=3 \
    CMD wget -q -O /dev/null http://127.0.0.1:8080/healthz || exit 1
