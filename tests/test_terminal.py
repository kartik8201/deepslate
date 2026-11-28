"""Comprehensive pytest suite for :mod:`backend.tools.terminal`."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime
import os
from pathlib import Path
import subprocess
import time
from typing import Any
from unittest.mock import MagicMock, patch

from docker.errors import APIError, DockerException
import pytest
from requests import Response

from backend.tools import (
    DEFAULT_CONTAINER_USER,
    DEFAULT_CONTAINER_WORKDIR,
    CommandValidationError,
    ContainerNotFoundError,
    ContainerStatus,
    DockerDaemonUnavailableError,
    DockerManager,
    ExecutionRequest,
    ExecutionResult,
    FilesystemManager,
    InvalidProjectIdError,
    InvalidWorkingDirectoryError,
    TerminalExecutionError,
    TerminalManager,
)
from tests.test_docker_manager import FakeContainer, FakeDockerClient


class ExecFakeContainer(FakeContainer):
    """Fake Docker container supporting configurable ``exec_run`` responses."""

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self.exec_calls: list[dict[str, Any]] = []
        self.exec_handler: Any = None

    def exec_run(self, **kwargs: Any) -> tuple[int, tuple[bytes, bytes]]:
        self.exec_calls.append(kwargs)
        if self.exec_handler is not None:
            return self.exec_handler(kwargs)
        return 0, (b"ok\n", b"")


class ExecFakeContainersCollection:
    """Wrapper around FakeDockerClient's collection that instantiates ExecFakeContainer."""

    def __init__(self, base_client: FakeDockerClient) -> None:
        self._inner = base_client.containers

    def __getattr__(self, name: str) -> Any:
        return getattr(self._inner, name)

    def create(self, **kwargs: Any) -> ExecFakeContainer:
        self._inner.create_calls.append(kwargs)
        name = kwargs["name"]
        for existing in self._inner.by_id.values():
            if existing.name == name:
                resp = Response()
                resp.status_code = 409
                raise APIError(f"Conflict: {name}", response=resp)
        self._inner._counter += 1
        cid = f"{self._inner._counter:064x}"
        container = ExecFakeContainer(container_id=cid, name=name, create_kwargs=kwargs)
        self._inner.by_id[cid] = container
        return container


@pytest.fixture
def fs_manager(tmp_path: Path) -> FilesystemManager:
    fs = FilesystemManager(workspaces_dir=tmp_path / "workspaces")
    fs.create_workspace("proj-alpha")
    fs.create_workspace("proj-beta")
    return fs


@pytest.fixture
def fake_client() -> FakeDockerClient:
    client = FakeDockerClient()
    client.containers = ExecFakeContainersCollection(client)  # type: ignore[assignment]
    return client


@pytest.fixture
def docker_manager(fs_manager: FilesystemManager, fake_client: FakeDockerClient) -> DockerManager:
    return DockerManager(filesystem_manager=fs_manager, client=fake_client)


@pytest.fixture
def terminal_manager(
    docker_manager: DockerManager, fs_manager: FilesystemManager
) -> TerminalManager:
    return TerminalManager(docker_manager=docker_manager, filesystem_manager=fs_manager)


# ---------------------------------------------------------------------------
# Allowed & rejected commands
# ---------------------------------------------------------------------------


