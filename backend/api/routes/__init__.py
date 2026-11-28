"""API route package exports."""

from backend.api.routes.auth import router as auth_router
from backend.api.routes.files import router as files_router
from backend.api.routes.projects import router as projects_router
from backend.api.routes.tasks import router as tasks_router

__all__ = ["auth_router", "files_router", "projects_router", "tasks_router"]
