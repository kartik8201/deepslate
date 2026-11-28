"""Phase 6F: Deployment readiness, production security, recovery, and backup verification tests."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
import json
import logging
from pathlib import Path
from unittest.mock import MagicMock
from uuid import uuid4

from httpx import ASGITransport, AsyncClient
from pydantic import ValidationError
import pytest
import yaml

from backend.api import health as health_module
from backend.config import Settings
from backend.database.database import configure_database
from backend.database.models import Project, Task, User
from backend.main import create_app
from backend.ops import (
    BackupError,
    ProductionRuntimeCoordinator,
    RedactingJsonFormatter,
    create_backup,
    restore_backup,
    verify_backup,
)
from backend.schemas.common import TaskStatus
from backend.services.auth_service import hash_password
from backend.services.worker import TaskWorker
from backend.tools import (
    ContainerConfig,
    DockerManager,
    FilesystemManager,
    GitManager,
)
from tests.conftest import auth_header, register_and_get_token

REPO_ROOT = Path(__file__).resolve().parent.parent


# ---------------------------------------------------------------------------
# 1 & 2. Production Settings Validation & Missing-Secret Rejection
# ---------------------------------------------------------------------------


def test_production_settings_reject_missing_or_insecure_defaults() -> None:
    base_kwargs = {
        "app_env": "production",
        "database_url": "sqlite:////data/db/deepslate.db",
        "jwt_secret_key": "X9!kP2@mQ7#vL4$nR8&wZ1^cB5*tY3+dF6",
        "cors_origins": "https://app.deepslate.example.com",
        "gemini_api_key": "fake-prod-gemini-key-placeholder-for-test",
    }
    prod = Settings(**base_kwargs)
    assert prod.resolved_log_format == "json"
    assert prod.sandbox_nano_cpus == 2_000_000_000

    # Placeholder JWT secret rejected in production
    with pytest.raises(ValidationError):
        Settings(
            **{
                **base_kwargs,
                "jwt_secret_key": "replace-with-a-strong-random-secret-at-least-32-chars",
            }
        )

    # Test secret key rejected in production
    with pytest.raises(ValidationError):
        Settings(
            **{
                **base_kwargs,
                "jwt_secret_key": "test-secret-key-for-deepslate-phase-1-only",
            }
        )

    # Low-entropy repeated secret rejected in production
    with pytest.raises(ValidationError):
        Settings(**{**base_kwargs, "jwt_secret_key": "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"})

    # In-memory DB rejected in production
    with pytest.raises(ValidationError):
        Settings(**{**base_kwargs, "database_url": "sqlite:///:memory:"})

    # Missing LLM credentials rejected in production when provider != ollama
    with pytest.raises(ValidationError):
        Settings(**{**base_kwargs, "gemini_api_key": None, "groq_api_key": None})

    # Explicit ollama provider allowed without cloud keys
    ollama_prod = Settings(
        **{
            **base_kwargs,
            "gemini_api_key": None,
            "groq_api_key": None,
            "llm_default_provider": "ollama",
            "ollama_base_url": "http://ollama:11434",
        }
    )
    assert ollama_prod.llm_default_provider == "ollama"

    # Wildcard CORS rejected
    with pytest.raises(ValidationError):
        Settings(**{**base_kwargs, "cors_origins": "*"})


# ---------------------------------------------------------------------------
# 3, 4, 11, 12, 14. Dockerfiles, Compose, .dockerignore, Sandbox & No Credentials
# ---------------------------------------------------------------------------


def test_dockerfiles_compose_and_ignore_hygiene() -> None:
    dockerignore = (REPO_ROOT / ".dockerignore").read_text(encoding="utf-8")
    for required_ignore in (".env", ".git", "workspaces", "backups", ".pytest_cache"):
        assert required_ignore in dockerignore

    backend_dockerfile = (REPO_ROOT / "docker" / "backend.Dockerfile").read_text(encoding="utf-8")
    assert "USER 1000:1000" in backend_dockerfile
    assert "HEALTHCHECK" in backend_dockerfile
    assert "STOPSIGNAL SIGTERM" in backend_dockerfile
    assert "uv.lock" in backend_dockerfile

    frontend_dockerfile = (REPO_ROOT / "docker" / "frontend.Dockerfile").read_text(encoding="utf-8")
    assert "nginxinc/nginx-unprivileged" in frontend_dockerfile
    assert "HEALTHCHECK" in frontend_dockerfile

    sandbox_dockerfile = (REPO_ROOT / "docker" / "Dockerfile").read_text(encoding="utf-8")
    assert "USER 1000:1000" in sandbox_dockerfile
    assert "PIP_NO_INDEX=1" in sandbox_dockerfile

    compose = yaml.safe_load((REPO_ROOT / "docker-compose.yml").read_text(encoding="utf-8"))
    services = compose["services"]
    assert "backend" in services
    assert "docker-proxy" in services
    assert "proxy" in services
    assert "frontend" in services and "frontend" in services["frontend"]["profiles"]

    # DB & Docker daemon must never be exposed publicly; frontend has zero docker sockets
    assert "ports" not in services["docker-proxy"]
    assert "ports" not in services["backend"]
    for vol in services["frontend"].get("volumes", []):
        assert "docker.sock" not in str(vol)
    for vol in services["backend"].get("volumes", []):
        assert "docker.sock" not in str(vol)

    assert compose["networks"]["execution_net"]["internal"] is True
    for embedded_secret_marker in ("AIzaSy", "gsk_", "sk-live-"):
        assert embedded_secret_marker not in (REPO_ROOT / "docker-compose.yml").read_text(
            encoding="utf-8"
        )
        assert embedded_secret_marker not in (REPO_ROOT / ".env.example").read_text(
            encoding="utf-8"
        )


def test_container_config_and_host_bind_mount_translation(tmp_path: Path) -> None:
    fs = FilesystemManager(workspaces_dir=tmp_path / "container_workspaces")
    fs.create_workspace("proj-123")
    mgr = DockerManager(
        filesystem_manager=fs,
        host_workspaces_dir="/var/lib/deepslate/workspaces",
        default_config=ContainerConfig(),
    )
    mapped = mgr.resolve_host_mount_path("proj-123")
    assert mapped == "/var/lib/deepslate/workspaces/proj-123"

    kwargs = mgr.build_container_kwargs("proj-123", mapped)
    assert kwargs["network_mode"] == "none"
    assert kwargs["privileged"] is False
    assert kwargs["cap_drop"] == ["ALL"]
    assert kwargs["security_opt"] == ["no-new-privileges:true"]
    assert kwargs["read_only"] is True
    assert kwargs["pids_limit"] >= 1
    assert kwargs["nano_cpus"] == 2_000_000_000
    assert kwargs["mem_limit"] == "2g"
    assert kwargs["volumes"] == {
        "/var/lib/deepslate/workspaces/proj-123": {"bind": "/workspace", "mode": "rw"}
    }


# ---------------------------------------------------------------------------
# 5, 6, 9, 10. Health Probes, Request Size Limits, Ops Metrics & Graceful Shutdown
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_health_probes_security_headers_size_limit_and_metrics(
    test_settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def fake_docker() -> str:
        return "available"

    monkeypatch.setattr(health_module, "check_docker_availability", fake_docker)
    monkeypatch.setattr(health_module, "check_sandbox_image_available", lambda *_a: "available")

    bounded_settings = test_settings.model_copy(update={"max_request_body_bytes": 1024})
    app = create_app(bounded_settings)

    async with app.router.lifespan_context(app):
        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://testserver") as client:
            live = await client.get("/api/v1/health/live")
            assert live.status_code == 200
            assert live.json()["data"] == {"status": "alive", "shutting_down": False}
            assert live.headers["x-content-type-options"] == "nosniff"
            assert live.headers["x-frame-options"] == "DENY"

            ready = await client.get("/api/v1/health/ready")
            assert ready.status_code == 200
            ready_data = ready.json()["data"]
            assert ready_data["status"] == "ready"
            assert ready_data["database"] == "connected"
            assert "database_url" not in ready.text

            # Detailed ops metrics must require authentication (public health does not leak counts)
            unauth_metrics = await client.get("/api/v1/ops/metrics")
            assert unauth_metrics.status_code == 401

            token = await register_and_get_token(client, email="ops@deepslate.dev")
            auth_metrics = await client.get("/api/v1/ops/metrics", headers=auth_header(token))
            assert auth_metrics.status_code == 200
            metrics = auth_metrics.json()["data"]
            assert metrics["worker"]["coordination_mode"] == "process-local"
            assert "tasks" in metrics and "storage" in metrics and "containers" in metrics

            # Payload size bound rejects oversized requests cleanly
            oversized = {"email": "big@deepslate.dev", "password": "A" * 2048}
            too_big = await client.post("/api/v1/auth/register", json=oversized)
            assert too_big.status_code == 413
            assert too_big.json()["error"]["code"] == "PAYLOAD_TOO_LARGE"


def test_structured_logging_redacts_secrets() -> None:
    formatter = RedactingJsonFormatter()
    record = logging.LogRecord(
        name="deepslate.test",
        level=logging.INFO,
        pathname=__file__,
        lineno=1,
        msg="Failed using GEMINI_API_KEY=AIzaSySecretTokenValue12345 and Bearer abcdefghijklmnopqrst",
        args=(),
        exc_info=None,
    )
    rendered = json.loads(formatter.format(record))
    assert "AIzaSySecretTokenValue12345" not in rendered["message"]
    assert "abcdefghijklmnopqrst" not in rendered["message"]
    assert "[REDACTED]" in rendered["message"]


@pytest.mark.asyncio
async def test_startup_crash_recovery_preserves_workspaces_and_cleans_orphan_containers(
    test_settings: Settings,
) -> None:
    _engine, session_factory = configure_database(test_settings.database_url)
    from backend.database.database import close_db, init_db

    await init_db()
    try:
        user_id = str(uuid4())
        proj_id = str(uuid4())
        active_ws = f"active-ws-{uuid4().hex[:8]}"
        task_id = str(uuid4())

        async with session_factory() as db:
            db.add(User(id=user_id, email="recover@deepslate.dev", password_hash=hash_password("Pass1234!")))
            db.add(Project(id=proj_id, user_id=user_id, name="Recover", workspace_id=active_ws))
            db.add(Task(id=task_id, project_id=proj_id, status=TaskStatus.EXECUTING.value, requirement="Build app"))
            await db.commit()

        fs = FilesystemManager(workspaces_dir=test_settings.workspaces_dir)
        fs.create_workspace(active_ws)
        fs.create_file(active_ws, "src/keep.py", "print('keep')\n")
        # Workspace present on disk without memory registration must NEVER be deleted
        fs.create_workspace("unregistered-disk-ws")
        fs.create_file("unregistered-disk-ws", "README.md", "# Do not delete\n")

        removed_orphan_calls: list[str] = []
        stopped_running_calls: list[str] = []

        orphan_ctr = MagicMock()
        orphan_ctr.id = "ctr-orphan"
        orphan_ctr.short_id = "ctr-orphan"
        orphan_ctr.name = "deepslate-proj-orphan-ws"
        orphan_ctr.status = "exited"
        orphan_ctr.image = MagicMock(tags=["deepslate-sandbox:latest"], id="img-sandbox")
        orphan_ctr.labels = {
            "deepslate.managed": "true",
            "deepslate.project_id": "orphan-ws",
            "deepslate.workspace_id": "orphan-ws",
        }
        orphan_ctr.attrs = {
            "Config": {"Labels": orphan_ctr.labels, "Image": "deepslate-sandbox:latest"},
            "State": {"Status": "exited"},
        }
        orphan_ctr.remove = lambda force=True: removed_orphan_calls.append("ctr-orphan")

        active_ctr = MagicMock()
        active_ctr.id = "ctr-active"
        active_ctr.short_id = "ctr-active"
        active_ctr.name = f"deepslate-proj-{active_ws}"
        active_ctr.status = "running"
        active_ctr.image = MagicMock(tags=["deepslate-sandbox:latest"], id="img-sandbox")
        active_ctr.labels = {
            "deepslate.managed": "true",
            "deepslate.project_id": active_ws,
            "deepslate.workspace_id": active_ws,
        }
        active_ctr.attrs = {
            "Config": {"Labels": active_ctr.labels, "Image": "deepslate-sandbox:latest"},
            "State": {"Status": "running"},
        }
        active_ctr.stop = lambda timeout=10: stopped_running_calls.append(active_ws)

        fake_client = MagicMock()
        fake_client.ping.return_value = True
        fake_client.containers.list.return_value = [orphan_ctr, active_ctr]
        fake_client.containers.get.side_effect = (
            lambda cid: active_ctr if cid in {"ctr-active", f"deepslate-proj-{active_ws}"} else orphan_ctr
        )

        docker_mgr = DockerManager(filesystem_manager=fs, client=fake_client)
        coordinator = ProductionRuntimeCoordinator(test_settings, docker_manager=docker_mgr)

        async with session_factory() as db:
            summary = await coordinator.startup_recovery(db)
            recovered_task = await db.get(Task, task_id)
            assert recovered_task is not None
            assert recovered_task.status == TaskStatus.FAILED.value
            assert recovered_task.error_message == "Task interrupted by server restart"

        assert summary["interrupted_tasks_recovered"] == 1
        assert summary["orphaned_containers_removed"] == 1
        assert removed_orphan_calls == ["ctr-orphan"]
        assert fs.read_file(active_ws, "src/keep.py")["content"] == "print('keep')\n"
        assert fs.read_file("unregistered-disk-ws", "README.md")["content"] == "# Do not delete\n"

        shutdown_res = await coordinator.graceful_shutdown()
        assert shutdown_res["stopped_containers"] == ["ctr-active"]
        assert active_ws in stopped_running_calls
    finally:
        await close_db()


@pytest.mark.asyncio
async def test_worker_graceful_shutdown_waits_within_timeout(test_settings: Settings) -> None:
    _engine, session_factory = configure_database(test_settings.database_url)
    from backend.database.database import close_db, init_db

    await init_db()
    try:
        worker = TaskWorker(session_factory=session_factory, poll_interval_seconds=0.05)

        class _NoopOrchestrator:
            async def run_task(self, task_id: str) -> None:
                return None

        worker._orchestrator = _NoopOrchestrator()
        worker.start()
        assert worker.is_running is True
        snap = worker.health_snapshot()
        assert snap["coordination_mode"] == "process-local"
        await worker.stop(timeout_seconds=2.0)
        assert worker.is_running is False
    finally:
        await close_db()


# ---------------------------------------------------------------------------
# 7, 13. Persistent Storage Across Restart + Backup & Restoration
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_persistent_storage_backup_verification_and_restore(tmp_path: Path) -> None:
    db_file = tmp_path / "db" / "deepslate.db"
    db_file.parent.mkdir(parents=True, exist_ok=True)
    ws_dir = tmp_path / "workspaces"
    backup_root = tmp_path / "backups"

    settings = Settings(
        app_env="test",
        database_url=f"sqlite+aiosqlite:///{db_file.as_posix()}",
        jwt_secret_key="test-secret-key-for-deepslate-phase-1-only",
        workspaces_dir=ws_dir,
        artifacts_dir=tmp_path / "artifacts",
        backups_dir=backup_root,
        logs_dir=tmp_path / "logs",
    )

    # First app boot writes project, Git repo, and file
    app1 = create_app(settings)
    async with app1.router.lifespan_context(app1):
        async with AsyncClient(transport=ASGITransport(app=app1), base_url="http://testserver") as c1:
            token = await register_and_get_token(c1, email="persist@deepslate.dev")
            proj_resp = await c1.post(
                "/api/v1/projects",
                json={"name": "Persistent Project"},
                headers=auth_header(token),
            )
            assert proj_resp.status_code == 201
            ws_id = proj_resp.json()["data"]["workspace_id"]

    fs = FilesystemManager(workspaces_dir=ws_dir)
    fs.create_workspace(ws_id)
    fs.create_file(ws_id, "app.py", "print('v1')\n")
    fs.create_file(ws_id, ".env", "GEMINI_API_KEY=never_in_backup\n")
    git = GitManager(filesystem_manager=fs)
    git.init_repo(ws_id)
    git.create_checkpoint(ws_id, label="persist-v1")

    # Second boot verifies DB + workspace data survives restart
    app2 = create_app(settings)
    async with app2.router.lifespan_context(app2):
        async with AsyncClient(transport=ASGITransport(app=app2), base_url="http://testserver") as c2:
            login_resp = await c2.post(
                "/api/v1/auth/login",
                json={"email": "persist@deepslate.dev", "password": "TestPassword123!"},
            )
            assert login_resp.status_code == 200
            new_token = login_resp.json()["data"]["access_token"]
            projects = await c2.get("/api/v1/projects", headers=auth_header(new_token))
            assert projects.json()["data"]["total"] == 1
            assert len(projects.json()["data"]["items"]) == 1

    # Consistent SQLite + workspace backup excludes .env secrets and passes SHA-256 verification
    bundle_dir, manifest = create_backup(
        database_url=settings.database_url,
        workspaces_dir=ws_dir,
        backup_root=backup_root,
        backup_name="snap-001",
    )
    assert manifest.database_sha256
    assert any(item.endswith(".env") for item in manifest.excluded_secret_files)
    verify_backup(bundle_dir)

    # Restore into populated target fails without explicit overwrite authorization
    with pytest.raises(BackupError):
        restore_backup(
            backup_dir=bundle_dir,
            target_database_url=settings.database_url,
            target_workspaces_dir=ws_dir,
            overwrite_existing=False,
        )

    # Restore into clean non-production temp target succeeds and restores files & Git history
    restore_db = tmp_path / "restored" / "deepslate.db"
    restore_ws = tmp_path / "restored" / "workspaces"
    res = restore_backup(
        backup_dir=bundle_dir,
        target_database_url=f"sqlite:///{restore_db.as_posix()}",
        target_workspaces_dir=restore_ws,
        overwrite_existing=False,
    )
    assert res.verified is True
    assert (restore_ws / ws_id / "app.py").read_text(encoding="utf-8") == "print('v1')\n"
    assert not (restore_ws / ws_id / ".env").exists()
    restored_git = GitManager(filesystem_manager=FilesystemManager(workspaces_dir=restore_ws))
    history = restored_git.get_history(ws_id)
    assert any("persist-v1" in c.message for c in history)