class TestCommandValidation:
    @pytest.mark.parametrize(
        ("command", "args", "expected_argv"),
        [
            ("python", ["--version"], ["python", "--version"]),
            ("python3", ["src/main.py"], ["python3", "src/main.py"]),
            ("python", ["-m", "pytest", "-q"], ["python", "-m", "pytest", "-q"]),
            ("pytest", ["-q", "tests/test_app.py"], ["pytest", "-q", "tests/test_app.py"]),
            ("node", ["src/index.js"], ["node", "src/index.js"]),
            ("npm", ["test"], ["npm", "test"]),
            ("npm", ["run", "build"], ["npm", "run", "build"]),
            ("npm", ["install", "--offline"], ["npm", "install", "--offline"]),
            ("npx", ["--no-install", "vite", "build"], ["npx", "--no-install", "vite", "build"]),
            ("pip", ["list"], ["pip", "list"]),
            ("pip", ["install", "--no-index", "pytest"], ["pip", "install", "--no-index", "pytest"]),
            (
                "python",
                ["-m", "pip", "install", "--no-index", "pydantic"],
                ["python", "-m", "pip", "install", "--no-index", "pydantic"],
            ),
        ],
    )
    def test_allowed_commands_pass_validation(
        self,
        terminal_manager: TerminalManager,
        command: str,
        args: list[str],
        expected_argv: list[str],
    ) -> None:
        assert terminal_manager.validate_command(command, args) == expected_argv

    @pytest.mark.parametrize(
        ("command", "args"),
        [
            ("sh", ["-c", "ls"]),
            ("bash", ["-c", "id"]),
            ("zsh", ["-c", "whoami"]),
            ("cmd", ["/c", "dir"]),
            ("powershell", ["-Command", "Get-ChildItem"]),
            ("curl", ["https://example.com"]),
            ("wget", ["http://evil.local"]),
            ("docker", ["ps"]),
            ("sudo", ["ls"]),
            ("rm", ["-rf", "/"]),
            ("pytest -q", []),
            ("/bin/sh", []),
            ("/usr/bin/python", ["--version"]),
            ("./evil.sh", []),
            ("python", ["-c", "print(1)"]),
            ("python3", ["-i"]),
            ("python", ["-m", "http.server"]),
            ("python", ["-m", "pty"]),
            ("python", ["-m", "pip", "install", "requests"]),
            ("node", ["-e", "process.exit(1)"]),
            ("node", ["--eval=console.log(1)"]),
            ("pip", ["install", "requests"]),
            ("pip", ["install", "--no-index", "--index-url=https://pypi.org/simple", "x"]),
            ("npm", ["install", "react"]),
            ("npm", ["install", "--registry=https://registry.npmjs.org", "--offline"]),
            ("npx", ["vite", "build"]),
            ("npx", ["-y", "create-react-app"]),
            ("pytest", ["tests/test_a.py && whoami"]),
            ("pytest", ["tests/test_a.py; id"]),
            ("pytest", ["tests/test_a.py | cat"]),
            ("pytest", ["`whoami`"]),
            ("pytest", ["$(id)"]),
            ("pytest", ["${HOME}"]),
            ("python", ["src/app.py > /tmp/out"]),
            ("python", ["src/app.py\nwhoami"]),
            ("python", ["src/app.py\x00"]),
            ("python", ["../secret.py"]),
            ("python", ["/etc/passwd"]),
            ("python", ["--rootdir=/etc"]),
            ("python", [".deepslate/config.json"]),
            ("node", ["C:\\Windows\\System32\\calc.exe"]),
            ("pytest", ["https://evil.example/payload.py"]),
        ],
    )
    def test_rejected_commands_and_injection_attempts(
        self,
        terminal_manager: TerminalManager,
        command: str,
        args: list[str],
    ) -> None:
        with pytest.raises(CommandValidationError):
            terminal_manager.validate_command(command, args)


# ---------------------------------------------------------------------------
# Project ID, missing container, and daemon error handling
# ---------------------------------------------------------------------------


