"""Isolated Docker container lifecycle manager for DEEPSLATE project execution.

Manages hardened, per-project sandbox containers backed by the official Python
Docker SDK while coordinating workspace resolution and validation with
:class:`backend.tools.filesystem.FilesystemManager`.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Iterable
from datetime import UTC, datetime
from enum import Enum
from pathlib import Path, PurePosixPath
import threading
from typing import Any

import docker
from docker.errors import APIError, DockerException, ImageNotFound, NotFound
from docker.models.containers import Container
from pydantic import BaseModel, Field, field_validator

from backend.tools.filesystem import (
    FilesystemError,
    FilesystemManager,
    InvalidWorkspaceError,
    WorkspaceNotFoundError,
)

DEFAULT_SANDBOX_IMAGE = "deepslate-sandbox:latest"
DEFAULT_CONTAINER_WORKDIR = "/workspace"
DEFAULT_CONTAINER_USER = "1000:1000"
DEFAULT_NANO_CPUS = 2_000_000_000  # 2.0 CPU cores
DEFAULT_MEM_LIMIT = "2g"
DEFAULT_PIDS_LIMIT = 128
DEFAULT_EXECUTION_TIMEOUT_SECONDS = 120
MAX_EXECUTION_TIMEOUT_SECONDS = 300
DEFAULT_STOP_TIMEOUT_SECONDS = 10
DEFAULT_TMPFS_SPEC = "rw,noexec,nosuid,nodev,size=256m"
CONTAINER_NAME_PREFIX = "deepslate-proj-"

MANAGED_LABEL_KEY = "deepslate.managed"
PROJECT_ID_LABEL_KEY = "deepslate.project_id"
WORKSPACE_ID_LABEL_KEY = "deepslate.workspace_id"
TIMEOUT_LABEL_KEY = "deepslate.execution_timeout_seconds"

_FORBIDDEN_ENV_FRAGMENTS = (
    "API_KEY",
    "SECRET",
    "TOKEN",
    "PASSWORD",
    "PRIVATE_KEY",
    "CREDENTIALS",
    "DATABASE_URL",
    "AWS_",
    "GEMINI_",
    "GROQ_",
    "OPENAI_",
    "ANTHROPIC_",
    "JWT_",
)

_FORBIDDEN_MOUNT_SUBSTRINGS = (
    "docker.sock",
    "docker_engine",
)


class ContainerStatus(str, Enum):
    """Normalized Docker container lifecycle states."""

    CREATED = "created"
    RUNNING = "running"
    PAUSED = "paused"
    RESTARTING = "restarting"
    REMOVING = "removing"
    EXITED = "exited"
    DEAD = "dead"
    UNKNOWN = "unknown"

    @classmethod
    def from_raw(cls, raw_status: str | None) -> ContainerStatus:
        """Convert a Docker daemon status string into :class:`ContainerStatus`."""
        if not raw_status:
            return cls.UNKNOWN
        normalized = raw_status.strip().lower()
        try:
            return cls(normalized)
        except ValueError:
            return cls.UNKNOWN


class DockerManagerError(Exception):
    """Base exception raised by :class:`DockerManager`."""

    def __init__(
        self,
        message: str,
        *,
        code: str = "DOCKER_ERROR",
        details: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.details = details or {}


class DockerDaemonUnavailableError(DockerManagerError):
    """Raised when the Docker daemon is unreachable or unresponsive."""

    def __init__(
        self,
        message: str = "Docker daemon is unavailable",
        *,
        details: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(message, code="DOCKER_DAEMON_UNAVAILABLE", details=details)


class InvalidProjectIdError(DockerManagerError, ValueError):
    """Raised when a project identifier fails validation."""

    def __init__(
        self,
        message: str,
        *,
        details: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(message, code="INVALID_PROJECT_ID", details=details)


class InvalidWorkspacePathError(DockerManagerError):
    """Raised when a project's workspace path is missing, escaped, or unsafe."""

    def __init__(
        self,
        message: str,
        *,
        details: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(message, code="INVALID_WORKSPACE_PATH", details=details)


class ContainerNotFoundError(DockerManagerError):
    """Raised when the target project container cannot be found."""

    def __init__(
        self,
        message: str,
        *,
        details: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(message, code="CONTAINER_NOT_FOUND", details=details)


class ContainerLifecycleError(DockerManagerError):
    """Raised when Docker container creation, start, stop, or removal fails."""

    def __init__(
        self,
        message: str,
        *,
        code: str = "CONTAINER_LIFECYCLE_ERROR",
        details: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(message, code=code, details=details)


class ContainerConfig(BaseModel):
    """Hardened sandbox container configuration for a DEEPSLATE project."""

    image: str = DEFAULT_SANDBOX_IMAGE
    user: str = DEFAULT_CONTAINER_USER
    nano_cpus: int = Field(default=DEFAULT_NANO_CPUS, gt=0)
    mem_limit: str = Field(default=DEFAULT_MEM_LIMIT, min_length=2)
    memswap_limit: str | None = None
    pids_limit: int = Field(default=DEFAULT_PIDS_LIMIT, ge=16, le=4096)
    execution_timeout_seconds: int = Field(
        default=DEFAULT_EXECUTION_TIMEOUT_SECONDS,
        ge=1,
        le=MAX_EXECUTION_TIMEOUT_SECONDS,
    )
    stop_timeout_seconds: int = Field(default=DEFAULT_STOP_TIMEOUT_SECONDS, ge=1, le=60)
    network_mode: str = "none"
    read_only_root: bool = True
    tmpfs_spec: str = DEFAULT_TMPFS_SPEC
    working_dir: str = DEFAULT_CONTAINER_WORKDIR
    command: list[str] = Field(default_factory=lambda: ["sleep", "infinity"])
    environment: dict[str, str] = Field(
        default_factory=lambda: {
            "HOME": "/tmp",
            "PYTHONDONTWRITEBYTECODE": "1",
            "PYTHONUNBUFFERED": "1",
            "PIP_NO_INDEX": "1",
            "NPM_CONFIG_OFFLINE": "true",
            "NPM_CONFIG_CACHE": "/tmp/.npm",
        }
    )

    @field_validator("image")
    @classmethod
    def validate_image(cls, value: str) -> str:
        cleaned = value.strip()
        if not cleaned:
            raise ValueError("Container image must not be empty")
        return cleaned

    @field_validator("user")
    @classmethod
    def validate_non_root_user(cls, value: str) -> str:
        cleaned = value.strip()
        if not cleaned or cleaned in {"root", "0", "0:0"} or cleaned.startswith("0:"):
            raise ValueError("Container user must be non-root")
        return cleaned

    @field_validator("network_mode")
    @classmethod
    def validate_network_disabled(cls, value: str) -> str:
        if value != "none":
            raise ValueError("network_mode must remain 'none' for isolated execution")
        return value

    @field_validator("working_dir")
    @classmethod
    def validate_working_dir(cls, value: str) -> str:
        cleaned = value.strip()
        if cleaned != DEFAULT_CONTAINER_WORKDIR:
            raise ValueError(f"working_dir must be '{DEFAULT_CONTAINER_WORKDIR}'")
        return cleaned

    @field_validator("environment")
    @classmethod
    def validate_no_secret_env(cls, value: dict[str, str]) -> dict[str, str]:
        for key in value:
            upper_key = key.upper()
            if any(fragment in upper_key for fragment in _FORBIDDEN_ENV_FRAGMENTS):
                raise ValueError(
                    f"Environment variable '{key}' is prohibited in sandbox containers"
                )
        return dict(value)

    def resolved_memswap_limit(self) -> str:
        """Disable additional swap beyond ``mem_limit`` unless explicitly configured."""
        return self.memswap_limit if self.memswap_limit is not None else self.mem_limit


class ContainerInfo(BaseModel):
    """Structured metadata and security snapshot for a managed project container."""

    container_id: str
    short_id: str
    name: str
    project_id: str
    workspace_id: str
    workspace_path: str | None = None
    image: str
    status: ContainerStatus
    running: bool
    exit_code: int | None = None
    created_at: str | None = None
    started_at: str | None = None
    finished_at: str | None = None
    labels: dict[str, str] = Field(default_factory=dict)
    resource_limits: dict[str, Any] = Field(default_factory=dict)
    security: dict[str, Any] = Field(default_factory=dict)


class DockerManager:
    """Asynchronous-friendly manager for isolated per-project Docker containers."""

    def __init__(
        self,
        *,
        filesystem_manager: FilesystemManager | None = None,
        workspaces_dir: str | Path | None = None,
        host_workspaces_dir: str | Path | None = None,
        default_config: ContainerConfig | None = None,
        client: docker.DockerClient | None = None,
        client_factory: Callable[[], docker.DockerClient] | None = None,
        auto_create_workspace: bool = False,
    ) -> None:
        """Initialize the Docker execution manager.

        Args:
            filesystem_manager: Optional shared :class:`FilesystemManager` to
                guarantee identical project-to-workspace resolution.
            workspaces_dir: Base workspace directory when no
                ``filesystem_manager`` is supplied.
            host_workspaces_dir: Optional daemon-host workspace root used to
                translate container-local workspace paths into host bind-mount
                paths when the backend runs inside a container.
            default_config: Default :class:`ContainerConfig` applied to created
                project containers.
            client: Optional pre-constructed Docker SDK client (useful for tests).
            client_factory: Optional callable returning a Docker SDK client.
            auto_create_workspace: Whether missing workspaces may be created via
                ``filesystem_manager`` before container creation.
        """
        self.filesystem = filesystem_manager or FilesystemManager(
            workspaces_dir=workspaces_dir
        )
        self.host_workspaces_dir = (
            str(host_workspaces_dir).strip() if host_workspaces_dir is not None else None
        ) or None
        self.default_config = default_config or ContainerConfig()
        self.auto_create_workspace = auto_create_workspace
        self._client: docker.DockerClient | None = client
        self._client_factory = client_factory or docker.from_env
        self._lock = threading.RLock()
        self._project_containers: dict[str, str] = {}

    # ------------------------------------------------------------------
    # Daemon & client helpers
    # ------------------------------------------------------------------

    def _get_client(self) -> docker.DockerClient:
        with self._lock:
            if self._client is None:
                try:
                    self._client = self._client_factory()
                except DockerException as exc:
                    raise DockerDaemonUnavailableError(
                        f"Failed to connect to Docker daemon: {exc}",
                        details={"error": str(exc)},
                    ) from exc
                except Exception as exc:
                    raise DockerDaemonUnavailableError(
                        f"Unexpected error connecting to Docker daemon: {exc}",
                        details={"error": str(exc)},
                    ) from exc
            return self._client

    def ping(self) -> bool:
        """Return ``True`` if the Docker daemon responds to a ping."""
        try:
            client = self._get_client()
            return bool(client.ping())
        except DockerManagerError:
            return False
        except DockerException:
            return False

    def ensure_daemon_available(self) -> None:
        """Verify Docker daemon connectivity or raise :class:`DockerDaemonUnavailableError`."""
        client = self._get_client()
        try:
            ok = client.ping()
        except DockerException as exc:
            raise DockerDaemonUnavailableError(
                f"Docker daemon is not reachable: {exc}",
                details={"error": str(exc)},
            ) from exc
        if not ok:
            raise DockerDaemonUnavailableError("Docker daemon ping returned False")

    # ------------------------------------------------------------------
    # Project ID & workspace validation
    # ------------------------------------------------------------------

    def validate_project_id(self, project_id: str) -> str:
        """Validate ``project_id`` using :class:`FilesystemManager` rules."""
        try:
            self.filesystem._validate_workspace_id(project_id)
        except InvalidWorkspaceError as exc:
            raise InvalidProjectIdError(
                f"Invalid project ID '{project_id}': {exc.message}",
                details={"project_id": project_id},
            ) from exc
        return project_id

    def resolve_workspace_path(self, project_id: str) -> Path:
        """Validate ``project_id`` and return its safe resolved host workspace path."""
        self.validate_project_id(project_id)
        try:
            if self.auto_create_workspace and not self.filesystem.workspace_exists(project_id):
                resolved = self.filesystem.create_workspace(project_id)
            else:
                resolved = self.filesystem.get_workspace_path(project_id)
        except WorkspaceNotFoundError as exc:
            raise InvalidWorkspacePathError(
                f"Workspace for project '{project_id}' does not exist",
                details={"project_id": project_id},
            ) from exc
        except FilesystemError as exc:
            raise InvalidWorkspacePathError(
                f"Unsafe or invalid workspace path for project '{project_id}': {exc.message}",
                details={"project_id": project_id, **exc.details},
            ) from exc

        if resolved.is_symlink() or not resolved.is_dir():
            raise InvalidWorkspacePathError(
                f"Workspace path for project '{project_id}' must be a real directory",
                details={"project_id": project_id, "workspace_path": str(resolved)},
            )

        base_dir = self.filesystem.workspaces_dir
        if not resolved.is_relative_to(base_dir) or resolved == base_dir:
            raise InvalidWorkspacePathError(
                f"Workspace path escapes configured workspaces root",
                details={"project_id": project_id},
            )

        self._assert_safe_host_mount(resolved)
        return resolved

    def resolve_host_mount_path(self, project_id: str) -> str:
        """Resolve the daemon-host bind-mount path for ``project_id``."""
        resolved = self.resolve_workspace_path(project_id)
        if self.host_workspaces_dir is None:
            return str(resolved)
        rel = resolved.relative_to(self.filesystem.workspaces_dir)
        host_root = self.host_workspaces_dir
        if host_root.startswith("/"):
            mapped = str(PurePosixPath(host_root.rstrip("/")) / PurePosixPath(rel.as_posix()))
        else:
            mapped = str((Path(host_root) / rel).resolve())
        self._assert_safe_host_mount(mapped)
        return mapped

    @staticmethod
    def container_name_for_project(project_id: str) -> str:
        """Return the deterministic Docker container name for ``project_id``."""
        return f"{CONTAINER_NAME_PREFIX}{project_id}"

    def build_container_kwargs(
        self,
        project_id: str,
        workspace_path: Path | str,
        config: ContainerConfig | None = None,
    ) -> dict[str, Any]:
        """Build hardened ``client.containers.create`` keyword arguments."""
        cfg = config or self.default_config
        self._assert_safe_host_mount(workspace_path)
        host_mount = str(workspace_path)

        labels = {
            MANAGED_LABEL_KEY: "true",
            PROJECT_ID_LABEL_KEY: project_id,
            WORKSPACE_ID_LABEL_KEY: project_id,
            TIMEOUT_LABEL_KEY: str(cfg.execution_timeout_seconds),
        }

        return {
            "image": cfg.image,
            "name": self.container_name_for_project(project_id),
            "command": list(cfg.command),
            "detach": True,
            "stdin_open": False,
            "tty": False,
            "auto_remove": False,
            "user": cfg.user,
            "working_dir": cfg.working_dir,
            "environment": dict(cfg.environment),
            "labels": labels,
            "volumes": {
                host_mount: {
                    "bind": cfg.working_dir,
                    "mode": "rw",
                }
            },
            "network_mode": cfg.network_mode,
            "privileged": False,
            "cap_drop": ["ALL"],
            "security_opt": ["no-new-privileges:true"],
            "read_only": cfg.read_only_root,
            "tmpfs": {"/tmp": cfg.tmpfs_spec},
            "nano_cpus": cfg.nano_cpus,
            "mem_limit": cfg.mem_limit,
            "memswap_limit": cfg.resolved_memswap_limit(),
            "pids_limit": cfg.pids_limit,
        }

    # ------------------------------------------------------------------
    # Container lifecycle operations (sync)
    # ------------------------------------------------------------------

    def create_container(
        self,
        project_id: str,
        *,
        config: ContainerConfig | None = None,
    ) -> ContainerInfo:
        """Create an isolated container for ``project_id`` or return an existing one.

        Repeated creation calls for the same project are idempotent and return
        the tracked container instead of creating duplicates.
        """
        workspace_path = self.resolve_workspace_path(project_id)
        cfg = config or self.default_config
        client = self._get_client()

        with self.filesystem.workspace_lock(project_id), self._lock:
            existing = self._find_container_for_project(client, project_id)
            if existing is not None:
                self._reload_container(existing)
                self._project_containers[project_id] = existing.id
                return self._to_container_info(
                    existing,
                    project_id=project_id,
                    workspace_path=workspace_path,
                    config=cfg,
                )

            host_mount_path = self.resolve_host_mount_path(project_id)
            create_kwargs = self.build_container_kwargs(project_id, host_mount_path, cfg)
            try:
                container = client.containers.create(**create_kwargs)
            except ImageNotFound as exc:
                raise ContainerLifecycleError(
                    f"Sandbox image '{cfg.image}' not found. Build it using docker/Dockerfile.",
                    code="IMAGE_NOT_FOUND",
                    details={"project_id": project_id, "image": cfg.image},
                ) from exc
            except APIError as exc:
                if getattr(exc, "status_code", None) == 409:
                    existing = self._find_container_for_project(client, project_id)
                    if existing is not None:
                        self._reload_container(existing)
                        self._project_containers[project_id] = existing.id
                        return self._to_container_info(
                            existing,
                            project_id=project_id,
                            workspace_path=workspace_path,
                            config=cfg,
                        )
                raise self._translate_docker_exception(
                    exc, operation="create_container", project_id=project_id
                ) from exc
            except DockerException as exc:
                raise self._translate_docker_exception(
                    exc, operation="create_container", project_id=project_id
                ) from exc

            self._reload_container(container)
            self._project_containers[project_id] = container.id
            return self._to_container_info(
                container,
                project_id=project_id,
                workspace_path=workspace_path,
                config=cfg,
            )

    def start_container(self, project_or_container_id: str) -> ContainerInfo:
        """Start an existing container if it is not already running."""
        container = self._resolve_container(project_or_container_id)
        self._reload_container(container)
        if ContainerStatus.from_raw(container.status) != ContainerStatus.RUNNING:
            try:
                container.start()
            except NotFound as exc:
                self._evict_project_mapping(container.id)
                raise ContainerNotFoundError(
                    f"Container '{project_or_container_id}' was not found",
                    details={"target": project_or_container_id},
                ) from exc
            except DockerException as exc:
                raise self._translate_docker_exception(
                    exc, operation="start_container", project_id=project_or_container_id
                ) from exc
            self._reload_container(container)

        return self._to_container_info(container)

    def ensure_project_container(
        self,
        project_id: str,
        *,
        config: ContainerConfig | None = None,
    ) -> ContainerInfo:
        """Create (if needed) and start a hardened container for ``project_id``."""
        info = self.create_container(project_id, config=config)
        if info.status != ContainerStatus.RUNNING:
            info = self.start_container(project_id)
        return info

    def stop_container(
        self,
        project_or_container_id: str,
        *,
        timeout: int | None = None,
    ) -> ContainerInfo:
        """Stop a running container gracefully (idempotent when already stopped)."""
        container = self._resolve_container(project_or_container_id)
        self._reload_container(container)
        status = ContainerStatus.from_raw(container.status)

        if status not in {ContainerStatus.EXITED, ContainerStatus.CREATED, ContainerStatus.DEAD}:
            stop_timeout = (
                timeout if timeout is not None else self.default_config.stop_timeout_seconds
            )
            try:
                container.stop(timeout=stop_timeout)
            except NotFound as exc:
                self._evict_project_mapping(container.id)
                raise ContainerNotFoundError(
                    f"Container '{project_or_container_id}' was not found",
                    details={"target": project_or_container_id},
                ) from exc
            except DockerException as exc:
                raise self._translate_docker_exception(
                    exc, operation="stop_container", project_id=project_or_container_id
                ) from exc
            self._reload_container(container)

        return self._to_container_info(container)

    def remove_container(
        self,
        project_or_container_id: str,
        *,
        force: bool = False,
        ignore_missing: bool = False,
    ) -> bool:
        """Remove a managed container and clear its project association."""
        try:
            container = self._resolve_container(project_or_container_id)
        except ContainerNotFoundError:
            if ignore_missing:
                return False
            raise

        container_id = container.id
        try:
            container.remove(force=force)
        except NotFound as exc:
            self._evict_project_mapping(container_id)
            if ignore_missing:
                return False
            raise ContainerNotFoundError(
                f"Container '{project_or_container_id}' was not found",
                details={"target": project_or_container_id},
            ) from exc
        except DockerException as exc:
            raise self._translate_docker_exception(
                exc, operation="remove_container", project_id=project_or_container_id
            ) from exc

        self._evict_project_mapping(container_id)
        return True

    # ------------------------------------------------------------------
    # Inspection, status, logs, and tracking
    # ------------------------------------------------------------------

    def get_container_status(self, project_or_container_id: str) -> ContainerStatus:
        """Inspect and return the live :class:`ContainerStatus`."""
        info = self.inspect_container(project_or_container_id)
        return info.status

    def inspect_container(self, project_or_container_id: str) -> ContainerInfo:
        """Return live inspection details for a project or container ID."""
        container = self._resolve_container(project_or_container_id)
        self._reload_container(container)
        return self._to_container_info(container)

    def get_container_logs(
        self,
        project_or_container_id: str,
        *,
        stdout: bool = True,
        stderr: bool = True,
        tail: int | str = 200,
        timestamps: bool = False,
    ) -> str:
        """Retrieve decoded container logs."""
        container = self._resolve_container(project_or_container_id)
        try:
            raw_logs = container.logs(
                stdout=stdout,
                stderr=stderr,
                tail=tail,
                timestamps=timestamps,
            )
        except NotFound as exc:
            self._evict_project_mapping(container.id)
            raise ContainerNotFoundError(
                f"Container '{project_or_container_id}' was not found",
                details={"target": project_or_container_id},
            ) from exc
        except DockerException as exc:
            raise self._translate_docker_exception(
                exc, operation="get_container_logs", project_id=project_or_container_id
            ) from exc

        if isinstance(raw_logs, bytes):
            return raw_logs.decode("utf-8", errors="replace")
        return str(raw_logs)

    def get_container_id(self, project_id: str) -> str | None:
        """Return the tracked or discovered container ID for ``project_id``, if any."""
        self.validate_project_id(project_id)
        with self._lock:
            cached = self._project_containers.get(project_id)
            if cached is not None:
                return cached

        client = self._get_client()
        container = self._find_container_for_project(client, project_id)
        if container is None:
            return None
        with self._lock:
            self._project_containers[project_id] = container.id
        return container.id

    def get_container(self, project_id: str) -> Container:
        """Return the raw Docker SDK :class:`Container` object for Phase 3 executors."""
        self.validate_project_id(project_id)
        return self._resolve_container(project_id)

    def list_managed_containers(self, *, all_states: bool = True) -> list[ContainerInfo]:
        """List all containers managed by DEEPSLATE."""
        client = self._get_client()
        try:
            containers = client.containers.list(
                all=all_states,
                filters={"label": f"{MANAGED_LABEL_KEY}=true"},
            )
        except DockerException as exc:
            raise self._translate_docker_exception(exc, operation="list_managed_containers") from exc

        results: list[ContainerInfo] = []
        with self._lock:
            for container in containers:
                info = self._to_container_info(container)
                if info.project_id:
                    self._project_containers[info.project_id] = info.container_id
                results.append(info)
        return results

    def cleanup_abandoned_containers(
        self,
        active_project_ids: Iterable[str] | None = None,
        *,
        remove_missing_workspaces: bool = True,
        remove_stopped: bool = False,
        max_idle_seconds: int | None = None,
    ) -> list[str]:
        """Stop and remove abandoned DEEPSLATE-managed containers.

        A container is considered abandoned if any of the following hold:
        - ``active_project_ids`` is supplied and its ``project_id`` is not in the set.
        - ``remove_missing_workspaces`` is ``True`` and its workspace folder no longer exists.
        - ``remove_stopped`` is ``True`` and its status is ``exited`` or ``dead``.
        - ``max_idle_seconds`` is set and a stopped container finished longer ago
          than ``max_idle_seconds``.

        Returns:
            List of removed container IDs.
        """
        active_set = set(active_project_ids) if active_project_ids is not None else None
        client = self._get_client()
        try:
            containers = client.containers.list(
                all=True,
                filters={"label": f"{MANAGED_LABEL_KEY}=true"},
            )
        except DockerException as exc:
            raise self._translate_docker_exception(
                exc, operation="cleanup_abandoned_containers"
            ) from exc

        removed_ids: list[str] = []
        now = datetime.now(UTC)

        for container in containers:
            self._reload_container(container)
            info = self._to_container_info(container)
            project_id = info.project_id

            should_remove = False
            if active_set is not None and project_id not in active_set:
                should_remove = True
            elif remove_missing_workspaces and project_id:
                try:
                    if not self.filesystem.workspace_exists(project_id):
                        should_remove = True
                except InvalidWorkspaceError:
                    should_remove = True

            if not should_remove and info.status in {ContainerStatus.EXITED, ContainerStatus.DEAD}:
                if remove_stopped:
                    should_remove = True
                elif max_idle_seconds is not None and info.finished_at:
                    finished = _parse_docker_timestamp(info.finished_at)
                    if finished is not None and (now - finished).total_seconds() >= max_idle_seconds:
                        should_remove = True

            if not should_remove:
                continue

            try:
                if info.status == ContainerStatus.RUNNING:
                    container.stop(timeout=self.default_config.stop_timeout_seconds)
                container.remove(force=True)
                removed_ids.append(container.id)
                self._evict_project_mapping(container.id)
            except NotFound:
                self._evict_project_mapping(container.id)
            except DockerException as exc:
                raise self._translate_docker_exception(
                    exc,
                    operation="cleanup_abandoned_containers",
                    project_id=project_id,
                ) from exc

        return removed_ids

    # ------------------------------------------------------------------
    # Async-friendly wrappers (for FastAPI / orchestrator event loop)
    # ------------------------------------------------------------------

    async def aping(self) -> bool:
        return await asyncio.to_thread(self.ping)

    async def aensure_daemon_available(self) -> None:
        await asyncio.to_thread(self.ensure_daemon_available)

    async def acreate_container(
        self,
        project_id: str,
        *,
        config: ContainerConfig | None = None,
    ) -> ContainerInfo:
        return await asyncio.to_thread(self.create_container, project_id, config=config)

    async def astart_container(self, project_or_container_id: str) -> ContainerInfo:
        return await asyncio.to_thread(self.start_container, project_or_container_id)

    async def aensure_project_container(
        self,
        project_id: str,
        *,
        config: ContainerConfig | None = None,
    ) -> ContainerInfo:
        return await asyncio.to_thread(
            self.ensure_project_container, project_id, config=config
        )

    async def astop_container(
        self,
        project_or_container_id: str,
        *,
        timeout: int | None = None,
    ) -> ContainerInfo:
        return await asyncio.to_thread(
            self.stop_container, project_or_container_id, timeout=timeout
        )

    async def aremove_container(
        self,
        project_or_container_id: str,
        *,
        force: bool = False,
        ignore_missing: bool = False,
    ) -> bool:
        return await asyncio.to_thread(
            self.remove_container,
            project_or_container_id,
            force=force,
            ignore_missing=ignore_missing,
        )

    async def aget_container_status(self, project_or_container_id: str) -> ContainerStatus:
        return await asyncio.to_thread(self.get_container_status, project_or_container_id)

    async def ainspect_container(self, project_or_container_id: str) -> ContainerInfo:
        return await asyncio.to_thread(self.inspect_container, project_or_container_id)

    async def aget_container_logs(
        self,
        project_or_container_id: str,
        *,
        stdout: bool = True,
        stderr: bool = True,
        tail: int | str = 200,
        timestamps: bool = False,
    ) -> str:
        return await asyncio.to_thread(
            self.get_container_logs,
            project_or_container_id,
            stdout=stdout,
            stderr=stderr,
            tail=tail,
            timestamps=timestamps,
        )

    async def alist_managed_containers(self, *, all_states: bool = True) -> list[ContainerInfo]:
        return await asyncio.to_thread(self.list_managed_containers, all_states=all_states)

    async def acleanup_abandoned_containers(
        self,
        active_project_ids: Iterable[str] | None = None,
        *,
        remove_missing_workspaces: bool = True,
        remove_stopped: bool = False,
        max_idle_seconds: int | None = None,
    ) -> list[str]:
        return await asyncio.to_thread(
            self.cleanup_abandoned_containers,
            active_project_ids,
            remove_missing_workspaces=remove_missing_workspaces,
            remove_stopped=remove_stopped,
            max_idle_seconds=max_idle_seconds,
        )

    # ------------------------------------------------------------------
    # Internal resolution and translation helpers
    # ------------------------------------------------------------------

    def _resolve_container(self, project_or_container_id: str) -> Container:
        if not isinstance(project_or_container_id, str) or not project_or_container_id.strip():
            raise InvalidProjectIdError(
                "Project or container identifier must be a non-empty string",
                details={"target": project_or_container_id},
            )

        client = self._get_client()

        with self._lock:
            tracked_cid = self._project_containers.get(project_or_container_id)

        if tracked_cid:
            try:
                return client.containers.get(tracked_cid)
            except NotFound:
                self._evict_project_mapping(tracked_cid)
            except DockerException as exc:
                raise self._translate_docker_exception(
                    exc, operation="get_container", project_id=project_or_container_id
                ) from exc

        # Try deterministic project container name if input is a valid project ID.
        if self._looks_like_project_id(project_or_container_id):
            container = self._find_container_for_project(client, project_or_container_id)
            if container is not None:
                with self._lock:
                    self._project_containers[project_or_container_id] = container.id
                return container

        # Fall back to direct container ID or exact container name lookup.
        try:
            container = client.containers.get(project_or_container_id)
        except NotFound as exc:
            raise ContainerNotFoundError(
                f"No container found for '{project_or_container_id}'",
                details={"target": project_or_container_id},
            ) from exc
        except DockerException as exc:
            raise self._translate_docker_exception(
                exc, operation="get_container", project_id=project_or_container_id
            ) from exc

        labels = _extract_labels(container)
        proj = labels.get(PROJECT_ID_LABEL_KEY)
        if proj:
            with self._lock:
                self._project_containers[proj] = container.id
        return container

    def _find_container_for_project(
        self,
        client: docker.DockerClient,
        project_id: str,
    ) -> Container | None:
        expected_name = self.container_name_for_project(project_id)
        try:
            return client.containers.get(expected_name)
        except NotFound:
            pass
        except DockerException as exc:
            raise self._translate_docker_exception(
                exc, operation="lookup_container", project_id=project_id
            ) from exc

        try:
            matches = client.containers.list(
                all=True,
                filters={
                    "label": [
                        f"{MANAGED_LABEL_KEY}=true",
                        f"{PROJECT_ID_LABEL_KEY}={project_id}",
                    ]
                },
            )
        except DockerException as exc:
            raise self._translate_docker_exception(
                exc, operation="lookup_container", project_id=project_id
            ) from exc

        return matches[0] if matches else None

    def _reload_container(self, container: Container) -> None:
        try:
            container.reload()
        except NotFound as exc:
            self._evict_project_mapping(container.id)
            raise ContainerNotFoundError(
                f"Container '{container.id}' no longer exists",
                details={"container_id": container.id},
            ) from exc
        except DockerException as exc:
            raise self._translate_docker_exception(exc, operation="reload_container") from exc

    def _evict_project_mapping(self, container_id: str) -> None:
        with self._lock:
            stale_keys = [
                pid for pid, cid in self._project_containers.items() if cid == container_id
            ]
            for pid in stale_keys:
                self._project_containers.pop(pid, None)

    def _looks_like_project_id(self, value: str) -> bool:
        try:
            self.filesystem._validate_workspace_id(value)
            return True
        except InvalidWorkspaceError:
            return False

    @staticmethod
    def _assert_safe_host_mount(host_path: Path | str) -> None:
        lower_path = str(host_path).lower()
        for forbidden in _FORBIDDEN_MOUNT_SUBSTRINGS:
            if forbidden in lower_path:
                raise InvalidWorkspacePathError(
                    f"Prohibited host mount path '{host_path}'",
                    details={"workspace_path": str(host_path)},
                )

    def _to_container_info(
        self,
        container: Container,
        *,
        project_id: str | None = None,
        workspace_path: Path | None = None,
        config: ContainerConfig | None = None,
    ) -> ContainerInfo:
        attrs = getattr(container, "attrs", None) or {}
        labels = _extract_labels(container)
        cfg_section = attrs.get("Config", {}) if isinstance(attrs, dict) else {}
        host_cfg = attrs.get("HostConfig", {}) if isinstance(attrs, dict) else {}
        state_cfg = attrs.get("State", {}) if isinstance(attrs, dict) else {}

        resolved_project_id = project_id or labels.get(PROJECT_ID_LABEL_KEY, "")
        resolved_workspace_id = labels.get(WORKSPACE_ID_LABEL_KEY, resolved_project_id)

        raw_status = getattr(container, "status", None) or state_cfg.get("Status")
        status = ContainerStatus.from_raw(raw_status)

        mounts = attrs.get("Mounts", []) if isinstance(attrs, dict) else []
        extracted_ws_path = str(workspace_path) if workspace_path is not None else None
        if extracted_ws_path is None and isinstance(mounts, list):
            for mount in mounts:
                if isinstance(mount, dict) and mount.get("Destination") == DEFAULT_CONTAINER_WORKDIR:
                    extracted_ws_path = mount.get("Source")
                    break

        image_name = cfg_section.get("Image")
        if not image_name:
            image_obj = getattr(container, "image", None)
            tags = getattr(image_obj, "tags", None) or []
            image_name = tags[0] if tags else (config.image if config else self.default_config.image)

        timeout_str = labels.get(TIMEOUT_LABEL_KEY)
        timeout_seconds = (
            int(timeout_str)
            if timeout_str and timeout_str.isdigit()
            else (config.execution_timeout_seconds if config else self.default_config.execution_timeout_seconds)
        )

        resource_limits = {
            "nano_cpus": host_cfg.get("NanoCpus", config.nano_cpus if config else None),
            "memory_bytes": host_cfg.get("Memory"),
            "mem_limit": config.mem_limit if config else self.default_config.mem_limit,
            "pids_limit": host_cfg.get("PidsLimit", config.pids_limit if config else None),
            "execution_timeout_seconds": timeout_seconds,
        }
        security = {
            "user": cfg_section.get("User", config.user if config else self.default_config.user),
            "privileged": host_cfg.get("Privileged", False),
            "cap_drop": host_cfg.get("CapDrop", ["ALL"]),
            "security_opt": host_cfg.get("SecurityOpt", ["no-new-privileges:true"]),
            "network_mode": host_cfg.get("NetworkMode", "none"),
            "read_only_root": host_cfg.get("ReadonlyRootfs", True),
        }

        container_id = getattr(container, "id", "") or ""
        short_id = getattr(container, "short_id", None) or container_id[:12]
        name = getattr(container, "name", None) or (attrs.get("Name") or "").lstrip("/")

        return ContainerInfo(
            container_id=container_id,
            short_id=short_id,
            name=name,
            project_id=resolved_project_id,
            workspace_id=resolved_workspace_id,
            workspace_path=extracted_ws_path,
            image=image_name,
            status=status,
            running=status == ContainerStatus.RUNNING,
            exit_code=state_cfg.get("ExitCode"),
            created_at=attrs.get("Created"),
            started_at=state_cfg.get("StartedAt"),
            finished_at=state_cfg.get("FinishedAt"),
            labels=labels,
            resource_limits=resource_limits,
            security=security,
        )

    @staticmethod
    def _translate_docker_exception(
        exc: DockerException,
        *,
        operation: str,
        project_id: str | None = None,
    ) -> DockerManagerError:
        details: dict[str, Any] = {"operation": operation, "error": str(exc)}
        if project_id is not None:
            details["project_id"] = project_id

        if isinstance(exc, NotFound):
            return ContainerNotFoundError(
                f"Docker container not found during {operation}",
                details=details,
            )

        if isinstance(exc, APIError):
            status_code = getattr(exc, "status_code", None)
            details["status_code"] = status_code
            if status_code is None or status_code >= 500:
                return DockerDaemonUnavailableError(
                    f"Docker daemon error during {operation}: {exc}",
                    details=details,
                )
            return ContainerLifecycleError(
                f"Docker API error during {operation}: {exc}",
                details=details,
            )

        # ConnectionError / TLS / socket errors surface as DockerException
        return DockerDaemonUnavailableError(
            f"Docker daemon unavailable during {operation}: {exc}",
            details=details,
        )


def _extract_labels(container: Container) -> dict[str, str]:
    labels = getattr(container, "labels", None)
    if isinstance(labels, dict):
        return {str(k): str(v) for k, v in labels.items()}
    attrs = getattr(container, "attrs", None) or {}
    if isinstance(attrs, dict):
        cfg = attrs.get("Config", {})
        if isinstance(cfg, dict) and isinstance(cfg.get("Labels"), dict):
            return {str(k): str(v) for k, v in cfg["Labels"].items()}
    return {}


def _parse_docker_timestamp(value: str) -> datetime | None:
    if not value or value.startswith("0001-01-01"):
        return None
    normalized = value.replace("Z", "+00:00")
    if "." in normalized:
        head, tail = normalized.split(".", 1)
        tz_part = ""
        frac = tail
        for sep in ("+", "-"):
            if sep in tail:
                frac, tz = tail.split(sep, 1)
                tz_part = sep + tz
                break
        normalized = f"{head}.{frac[:6]}{tz_part}"
    try:
        parsed = datetime.fromisoformat(normalized)
        return parsed if parsed.tzinfo is not None else parsed.replace(tzinfo=UTC)
    except ValueError:
        return None
