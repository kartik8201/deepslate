"""Unit and optional integration tests for :mod:`backend.tools.docker_manager`."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
import os
from pathlib import Path
import time
from typing import Any
from unittest.mock import MagicMock
from uuid import uuid4

import docker
from docker.errors import APIError, DockerException, ImageNotFound, NotFound
import pytest
from requests import Response

from backend.tools import (
    CONTAINER_NAME_PREFIX,
    DEFAULT_CONTAINER_USER,
    DEFAULT_CONTAINER_WORKDIR,
    DEFAULT_EXECUTION_TIMEOUT_SECONDS,
    DEFAULT_MEM_LIMIT,
    DEFAULT_NANO_CPUS,
    DEFAULT_PIDS_LIMIT,
    DEFAULT_SANDBOX_IMAGE,
    ContainerConfig,
    ContainerLifecycleError,
    ContainerNotFoundError,
    ContainerStatus,
    DockerDaemonUnavailableError,
    DockerManager,
    FilesystemManager,
    InvalidProjectIdError,
    InvalidWorkspacePathError,
)
from backend.tools.docker_manager import (
    MANAGED_LABEL_KEY,
    PROJECT_ID_LABEL_KEY,
    TIMEOUT_LABEL_KEY,
    WORKSPACE_ID_LABEL_KEY,
)


def _make_api_error(status_code: int, message: str = "docker error") -> APIError:
    response = Response()
    response.status_code = status_code
    return APIError(message, response=response)


class FakeContainer:
    """In-memory fake matching the Docker SDK Container surface used by DockerManager."""

    def __init__(
        self,
        *,
        container_id: str,
        name: str,
        create_kwargs: dict[str, Any],
        status: str = "created",
        logs_bytes: bytes = b"sandbox ready\n",
        finished_at: str | None = None,
    ) -> None:
        self.id = container_id
        self.short_id = container_id[:12]
        self.name = name
        self.status = status
        self.create_kwargs = create_kwargs
        self._logs_bytes = logs_bytes
        self.start_calls = 0
        self.stop_calls = 0
        self.remove_calls = 0
        self.reload_calls = 0
        self.labels = dict(create_kwargs.get("labels", {}))

        volumes = create_kwargs.get("volumes", {})
        mounts = [
            {
                "Type": "bind",
                "Source": src,
                "Destination": cfg["bind"],
                "Mode": cfg.get("mode", "rw"),
            }
            for src, cfg in volumes.items()
        ]
        self.attrs: dict[str, Any] = {
            "Id": container_id,
            "Name": f"/{name}",
            "Created": "2026-11-28T12:00:00Z",
            "Config": {
                "Image": create_kwargs["image"],
                "User": create_kwargs["user"],
                "Labels": dict(self.labels),
                "Env": [f"{k}={v}" for k, v in create_kwargs.get("environment", {}).items()],
            },
            "HostConfig": {
                "NanoCpus": create_kwargs["nano_cpus"],
                "Memory": 2 * 1024 * 1024 * 1024,
                "PidsLimit": create_kwargs["pids_limit"],
                "Privileged": create_kwargs["privileged"],
                "CapDrop": list(create_kwargs["cap_drop"]),
                "SecurityOpt": list(create_kwargs["security_opt"]),
                "NetworkMode": create_kwargs["network_mode"],
                "ReadonlyRootfs": create_kwargs["read_only"],
            },
            "State": {
                "Status": status,
                "ExitCode": 0,
                "StartedAt": "2026-11-28T12:00:01Z" if status == "running" else "0001-01-01T00:00:00Z",
                "FinishedAt": finished_at or "0001-01-01T00:00:00Z",
            },
            "Mounts": mounts,
        }

    def reload(self) -> None:
        self.reload_calls += 1
        self.attrs["State"]["Status"] = self.status

    def start(self) -> None:
        self.start_calls += 1
        self.status = "running"
        self.attrs["State"]["Status"] = "running"
        self.attrs["State"]["StartedAt"] = datetime.now(UTC).isoformat().replace("+00:00", "Z")

    def stop(self, timeout: int = 10) -> None:  # noqa: ARG002
        self.stop_calls += 1
        self.status = "exited"
        self.attrs["State"]["Status"] = "exited"
        self.attrs["State"]["FinishedAt"] = datetime.now(UTC).isoformat().replace("+00:00", "Z")

    def remove(self, force: bool = False) -> None:
        if self.status == "running" and not force:
            raise _make_api_error(409, "cannot remove running container without force")
        self.remove_calls += 1

    def logs(
        self,
        stdout: bool = True,  # noqa: ARG002
        stderr: bool = True,  # noqa: ARG002
        tail: int | str = 200,  # noqa: ARG002
        timestamps: bool = False,  # noqa: ARG002
    ) -> bytes:
        return self._logs_bytes


class FakeContainersCollection:
    """In-memory Docker containers collection simulating create/get/list."""

    def __init__(self) -> None:
        self.by_id: dict[str, FakeContainer] = {}
        self.create_calls: list[dict[str, Any]] = []
        self._counter = 0

    def create(self, **kwargs: Any) -> FakeContainer:
        self.create_calls.append(kwargs)
        name = kwargs["name"]
        for existing in self.by_id.values():
            if existing.name == name:
                raise _make_api_error(409, f"Conflict: container name '{name}' already in use")
        self._counter += 1
        cid = f"{self._counter:064x}"
        container = FakeContainer(container_id=cid, name=name, create_kwargs=kwargs)
        self.by_id[cid] = container
        return container

    def get(self, key: str) -> FakeContainer:
        if key in self.by_id:
            return self.by_id[key]
        for container in self.by_id.values():
            if container.name == key or container.short_id == key:
                return container
        raise NotFound(f"No such container: {key}")

    def list(self, all: bool = False, filters: dict[str, Any] | None = None) -> list[FakeContainer]:  # noqa: A002
        results = list(self.by_id.values())
        if not all:
            results = [c for c in results if c.status == "running"]

        if filters and "label" in filters:
            raw_labels = filters["label"]
            label_filters = [raw_labels] if isinstance(raw_labels, str) else list(raw_labels)
            for item in label_filters:
                if "=" in item:
                    k, v = item.split("=", 1)
                    results = [c for c in results if c.labels.get(k) == v]
                else:
                    results = [c for c in results if item in c.labels]
        return results

    def delete_underlying(self, container_id: str) -> None:
        self.by_id.pop(container_id, None)


class FakeDockerClient:
    """Mocked Docker SDK client backed by :class:`FakeContainersCollection`."""

    def __init__(self, *, ping_ok: bool = True) -> None:
        self.containers = FakeContainersCollection()
        self._ping_ok = ping_ok

    def ping(self) -> bool:
        if not self._ping_ok:
            raise DockerException("Cannot connect to the Docker daemon")
        return True


@pytest.fixture
def fs_manager(tmp_path: Path) -> FilesystemManager:
    fs = FilesystemManager(workspaces_dir=tmp_path / "workspaces")
    fs.create_workspace("proj-alpha")
    fs.create_workspace("proj-beta")
    return fs


@pytest.fixture
def fake_client() -> FakeDockerClient:
    return FakeDockerClient()


@pytest.fixture
def docker_manager(fs_manager: FilesystemManager, fake_client: FakeDockerClient) -> DockerManager:
    return DockerManager(filesystem_manager=fs_manager, client=fake_client)


# ---------------------------------------------------------------------------
# Container lifecycle: create, start, inspect, status, logs, stop, remove
# ---------------------------------------------------------------------------


class TestContainerLifecycle:
    def test_create_container_returns_hardened_info_and_tracks_project(
        self,
        docker_manager: DockerManager,
        fs_manager: FilesystemManager,
        fake_client: FakeDockerClient,
    ) -> None:
        info = docker_manager.create_container("proj-alpha")

        assert info.name == f"{CONTAINER_NAME_PREFIX}proj-alpha"
        assert info.project_id == "proj-alpha"
        assert info.workspace_id == "proj-alpha"
        assert info.workspace_path == str(fs_manager.get_workspace_path("proj-alpha"))
        assert info.image == DEFAULT_SANDBOX_IMAGE
        assert info.status == ContainerStatus.CREATED
        assert info.running is False
        assert docker_manager.get_container_id("proj-alpha") == info.container_id
        assert len(fake_client.containers.create_calls) == 1

    def test_start_inspect_logs_stop_and_remove_lifecycle(
        self,
        docker_manager: DockerManager,
        fake_client: FakeDockerClient,
    ) -> None:
        created = docker_manager.create_container("proj-alpha")
        assert created.status == ContainerStatus.CREATED

        started = docker_manager.start_container("proj-alpha")
        assert started.status == ContainerStatus.RUNNING
        assert started.running is True
        assert docker_manager.get_container_status("proj-alpha") == ContainerStatus.RUNNING

        inspected = docker_manager.inspect_container(started.container_id)
        assert inspected.container_id == started.container_id
        assert inspected.labels[MANAGED_LABEL_KEY] == "true"
        assert inspected.labels[PROJECT_ID_LABEL_KEY] == "proj-alpha"
        assert inspected.labels[WORKSPACE_ID_LABEL_KEY] == "proj-alpha"

        logs = docker_manager.get_container_logs("proj-alpha", tail=50)
        assert logs == "sandbox ready\n"

        stopped = docker_manager.stop_container("proj-alpha")
        assert stopped.status == ContainerStatus.EXITED
        assert stopped.running is False

        # Stopping an already-stopped container is idempotent.
        stopped_again = docker_manager.stop_container("proj-alpha")
        assert stopped_again.status == ContainerStatus.EXITED

        # Remove container and verify tracking is cleared.
        removed = docker_manager.remove_container("proj-alpha")
        assert removed is True
        fake_client.containers.delete_underlying(created.container_id)
        assert docker_manager.get_container_id("proj-alpha") is None

    def test_ensure_project_container_creates_and_starts_in_one_call(
        self,
        docker_manager: DockerManager,
    ) -> None:
        info = docker_manager.ensure_project_container("proj-alpha")
        assert info.status == ContainerStatus.RUNNING
        assert info.running is True

        # Calling again starts/returns without creating a second container.
        second = docker_manager.ensure_project_container("proj-alpha")
        assert second.container_id == info.container_id
        assert second.status == ContainerStatus.RUNNING

    def test_duplicate_creation_requests_do_not_create_duplicate_containers(
        self,
        docker_manager: DockerManager,
        fake_client: FakeDockerClient,
    ) -> None:
        first = docker_manager.create_container("proj-alpha")
        second = docker_manager.create_container("proj-alpha")

        assert first.container_id == second.container_id
        assert len(fake_client.containers.create_calls) == 1

        # Even with a fresh DockerManager instance (empty in-memory map),
        # lookup by deterministic name/labels prevents duplicate creation.
        fresh_manager = DockerManager(
            filesystem_manager=docker_manager.filesystem,
            client=fake_client,
        )
        third = fresh_manager.create_container("proj-alpha")
        assert third.container_id == first.container_id
        assert len(fake_client.containers.create_calls) == 1

    def test_409_conflict_race_recovers_existing_container(
        self,
        fs_manager: FilesystemManager,
    ) -> None:
        client = FakeDockerClient()
        existing_kwargs = DockerManager(filesystem_manager=fs_manager, client=client).build_container_kwargs(
            "proj-alpha", fs_manager.get_workspace_path("proj-alpha")
        )
        existing_container = client.containers.create(**existing_kwargs)

        manager = DockerManager(filesystem_manager=fs_manager, client=client)
        # Force _find_container_for_project to miss once before create() hits 409,
        # then succeed on the conflict-recovery lookup.
        original_find = manager._find_container_for_project
        calls = {"count": 0}

        def race_find(c: Any, pid: str) -> Any:
            calls["count"] += 1
            if calls["count"] == 1:
                return None
            return original_find(c, pid)

        manager._find_container_for_project = race_find  # type: ignore[method-assign]
        recovered = manager.create_container("proj-alpha")
        assert recovered.container_id == existing_container.id

    def test_remove_running_container_requires_force(
        self,
        docker_manager: DockerManager,
    ) -> None:
        docker_manager.ensure_project_container("proj-alpha")
        with pytest.raises(ContainerLifecycleError):
            docker_manager.remove_container("proj-alpha", force=False)

        assert docker_manager.remove_container("proj-alpha", force=True) is True


# ---------------------------------------------------------------------------
# Security & resource limits verification
# ---------------------------------------------------------------------------


class TestSecurityAndResourceConfiguration:
    def test_container_kwargs_enforce_hardened_security_and_limits(
        self,
        docker_manager: DockerManager,
        fs_manager: FilesystemManager,
        fake_client: FakeDockerClient,
    ) -> None:
        # Put a fake secret into host environment to verify it never leaks.
        os.environ["GEMINI_API_KEY"] = "super-secret-host-key"
        try:
            docker_manager.create_container("proj-alpha")
        finally:
            os.environ.pop("GEMINI_API_KEY", None)

        kwargs = fake_client.containers.create_calls[0]
        ws_path = str(fs_manager.get_workspace_path("proj-alpha"))

        # Isolation & privilege hardening
        assert kwargs["user"] == DEFAULT_CONTAINER_USER
        assert kwargs["privileged"] is False
        assert kwargs["cap_drop"] == ["ALL"]
        assert kwargs["security_opt"] == ["no-new-privileges:true"]
        assert kwargs["network_mode"] == "none"
        assert kwargs["read_only"] is True
        assert kwargs["stdin_open"] is False
        assert kwargs["tty"] is False
        assert kwargs["tmpfs"] == {"/tmp": "rw,noexec,nosuid,nodev,size=256m"}

        # Dedicated workspace-only mount and no Docker socket
        assert kwargs["working_dir"] == DEFAULT_CONTAINER_WORKDIR
        assert kwargs["volumes"] == {
            ws_path: {"bind": DEFAULT_CONTAINER_WORKDIR, "mode": "rw"}
        }
        assert all("docker.sock" not in src.lower() for src in kwargs["volumes"])

        # Resource limits
        assert kwargs["nano_cpus"] == DEFAULT_NANO_CPUS
        assert kwargs["mem_limit"] == DEFAULT_MEM_LIMIT
        assert kwargs["memswap_limit"] == DEFAULT_MEM_LIMIT
        assert kwargs["pids_limit"] == DEFAULT_PIDS_LIMIT
        assert kwargs["labels"][TIMEOUT_LABEL_KEY] == str(DEFAULT_EXECUTION_TIMEOUT_SECONDS)

        # No host secret leakage
        env = kwargs["environment"]
        assert "GEMINI_API_KEY" not in env
        assert env["PIP_NO_INDEX"] == "1"
        assert env["NPM_CONFIG_OFFLINE"] == "true"

    def test_custom_resource_and_timeout_limits_apply(
        self,
        docker_manager: DockerManager,
        fake_client: FakeDockerClient,
    ) -> None:
        custom = ContainerConfig(
            nano_cpus=1_000_000_000,
            mem_limit="1g",
            pids_limit=64,
            execution_timeout_seconds=180,
        )
        info = docker_manager.create_container("proj-alpha", config=custom)
        kwargs = fake_client.containers.create_calls[0]

        assert kwargs["nano_cpus"] == 1_000_000_000
        assert kwargs["mem_limit"] == "1g"
        assert kwargs["memswap_limit"] == "1g"
        assert kwargs["pids_limit"] == 64
        assert info.resource_limits["execution_timeout_seconds"] == 180

    @pytest.mark.parametrize("bad_user", ["", "root", "0", "0:0", "0:1000"])
    def test_config_rejects_root_user(self, bad_user: str) -> None:
        with pytest.raises(ValueError, match="non-root"):
            ContainerConfig(user=bad_user)

    def test_config_rejects_network_enabled_and_secret_env_vars(self) -> None:
        with pytest.raises(ValueError, match="network_mode"):
            ContainerConfig(network_mode="bridge")

        for secret_key in ("GEMINI_API_KEY", "JWT_SECRET_KEY", "GITHUB_TOKEN", "DB_PASSWORD"):
            with pytest.raises(ValueError, match="prohibited"):
                ContainerConfig(environment={secret_key: "leaked"})

        with pytest.raises(ValueError):
            ContainerConfig(execution_timeout_seconds=301)

        with pytest.raises(ValueError):
            ContainerConfig(pids_limit=4)

        with pytest.raises(ValueError, match="working_dir"):
            ContainerConfig(working_dir="/etc")


# ---------------------------------------------------------------------------
# Error handling: missing containers, invalid project IDs, daemon, workspaces
# ---------------------------------------------------------------------------


class TestErrorHandling:
    def test_missing_container_errors_and_ignore_missing(
        self,
        docker_manager: DockerManager,
    ) -> None:
        with pytest.raises(ContainerNotFoundError):
            docker_manager.start_container("proj-alpha")
        with pytest.raises(ContainerNotFoundError):
            docker_manager.stop_container("proj-alpha")
        with pytest.raises(ContainerNotFoundError):
            docker_manager.get_container_status("proj-alpha")
        with pytest.raises(ContainerNotFoundError):
            docker_manager.inspect_container("proj-alpha")
        with pytest.raises(ContainerNotFoundError):
            docker_manager.get_container_logs("proj-alpha")
        with pytest.raises(ContainerNotFoundError):
            docker_manager.remove_container("proj-alpha")

        assert docker_manager.remove_container("proj-alpha", ignore_missing=True) is False
        assert docker_manager.get_container_id("proj-alpha") is None

    @pytest.mark.parametrize(
        "bad_project_id",
        [
            "",
            ".",
            "..",
            "../other",
            "a/b",
            "a\\b",
            "proj\x00evil",
            "proj with space",
            "-leading-dash",
            "CON",
            "nul.txt",
        ],
    )
    def test_invalid_project_ids_are_rejected(
        self,
        docker_manager: DockerManager,
        bad_project_id: str,
    ) -> None:
        with pytest.raises(InvalidProjectIdError):
            docker_manager.create_container(bad_project_id)
        with pytest.raises(InvalidProjectIdError):
            docker_manager.get_container_id(bad_project_id)
        with pytest.raises(InvalidProjectIdError):
            docker_manager.get_container(bad_project_id)

    def test_invalid_or_missing_workspace_paths_are_rejected(
        self,
        tmp_path: Path,
        fake_client: FakeDockerClient,
    ) -> None:
        fs = FilesystemManager(workspaces_dir=tmp_path / "workspaces")
        manager = DockerManager(filesystem_manager=fs, client=fake_client)

        # Workspace does not exist yet
        with pytest.raises(InvalidWorkspacePathError, match="does not exist"):
            manager.create_container("missing-project")

        # Workspace entry is a regular file instead of directory
        fs.workspaces_dir.mkdir(parents=True, exist_ok=True)
        (fs.workspaces_dir / "file-proj").write_text("not a dir", encoding="utf-8")
        with pytest.raises(InvalidWorkspacePathError):
            manager.create_container("file-proj")

        # Symlink workspace must be rejected
        outside = tmp_path / "outside"
        outside.mkdir()
        link_ws = fs.workspaces_dir / "symlink-proj"
        try:
            link_ws.symlink_to(outside, target_is_directory=True)
        except OSError:
            pass
        else:
            with pytest.raises(InvalidWorkspacePathError):
                manager.create_container("symlink-proj")

        # Docker socket mount guard
        with pytest.raises(InvalidWorkspacePathError, match="Prohibited"):
            manager.build_container_kwargs("proj-alpha", Path("/var/run/docker.sock"))

    def test_docker_daemon_unavailable_and_sdk_errors(
        self,
        fs_manager: FilesystemManager,
    ) -> None:
        down_manager = DockerManager(
            filesystem_manager=fs_manager,
            client_factory=MagicMock(side_effect=DockerException("daemon offline")),
        )
        assert down_manager.ping() is False
        with pytest.raises(DockerDaemonUnavailableError):
            down_manager.ensure_daemon_available()
        with pytest.raises(DockerDaemonUnavailableError):
            down_manager.create_container("proj-alpha")

        broken_client = FakeDockerClient(ping_ok=False)
        ping_fail_manager = DockerManager(filesystem_manager=fs_manager, client=broken_client)
        assert ping_fail_manager.ping() is False
        with pytest.raises(DockerDaemonUnavailableError):
            ping_fail_manager.ensure_daemon_available()

        # ImageNotFound translates to ContainerLifecycleError with IMAGE_NOT_FOUND
        missing_img_client = FakeDockerClient()
        missing_img_client.containers.create = MagicMock(  # type: ignore[method-assign]
            side_effect=ImageNotFound("No such image")
        )
        img_manager = DockerManager(filesystem_manager=fs_manager, client=missing_img_client)
        with pytest.raises(ContainerLifecycleError) as exc_info:
            img_manager.create_container("proj-alpha")
        assert exc_info.value.code == "IMAGE_NOT_FOUND"

        # 500 APIError translates to DockerDaemonUnavailableError
        err500_client = FakeDockerClient()
        err500_client.containers.create = MagicMock(  # type: ignore[method-assign]
            side_effect=_make_api_error(500, "internal daemon failure")
        )
        err500_manager = DockerManager(filesystem_manager=fs_manager, client=err500_client)
        with pytest.raises(DockerDaemonUnavailableError):
            err500_manager.create_container("proj-alpha")


# ---------------------------------------------------------------------------
# Abandoned container cleanup & async wrappers
# ---------------------------------------------------------------------------


class TestCleanupAndAsyncWrappers:
    def test_cleanup_abandoned_containers_removes_orphans_and_preserves_active(
        self,
        docker_manager: DockerManager,
        fs_manager: FilesystemManager,
        fake_client: FakeDockerClient,
    ) -> None:
        alpha = docker_manager.ensure_project_container("proj-alpha")
        beta = docker_manager.ensure_project_container("proj-beta")

        fs_manager.create_workspace("proj-deleted-later")
        gamma = docker_manager.create_container("proj-deleted-later")

        # Simulate idle exited container whose finished_at is older than threshold
        stale_finished = (datetime.now(UTC) - timedelta(minutes=30)).isoformat().replace(
            "+00:00", "Z"
        )
        fake_client.containers.by_id[gamma.container_id].status = "exited"
        fake_client.containers.by_id[gamma.container_id].attrs["State"]["FinishedAt"] = stale_finished

        removed = docker_manager.cleanup_abandoned_containers(
            active_project_ids={"proj-alpha"},
            max_idle_seconds=60,
        )

        assert set(removed) == {beta.container_id, gamma.container_id}
        assert alpha.container_id not in removed
        assert docker_manager.get_container_id("proj-alpha") == alpha.container_id

    async def test_async_wrappers_support_full_lifecycle(
        self,
        docker_manager: DockerManager,
    ) -> None:
        assert await docker_manager.aping() is True
        await docker_manager.aensure_daemon_available()

        info = await docker_manager.aensure_project_container("proj-alpha")
        assert info.status == ContainerStatus.RUNNING

        status = await docker_manager.aget_container_status("proj-alpha")
        assert status == ContainerStatus.RUNNING

        inspected = await docker_manager.ainspect_container("proj-alpha")
        assert inspected.project_id == "proj-alpha"

        logs = await docker_manager.aget_container_logs("proj-alpha")
        assert "sandbox ready" in logs

        managed = await docker_manager.alist_managed_containers()
        assert len(managed) == 1

        stopped = await docker_manager.astop_container("proj-alpha")
        assert stopped.status == ContainerStatus.EXITED

        assert await docker_manager.aremove_container("proj-alpha") is True


# ---------------------------------------------------------------------------
# Optional live Docker integration test (skipped when Docker daemon unavailable)
# ---------------------------------------------------------------------------


def _live_docker_image_available() -> tuple[bool, str]:
    image = os.environ.get("DEEPSLATE_TEST_DOCKER_IMAGE", "alpine:3.20")
    try:
        client = docker.from_env()
        if not client.ping():
            return False, image
        client.images.get(image)
        return True, image
    except Exception:
        return False, image


_HAS_LIVE_DOCKER, _LIVE_TEST_IMAGE = _live_docker_image_available()


@pytest.mark.integration
@pytest.mark.skipif(
    not _HAS_LIVE_DOCKER,
    reason="Live Docker daemon or DEEPSLATE_TEST_DOCKER_IMAGE not available",
)
def test_live_docker_container_lifecycle_and_isolation(
    docker_bind_workspaces_dir: Path,
) -> None:
    project_id = f"live-integ-{uuid4().hex[:8]}"
    fs = FilesystemManager(workspaces_dir=docker_bind_workspaces_dir)
    ws_path = fs.create_workspace(project_id)
    assert ws_path.is_dir()
    fs.create_file(project_id, "hello.txt", "deepslate\n")

    cfg = ContainerConfig(
        image=_LIVE_TEST_IMAGE,
        command=["sh", "-c", "id -u && cat /workspace/hello.txt && sleep 30"],
    )
    manager = DockerManager(filesystem_manager=fs, default_config=cfg)

    try:
        info = manager.ensure_project_container(project_id)
        assert info.status == ContainerStatus.RUNNING
        assert info.workspace_path == str(ws_path)
        assert info.security["privileged"] is False
        assert info.security["network_mode"] == "none"
        assert info.security["read_only_root"] is True

        # Verify the container genuinely mounted /workspace and ran as UID 1000
        logs = ""
        for _ in range(20):
            logs = manager.get_container_logs(project_id)
            if "deepslate" in logs and "1000" in logs:
                break
            time.sleep(0.1)
        assert "1000" in logs
        assert "deepslate" in logs

        stopped = manager.stop_container(project_id, timeout=2)
        assert stopped.status == ContainerStatus.EXITED
    finally:
        manager.remove_container(project_id, force=True, ignore_missing=True)