class TestContainerAndProjectErrors:
    @pytest.mark.parametrize(
        "bad_project_id",
        ["", ".", "..", "../other", "a/b", "a\\b", "proj\x00evil", "CON", "bad space"],
    )
    def test_invalid_project_ids_are_rejected(
        self,
        terminal_manager: TerminalManager,
        bad_project_id: str,
    ) -> None:
        req = ExecutionRequest(project_id=bad_project_id, command="pytest")
        with pytest.raises(InvalidProjectIdError):
            terminal_manager.execute(req)

    def test_missing_container_raises_container_not_found(
        self,
        terminal_manager: TerminalManager,
    ) -> None:
        req = ExecutionRequest(project_id="proj-alpha", command="pytest", args=["-q"])
        with pytest.raises(ContainerNotFoundError):
            terminal_manager.execute(req)

    def test_stopped_container_behavior_respects_auto_start(
        self,
        docker_manager: DockerManager,
        fs_manager: FilesystemManager,
    ) -> None:
        docker_manager.create_container("proj-alpha")

        strict_terminal = TerminalManager(
            docker_manager=docker_manager,
            filesystem_manager=fs_manager,
            auto_start=False,
        )
        with pytest.raises(TerminalExecutionError, match="not running"):
            strict_terminal.execute(ExecutionRequest(project_id="proj-alpha", command="pytest"))

        auto_terminal = TerminalManager(
            docker_manager=docker_manager,
            filesystem_manager=fs_manager,
            auto_start=True,
        )
        res = auto_terminal.execute(ExecutionRequest(project_id="proj-alpha", command="pytest"))
        assert res.status == "SUCCESS"
        assert docker_manager.get_container_status("proj-alpha") == ContainerStatus.RUNNING

    def test_docker_daemon_error_during_exec_is_translated(
        self,
        docker_manager: DockerManager,
        terminal_manager: TerminalManager,
        fake_client: FakeDockerClient,
    ) -> None:
        info = docker_manager.ensure_project_container("proj-alpha")
        container = fake_client.containers.by_id[info.container_id]
        assert isinstance(container, ExecFakeContainer)
        container.exec_handler = lambda _kw: (_ for _ in ()).throw(
            DockerException("daemon connection reset")
        )

        with pytest.raises(DockerDaemonUnavailableError):
            terminal_manager.execute(ExecutionRequest(project_id="proj-alpha", command="pytest"))


# ---------------------------------------------------------------------------
# Execution output, exit codes, timeouts, and async execution
# ---------------------------------------------------------------------------


