# DEEPSLATE — Production Deployment Guide

## 1. Deployment Architecture

DEEPSLATE separates **control-plane services** from **untrusted generated-code execution containers**:

```
[HTTPS / Reverse Proxy (Nginx unprivileged:8080)]
        |   (app_net)
        v
[DEEPSLATE Backend API + TaskWorker (--workers 1)]
        |   (execution_net, internal: true)
        v
[docker-socket-proxy (restricted API)] ---> [Host Docker Engine]
                                                   |
                                            [deepslate-sandbox:latest]
                                            (network=none, cap_drop=ALL,
                                             read-only rootfs, UID 1000)
```

- **Backend container (`docker/backend.Dockerfile`):** Runs FastAPI + `TaskWorker` with `--workers 1` using non-root UID/GID `1000`. Preserves `docker`, `litellm`, and `PyJWT`.
- **Sandbox image (`docker/Dockerfile`):** `deepslate-sandbox:latest` remains completely isolated from control-plane credentials and runs generated Python/Node code with `--network none`.
- **Frontend container (`docker/frontend.Dockerfile`):** Multi-stage Node 20 build + unprivileged Nginx. Enabled via Compose `--profile frontend` once Aditya's `frontend/` React sources from `main` are merged into the deployment branch.
- **Database:** SQLite (`aiosqlite`) on persistent volume `/data/db` for single-node private/staging deployments; PostgreSQL migration is deferred to Phase 6E.

## 2. Host Prerequisites (Linux Server)

- Ubuntu 24.04 LTS or Debian 12 x86_64/ARM64
- Docker Engine `>= 24.0` + Docker Compose v2 plugin (`docker compose`)
- TLS reverse proxy (Nginx/Caddy or host proxy with Let's Encrypt certificates)
- Host workspace root (e.g., `/var/lib/deepslate/workspaces`) owned by `1000:1000`

### Minimum vs. Recommended Server Specifications

| Tier | vCPU | RAM | Storage (NVMe/SSD) | Workload Capacity |
| --- | --- | --- | --- | --- |
| **Minimum (Private Dev / Staging)** | 2 vCPU | 4 GB RAM | 40 GB SSD | 1 active task + 1 sandbox container (`2g` limit) |
| **Recommended (24/7 Team Hosting)** | 4 vCPU | 8–16 GB RAM | 100 GB NVMe SSD | Concurrent API + single worker + sandbox headroom (`2`–`4 GB`) + local backups |

### Estimated Monthly Hosting Costs in INR

*Assumptions: 1 USD ≈ ₹85, Linux cloud VM (e.g., Hetzner Cloud / DigitalOcean / AWS Lightsail Mumbai `ap-south-1`), 24/7 operation (730 hrs/month), excluding metered external LLM API token spend (Gemini/Groq).*

| Provider / Spec Example | Approx Monthly USD | Approx Monthly INR | Notes |
| --- | --- | --- | --- |
| Budget VPS (2 vCPU, 4 GB RAM, 40–80 GB SSD) | \$5–\$24 | ₹425 – ₹2,040 / month | Minimum viable for staging; tight under `2g` sandbox load |
| Recommended VPS (4 vCPU, 8 GB RAM, 100–160 GB NVMe) | \$14–\$48 | ₹1,190 – ₹4,080 / month | Comfortable headroom for API, build tests, exports, and backups |
| Production + External Managed Postgres + Offsite Backups (Future Phase 6E) | \$45–\$95 | ₹3,825 – ₹8,075 / month | After multi-worker & DB separation |

## 3. Bind-Mount Path Consistency (Windows vs. Linux)

`DockerManager` launches **sibling containers** via the host Docker daemon (`DOCKER_HOST`). When `backend` runs inside Docker itself:

- Set `HOST_WORKSPACES_BIND=/var/lib/deepslate/workspaces` (host path)
- Set `WORKSPACES_DIR=/data/workspaces` (backend container path)
- Set `DOCKER_HOST_WORKSPACES_DIR=/var/lib/deepslate/workspaces` so `DockerManager.resolve_host_mount_path()` translates `/data/workspaces/<id>` into `/var/lib/deepslate/workspaces/<id>` when calling Docker's container create API.
- **Windows Development:** Run backend directly on host (`WORKSPACES_DIR=./workspaces`) or keep test bind mounts inside the repository rather than `%TEMP%` so Docker Desktop WSL2 mounts work cleanly.

## 4. Environment Configuration

Copy `.env.example` to `.env` and populate secrets:

```bash
cp .env.example .env
chmod 600 .env
```

In `APP_ENV=production`, startup **fails closed** (`pydantic.ValidationError`) if:
- `JWT_SECRET_KEY` is shorter than 32 chars, contains placeholder strings (`replace-with-`, `changeme`, `test-secret-key`), or has fewer than 10 unique characters.
- `DATABASE_URL` uses `:memory:`.
- `CORS_ORIGINS` contains `*` or malformed non-HTTP(S) URLs.
- No cloud LLM API key (`GEMINI_API_KEY` or `GROQ_API_KEY`) is configured while `LLM_DEFAULT_PROVIDER` is not `ollama`.

## 5. Build, Validate & Launch Commands

```bash
# 1. Build sandbox image first (required by readiness probe in production)
docker build -t deepslate-sandbox:latest -f docker/Dockerfile .

# 2. Build production backend image
docker build -t deepslate-backend:latest -f docker/backend.Dockerfile .

# 3. Validate compose configuration
docker compose config --quiet

# 4. Prepare host workspace directory with matching UID/GID 1000 ownership
sudo mkdir -p /var/lib/deepslate/workspaces
sudo chown 1000:1000 /var/lib/deepslate/workspaces

# 5. Start core stack (docker-proxy + backend + reverse proxy)
HOST_WORKSPACES_BIND=/var/lib/deepslate/workspaces \
DOCKER_HOST_WORKSPACES_DIR=/var/lib/deepslate/workspaces \
docker compose up -d

# 6. Optional: activate frontend once main/integration frontend/ sources are merged
docker compose --profile frontend up -d
```

## 6. Deferred Work & Team Dependencies Blocking Full Public Launch

1. **Unfinished Teammate Work (`feature/backend-api` vs `integration/deepslate-v1`):**
   - Connect Kartik's `Orchestrator` (`backend/orchestrator/`) + `AgentToolBridge` to Aman's `TaskWorker` (`OrchestratorProtocol.run_task(task_id: str)`).
   - Implement concrete DB/WS adapters for `ToolRegistry` (`ToolCallPersistence`, `ApprovalService`, `EventPublisher`, `ExecutionLogProvider`) and `/approvals`, `/artifacts`, `/ws/tasks/{id}` routes.
   - Wire `WorkspaceLifecycleManager` into `project_service.py` and `task_service.cancel_task`.
   - Merge Aditya's `frontend/` React dashboard from `main` to activate the `frontend` Docker service.
2. **Deferred Phases 6D & 6E:**
   - Phase 6D: Full backend-frontend WebSocket streaming, live approval UX, and artifact download streaming.
   - Phase 6E: PostgreSQL migration (`asyncpg`), Redis/distributed lock & cancellation backend (removing the `--workers 1` constraint), and multi-tenant isolation (gVisor/Firecracker/dedicated execution host).
