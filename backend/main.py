from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware

from backend.api.routes import health_router, projects_router
from backend.config import settings
from backend.database.connection import close_db, init_db


@asynccontextmanager
async def lifespan(_app: FastAPI) -> AsyncIterator[None]:
    """Manage application startup and shutdown lifecycle."""
    await init_db()
    try:
        yield
    finally:
        await close_db()


def register_routers(app: FastAPI) -> None:
    """Register API routers on the FastAPI application."""
    app.include_router(health_router)
    app.include_router(projects_router)


def configure_cors(app: FastAPI) -> None:
    """Configure CORS middleware from application settings."""
    app.add_middleware(
        CORSMiddleware,
        allow_origins=settings.CORS_ORIGINS,
        allow_credentials=settings.CORS_ALLOW_CREDENTIALS,
        allow_methods=settings.CORS_ALLOW_METHODS,
        allow_headers=settings.CORS_ALLOW_HEADERS,
    )


def create_app() -> FastAPI:
    """Construct and configure the FastAPI application instance."""
    application = FastAPI(
        title=settings.APP_NAME,
        version=settings.APP_VERSION,
        debug=settings.DEBUG,
        lifespan=lifespan,
    )
    configure_cors(application)
    register_routers(application)
    return application


app = create_app()