class TestExecutionLifecycleAndTimeouts:
    def test_successful_execution_captures_stdout_stderr_and_metadata(
        self,
        docker_manager: DockerManager,
        terminal_manager: TerminalManager,
        fake_client: FakeDockerClient,
    ) -> None:
        info = docker_manager.ensure_project_container("proj-alpha")
        container = fake_client.containers.by_id[info.container_id]
        assert isinstance(container, ExecFakeContainer)
        container.exec_handler = lambda _kw: (
            0,
            (b"4 passed in 0.12s\n", b"DeprecationWarning: sample\n"),
        )

        req = ExecutionRequest(
            workspace_id="proj-alpha",
            command="pytest",
            args=["-q"],
            working_dir="tests",
            timeout_seconds=30,
        )
        result = terminal_manager.execute(req)

        assert isinstance(result, ExecutionResult)
        assert result.execution_id == req.execution_id
        assert result.project_id == "proj-alpha"
        assert result.workspace_id == "proj-alpha"
        assert result.container_id == info.container_id
        assert result.command == "pytest -q"
        assert result.args == ["-q"]
        assert result.working_dir == "/workspace/tests"
        assert result.exit_code == 0
        assert result.stdout == "4 passed in 0.12s\n"
        assert result.stderr == "DeprecationWarning: sample\n"
        assert result.timed_out is False
        assert result.status == "SUCCESS"
        assert result.completed_at >= result.started_at
        assert result.duration_ms >= 0

    def test_nonzero_exit_code_returns_failed_status(
        self,
        docker_manager: DockerManager,
        terminal_manager: TerminalManager,
        fake_client: FakeDockerClient,
    ) -> None:
        info = docker_manager.ensure_project_container("proj-alpha")
        container = fake_client.containers.by_id[info.container_id]
        assert isinstance(container, ExecFakeContainer)
        container.exec_handler = lambda _kw: (1, (b"1 failed\n", b"AssertionError\n"))

        result = terminal_manager.execute(
            ExecutionRequest(project_id="proj-alpha", command="pytest", args=["-q"])
        )

        assert result.exit_code == 1
        assert result.status == "FAILED"
        assert result.timed_out is False
        assert "1 failed" in result.stdout
        assert "AssertionError" in result.stderr

    def test_output_truncation_prevents_unbounded_memory_growth(
        self,
        docker_manager: DockerManager,
        fs_manager: FilesystemManager,
        fake_client: FakeDockerClient,
    ) -> None:
        info = docker_manager.ensure_project_container("proj-alpha")
        container = fake_client.containers.by_id[info.container_id]
        assert isinstance(container, ExecFakeContainer)
        container.exec_handler = lambda _kw: (0, (b"A" * 200, b""))

        tm = TerminalManager(
            docker_manager=docker_manager,
            filesystem_manager=fs_manager,
            max_output_bytes=50,
        )
        result = tm.execute(ExecutionRequest(project_id="proj-alpha", command="python", args=["src/a.py"]))
        assert "output truncated at 50 bytes" in result.stdout
        assert result.stdout.startswith("A" * 50)

    def test_sync_execution_timeout_returns_timeout_and_stops_container(
        self,
        docker_manager: DockerManager,
        terminal_manager: TerminalManager,
        fake_client: FakeDockerClient,
    ) -> None:
        info = docker_manager.ensure_project_container("proj-alpha")
        container = fake_client.containers.by_id[info.container_id]
        assert isinstance(container, ExecFakeContainer)

        def slow_exec(_kw: Any) -> tuple[int, tuple[bytes, bytes]]:
            time.sleep(1.5)
            return 0, (b"late\n", b"")

        container.exec_handler = slow_exec

        result = terminal_manager.execute(
            ExecutionRequest(project_id="proj-alpha", command="python", args=["src/loop.py"], timeout_seconds=1)
        )

        assert result.status == "TIMEOUT"
        assert result.timed_out is True
        assert result.exit_code == 124
        assert "timed out" in result.stderr.lower()
        assert container.stop_calls >= 1

    async def test_async_execution_does_not_block_event_loop_and_streams_callbacks(
        self,
        docker_manager: DockerManager,
        terminal_manager: TerminalManager,
        fake_client: FakeDockerClient,
    ) -> None:
        info = docker_manager.ensure_project_container("proj-alpha")
        container = fake_client.containers.by_id[info.container_id]
        assert isinstance(container, ExecFakeContainer)

        def delayed_exec(_kw: Any) -> tuple[int, tuple[bytes, bytes]]:
            time.sleep(0.2)
            return 0, (b"async stdout\n", b"async stderr\n")

        container.exec_handler = delayed_exec

        ticks = 0

        async def ticker() -> None:
            nonlocal ticks
            for _ in range(5):
                await asyncio.sleep(0.02)
                ticks += 1

        captured: list[tuple[str, str]] = []

        async def on_output(stream: str, chunk: str) -> None:
            captured.append((stream, chunk))

        req = ExecutionRequest(project_id="proj-alpha", command="pytest", args=["-q"])
        result, _ = await asyncio.gather(
            terminal_manager.aexecute(req, on_output=on_output),
            ticker(),
        )

        assert ticks == 5
        assert result.status == "SUCCESS"
        assert result.stdout == "async stdout\n"
        assert result.stderr == "async stderr\n"
        assert ("stdout", "async stdout\n") in captured
        assert ("stderr", "async stderr\n") in captured

    async def test_async_execution_timeout(
        self,
        docker_manager: DockerManager,
        terminal_manager: TerminalManager,
        fake_client: FakeDockerClient,
    ) -> None:
        info = docker_manager.ensure_project_container("proj-alpha")
        container = fake_client.containers.by_id[info.container_id]
        assert isinstance(container, ExecFakeContainer)

        def slow_exec(_kw: Any) -> tuple[int, tuple[bytes, bytes]]:
            time.sleep(1.5)
            return 0, (b"", b"")

        container.exec_handler = slow_exec

        result = await terminal_manager.aexecute(
            ExecutionRequest(project_id="proj-alpha", command="node", args=["src/spin.js"], timeout_seconds=1)
        )
        assert result.status == "TIMEOUT"
        assert result.timed_out is True
        assert result.exit_code == 124
        assert container.stop_calls >= 1


# ---------------------------------------------------------------------------
# Security & workspace isolation enforcement
# ---------------------------------------------------------------------------


