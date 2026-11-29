"""FastAPI application entry point and lifespan configuration for DEEPSLATE."""

from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager

from fastapi import FastAPI, Request, Response
from fastapi.middleware.cors import CORSMiddleware
from starlette.middleware.base import BaseHTTPMiddleware

from backend.api.errors import _error_response, register_exception_handlers
from backend.api.health import router as health_router
from backend.api.routes.auth import router as auth_router
from backend.api.routes.files import router as files_router
from backend.api.routes.projects import router as projects_router
from backend.api.routes.tasks import router as tasks_router
from backend.config import Settings, get_settings
from backend.database.database import close_db, configure_database, init_db
from backend.ops.logging import configure_logging
from backend.ops.runtime import ProductionRuntimeCoordinator
from backend.services.orchestrator_adapter import OrchestratorTaskAdapter
from backend.services.worker import OrchestratorProtocol, TaskWorker


class RequestSecurityMiddleware(BaseHTTPMiddleware):
    """Enforces maximum request payload bounds and defensive HTTP security headers."""

    def __init__(self, app: FastAPI, *, max_request_body_bytes: int) -> None:
        super().__init__(app)
        self._max_bytes = max_request_body_bytes

    async def dispatch(
        self,
        request: Request,
        call_next: Callable[[Request], Awaitable[Response]],
    ) -> Response:
        content_length = request.headers.get("content-length")
        if content_length is not None:
            try:
                if int(content_length) > self._max_bytes:
                    return _error_response(
                        413,
                        "PAYLOAD_TOO_LARGE",
                        f"Request payload exceeds limit of {self._max_bytes} bytes",
                    )
            except ValueError:
                return _error_response(400, "BAD_REQUEST", "Invalid Content-Length header")

        body = await request.body()
        if len(body) > self._max_bytes:
            return _error_response(
                413,
                "PAYLOAD_TOO_LARGE",
                f"Request payload exceeds limit of {self._max_bytes} bytes",
            )

        response = await call_next(request)
        response.headers.setdefault("X-Content-Type-Options", "nosniff")
        response.headers.setdefault("X-Frame-Options", "DENY")
        response.headers.setdefault("Referrer-Policy", "no-referrer")
        return response


def create_app(
    settings: Settings | None = None,
    *,
    orchestrator: OrchestratorProtocol | None = None,
) -> FastAPI:
    """Create and configure the FastAPI application instance."""
    resolved_settings = settings or get_settings()
    configure_logging(
        level=resolved_settings.log_level,
        log_format=resolved_settings.resolved_log_format,
        logs_dir=(resolved_settings.logs_dir if resolved_settings.app_env == "production" else None),
    )

    @asynccontextmanager
    async def lifespan(_app: FastAPI) -> AsyncIterator[None]:
        _app.state.shutting_down = False
        coordinator = ProductionRuntimeCoordinator(resolved_settings)
        _app.state.runtime_coordinator = coordinator

        _engine, session_factory = configure_database(resolved_settings.database_url)
        await init_db()
        async with session_factory() as db:
            _app.state.startup_recovery_summary = await coordinator.startup_recovery(db)

        resolved_orchestrator = orchestrator
        if resolved_orchestrator is None and resolved_settings.app_env != "test":
            resolved_orchestrator = OrchestratorTaskAdapter(
                settings=resolved_settings,
                session_factory=session_factory,
                coordinator=coordinator,
            )

        worker = TaskWorker(
            session_factory=session_factory,
            orchestrator=resolved_orchestrator,
        )
        _app.state.task_worker = worker
        _app.state.orchestrator = resolved_orchestrator
        worker.start()
        try:
            yield
        finally:
            _app.state.shutting_down = True
            await worker.stop(timeout_seconds=resolved_settings.graceful_shutdown_timeout_seconds)
            await coordinator.graceful_shutdown()
            await close_db()

    docs_enabled = resolved_settings.app_env != "production"
    application = FastAPI(
        title="DEEPSLATE API",
        version=resolved_settings.app_version,
        docs_url="/docs" if docs_enabled else None,
        redoc_url="/redoc" if docs_enabled else None,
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
    application.add_middleware(
        RequestSecurityMiddleware,
        max_request_body_bytes=resolved_settings.max_request_body_bytes,
    )

    register_exception_handlers(application)
    application.include_router(health_router, prefix="/api/v1")
    application.include_router(auth_router, prefix="/api/v1")
    application.include_router(projects_router, prefix="/api/v1")
    application.include_router(files_router, prefix="/api/v1")
    application.include_router(tasks_router, prefix="/api/v1")

    return application


app = create_app()
