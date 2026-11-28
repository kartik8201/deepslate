# DEEPSLATE — Production Security Architecture & Residual Risks

## 1. Preserved Execution Sandbox Controls

Every generated-code container created by `DockerManager` enforces:
- **Non-root execution:** UID/GID `1000:1000` (`deepslate`), verified at config and image build time.
- **No privilege escalation:** `privileged=False`, `cap_drop=["ALL"]`, `security_opt=["no-new-privileges:true"]`.
- **Disabled egress & lateral movement:** `network_mode="none"`.
- **Read-only root filesystem:** `read_only=True` with bounded `noexec,nosuid,nodev` `/tmp` tmpfs (`256m`).
- **Resource bounds:** `nano_cpus` (default `2.0` vCPU), `mem_limit` + `memswap_limit` (`2g`, disabling swap), `pids_limit` (`128`), and per-command timeout caps (`<= 300s`).
- **Host mount protection:** Single workspace directory bind mount (`/workspace:rw`) strictly verified under `workspaces_dir`, blocking symlinks and `docker.sock`/`docker_engine` strings.
- **Command & filesystem safety:** Command allowlists in `TerminalManager`, path-containment and `.deepslate` hiding in `FilesystemManager`, secret exclusion in `GitManager` & `ExportManager`, and `git -c` safety options against repository-controlled `.git/config` exploitation.

## 2. Control-Plane & Secret Security

- **Zero secret propagation into sandboxes:** `ContainerConfig` rejects forbidden environment prefixes/names (`API_KEY`, `SECRET`, `TOKEN`, `PASSWORD`, `DATABASE_URL`, `AWS_`, `GEMINI_`, `GROQ_`, `OPENAI_`, `ANTHROPIC_`, `JWT_`). `.dockerignore` excludes `.env*`, `*.db*`, `workspaces`, and `backups`.
- **Recursive log & output sanitization:** `backend/tools/redaction.py` (`redact_secrets`, `redact_string`) and `backend/ops/logging.py` (`RedactingJsonFormatter`) strip bearer tokens, provider API keys, and credential assignments from logs and tool results.
- **Fail-closed approvals & identity:** `ToolRegistry` enforces `ConfigDict(extra="forbid")` on `ToolRequest` so client-supplied approval flags are rejected; `PermissionPolicy` always requires `ApprovalService` confirmation for `DESTRUCTIVE` operations.
- **HTTP hardening (`backend/main.py` & `docker/nginx/reverse-proxy.conf`):**
  - Enforced `MAX_REQUEST_BODY_BYTES` (`10 MiB` default, `413 PAYLOAD_TOO_LARGE`).
  - Reverse proxy rate-limiting (`api_rate_limit`, `auth_rate_limit`).
  - `X-Content-Type-Options: nosniff`, `X-Frame-Options: DENY`, `Referrer-Policy: no-referrer`.
  - `/docs` and `/redoc` automatically disabled when `APP_ENV=production`.
  - Strict non-wildcard `CORS_ORIGINS`.

## 3. Docker Daemon Access Risk & Hardening

Unrestricted access to `/var/run/docker.sock` is **host root-equivalent privilege**.
- `docker-compose.yml` never mounts `/var/run/docker.sock` into `backend`, `frontend`, `proxy`, or generated-code containers.
- `backend` talks exclusively over an `internal: true` bridge network (`execution_net`) to `docker-proxy` (`tecnativa/docker-socket-proxy`), which disables `BUILD`, `COMMIT`, `NETWORKS`, `VOLUMES`, `SECRETS`, `SWARM`, `NODES`, and `SYSTEM` endpoints.
- **For future public multi-tenant production:** Move sandbox execution onto a **dedicated ephemeral execution host / VM** paired with **gVisor (`runsc`)** or **Firecracker microVMs (Kata Containers)** rather than relying solely on standard Linux kernel namespaces on the API host.

## 4. Residual Risks of Untrusted AI-Generated Code

Even with hardened `runc` Docker containers:
1. **Shared Linux kernel attack surface:** Standard containers share the host kernel syscall table; kernel CVEs remain a breakout risk under adversarial workloads.
2. **Process-local thread cancellation limitation:** Synchronous SDK/wait calls wrapped in `asyncio.to_thread` cannot be forcibly killed by Python `asyncio` task cancellation alone; `WorkspaceLifecycleManager` mitigates this via container `stop` and workspace epoch guards, but dedicated VM isolation is required for hostile multi-tenant isolation.
3. **Host disk exhaustion:** Heavy generated builds inside `/workspace` share the host filesystem unless workspace volumes use dedicated per-project quotas (`XFS pquota` / thin loopback LVM) at the Linux host level.
4. **In-process worker concurrency:** `WorkspaceLifecycleManager` currently holds process-local locks and cancellation state; deploying multiple backend/worker replicas before Phase 6E distributed state would create split-brain lock state.
