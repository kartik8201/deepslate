# DEEPSLATE — Operations, Monitoring, Crash Recovery & Backup Runbook

## 1. Health Checks & Monitoring

### Public Endpoints (Sanitized — Zero Infrastructure Leaks)
- `GET /api/v1/health`: Existing contracted status endpoint (`status`, `database`, `docker`, `version`).
- `GET /api/v1/health/live`: Lightweight process liveness check (`200 OK` while active, `503 SERVICE_UNAVAILABLE` once graceful shutdown begins).
- `GET /api/v1/health/ready`: Readiness probe verifying SQLite database connectivity plus Docker daemon and `DOCKER_SANDBOX_IMAGE` availability when `APP_ENV=production` and `DOCKER_REQUIRE_AVAILABLE_IN_PRODUCTION=true`. Never returns host paths, DSNs, or stack traces.

### Authenticated Operational Telemetry
- `GET /api/v1/ops/metrics` (requires valid JWT Bearer token):
  - **Tasks:** `queued`, `active`, `completed`, `failed`, `cancelled`, `awaiting_approval`, `total`
  - **Events:** `cancellations`, `timeouts`, `server_interruptions`
  - **Containers:** `docker`, `sandbox_image`, `sandbox_image_status`, `active_running`, `total_managed`
  - **Worker:** `running`, `orchestrator_attached`, `active_task_id`, `max_concurrent_tasks`, `coordination_mode` (`"process-local"`)
  - **Storage:** total / used / free bytes and entry counts for `workspaces_dir`, `artifacts_dir`, `backups_dir`

*Note on terminal output behavior:* `TerminalManager` currently returns **buffered** command output upon completion (with size bounds), not incremental WebSocket streaming.

## 2. Single-Worker Architecture & Graceful Shutdown

- `TaskWorker` (`backend/services/worker.py`) claims `QUEUED` tasks sequentially (`--workers 1`, `MAX_CONCURRENT_TASKS=1`) because `WorkspaceLifecycleManager` tracks workspace locks and leases in process-local memory.
- On `SIGTERM`, FastAPI lifespan sets `shutting_down = True` (causing `/health/ready` and `/health/live` to fail cleanly so the load balancer drains traffic), awaits `TaskWorker.stop(timeout_seconds=GRACEFUL_SHUTDOWN_TIMEOUT_SECONDS)`, calls `ProductionRuntimeCoordinator.graceful_shutdown()` to stop still-running managed sandbox containers (while preserving all `/data/workspaces` files), and closes the database pool.

## 3. Startup Crash Recovery Guarantees & Limitations

During FastAPI startup (`ProductionRuntimeCoordinator.startup_recovery()`):
1. Calls `task_service.recover_interrupted_tasks(db)` to transition previously running tasks (`PLANNING..AWAITING_APPROVAL`) to `FAILED` with `SERVER_RESTART_INTERRUPTED`, preserving `checkpoint_data` and leaving `QUEUED` tasks ready to run.
2. Reads all active `Project.workspace_id` rows from SQLite and invokes `WorkspaceLifecycleManager.cleanup_abandoned_containers(actor=WorkspaceActor(user_id="system", is_system=True), active_project_ids=..., remove_missing_workspaces=False)`.
3. **Data Preservation Guarantee:** Startup recovery **never deletes user workspace directories** on disk solely because process-local tracking state restarted empty.
4. Prunes expired export archives beyond `ARTIFACT_RETENTION_HOURS` / `MAX_EXPORTS_PER_PROJECT` via `ExportManager.acleanup_exports()`.

*Limitation:* Python worker threads blocked inside synchronous `asyncio.to_thread` calls cannot be aborted mid-syscall by `asyncio.Task.cancel()`; stopping the sandbox container terminates container-side commands while lease draining + epoch checks prevent stale writes from touching a deleted workspace.

## 4. Database & Workspace Backup and Restoration

`backend/ops/backup.py` uses the **SQLite Online Backup API** (`sqlite3.Connection.backup`) so snapshots remain transactionally consistent while DEEPSLATE is running, packages `workspaces_dir` (including `.git` repos and exports) into a tar.gz bundle excluding `.env*` secrets and symlinks, records SHA-256 checksums in `manifest.json`, and restricts POSIX file permissions (`0700`/`0600`).

### Create & Verify Backup
```bash
docker compose exec backend python -m backend.ops.backup create
docker compose exec backend python -m backend.ops.backup verify /data/backups/<bundle-name>
```

### Restore Backup
Restoration **refuses to overwrite existing non-empty database or workspace data** unless `--authorize-overwrite` is explicitly passed:

```bash
# Always stop active worker writes first, verify checksums, then restore with explicit authorization
docker compose stop backend
docker compose run --rm backend python -m backend.ops.backup verify /data/backups/<bundle-name>
docker compose run --rm backend python -m backend.ops.backup restore /data/backups/<bundle-name> --authorize-overwrite
docker compose start backend
```
