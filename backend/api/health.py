"""Health-check endpoint verifying API, database, and Docker availability."""

import shutil
import subprocess
import asyncio
from typing import Literal

from fastapi import APIRouter, Depends
from sqlalchemy.ext.asyncio import AsyncSession

from backend.api.errors import AppError
from backend.config import Settings, get_settings
from backend.database.database import check_db_connection, get_db
from backend.schemas.common import ApiSuccessResponse, HealthData

router = APIRouter(tags=["health"])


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
    blocks the event loop.  Compatible with the Windows ProactorEventLoop which
    does not support ``asyncio.create_subprocess_exec`` in all environments.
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
    """Return service health status for API, SQLite database, and Docker."""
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
