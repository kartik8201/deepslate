"""FastAPI application entry point and lifespan configuration for DEEPSLATE."""

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware

from backend.api.errors import register_exception_handlers
from backend.api.health import router as health_router
from backend.api.routes.auth import router as auth_router
from backend.api.routes.files import router as files_router
from backend.api.routes.projects import router as projects_router
from backend.api.routes.tasks import router as tasks_router
from backend.config import Settings, get_settings
from backend.database.database import close_db, configure_database, init_db
from backend.services import task_service
from backend.services.worker import OrchestratorProtocol, TaskWorker


def create_app(
    settings: Settings | None = None,
    *,
    orchestrator: OrchestratorProtocol | None = None,
) -> FastAPI:
    """Create and configure the FastAPI application instance."""
    resolved_settings = settings or get_settings()

    @asynccontextmanager
    async def lifespan(_app: FastAPI) -> AsyncIterator[None]:
        resolved_settings.workspaces_dir.mkdir(parents=True, exist_ok=True)
        _engine, session_factory = configure_database(resolved_settings.database_url)
        await init_db()
        async with session_factory() as db:
            await task_service.recover_interrupted_tasks(db)

        worker = TaskWorker(
            session_factory=session_factory,
            orchestrator=orchestrator,
        )
        _app.state.task_worker = worker
        worker.start()
        try:
            yield
        finally:
            await worker.stop()
            await close_db()

    application = FastAPI(
        title="DEEPSLATE API",
        version=resolved_settings.app_version,
        docs_url="/docs",
        redoc_url="/redoc",
        lifespan=lifespan,
    )

    if settings is not None:
        application.dependency_overrides[get_settings] = lambda: resolved_settings

    application.add_middleware(
        CORSMiddleware,
        allow_origins=resolved_settings.cors_origin_list,
        allow_credentials=True,
        allow_methods=["GET", "POST", "PATCH", "DELETE", "OPTIONS"],
        allow_headers=["Authorization", "Content-Type"],
    )

    register_exception_handlers(application)
    application.include_router(health_router, prefix="/api/v1")
    application.include_router(auth_router, prefix="/api/v1")
    application.include_router(projects_router, prefix="/api/v1")
    application.include_router(files_router, prefix="/api/v1")
    application.include_router(tasks_router, prefix="/api/v1")

    return application


app = create_app()