class TestSecurityEnforcement:
    def test_exec_run_enforces_non_root_unprivileged_no_host_env_and_never_uses_host_subprocess(
        self,
        docker_manager: DockerManager,
        terminal_manager: TerminalManager,
        fake_client: FakeDockerClient,
    ) -> None:
        info = docker_manager.ensure_project_container("proj-alpha")
        container = fake_client.containers.by_id[info.container_id]
        assert isinstance(container, ExecFakeContainer)

        os.environ["GEMINI_API_KEY"] = "host-secret-value"
        os.environ["JWT_SECRET_KEY"] = "host-jwt-secret"
        try:
            with (
                patch.object(subprocess, "run", side_effect=AssertionError("Host subprocess forbidden")),
                patch.object(subprocess, "Popen", side_effect=AssertionError("Host Popen forbidden")),
            ):
                res = terminal_manager.execute(
                    ExecutionRequest(
                        project_id="proj-alpha",
                        command="python",
                        args=["src/main.py"],
                        working_dir="/workspace/src",
                    )
                )
        finally:
            os.environ.pop("GEMINI_API_KEY", None)
            os.environ.pop("JWT_SECRET_KEY", None)

        assert res.status == "SUCCESS"
        assert len(container.exec_calls) == 1
        exec_kw = container.exec_calls[0]

        assert exec_kw["cmd"] == ["python", "src/main.py"]
        assert exec_kw["privileged"] is False
        assert exec_kw["stdin"] is False
        assert exec_kw["tty"] is False
        assert exec_kw["user"] == DEFAULT_CONTAINER_USER
        assert exec_kw["workdir"] == f"{DEFAULT_CONTAINER_WORKDIR}/src"
        assert exec_kw["demux"] is True

        env = exec_kw["environment"]
        assert "GEMINI_API_KEY" not in env
        assert "JWT_SECRET_KEY" not in env
        assert env["PIP_NO_INDEX"] == "1"
        assert env["NPM_CONFIG_OFFLINE"] == "true"

    def test_request_rejects_secret_environment_variables(self) -> None:
        for secret_key in ("GEMINI_API_KEY", "GROQ_API_KEY", "JWT_SECRET_KEY", "DB_PASSWORD"):
            with pytest.raises(ValueError, match="prohibited"):
                ExecutionRequest(
                    project_id="proj-alpha",
                    command="pytest",
                    environment={secret_key: "secret"},
                )

    @pytest.mark.parametrize(
        "bad_workdir",
        [
            "../proj-beta",
            "../../etc",
            "/etc",
            "/tmp",
            "/workspace/../etc",
            "/workspace/.deepslate",
            ".deepslate",
            "C:\\Windows",
            "nonexistent_dir",
            "src\x00evil",
        ],
    )
    def test_invalid_working_directories_are_rejected(
        self,
        docker_manager: DockerManager,
        terminal_manager: TerminalManager,
        bad_workdir: str,
    ) -> None:
        docker_manager.ensure_project_container("proj-alpha")
        with pytest.raises(InvalidWorkingDirectoryError):
            terminal_manager.execute(
                ExecutionRequest(
                    project_id="proj-alpha",
                    command="pytest",
                    working_dir=bad_workdir,
                )
            )

    def test_refuses_execution_if_container_violates_security_invariants(
        self,
        docker_manager: DockerManager,
        terminal_manager: TerminalManager,
        fake_client: FakeDockerClient,
    ) -> None:
        info = docker_manager.ensure_project_container("proj-alpha")
        container = fake_client.containers.by_id[info.container_id]
        assert isinstance(container, ExecFakeContainer)

        # Case 1: privileged container
        container.attrs["HostConfig"]["Privileged"] = True
        with pytest.raises(TerminalExecutionError, match="privileged"):
            terminal_manager.execute(ExecutionRequest(project_id="proj-alpha", command="pytest"))
        container.attrs["HostConfig"]["Privileged"] = False

        # Case 2: network enabled
        container.attrs["HostConfig"]["NetworkMode"] = "bridge"
        with pytest.raises(TerminalExecutionError, match="network"):
            terminal_manager.execute(ExecutionRequest(project_id="proj-alpha", command="pytest"))
        container.attrs["HostConfig"]["NetworkMode"] = "none"

        # Case 3: root user
        container.attrs["Config"]["User"] = "0:0"
        with pytest.raises(TerminalExecutionError, match="root"):
            terminal_manager.execute(ExecutionRequest(project_id="proj-alpha", command="pytest"))
        assert len(container.exec_calls) == 0
