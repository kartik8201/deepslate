"""FastAPI lifespan, health-check endpoint, CORS, and error envelope tests."""

import subprocess
from unittest.mock import MagicMock

from httpx import ASGITransport, AsyncClient
import pytest

from backend.api import health as health_module
from backend.api.health import _run_docker_check, check_docker_availability
from backend.config import Settings
from backend.main import create_app


async def test_health_endpoint_returns_contract_response(
    test_settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    """GET /api/v1/health should initialize DB via lifespan and return ApiSuccessResponse."""

    async def fake_docker_check() -> str:
        return "unavailable"

    monkeypatch.setattr(health_module, "check_docker_availability", fake_docker_check)

    app = create_app(test_settings)
    async with app.router.lifespan_context(app):
        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://testserver") as client:
            response = await client.get(
                "/api/v1/health",
                headers={"Origin": "http://localhost:5173"},
            )

    assert response.status_code == 200
    assert response.headers.get("access-control-allow-origin") == "http://localhost:5173"
    assert response.json() == {
        "success": True,
        "data": {
            "status": "ok",
            "database": "connected",
            "docker": "unavailable",
            "version": "1.0.0",
        },
        "message": "Service is healthy",
    }


async def test_health_endpoint_reports_500_when_db_unavailable(
    test_settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    """GET /api/v1/health should return standard 500 ApiErrorResponse if DB check fails."""

    async def failing_db_check(_session: object) -> bool:
        return False

    monkeypatch.setattr(health_module, "check_db_connection", failing_db_check)

    app = create_app(test_settings)
    async with app.router.lifespan_context(app):
        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://testserver") as client:
            response = await client.get("/api/v1/health")

    assert response.status_code == 500
    body = response.json()
    assert body["success"] is False
    assert body["error"]["code"] == "INTERNAL_ERROR"
    assert body["error"]["details"]["database"] == "unavailable"


async def test_not_found_uses_standard_error_envelope(test_settings: Settings) -> None:
    """Unknown routes must return ApiErrorResponse with code NOT_FOUND."""
    app = create_app(test_settings)
    async with app.router.lifespan_context(app):
        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://testserver") as client:
            response = await client.get("/api/v1/does-not-exist")

    assert response.status_code == 404
    body = response.json()
    assert body == {
        "success": False,
        "error": {
            "code": "NOT_FOUND",
            "message": "Not Found",
            "details": None,
        },
    }


# ---------------------------------------------------------------------------
# _run_docker_check — synchronous helper (no event loop needed)
# ---------------------------------------------------------------------------


class TestRunDockerCheck:
    """Unit-test the synchronous _run_docker_check helper directly."""

    def test_docker_available_returns_available(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """returncode == 0 → 'available'."""
        fake_result = MagicMock()
        fake_result.returncode = 0
        monkeypatch.setattr(health_module.subprocess, "run", lambda *a, **kw: fake_result)
        assert _run_docker_check("/usr/bin/docker") == "available"

    def test_docker_command_nonzero_returns_unavailable(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """returncode != 0 → 'unavailable'."""
        fake_result = MagicMock()
        fake_result.returncode = 1
        monkeypatch.setattr(health_module.subprocess, "run", lambda *a, **kw: fake_result)
        assert _run_docker_check("/usr/bin/docker") == "unavailable"

    def test_docker_timeout_returns_unavailable(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """subprocess.TimeoutExpired → 'unavailable'."""

        def _raise(*a, **kw):
            raise subprocess.TimeoutExpired(cmd="docker", timeout=2)

        monkeypatch.setattr(health_module.subprocess, "run", _raise)
        assert _run_docker_check("/usr/bin/docker") == "unavailable"

    def test_docker_binary_missing_returns_unavailable(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """FileNotFoundError (binary gone between which() and run()) → 'unavailable'."""

        def _raise(*a, **kw):
            raise FileNotFoundError("docker not found")

        monkeypatch.setattr(health_module.subprocess, "run", _raise)
        assert _run_docker_check("/usr/bin/docker") == "unavailable"

    def test_unexpected_exception_returns_unavailable(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Any unexpected error must not propagate; returns 'unavailable'."""

        def _raise(*a, **kw):
            raise RuntimeError("boom")

        monkeypatch.setattr(health_module.subprocess, "run", _raise)
        assert _run_docker_check("/usr/bin/docker") == "unavailable"


# ---------------------------------------------------------------------------
# check_docker_availability — async wrapper
# ---------------------------------------------------------------------------


class TestCheckDockerAvailability:
    """Unit-test the async check_docker_availability() function."""

    async def test_docker_cli_missing_returns_unavailable(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """shutil.which returning None must short-circuit to 'unavailable'."""
        monkeypatch.setattr(health_module.shutil, "which", lambda _: None)
        result = await check_docker_availability()
        assert result == "unavailable"

    async def test_docker_available_via_thread(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """When Docker is on PATH and returns 0, result must be 'available'."""
        monkeypatch.setattr(health_module.shutil, "which", lambda _: "/usr/bin/docker")
        fake_result = MagicMock()
        fake_result.returncode = 0
        monkeypatch.setattr(health_module.subprocess, "run", lambda *a, **kw: fake_result)
        result = await check_docker_availability()
        assert result == "available"

    async def test_docker_unavailable_via_thread(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """When Docker returns nonzero, result must be 'unavailable'."""
        monkeypatch.setattr(health_module.shutil, "which", lambda _: "/usr/bin/docker")
        fake_result = MagicMock()
        fake_result.returncode = 1
        monkeypatch.setattr(health_module.subprocess, "run", lambda *a, **kw: fake_result)
        result = await check_docker_availability()
        assert result == "unavailable"
