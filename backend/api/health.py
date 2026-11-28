"""Health, liveness, readiness, and authenticated operational metrics endpoints."""

import asyncio
import shutil
import subprocess
from typing import Literal

from fastapi import APIRouter, Depends, Request
from pydantic import BaseModel
from sqlalchemy.ext.asyncio import AsyncSession

from backend.api.deps import get_current_user_id
from backend.api.errors import AppError
from backend.config import Settings, get_settings
from backend.database.database import check_db_connection, get_db
from backend.ops.runtime import (
    ProductionRuntimeCoordinator,
    RuntimeMetricsSnapshot,
    check_sandbox_image_available,
    collect_runtime_metrics,
)
from backend.schemas.common import ApiSuccessResponse, HealthData

router = APIRouter(tags=["health"])


class LivenessData(BaseModel):
    """Sanitized process liveness response."""

    status: Literal["alive", "shutting_down"]
    shutting_down: bool


class ReadinessData(BaseModel):
    """Sanitized service readiness response without sensitive internals."""

    status: Literal["ready", "not_ready"]
    database: Literal["connected", "unavailable"]
    docker: Literal["available", "unavailable"]
    sandbox_image: Literal["available", "unavailable", "unknown"]
    worker_status: Literal["running", "idle_no_orchestrator", "stopped"]
    version: str


def _run_docker_check(docker_bin: str) -> Literal["available", "unavailable"]:
    """Synchronous Docker probe — safe to call from a thread pool."""
    try:
        result = subprocess.run(
            [docker_bin, "info", "--format", "{{.ServerVersion}}"],
            capture_output=True,
            timeout=2,
        )
        return "available" if result.returncode == 0 else "unavailable"
    except subprocess.TimeoutExpired:
        return "unavailable"
    except FileNotFoundError:
        return "unavailable"
    except OSError:
        return "unavailable"
    except Exception:
        return "unavailable"


async def check_docker_availability() -> Literal["available", "unavailable"]:
    """Check whether the Docker daemon is reachable.

    Uses ``asyncio.to_thread`` so the blocking ``subprocess.run`` call never
    blocks the event loop. Compatible with the Windows ProactorEventLoop.
    """
    docker_bin = shutil.which("docker")
    if docker_bin is None:
        return "unavailable"

    try:
        return await asyncio.to_thread(_run_docker_check, docker_bin)
    except Exception:
        return "unavailable"


@router.get("/health", response_model=ApiSuccessResponse[HealthData])
async def health_check(
    db: AsyncSession = Depends(get_db),
    settings: Settings = Depends(get_settings),
) -> ApiSuccessResponse[HealthData]:
    """Return contracted service health status for API, database, and Docker."""
    db_ok = await check_db_connection(db)
    docker_status = await check_docker_availability()

    if not db_ok:
        raise AppError(
            status_code=500,
            code="INTERNAL_ERROR",
            message="Database connection unavailable",
            details={"database": "unavailable", "docker": docker_status},
        )

    return ApiSuccessResponse(
        data=HealthData(
            status="ok",
            database="connected",
            docker=docker_status,
            version=settings.app_version,
        ),
        message="Service is healthy",
    )


@router.get("/health/live", response_model=ApiSuccessResponse[LivenessData])
async def liveness_check(request: Request) -> ApiSuccessResponse[LivenessData]:
    """Return lightweight process liveness status for orchestrators and load balancers."""
    shutting_down = bool(getattr(request.app.state, "shutting_down", False))
    if shutting_down:
        raise AppError(
            status_code=503,
            code="SERVICE_UNAVAILABLE",
            message="Service is shutting down",
            details={"status": "shutting_down", "shutting_down": True},
        )
    return ApiSuccessResponse(
        data=LivenessData(status="alive", shutting_down=False),
        message="Service is alive",
    )


@router.get("/health/ready", response_model=ApiSuccessResponse[ReadinessData])
async def readiness_check(
    request: Request,
    db: AsyncSession = Depends(get_db),
    settings: Settings = Depends(get_settings),
) -> ApiSuccessResponse[ReadinessData]:
    """Verify database, Docker/sandbox readiness (when required), and worker status."""
    shutting_down = bool(getattr(request.app.state, "shutting_down", False))
    db_ok = await check_db_connection(db)
    docker_status = await check_docker_availability()
    image_status: Literal["available", "unavailable", "unknown"] = "unknown"
    if docker_status == "available":
        image_status = await asyncio.to_thread(
            check_sandbox_image_available,
            settings.docker_sandbox_image,
            settings.docker_host,
        )

    worker = getattr(request.app.state, "task_worker", None)
    if worker is not None and worker.is_running:
        worker_status: Literal["running", "idle_no_orchestrator", "stopped"] = "running"
    elif worker is not None and getattr(worker, "_orchestrator", None) is None:
        worker_status = "idle_no_orchestrator"
    else:
        worker_status = "stopped"

    docker_required = (
        settings.app_env == "production" and settings.docker_require_available_in_production
    )
    docker_ready = (not docker_required) or (
        docker_status == "available" and image_status == "available"
    )
    ready = (not shutting_down) and db_ok and docker_ready

    payload = ReadinessData(
        status="ready" if ready else "not_ready",
        database="connected" if db_ok else "unavailable",
        docker=docker_status,
        sandbox_image=image_status,
        worker_status=worker_status,
        version=settings.app_version,
    )

    if not ready:
        raise AppError(
            status_code=503,
            code="SERVICE_UNAVAILABLE",
            message="Service is not ready to accept traffic",
            details=payload.model_dump(mode="json"),
        )

    return ApiSuccessResponse(
        data=payload,
        message="Service is ready",
    )


@router.get("/ops/metrics", response_model=ApiSuccessResponse[RuntimeMetricsSnapshot])
async def runtime_metrics(
    request: Request,
    _user_id: str = Depends(get_current_user_id),
    db: AsyncSession = Depends(get_db),
    settings: Settings = Depends(get_settings),
) -> ApiSuccessResponse[RuntimeMetricsSnapshot]:
    """Return authenticated operational metrics for tasks, containers, worker, and storage."""
    coordinator = getattr(request.app.state, "runtime_coordinator", None)
    if coordinator is None:
        coordinator = ProductionRuntimeCoordinator(settings)
    worker = getattr(request.app.state, "task_worker", None)
    snapshot = await collect_runtime_metrics(
        db=db,
        settings=settings,
        coordinator=coordinator,
        worker=worker,
    )
    return ApiSuccessResponse(
        data=snapshot,
        message="Operational metrics collected",
    )
