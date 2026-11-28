"""Secure containerized Terminal Manager for DEEPSLATE Phase 3.

Validates structured execution requests against an explicit command allowlist
and workspace containment rules, then executes approved commands exclusively
inside per-project isolated Docker containers managed by :class:`DockerManager`.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from pathlib import Path, PurePosixPath, PureWindowsPath
import queue
import re
import threading
import time
from typing import Any, Literal
from uuid import UUID, uuid4

from docker.errors import APIError, DockerException, NotFound
from pydantic import AliasChoices, BaseModel, ConfigDict, Field, field_validator

from backend.tools.docker_manager import (
    DEFAULT_CONTAINER_USER,
    DEFAULT_CONTAINER_WORKDIR,
    DEFAULT_EXECUTION_TIMEOUT_SECONDS,
    MAX_EXECUTION_TIMEOUT_SECONDS,
    ContainerInfo,
    ContainerNotFoundError,
    ContainerStatus,
    DockerDaemonUnavailableError,
    DockerManager,
    _FORBIDDEN_ENV_FRAGMENTS,
)
from backend.tools.filesystem import (
    INTERNAL_METADATA_DIR,
    FilesystemError,
    FilesystemManager,
    InvalidWorkspaceError,
    WorkspaceNotFoundError,
)

DEFAULT_MAX_OUTPUT_BYTES = 1_048_576  # 1 MiB per stream

ALLOWED_EXECUTABLES: frozenset[str] = frozenset(
    {
        "python",
        "python3",
        "pytest",
        "node",
        "npm",
        "npx",
        "pip",
    }
)

FORBIDDEN_EXECUTABLES: frozenset[str] = frozenset(
    {
        "sh",
        "bash",
        "zsh",
        "dash",
        "ash",
        "csh",
        "ksh",
        "fish",
        "cmd",
        "cmd.exe",
        "powershell",
        "pwsh",
        "sudo",
        "su",
        "env",
        "eval",
        "exec",
        "curl",
        "wget",
        "nc",
        "ncat",
        "ssh",
        "scp",
        "sftp",
        "docker",
        "docker-compose",
        "chmod",
        "chown",
        "mount",
        "umount",
        "rm",
        "rmdir",
        "dd",
        "mkfs",
    }
)

_SHELL_INJECTION_PATTERNS: tuple[str, ...] = (
    "&&",
    "||",
    ";",
    "|",
    "`",
    "$(",
    "${",
    ">",
    "<",
    "\n",
    "\r",
    "\x00",
)

_DISALLOWED_PYTHON_FLAGS: frozenset[str] = frozenset({"-c", "-i", "-"})
_DISALLOWED_NODE_FLAGS: frozenset[str] = frozenset(
    {"-e", "--eval", "-p", "--print", "-i", "--interactive", "-"}
)
_DISALLOWED_PYTHON_MODULES: frozenset[str] = frozenset(
    {"pty", "webbrowser", "http.server", "xmlrpc.server", "smtpd"}
)
_NETWORK_URL_PATTERN = re.compile(r"(https?|ftp|ssh|git\+https?|git\+ssh)://", re.IGNORECASE)
_NPM_SCRIPT_NAME_PATTERN = re.compile(r"^[A-Za-z0-9:._-]{1,64}$")
_NPX_BIN_NAME_PATTERN = re.compile(r"^[A-Za-z0-9._-]{1,64}$")

OutputCallback = Callable[[str, str], Awaitable[None]]


class TerminalError(Exception):
    """Base exception raised by :class:`TerminalManager`."""

    def __init__(
        self,
        message: str,
        *,
        code: str = "TERMINAL_ERROR",
        details: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.details = details or {}


class CommandValidationError(TerminalError, ValueError):
    """Raised when a command or argument fails allowlist or security validation."""

    def __init__(
        self,
        message: str,
        *,
        details: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(message, code="COMMAND_NOT_ALLOWED", details=details)


class InvalidWorkingDirectoryError(TerminalError, ValueError):
    """Raised when ``working_dir`` escapes ``/workspace`` or does not exist."""

    def __init__(
        self,
        message: str,
        *,
        details: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(message, code="INVALID_WORKING_DIRECTORY", details=details)


class TerminalExecutionError(TerminalError):
    """Raised when container execution cannot start or violates security invariants."""

    def __init__(
        self,
        message: str,
        *,
        code: str = "TERMINAL_EXECUTION_ERROR",
        details: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(message, code=code, details=details)


class ExecutionRequest(BaseModel):
    """Structured request for executing an approved command inside a project container."""

    model_config = ConfigDict(populate_by_name=True)

    execution_id: UUID = Field(default_factory=uuid4)
    project_id: str = Field(validation_alias=AliasChoices("project_id", "workspace_id"))
    command: str = Field(min_length=1, max_length=128)
    args: list[str] = Field(default_factory=list)
    working_dir: str = "."
    timeout_seconds: int = Field(
        default=DEFAULT_EXECUTION_TIMEOUT_SECONDS,
        ge=1,
        le=MAX_EXECUTION_TIMEOUT_SECONDS,
    )
    environment: dict[str, str] = Field(default_factory=dict)

    @property
    def workspace_id(self) -> str:
        """Return workspace identifier (synonymous with ``project_id``)."""
        return self.project_id

    @field_validator("environment")
    @classmethod
    def validate_safe_environment(cls, value: dict[str, str]) -> dict[str, str]:
        """Reject secret-like environment keys so host credentials are never forwarded."""
        for key, val in value.items():
            if not isinstance(key, str) or not isinstance(val, str):
                raise ValueError("Environment keys and values must be strings")
            if "\x00" in key or "\x00" in val:
                raise ValueError("Environment entries must not contain null bytes")
            upper_key = key.upper()
            if any(fragment in upper_key for fragment in _FORBIDDEN_ENV_FRAGMENTS):
                raise ValueError(
                    f"Environment variable '{key}' is prohibited in sandbox execution"
                )
        return dict(value)


class ExecutionResult(BaseModel):
    """Structured result captured from containerized command execution."""

    execution_id: UUID
    project_id: str
    workspace_id: str
    container_id: str
    command: str
    args: list[str] = Field(default_factory=list)
    working_dir: str
    exit_code: int
    stdout: str
    stderr: str
    started_at: datetime
    completed_at: datetime
    duration_ms: int = Field(ge=0)
    timed_out: bool = False
    status: Literal["SUCCESS", "FAILED", "TIMEOUT", "ERROR"]


class TerminalManager:
    """Executes allowlisted commands strictly inside isolated project Docker containers."""

    def __init__(
        self,
        *,
        docker_manager: DockerManager | None = None,
        filesystem_manager: FilesystemManager | None = None,
        auto_start: bool = False,
        stop_on_timeout: bool = True,
        max_output_bytes: int = DEFAULT_MAX_OUTPUT_BYTES,
    ) -> None:
        """Initialize the terminal execution manager.

        Args:
            docker_manager: Existing :class:`DockerManager` instance. When omitted,
                a new instance sharing ``filesystem_manager`` is created.
            filesystem_manager: Existing :class:`FilesystemManager` instance.
                Defaults to ``docker_manager.filesystem`` when available.
            auto_start: If ``True``, automatically start an existing stopped
                container before executing. Defaults to ``False``.
            stop_on_timeout: If ``True``, stop the container when an execution
                exceeds ``timeout_seconds`` to terminate runaway child processes.
            max_output_bytes: Maximum captured bytes per stdout/stderr stream.
        """
        if max_output_bytes <= 0:
            raise ValueError("max_output_bytes must be positive")

        if docker_manager is not None:
            self.docker_manager = docker_manager
            self.filesystem = filesystem_manager or docker_manager.filesystem
        else:
            self.filesystem = filesystem_manager or FilesystemManager()
            self.docker_manager = DockerManager(filesystem_manager=self.filesystem)

        self.auto_start = auto_start
        self.stop_on_timeout = stop_on_timeout
        self.max_output_bytes = max_output_bytes

    # ------------------------------------------------------------------
    # Validation helpers
    # ------------------------------------------------------------------

    def validate_command(self, command: str, args: list[str] | None = None) -> list[str]:
        """Validate ``command`` and ``args`` against allowlist and injection rules.

        Returns:
            Normalized argument vector ``[executable, *args]`` suitable for
            ``container.exec_run(cmd=..., ...)`` with ``shell=False`` semantics.
        """
        if not isinstance(command, str) or not command.strip():
            raise CommandValidationError("Command must be a non-empty string")

        raw_cmd = command.strip()
        if any(ch.isspace() for ch in raw_cmd):
            raise CommandValidationError(
                f"Command '{command}' must be a single executable name without whitespace; "
                "pass arguments in 'args'",
                details={"command": command},
            )
        if "/" in raw_cmd or "\\" in raw_cmd or ":" in raw_cmd:
            raise CommandValidationError(
                f"Path-qualified executables are not permitted: '{command}'",
                details={"command": command},
            )
        self._assert_no_shell_injection(raw_cmd, field_name="command")

        executable = raw_cmd.lower()
        if executable in FORBIDDEN_EXECUTABLES or executable not in ALLOWED_EXECUTABLES:
            raise CommandValidationError(
                f"Command '{raw_cmd}' is not in the allowed executables list",
                details={"command": raw_cmd, "allowed": sorted(ALLOWED_EXECUTABLES)},
            )

        validated_args: list[str] = []
        for idx, arg in enumerate(args or []):
            if not isinstance(arg, str):
                raise CommandValidationError(
                    f"Argument at index {idx} must be a string",
                    details={"index": idx},
                )
            self._assert_no_shell_injection(arg, field_name=f"args[{idx}]")
            self._validate_arg_path_safety(arg)
            validated_args.append(arg)

        self._validate_executable_args(executable, validated_args)
        return [executable, *validated_args]

    def validate_working_dir(self, project_id: str, working_dir: str) -> str:
        """Validate ``working_dir`` and map it to a safe ``/workspace`` container path."""
        self.docker_manager.validate_project_id(project_id)

        if not isinstance(working_dir, str):
            raise InvalidWorkingDirectoryError("working_dir must be a string")
        if "\x00" in working_dir:
            raise InvalidWorkingDirectoryError("working_dir contains null byte")

        cleaned = working_dir.strip()
        if cleaned in {"", ".", "./", DEFAULT_CONTAINER_WORKDIR, f"{DEFAULT_CONTAINER_WORKDIR}/"}:
            rel_input = ""
        elif cleaned.startswith(f"{DEFAULT_CONTAINER_WORKDIR}/"):
            rel_input = cleaned[len(DEFAULT_CONTAINER_WORKDIR) + 1 :]
        elif cleaned.startswith("/") or cleaned.startswith("\\"):
            raise InvalidWorkingDirectoryError(
                f"Working directory '{working_dir}' must be inside {DEFAULT_CONTAINER_WORKDIR}",
                details={"working_dir": working_dir},
            )
        else:
            win_pure = PureWindowsPath(cleaned)
            if win_pure.drive or win_pure.is_absolute() or PurePosixPath(cleaned).is_absolute():
                raise InvalidWorkingDirectoryError(
                    f"Absolute or drive-qualified working_dir is prohibited: '{working_dir}'",
                    details={"working_dir": working_dir},
                )
            rel_input = cleaned

        try:
            ws_root = self.filesystem.get_workspace_path(project_id)
            target_dir, rel_posix = self.filesystem._resolve_workspace_path(
                ws_root,
                rel_input,
                allow_root=True,
                allow_internal=False,
            )
            self.filesystem._check_ancestors_for_symlink_escape(ws_root, target_dir, rel_posix)
            if target_dir.is_symlink():
                self.filesystem._ensure_symlink_safe(ws_root, target_dir, rel_posix)
        except WorkspaceNotFoundError as exc:
            raise InvalidWorkingDirectoryError(
                f"Workspace for project '{project_id}' does not exist",
                details={"project_id": project_id},
            ) from exc
        except InvalidWorkspaceError as exc:
            raise InvalidWorkingDirectoryError(
                f"Invalid workspace '{project_id}': {exc.message}",
                details={"project_id": project_id},
            ) from exc
        except FilesystemError as exc:
            raise InvalidWorkingDirectoryError(
                f"Invalid working directory '{working_dir}': {exc.message}",
                details={"working_dir": working_dir, **exc.details},
            ) from exc

        if not target_dir.exists() or not target_dir.is_dir():
            raise InvalidWorkingDirectoryError(
                f"Working directory '{working_dir}' does not exist as a directory in workspace",
                details={"working_dir": working_dir, "resolved_relative": rel_posix},
            )

        if not rel_posix:
            return DEFAULT_CONTAINER_WORKDIR
        return f"{DEFAULT_CONTAINER_WORKDIR}/{rel_posix}"

    # ------------------------------------------------------------------
    # Execution entry points (sync & async)
    # ------------------------------------------------------------------

    def execute(self, request: ExecutionRequest) -> ExecutionResult:
        """Execute an approved command synchronously inside the project's container."""
        self.docker_manager.validate_project_id(request.project_id)
        container_workdir = self.validate_working_dir(request.project_id, request.working_dir)
        argv = self.validate_command(request.command, request.args)
        container, info = self._prepare_container(request.project_id)
        exec_env = self._build_exec_environment(request.environment)

        started_at = datetime.now(UTC)
        start_mono = time.monotonic()

        result_queue: queue.Queue[tuple[str, Any]] = queue.Queue(maxsize=1)

        def _worker() -> None:
            try:
                raw = container.exec_run(
                    cmd=argv,
                    stdout=True,
                    stderr=True,
                    stdin=False,
                    tty=False,
                    privileged=False,
                    user=info.security.get("user", DEFAULT_CONTAINER_USER),
                    workdir=container_workdir,
                    environment=exec_env,
                    demux=True,
                )
                result_queue.put(("ok", raw))
            except BaseException as exc:  # noqa: BLE001
                result_queue.put(("err", exc))

        worker = threading.Thread(target=_worker, daemon=True)
        worker.start()
        worker.join(timeout=request.timeout_seconds)

        if worker.is_alive():
            return self._handle_timeout_sync(
                request=request,
                info=info,
                argv=argv,
                container_workdir=container_workdir,
                started_at=started_at,
                start_mono=start_mono,
            )

        kind, payload = result_queue.get_nowait()
        if kind == "err":
            raise self._translate_exec_exception(payload, project_id=request.project_id)

        return self._build_success_or_failed_result(
            request=request,
            info=info,
            argv=argv,
            container_workdir=container_workdir,
            raw_exec_result=payload,
            started_at=started_at,
            start_mono=start_mono,
        )

    async def aexecute(
        self,
        request: ExecutionRequest,
        *,
        on_output: OutputCallback | None = None,
    ) -> ExecutionResult:
        """Execute an approved command asynchronously without blocking the event loop."""
        self.docker_manager.validate_project_id(request.project_id)
        container_workdir = self.validate_working_dir(request.project_id, request.working_dir)
        argv = self.validate_command(request.command, request.args)
        container, info = await asyncio.to_thread(self._prepare_container, request.project_id)
        exec_env = self._build_exec_environment(request.environment)

        started_at = datetime.now(UTC)
        start_mono = time.monotonic()

        def _invoke() -> Any:
            return container.exec_run(
                cmd=argv,
                stdout=True,
                stderr=True,
                stdin=False,
                tty=False,
                privileged=False,
                user=info.security.get("user", DEFAULT_CONTAINER_USER),
                workdir=container_workdir,
                environment=exec_env,
                demux=True,
            )

        try:
            raw = await asyncio.wait_for(
                asyncio.to_thread(_invoke),
                timeout=request.timeout_seconds,
            )
        except TimeoutError:
            if self.stop_on_timeout:
                try:
                    await self.docker_manager.astop_container(request.project_id, timeout=2)
                except Exception:
                    pass
            result = self._make_timeout_result(
                request=request,
                info=info,
                argv=argv,
                container_workdir=container_workdir,
                started_at=started_at,
                start_mono=start_mono,
            )
            if on_output is not None and result.stderr:
                await on_output("stderr", result.stderr)
            return result
        except Exception as exc:
            raise self._translate_exec_exception(exc, project_id=request.project_id) from exc

        result = self._build_success_or_failed_result(
            request=request,
            info=info,
            argv=argv,
            container_workdir=container_workdir,
            raw_exec_result=raw,
            started_at=started_at,
            start_mono=start_mono,
        )
        if on_output is not None:
            if result.stdout:
                await on_output("stdout", result.stdout)
            if result.stderr:
                await on_output("stderr", result.stderr)
        return result

    # ------------------------------------------------------------------
    # Internal container, argument, and result helpers
    # ------------------------------------------------------------------

    def _prepare_container(self, project_id: str) -> tuple[Any, ContainerInfo]:
        container = self.docker_manager.get_container(project_id)
        info = self.docker_manager.inspect_container(project_id)

        if info.status != ContainerStatus.RUNNING:
            if self.auto_start:
                info = self.docker_manager.start_container(project_id)
                container = self.docker_manager.get_container(project_id)
            else:
                raise TerminalExecutionError(
                    f"Container for project '{project_id}' is not running (status: {info.status.value})",
                    code="CONTAINER_NOT_RUNNING",
                    details={"project_id": project_id, "status": info.status.value},
                )

        self._verify_container_security(info)
        return container, info

    @staticmethod
    def _verify_container_security(info: ContainerInfo) -> None:
        if info.security.get("privileged") is not False:
            raise TerminalExecutionError(
                "Refusing execution inside a privileged container",
                code="UNSAFE_CONTAINER_CONFIGURATION",
                details={"container_id": info.container_id},
            )
        if info.security.get("network_mode") != "none":
            raise TerminalExecutionError(
                "Refusing execution inside a container with network enabled",
                code="UNSAFE_CONTAINER_CONFIGURATION",
                details={"container_id": info.container_id},
            )
        user = str(info.security.get("user", "")).strip()
        if not user or user in {"root", "0", "0:0"} or user.startswith("0:"):
            raise TerminalExecutionError(
                "Refusing execution inside a container running as root",
                code="UNSAFE_CONTAINER_CONFIGURATION",
                details={"container_id": info.container_id, "user": user},
            )

    def _build_exec_environment(self, overrides: dict[str, str]) -> dict[str, str]:
        # Explicit minimal environment — never read or forward host os.environ.
        base = dict(self.docker_manager.default_config.environment)
        base.update(overrides)
        return base

    @staticmethod
    def _assert_no_shell_injection(value: str, *, field_name: str) -> None:
        for token in _SHELL_INJECTION_PATTERNS:
            if token in value:
                raise CommandValidationError(
                    f"Disallowed shell metacharacter or control character in {field_name}",
                    details={"field": field_name, "token": repr(token)},
                )

    @staticmethod
    def _validate_arg_path_safety(arg: str) -> None:
        # Inspect value portion for --flag=value arguments as well as plain args.
        candidate = arg.split("=", 1)[1] if arg.startswith("-") and "=" in arg else arg
        if not candidate:
            return

        if _NETWORK_URL_PATTERN.search(candidate):
            raise CommandValidationError(
                f"Network URLs are not permitted in command arguments: '{arg}'",
                details={"arg": arg},
            )

        normalized = candidate.replace("\\", "/")
        parts = [p for p in normalized.split("/") if p not in ("", ".")]
        if ".." in parts:
            raise CommandValidationError(
                f"Path traversal ('..') is not permitted in argument '{arg}'",
                details={"arg": arg},
            )

        if ":" in candidate and (
            PureWindowsPath(candidate).drive
            or candidate.lower().startswith(("c:", "d:", "file:"))
        ):
            raise CommandValidationError(
                f"Drive-qualified or file URI path is not permitted: '{arg}'",
                details={"arg": arg},
            )

        if candidate.startswith("/") or candidate.startswith("\\"):
            if normalized != DEFAULT_CONTAINER_WORKDIR and not normalized.startswith(
                f"{DEFAULT_CONTAINER_WORKDIR}/"
            ):
                raise CommandValidationError(
                    f"Host or non-workspace absolute path is not permitted: '{arg}'",
                    details={"arg": arg},
                )
            rel_parts = [
                p
                for p in normalized[len(DEFAULT_CONTAINER_WORKDIR) :].split("/")
                if p not in ("", ".")
            ]
            if rel_parts and rel_parts[0] == INTERNAL_METADATA_DIR:
                raise CommandValidationError(
                    f"Access to '{INTERNAL_METADATA_DIR}' is prohibited in command arguments",
                    details={"arg": arg},
                )
        elif parts and parts[0] == INTERNAL_METADATA_DIR:
            raise CommandValidationError(
                f"Access to '{INTERNAL_METADATA_DIR}' is prohibited in command arguments",
                details={"arg": arg},
            )

    @classmethod
    def _validate_executable_args(cls, executable: str, args: list[str]) -> None:
        if executable in {"python", "python3"}:
            for idx, arg in enumerate(args):
                if arg in _DISALLOWED_PYTHON_FLAGS or arg.startswith("-c"):
                    raise CommandValidationError(
                        f"Inline or interactive Python flag '{arg}' is prohibited",
                        details={"command": executable, "arg": arg},
                    )
                if arg == "-m" and idx + 1 < len(args):
                    mod = args[idx + 1]
                    if mod in _DISALLOWED_PYTHON_MODULES:
                        raise CommandValidationError(
                            f"Python module '{mod}' is prohibited",
                            details={"command": executable, "module": mod},
                        )
                    if mod == "pip":
                        cls._validate_pip_args(args[idx + 2 :])
                elif arg.startswith("-m") and len(arg) > 2:
                    mod = arg[2:]
                    if mod in _DISALLOWED_PYTHON_MODULES:
                        raise CommandValidationError(
                            f"Python module '{mod}' is prohibited",
                            details={"command": executable, "module": mod},
                        )
                    if mod == "pip":
                        cls._validate_pip_args(args[idx + 1 :])

        elif executable == "node":
            for arg in args:
                if arg in _DISALLOWED_NODE_FLAGS or arg.startswith(("-e=", "--eval=")):
                    raise CommandValidationError(
                        f"Inline or interactive Node flag '{arg}' is prohibited",
                        details={"command": executable, "arg": arg},
                    )

        elif executable == "pip":
            cls._validate_pip_args(args)

        elif executable == "npm":
            cls._validate_npm_args(args)

        elif executable == "npx":
            cls._validate_npx_args(args)

    @staticmethod
    def _validate_pip_args(args: list[str]) -> None:
        for arg in args:
            lower = arg.lower()
            if lower in {"-i", "--index-url", "--extra-index-url", "--trusted-host"} or lower.startswith(
                ("--index-url=", "--extra-index-url=", "--trusted-host=")
            ):
                raise CommandValidationError(
                    f"Online package index flag '{arg}' is prohibited for pip",
                    details={"arg": arg},
                )
        subcommands = [a.lower() for a in args if not a.startswith("-")]
        if subcommands and subcommands[0] in {"install", "download", "wheel"}:
            if "--no-index" not in args:
                raise CommandValidationError(
                    "pip install/download/wheel requires '--no-index' for offline execution",
                    details={"args": args},
                )

    @staticmethod
    def _validate_npm_args(args: list[str]) -> None:
        for arg in args:
            lower = arg.lower()
            if lower == "--registry" or lower.startswith("--registry="):
                raise CommandValidationError(
                    "Custom npm registry flags are prohibited",
                    details={"arg": arg},
                )
        positional = [a for a in args if not a.startswith("-")]
        if not positional:
            return
        subcmd = positional[0].lower()
        if subcmd in {"install", "i", "ci", "add", "update", "publish", "login", "exec"}:
            if "--offline" not in args:
                raise CommandValidationError(
                    f"npm '{subcmd}' requires '--offline' in isolated execution",
                    details={"args": args},
                )
        elif subcmd == "run" and len(positional) > 1:
            script = positional[1]
            if not _NPM_SCRIPT_NAME_PATTERN.fullmatch(script):
                raise CommandValidationError(
                    f"Invalid npm script name '{script}'",
                    details={"script": script},
                )

    @staticmethod
    def _validate_npx_args(args: list[str]) -> None:
        for arg in args:
            lower = arg.lower()
            if lower in {"-y", "--yes"}:
                raise CommandValidationError(
                    "npx auto-install flag ('-y'/'--yes') is prohibited",
                    details={"arg": arg},
                )
        if "--no-install" not in args and "--version" not in args and "-v" not in args:
            raise CommandValidationError(
                "npx requires '--no-install' for local-only offline execution",
                details={"args": args},
            )
        positional = [a for a in args if not a.startswith("-")]
        if positional and not _NPX_BIN_NAME_PATTERN.fullmatch(positional[0]):
            raise CommandValidationError(
                f"Invalid local binary name '{positional[0]}' for npx",
                details={"binary": positional[0]},
            )

    def _handle_timeout_sync(
        self,
        *,
        request: ExecutionRequest,
        info: ContainerInfo,
        argv: list[str],
        container_workdir: str,
        started_at: datetime,
        start_mono: float,
    ) -> ExecutionResult:
        if self.stop_on_timeout:
            try:
                self.docker_manager.stop_container(request.project_id, timeout=2)
            except Exception:
                pass
        return self._make_timeout_result(
            request=request,
            info=info,
            argv=argv,
            container_workdir=container_workdir,
            started_at=started_at,
            start_mono=start_mono,
        )

    @staticmethod
    def _make_timeout_result(
        *,
        request: ExecutionRequest,
        info: ContainerInfo,
        argv: list[str],
        container_workdir: str,
        started_at: datetime,
        start_mono: float,
    ) -> ExecutionResult:
        completed_at = datetime.now(UTC)
        duration_ms = max(0, int((time.monotonic() - start_mono) * 1000))
        return ExecutionResult(
            execution_id=request.execution_id,
            project_id=request.project_id,
            workspace_id=request.workspace_id,
            container_id=info.container_id,
            command=" ".join(argv),
            args=list(argv[1:]),
            working_dir=container_workdir,
            exit_code=124,
            stdout="",
            stderr=f"Command timed out after {request.timeout_seconds} seconds",
            started_at=started_at,
            completed_at=completed_at,
            duration_ms=duration_ms,
            timed_out=True,
            status="TIMEOUT",
        )

    def _build_success_or_failed_result(
        self,
        *,
        request: ExecutionRequest,
        info: ContainerInfo,
        argv: list[str],
        container_workdir: str,
        raw_exec_result: Any,
        started_at: datetime,
        start_mono: float,
    ) -> ExecutionResult:
        completed_at = datetime.now(UTC)
        duration_ms = max(0, int((time.monotonic() - start_mono) * 1000))

        exit_code, stdout_text, stderr_text = self._unpack_exec_output(raw_exec_result)
        status: Literal["SUCCESS", "FAILED", "TIMEOUT", "ERROR"] = (
            "SUCCESS" if exit_code == 0 else "FAILED"
        )

        return ExecutionResult(
            execution_id=request.execution_id,
            project_id=request.project_id,
            workspace_id=request.workspace_id,
            container_id=info.container_id,
            command=" ".join(argv),
            args=list(argv[1:]),
            working_dir=container_workdir,
            exit_code=exit_code,
            stdout=stdout_text,
            stderr=stderr_text,
            started_at=started_at,
            completed_at=completed_at,
            duration_ms=duration_ms,
            timed_out=False,
            status=status,
        )

    def _unpack_exec_output(self, raw_exec_result: Any) -> tuple[int, str, str]:
        exit_code = getattr(raw_exec_result, "exit_code", None)
        output = getattr(raw_exec_result, "output", None)
        if exit_code is None and isinstance(raw_exec_result, tuple) and len(raw_exec_result) == 2:
            exit_code, output = raw_exec_result

        if exit_code is None:
            raise TerminalExecutionError(
                "Docker exec_run returned no exit code",
                details={"raw_result": repr(raw_exec_result)},
            )

        if isinstance(output, tuple) and len(output) == 2:
            raw_out, raw_err = output
        else:
            raw_out, raw_err = output, b""

        return (
            int(exit_code),
            self._decode_stream(raw_out),
            self._decode_stream(raw_err),
        )

    def _decode_stream(self, chunk: bytes | str | None) -> str:
        if chunk is None:
            return ""
        if isinstance(chunk, str):
            raw_bytes = chunk.encode("utf-8", errors="replace")
        else:
            raw_bytes = bytes(chunk)

        if len(raw_bytes) > self.max_output_bytes:
            truncated = raw_bytes[: self.max_output_bytes].decode("utf-8", errors="replace")
            return f"{truncated}\n...[output truncated at {self.max_output_bytes} bytes]"
        return raw_bytes.decode("utf-8", errors="replace")

    def _translate_exec_exception(self, exc: BaseException, *, project_id: str) -> Exception:
        if isinstance(exc, NotFound):
            return ContainerNotFoundError(
                f"Container for project '{project_id}' was not found",
                details={"project_id": project_id},
            )
        if isinstance(exc, (APIError, DockerException)):
            return self.docker_manager._translate_docker_exception(
                exc, operation="exec_run", project_id=project_id
            )
        if isinstance(exc, (TerminalError, ContainerNotFoundError, DockerDaemonUnavailableError)):
            return exc
        return TerminalExecutionError(
            f"Unexpected execution failure for project '{project_id}': {exc}",
            details={"project_id": project_id, "error": str(exc)},
        )
