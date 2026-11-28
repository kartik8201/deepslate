"""Automated testing engine for DEEPSLATE Phase 4.

Detects project stacks, discovers test suites and configurations via
:class:`backend.tools.filesystem.FilesystemManager`, runs approved test and
build checks exclusively inside isolated Docker containers via
:class:`backend.tools.terminal.TerminalManager`, parses framework outputs
honestly without fabricating counts, and produces structured AI feedback.
"""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime
from enum import Enum
import json
from pathlib import PurePosixPath
import re
from typing import Any, Literal
from uuid import UUID, uuid4

from pydantic import BaseModel, Field

from backend.tools.docker_manager import (
    DEFAULT_EXECUTION_TIMEOUT_SECONDS,
    MAX_EXECUTION_TIMEOUT_SECONDS,
    ContainerLifecycleError,
    ContainerNotFoundError,
    DockerDaemonUnavailableError,
    DockerManagerError,
    InvalidProjectIdError,
    InvalidWorkspacePathError,
)
from backend.tools.filesystem import (
    FilesystemError,
    FilesystemManager,
    InvalidWorkspaceError,
    PathSecurityError,
    WorkspaceFileNotFoundError,
    WorkspaceNotFoundError,
    WorkspacePermissionError,
)
from backend.tools.terminal import (
    ALLOWED_EXECUTABLES,
    CommandValidationError,
    ExecutionRequest,
    ExecutionResult,
    InvalidWorkingDirectoryError,
    OutputCallback,
    TerminalError,
    TerminalExecutionError,
    TerminalManager,
)

DEFAULT_MAX_RETRIES = 3
MAX_ALLOWED_RETRIES = 10
DEFAULT_FEEDBACK_OUTPUT_CHARS = 4000

_IGNORED_DIR_NAMES: frozenset[str] = frozenset(
    {
        "node_modules",
        ".venv",
        "venv",
        "__pycache__",
        ".pytest_cache",
        ".mypy_cache",
        ".ruff_cache",
        ".git",
        "dist",
        "build",
        "coverage",
    }
)
_TEST_DIR_NAMES: frozenset[str] = frozenset(
    {"tests", "test", "__tests__", "spec", "specs", "e2e", "integration"}
)
_INTEGRATION_HINTS: tuple[str, ...] = ("integration", "e2e")
_JS_TEST_SUFFIXES: tuple[str, ...] = (
    ".test.js",
    ".spec.js",
    ".test.jsx",
    ".spec.jsx",
    ".test.ts",
    ".spec.ts",
    ".test.tsx",
    ".spec.tsx",
    ".test.mjs",
    ".spec.mjs",
    ".test.cjs",
    ".spec.cjs",
)
_SHELL_OPERATOR_TOKENS: tuple[str, ...] = ("&&", "||", ";", "|", "`", "$(", ">", "<", "\n", "\r")


class ProjectType(str, Enum):
    """Detected project technology stack."""

    PYTHON = "python"
    NODEJS = "nodejs"
    REACT_VITE = "react_vite"
    UNKNOWN = "unknown"


class TestFramework(str, Enum):
    """Supported test/verification frameworks."""

    PYTEST = "pytest"
    UNITTEST = "unittest"
    VITEST = "vitest"
    JEST = "jest"
    NPM_TEST = "npm_test"
    NODE_TEST = "node_test"
    VITE_BUILD = "vite_build"
    UNKNOWN = "unknown"


class TestStatus(str, Enum):
    """Normalized test and check outcome status."""

    PASSED = "PASSED"
    FAILED = "FAILED"
    ERROR = "ERROR"
    TIMEOUT = "TIMEOUT"
    SKIPPED = "SKIPPED"


class TestingError(Exception):
    """Base exception raised by :class:`TestingManager`."""

    def __init__(
        self,
        message: str,
        *,
        code: str = "TESTING_ERROR",
        details: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.details = details or {}


class TestDiscoveryError(TestingError):
    """Raised when test discovery fails due to invalid workspace or target state."""

    def __init__(
        self,
        message: str,
        *,
        details: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(message, code="TEST_DISCOVERY_ERROR", details=details)


class TestFrameworkNotFoundError(TestingError):
    """Raised when tests are explicitly requested without an available framework."""

    def __init__(
        self,
        message: str,
        *,
        details: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(message, code="TEST_FRAMEWORK_NOT_FOUND", details=details)


class TestExecutionError(TestingError):
    """Raised when test execution cannot proceed cleanly."""

    def __init__(
        self,
        message: str,
        *,
        code: str = "TEST_EXECUTION_ERROR",
        details: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(message, code=code, details=details)


class RetryLimitExceededError(TestingError, ValueError):
    """Raised when ``retry_attempt`` exceeds the configured ``max_retries`` bound."""

    def __init__(
        self,
        message: str,
        *,
        details: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(message, code="RETRY_LIMIT_EXCEEDED", details=details)


class TestCommandSpec(BaseModel):
    """Planned command specification for a unit, integration, or build check."""

    name: str
    kind: Literal["unit", "integration", "build"]
    framework: TestFramework
    command: str
    args: list[str] = Field(default_factory=list)
    working_dir: str = "."
    allowed: bool = True
    disallowed_reason: str | None = None


class TestPlan(BaseModel):
    """Discovery output detailing project stack, test files, and planned checks."""

    project_id: str
    workspace_id: str
    project_type: ProjectType
    framework: TestFramework
    test_directories: list[str] = Field(default_factory=list)
    test_files: list[str] = Field(default_factory=list)
    unit_test_files: list[str] = Field(default_factory=list)
    integration_test_files: list[str] = Field(default_factory=list)
    config_files: list[str] = Field(default_factory=list)
    package_scripts: dict[str, str] = Field(default_factory=dict)
    checks: list[TestCommandSpec] = Field(default_factory=list)
    warnings: list[str] = Field(default_factory=list)


class TestFailureDetail(BaseModel):
    """Structured failure entry extracted from test runner output."""

    test_name: str
    file_path: str | None = None
    error_message: str
    snippet: str | None = None


class AIFeedbackSummary(BaseModel):
    """Structured diagnostic feedback for the AI Developer/Debugger agent."""

    should_retry: bool
    retry_attempt: int = Field(ge=0)
    max_retries: int = Field(ge=1)
    remaining_retries: int = Field(ge=0)
    retry_exhausted: bool
    status: TestStatus
    project_type: ProjectType
    framework: TestFramework
    summary: str
    failed_tests: list[str] = Field(default_factory=list)
    failures: list[TestFailureDetail] = Field(default_factory=list)
    error_messages: list[str] = Field(default_factory=list)
    relevant_output: str = ""
    suggested_context: list[str] = Field(default_factory=list)


class TestResult(BaseModel):
    """Outcome and parsed metrics of a single executed check."""

    execution_id: UUID
    name: str
    kind: Literal["unit", "integration", "build"]
    framework: TestFramework
    command: str
    status: TestStatus
    total: int | None = None
    passed: int | None = None
    failed: int | None = None
    skipped: int | None = None
    counts_known: bool = False
    exit_code: int | None = None
    stdout: str = ""
    stderr: str = ""
    duration_ms: int = Field(default=0, ge=0)
    timed_out: bool = False
    infrastructure_error: bool = False
    error_code: str | None = None
    error_message: str | None = None
    failures: list[TestFailureDetail] = Field(default_factory=list)
    executed_at: datetime


class TestReport(BaseModel):
    """Aggregated project test report across executed checks."""

    report_id: UUID = Field(default_factory=uuid4)
    project_id: str
    workspace_id: str
    project_type: ProjectType
    framework: TestFramework
    status: TestStatus
    passed_overall: bool
    total: int | None = None
    passed: int | None = None
    failed: int | None = None
    skipped: int | None = None
    counts_known: bool = False
    total_duration_ms: int = Field(default=0, ge=0)
    timed_out: bool = False
    infrastructure_error: bool = False
    retry_attempt: int = Field(default=0, ge=0)
    max_retries: int = Field(default=DEFAULT_MAX_RETRIES, ge=1)
    plan: TestPlan
    results: list[TestResult] = Field(default_factory=list)
    ai_feedback: AIFeedbackSummary
    generated_at: datetime = Field(default_factory=lambda: datetime.now(UTC))


class TestingManager:
    """Detects project types, discovers tests, executes via TerminalManager, and analyzes results."""

    def __init__(
        self,
        *,
        terminal_manager: TerminalManager | None = None,
        filesystem_manager: FilesystemManager | None = None,
        max_retries: int = DEFAULT_MAX_RETRIES,
        default_timeout_seconds: int = DEFAULT_EXECUTION_TIMEOUT_SECONDS,
        feedback_output_chars: int = DEFAULT_FEEDBACK_OUTPUT_CHARS,
    ) -> None:
        if isinstance(max_retries, bool) or not isinstance(max_retries, int) or not (
            1 <= max_retries <= MAX_ALLOWED_RETRIES
        ):
            raise ValueError(
                f"max_retries must be an integer between 1 and {MAX_ALLOWED_RETRIES}"
            )
        if (
            isinstance(default_timeout_seconds, bool)
            or not isinstance(default_timeout_seconds, int)
            or not (1 <= default_timeout_seconds <= MAX_EXECUTION_TIMEOUT_SECONDS)
        ):
            raise ValueError(
                f"default_timeout_seconds must be between 1 and {MAX_EXECUTION_TIMEOUT_SECONDS}"
            )
        if feedback_output_chars <= 0:
            raise ValueError("feedback_output_chars must be positive")

        if terminal_manager is not None:
            self.terminal_manager = terminal_manager
            self.filesystem = filesystem_manager or terminal_manager.filesystem
        else:
            self.filesystem = filesystem_manager or FilesystemManager()
            self.terminal_manager = TerminalManager(filesystem_manager=self.filesystem)

        self.max_retries = max_retries
        self.default_timeout_seconds = default_timeout_seconds
        self.feedback_output_chars = feedback_output_chars

    # ------------------------------------------------------------------
    # Project detection & test discovery
    # ------------------------------------------------------------------

    def detect_project_type(self, project_id: str) -> ProjectType:
        """Inspect workspace configuration files to detect the project stack."""
        self._validate_project_id(project_id)
        entries = self._list_workspace_entries(project_id)
        file_paths = {e["path"] for e in entries if e["type"] == "file"}
        pkg_data = self._read_package_json(project_id, file_paths)

        has_vite_config = any(
            PurePosixPath(p).name.startswith(("vite.config.", "vitest.config."))
            for p in file_paths
        )
        has_package_json = "package.json" in file_paths
        has_python_config = bool(
            file_paths
            & {
                "pyproject.toml",
                "requirements.txt",
                "requirements-dev.txt",
                "pytest.ini",
                "setup.py",
                "setup.cfg",
            }
        )
        has_python_files = any(p.endswith(".py") for p in file_paths if not _is_ignored_path(p))

        if has_package_json:
            deps = self._collect_npm_dependencies(pkg_data)
            scripts = self._collect_npm_scripts(pkg_data)
            is_react_or_vite = (
                "react" in deps
                or "react-dom" in deps
                or "vite" in deps
                or has_vite_config
                or any("vite" in cmd.lower() for cmd in scripts.values())
            )
            if is_react_or_vite:
                return ProjectType.REACT_VITE
            return ProjectType.NODEJS

        if has_vite_config:
            return ProjectType.REACT_VITE

        if has_python_config or has_python_files:
            return ProjectType.PYTHON

        return ProjectType.UNKNOWN

    def discover_tests(
        self,
        project_id: str,
        *,
        working_dir: str = ".",
    ) -> TestPlan:
        """Discover test files, frameworks, scripts, and safe planned commands."""
        self._validate_project_id(project_id)
        self.terminal_manager.validate_working_dir(project_id, working_dir)

        entries = self._list_workspace_entries(project_id)
        filtered = [e for e in entries if not _is_ignored_path(e["path"])]
        file_paths = {e["path"] for e in filtered if e["type"] == "file"}
        dir_paths = {e["path"] for e in filtered if e["type"] == "directory"}

        project_type = self.detect_project_type(project_id)
        pkg_data = self._read_package_json(project_id, file_paths)
        package_scripts = self._collect_npm_scripts(pkg_data)

        config_files = sorted(
            p
            for p in file_paths
            if PurePosixPath(p).name
            in {
                "pyproject.toml",
                "requirements.txt",
                "requirements-dev.txt",
                "pytest.ini",
                "setup.cfg",
                "setup.py",
                "conftest.py",
                "package.json",
                "tsconfig.json",
            }
            or PurePosixPath(p).name.startswith(("vite.config.", "vitest.config.", "jest.config."))
        )

        test_directories = sorted(
            d
            for d in dir_paths
            if any(part.lower() in _TEST_DIR_NAMES for part in PurePosixPath(d).parts)
        )

        if project_type == ProjectType.PYTHON:
            return self._discover_python_plan(
                project_id=project_id,
                working_dir=working_dir,
                file_paths=file_paths,
                test_directories=test_directories,
                config_files=config_files,
                package_scripts=package_scripts,
            )

        if project_type in {ProjectType.NODEJS, ProjectType.REACT_VITE}:
            return self._discover_node_plan(
                project_id=project_id,
                project_type=project_type,
                working_dir=working_dir,
                file_paths=file_paths,
                test_directories=test_directories,
                config_files=config_files,
                pkg_data=pkg_data,
                package_scripts=package_scripts,
            )

        return TestPlan(
            project_id=project_id,
            workspace_id=project_id,
            project_type=ProjectType.UNKNOWN,
            framework=TestFramework.UNKNOWN,
            test_directories=test_directories,
            config_files=config_files,
            package_scripts=package_scripts,
            warnings=["Unsupported or unknown project type; no test framework detected."],
        )

    # ------------------------------------------------------------------
    # Test execution (sync & async)
    # ------------------------------------------------------------------

    def run_tests(
        self,
        project_id: str,
        *,
        suite: Literal["all", "unit", "integration", "build"] = "all",
        framework: TestFramework | str | None = None,
        target: str | None = None,
        working_dir: str = ".",
        timeout_seconds: int | None = None,
        include_build: bool = False,
        retry_attempt: int = 0,
        require_framework: bool = False,
    ) -> TestReport:
        """Discover and execute approved tests/build checks inside the project container."""
        self._validate_project_id(project_id)
        self._validate_retry_attempt(retry_attempt)
        effective_timeout = self._resolve_timeout(timeout_seconds)
        normalized_target = self._validate_target_path(project_id, target)
        self.terminal_manager.validate_working_dir(project_id, working_dir)

        plan = self.discover_tests(project_id, working_dir=working_dir)
        checks = self._select_checks(
            plan=plan,
            suite=suite,
            framework=framework,
            target=normalized_target,
            working_dir=working_dir,
            include_build=include_build,
            require_framework=require_framework,
        )

        if not checks:
            return self._build_no_checks_report(
                project_id=project_id,
                plan=plan,
                retry_attempt=retry_attempt,
            )

        results: list[TestResult] = []
        for check in checks:
            if not check.allowed:
                results.append(self._make_disallowed_result(check))
                continue

            req = ExecutionRequest(
                project_id=project_id,
                command=check.command,
                args=list(check.args),
                working_dir=check.working_dir,
                timeout_seconds=effective_timeout,
            )
            try:
                exec_res = self.terminal_manager.execute(req)
                results.append(self._analyze_execution_result(check, exec_res))
            except (
                ContainerNotFoundError,
                DockerDaemonUnavailableError,
                TerminalExecutionError,
                ContainerLifecycleError,
                CommandValidationError,
                InvalidWorkingDirectoryError,
            ) as exc:
                results.append(self._make_infrastructure_error_result(check, req.execution_id, exc))

        return self._aggregate_report(
            project_id=project_id,
            plan=plan,
            results=results,
            retry_attempt=retry_attempt,
        )

    async def arun_tests(
        self,
        project_id: str,
        *,
        suite: Literal["all", "unit", "integration", "build"] = "all",
        framework: TestFramework | str | None = None,
        target: str | None = None,
        working_dir: str = ".",
        timeout_seconds: int | None = None,
        include_build: bool = False,
        retry_attempt: int = 0,
        require_framework: bool = False,
        on_output: OutputCallback | None = None,
    ) -> TestReport:
        """Asynchronously discover and execute tests without blocking the event loop."""
        self._validate_project_id(project_id)
        self._validate_retry_attempt(retry_attempt)
        effective_timeout = self._resolve_timeout(timeout_seconds)
        normalized_target = self._validate_target_path(project_id, target)
        self.terminal_manager.validate_working_dir(project_id, working_dir)

        plan = await asyncio.to_thread(self.discover_tests, project_id, working_dir=working_dir)
        checks = self._select_checks(
            plan=plan,
            suite=suite,
            framework=framework,
            target=normalized_target,
            working_dir=working_dir,
            include_build=include_build,
            require_framework=require_framework,
        )

        if not checks:
            return self._build_no_checks_report(
                project_id=project_id,
                plan=plan,
                retry_attempt=retry_attempt,
            )

        results: list[TestResult] = []
        for check in checks:
            if not check.allowed:
                results.append(self._make_disallowed_result(check))
                continue

            req = ExecutionRequest(
                project_id=project_id,
                command=check.command,
                args=list(check.args),
                working_dir=check.working_dir,
                timeout_seconds=effective_timeout,
            )
            try:
                exec_res = await self.terminal_manager.aexecute(req, on_output=on_output)
                results.append(self._analyze_execution_result(check, exec_res))
            except (
                ContainerNotFoundError,
                DockerDaemonUnavailableError,
                TerminalExecutionError,
                ContainerLifecycleError,
                CommandValidationError,
                InvalidWorkingDirectoryError,
            ) as exc:
                results.append(self._make_infrastructure_error_result(check, req.execution_id, exc))

        return self._aggregate_report(
            project_id=project_id,
            plan=plan,
            results=results,
            retry_attempt=retry_attempt,
        )

    async def adetect_project_type(self, project_id: str) -> ProjectType:
        return await asyncio.to_thread(self.detect_project_type, project_id)

    async def adiscover_tests(self, project_id: str, *, working_dir: str = ".") -> TestPlan:
        return await asyncio.to_thread(self.discover_tests, project_id, working_dir=working_dir)

    # ------------------------------------------------------------------
    # Discovery helpers
    # ------------------------------------------------------------------

    def _discover_python_plan(
        self,
        *,
        project_id: str,
        working_dir: str,
        file_paths: set[str],
        test_directories: list[str],
        config_files: list[str],
        package_scripts: dict[str, str],
    ) -> TestPlan:
        py_tests = sorted(
            p
            for p in file_paths
            if p.endswith(".py")
            and (
                PurePosixPath(p).name.startswith("test_")
                or PurePosixPath(p).name.endswith("_test.py")
            )
        )
        unit_files = [p for p in py_tests if not _is_integration_path(p)]
        integration_files = [p for p in py_tests if _is_integration_path(p)]

        has_pytest = self._has_pytest_signal(project_id, file_paths, py_tests)
        has_unittest = self._has_unittest_signal(project_id, py_tests)

        warnings: list[str] = []
        checks: list[TestCommandSpec] = []

        if has_pytest:
            framework = TestFramework.PYTEST
            if unit_files and integration_files:
                checks.append(
                    self._validated_check(
                        name="pytest-unit",
                        kind="unit",
                        framework=TestFramework.PYTEST,
                        command="python",
                        args=["-m", "pytest", "-v", *unit_files],
                        working_dir=working_dir,
                    )
                )
                checks.append(
                    self._validated_check(
                        name="pytest-integration",
                        kind="integration",
                        framework=TestFramework.PYTEST,
                        command="python",
                        args=["-m", "pytest", "-v", *integration_files],
                        working_dir=working_dir,
                    )
                )
            elif integration_files and not unit_files:
                checks.append(
                    self._validated_check(
                        name="pytest-integration",
                        kind="integration",
                        framework=TestFramework.PYTEST,
                        command="python",
                        args=["-m", "pytest", "-v", *integration_files],
                        working_dir=working_dir,
                    )
                )
            elif py_tests or "pytest.ini" in file_paths or self._pyproject_mentions_pytest(project_id, file_paths):
                checks.append(
                    self._validated_check(
                        name="pytest-unit",
                        kind="unit",
                        framework=TestFramework.PYTEST,
                        command="python",
                        args=["-m", "pytest", "-v"],
                        working_dir=working_dir,
                    )
                )
        elif has_unittest and py_tests:
            framework = TestFramework.UNITTEST
            if unit_files or not integration_files:
                checks.append(
                    self._validated_check(
                        name="unittest-unit",
                        kind="unit",
                        framework=TestFramework.UNITTEST,
                        command="python",
                        args=["-m", "unittest", "discover", "-v"],
                        working_dir=working_dir,
                    )
                )
            if integration_files:
                integ_dirs = sorted({str(PurePosixPath(p).parent) for p in integration_files})
                checks.append(
                    self._validated_check(
                        name="unittest-integration",
                        kind="integration",
                        framework=TestFramework.UNITTEST,
                        command="python",
                        args=["-m", "unittest", "discover", "-s", integ_dirs[0], "-v"],
                        working_dir=working_dir,
                    )
                )
        else:
            framework = TestFramework.UNKNOWN
            warnings.append(
                "Python project detected, but no test framework (pytest/unittest) or test files were found."
            )

        for chk in checks:
            if not chk.allowed and chk.disallowed_reason:
                warnings.append(chk.disallowed_reason)

        return TestPlan(
            project_id=project_id,
            workspace_id=project_id,
            project_type=ProjectType.PYTHON,
            framework=framework,
            test_directories=test_directories,
            test_files=py_tests,
            unit_test_files=unit_files,
            integration_test_files=integration_files,
            config_files=config_files,
            package_scripts=package_scripts,
            checks=checks,
            warnings=warnings,
        )

    def _discover_node_plan(
        self,
        *,
        project_id: str,
        project_type: ProjectType,
        working_dir: str,
        file_paths: set[str],
        test_directories: list[str],
        config_files: list[str],
        pkg_data: dict[str, Any],
        package_scripts: dict[str, str],
    ) -> TestPlan:
        js_tests = sorted(
            p
            for p in file_paths
            if p.endswith(_JS_TEST_SUFFIXES)
            or (
                "__tests__" in PurePosixPath(p).parts
                and p.endswith((".js", ".jsx", ".ts", ".tsx", ".mjs", ".cjs"))
            )
        )
        unit_files = [p for p in js_tests if not _is_integration_path(p)]
        integration_files = [p for p in js_tests if _is_integration_path(p)]

        deps = self._collect_npm_dependencies(pkg_data)
        test_script = package_scripts.get("test", "").strip()
        integ_script = (
            package_scripts.get("test:integration")
            or package_scripts.get("test:e2e")
            or ""
        ).strip()
        build_script = package_scripts.get("build", "").strip()

        has_vitest = (
            "vitest" in deps
            or any(PurePosixPath(p).name.startswith("vitest.config.") for p in file_paths)
            or "vitest" in test_script.lower()
        )
        has_jest = (
            "jest" in deps
            or any(PurePosixPath(p).name.startswith("jest.config.") for p in file_paths)
            or "jest" in test_script.lower()
        )
        has_node_test = "node --test" in test_script.lower()
        has_placeholder_npm_test = "no test specified" in test_script.lower()

        warnings: list[str] = []
        checks: list[TestCommandSpec] = []

        test_script_unsafe_reason = (
            self._inspect_package_script_safety("test", test_script)
            if (test_script and not has_placeholder_npm_test)
            else None
        )

        if test_script_unsafe_reason is not None:
            framework = (
                TestFramework.VITEST
                if has_vitest
                else (
                    TestFramework.JEST
                    if has_jest
                    else (TestFramework.NODE_TEST if has_node_test else TestFramework.NPM_TEST)
                )
            )
            checks.append(
                TestCommandSpec(
                    name="npm-test",
                    kind="unit",
                    framework=framework,
                    command="npm",
                    args=["test"],
                    working_dir=working_dir,
                    allowed=False,
                    disallowed_reason=test_script_unsafe_reason,
                )
            )
        elif has_vitest:
            framework = TestFramework.VITEST
            if unit_files or not integration_files:
                args = ["--no-install", "vitest", "run", *unit_files] if (unit_files and integration_files) else ["--no-install", "vitest", "run"]
                checks.append(
                    self._validated_check(
                        name="vitest-unit",
                        kind="unit",
                        framework=TestFramework.VITEST,
                        command="npx",
                        args=args,
                        working_dir=working_dir,
                    )
                )
            if integration_files:
                checks.append(
                    self._validated_check(
                        name="vitest-integration",
                        kind="integration",
                        framework=TestFramework.VITEST,
                        command="npx",
                        args=["--no-install", "vitest", "run", *integration_files],
                        working_dir=working_dir,
                    )
                )
        elif has_jest:
            framework = TestFramework.JEST
            if unit_files or not integration_files:
                args = ["--no-install", "jest", *unit_files] if (unit_files and integration_files) else ["--no-install", "jest"]
                checks.append(
                    self._validated_check(
                        name="jest-unit",
                        kind="unit",
                        framework=TestFramework.JEST,
                        command="npx",
                        args=args,
                        working_dir=working_dir,
                    )
                )
            if integration_files:
                checks.append(
                    self._validated_check(
                        name="jest-integration",
                        kind="integration",
                        framework=TestFramework.JEST,
                        command="npx",
                        args=["--no-install", "jest", *integration_files],
                        working_dir=working_dir,
                    )
                )
        elif has_node_test:
            framework = TestFramework.NODE_TEST
            test_args = ["--test", *unit_files] if unit_files else ["--test"]
            checks.append(
                self._validated_check(
                    name="node-test-unit",
                    kind="unit",
                    framework=TestFramework.NODE_TEST,
                    command="node",
                    args=test_args,
                    working_dir=working_dir,
                )
            )
            if integration_files:
                checks.append(
                    self._validated_check(
                        name="node-test-integration",
                        kind="integration",
                        framework=TestFramework.NODE_TEST,
                        command="node",
                        args=["--test", *integration_files],
                        working_dir=working_dir,
                    )
                )
        elif test_script and not has_placeholder_npm_test:
            framework = TestFramework.NPM_TEST
            checks.append(
                self._validated_npm_script_check(
                    name="npm-test",
                    kind="unit",
                    framework=TestFramework.NPM_TEST,
                    script_name="test",
                    script_body=test_script,
                    working_dir=working_dir,
                )
            )
        else:
            framework = TestFramework.UNKNOWN
            warnings.append(
                f"{project_type.value} project detected, but no configured test framework or test script was found."
            )

        if integ_script and not any(c.kind == "integration" for c in checks):
            script_key = "test:integration" if "test:integration" in package_scripts else "test:e2e"
            checks.append(
                self._validated_npm_script_check(
                    name=f"npm-{script_key}",
                    kind="integration",
                    framework=framework if framework != TestFramework.UNKNOWN else TestFramework.NPM_TEST,
                    script_name=script_key,
                    script_body=integ_script,
                    working_dir=working_dir,
                )
            )

        if build_script:
            build_fw = (
                TestFramework.VITE_BUILD
                if (project_type == ProjectType.REACT_VITE or "vite" in build_script.lower())
                else TestFramework.NPM_TEST
            )
            checks.append(
                self._validated_npm_script_check(
                    name="npm-build",
                    kind="build",
                    framework=build_fw,
                    script_name="build",
                    script_body=build_script,
                    working_dir=working_dir,
                )
            )
        elif project_type == ProjectType.REACT_VITE and "vite" in deps:
            checks.append(
                self._validated_check(
                    name="vite-build",
                    kind="build",
                    framework=TestFramework.VITE_BUILD,
                    command="npx",
                    args=["--no-install", "vite", "build"],
                    working_dir=working_dir,
                )
            )

        for chk in checks:
            if not chk.allowed and chk.disallowed_reason:
                warnings.append(chk.disallowed_reason)

        return TestPlan(
            project_id=project_id,
            workspace_id=project_id,
            project_type=project_type,
            framework=framework,
            test_directories=test_directories,
            test_files=js_tests,
            unit_test_files=unit_files,
            integration_test_files=integration_files,
            config_files=config_files,
            package_scripts=package_scripts,
            checks=checks,
            warnings=warnings,
        )

    def _validated_check(
        self,
        *,
        name: str,
        kind: Literal["unit", "integration", "build"],
        framework: TestFramework,
        command: str,
        args: list[str],
        working_dir: str,
    ) -> TestCommandSpec:
        try:
            self.terminal_manager.validate_command(command, args)
            return TestCommandSpec(
                name=name,
                kind=kind,
                framework=framework,
                command=command,
                args=args,
                working_dir=working_dir,
                allowed=True,
            )
        except CommandValidationError as exc:
            return TestCommandSpec(
                name=name,
                kind=kind,
                framework=framework,
                command=command,
                args=args,
                working_dir=working_dir,
                allowed=False,
                disallowed_reason=f"Check '{name}' blocked by TerminalManager security policy: {exc.message}",
            )

    def _validated_npm_script_check(
        self,
        *,
        name: str,
        kind: Literal["unit", "integration", "build"],
        framework: TestFramework,
        script_name: str,
        script_body: str,
        working_dir: str,
    ) -> TestCommandSpec:
        reason = self._inspect_package_script_safety(script_name, script_body)
        if reason is not None:
            return TestCommandSpec(
                name=name,
                kind=kind,
                framework=framework,
                command="npm",
                args=["test"] if script_name == "test" else ["run", script_name],
                working_dir=working_dir,
                allowed=False,
                disallowed_reason=reason,
            )
        args = ["test"] if script_name == "test" else ["run", script_name]
        return self._validated_check(
            name=name,
            kind=kind,
            framework=framework,
            command="npm",
            args=args,
            working_dir=working_dir,
        )

    def _inspect_package_script_safety(self, script_name: str, script_body: str) -> str | None:
        if any(token in script_body for token in _SHELL_OPERATOR_TOKENS):
            return (
                f"Package script '{script_name}' contains shell chaining or injection operators "
                "not permitted by TerminalManager security policy."
            )
        tokens = script_body.strip().split()
        if not tokens:
            return f"Package script '{script_name}' is empty."
        runner = PurePosixPath(tokens[0]).name.lower()
        # Allow local npm/npx binaries from node_modules/.bin (vitest, jest, vite, tsc, eslint)
        # or explicitly allowlisted executables.
        safe_local_runners = ALLOWED_EXECUTABLES | {"vitest", "jest", "vite", "tsc", "eslint"}
        if runner not in safe_local_runners:
            return (
                f"Package script '{script_name}' invokes '{runner}', which is not permitted by "
                "TerminalManager allowlist."
            )
        for arg in tokens[1:]:
            try:
                self.terminal_manager._validate_arg_path_safety(arg)
            except CommandValidationError as exc:
                return f"Package script '{script_name}' has unsafe argument '{arg}': {exc.message}"
        return None

    # ------------------------------------------------------------------
    # Check selection & validation helpers
    # ------------------------------------------------------------------

    def _select_checks(
        self,
        *,
        plan: TestPlan,
        suite: Literal["all", "unit", "integration", "build"],
        framework: TestFramework | str | None,
        target: str | None,
        working_dir: str,
        include_build: bool,
        require_framework: bool,
    ) -> list[TestCommandSpec]:
        requested_fw = self._coerce_framework(framework)
        if requested_fw is not None and requested_fw != TestFramework.UNKNOWN:
            return [
                self._build_explicit_framework_check(
                    framework=requested_fw,
                    target=target,
                    working_dir=working_dir,
                )
            ]

        if suite == "build":
            selected = [c for c in plan.checks if c.kind == "build"]
        elif suite == "unit":
            selected = [c for c in plan.checks if c.kind == "unit"]
        elif suite == "integration":
            selected = [c for c in plan.checks if c.kind == "integration"]
        else:
            selected = [
                c
                for c in plan.checks
                if c.kind in {"unit", "integration"} or (include_build and c.kind == "build")
            ]

        if target is not None and selected:
            updated: list[TestCommandSpec] = []
            for chk in selected:
                if chk.kind == "build":
                    updated.append(chk)
                    continue
                updated.append(self._apply_target_to_check(chk, target))
            selected = updated

        if not selected and require_framework:
            raise TestFrameworkNotFoundError(
                f"No test framework available for project '{plan.project_id}' (suite='{suite}')",
                details={"project_id": plan.project_id, "project_type": plan.project_type.value},
            )

        return selected

    def _build_explicit_framework_check(
        self,
        *,
        framework: TestFramework,
        target: str | None,
        working_dir: str,
    ) -> TestCommandSpec:
        if framework == TestFramework.PYTEST:
            args = ["-m", "pytest", "-v", target] if target else ["-m", "pytest", "-v"]
            return self._validated_check(
                name="pytest-explicit",
                kind="unit",
                framework=framework,
                command="python",
                args=args,
                working_dir=working_dir,
            )
        if framework == TestFramework.UNITTEST:
            args = ["-m", "unittest", target, "-v"] if target else ["-m", "unittest", "discover", "-v"]
            return self._validated_check(
                name="unittest-explicit",
                kind="unit",
                framework=framework,
                command="python",
                args=args,
                working_dir=working_dir,
            )
        if framework == TestFramework.VITEST:
            args = ["--no-install", "vitest", "run", target] if target else ["--no-install", "vitest", "run"]
            return self._validated_check(
                name="vitest-explicit",
                kind="unit",
                framework=framework,
                command="npx",
                args=args,
                working_dir=working_dir,
            )
        if framework == TestFramework.JEST:
            args = ["--no-install", "jest", target] if target else ["--no-install", "jest"]
            return self._validated_check(
                name="jest-explicit",
                kind="unit",
                framework=framework,
                command="npx",
                args=args,
                working_dir=working_dir,
            )
        if framework == TestFramework.NODE_TEST:
            args = ["--test", target] if target else ["--test"]
            return self._validated_check(
                name="node-test-explicit",
                kind="unit",
                framework=framework,
                command="node",
                args=args,
                working_dir=working_dir,
            )
        if framework == TestFramework.NPM_TEST:
            return self._validated_check(
                name="npm-test-explicit",
                kind="unit",
                framework=framework,
                command="npm",
                args=["test"],
                working_dir=working_dir,
            )
        if framework == TestFramework.VITE_BUILD:
            return self._validated_check(
                name="vite-build-explicit",
                kind="build",
                framework=framework,
                command="npx",
                args=["--no-install", "vite", "build"],
                working_dir=working_dir,
            )
        raise TestFrameworkNotFoundError(f"Unsupported test framework: {framework.value}")

    def _apply_target_to_check(self, check: TestCommandSpec, target: str) -> TestCommandSpec:
        if check.framework == TestFramework.PYTEST:
            args = ["-m", "pytest", "-v", target]
        elif check.framework == TestFramework.UNITTEST:
            args = ["-m", "unittest", target, "-v"]
        elif check.framework == TestFramework.VITEST:
            args = ["--no-install", "vitest", "run", target]
        elif check.framework == TestFramework.JEST:
            args = ["--no-install", "jest", target]
        elif check.framework == TestFramework.NODE_TEST:
            args = ["--test", target]
        else:
            return check

        return self._validated_check(
            name=check.name,
            kind=check.kind,
            framework=check.framework,
            command=check.command,
            args=args,
            working_dir=check.working_dir,
        )

    def _validate_project_id(self, project_id: str) -> None:
        try:
            self.filesystem._validate_workspace_id(project_id)
        except InvalidWorkspaceError as exc:
            raise InvalidProjectIdError(
                f"Invalid project ID '{project_id}': {exc.message}",
                details={"project_id": project_id},
            ) from exc
        self.terminal_manager.docker_manager.validate_project_id(project_id)

    def _validate_retry_attempt(self, retry_attempt: int) -> None:
        if isinstance(retry_attempt, bool) or not isinstance(retry_attempt, int) or retry_attempt < 0:
            raise ValueError("retry_attempt must be a non-negative integer")
        if retry_attempt > self.max_retries:
            raise RetryLimitExceededError(
                f"Retry attempt {retry_attempt} exceeds max_retries limit of {self.max_retries}",
                details={"retry_attempt": retry_attempt, "max_retries": self.max_retries},
            )

    def _resolve_timeout(self, timeout_seconds: int | None) -> int:
        if timeout_seconds is None:
            return self.default_timeout_seconds
        if (
            isinstance(timeout_seconds, bool)
            or not isinstance(timeout_seconds, int)
            or not (1 <= timeout_seconds <= MAX_EXECUTION_TIMEOUT_SECONDS)
        ):
            raise ValueError(
                f"timeout_seconds must be between 1 and {MAX_EXECUTION_TIMEOUT_SECONDS}"
            )
        return timeout_seconds

    def _validate_target_path(self, project_id: str, target: str | None) -> str | None:
        if target is None:
            return None
        ws_root = self.filesystem.get_workspace_path(project_id)
        try:
            resolved_target, rel_posix = self.filesystem._resolve_workspace_path(
                ws_root,
                target,
                allow_root=False,
                allow_internal=False,
            )
            self.filesystem._check_ancestors_for_symlink_escape(ws_root, resolved_target, rel_posix)
            if resolved_target.is_symlink():
                self.filesystem._ensure_symlink_safe(ws_root, resolved_target, rel_posix)
        except (PathSecurityError, WorkspacePermissionError):
            raise
        except FilesystemError as exc:
            raise TestDiscoveryError(
                f"Invalid test target '{target}': {exc.message}",
                details={"target": target, **exc.details},
            ) from exc
        return rel_posix

    def _list_workspace_entries(self, project_id: str) -> list[dict[str, Any]]:
        try:
            listing = self.filesystem.list_files(project_id, "", recursive=True)
            return list(listing.get("entries", []))
        except WorkspaceNotFoundError:
            raise
        except (PathSecurityError, WorkspacePermissionError):
            raise
        except FilesystemError as exc:
            raise TestDiscoveryError(
                f"Unable to inspect workspace '{project_id}': {exc.message}",
                details={"project_id": project_id, **exc.details},
            ) from exc

    def _read_text_safe(self, project_id: str, rel_path: str) -> str | None:
        try:
            return str(self.filesystem.read_file(project_id, rel_path)["content"])
        except (WorkspaceFileNotFoundError, FilesystemError):
            return None

    def _read_package_json(self, project_id: str, file_paths: set[str]) -> dict[str, Any]:
        if "package.json" not in file_paths:
            return {}
        raw = self._read_text_safe(project_id, "package.json")
        if not raw:
            return {}
        try:
            parsed = json.loads(raw)
            return parsed if isinstance(parsed, dict) else {}
        except json.JSONDecodeError:
            return {}

    @staticmethod
    def _collect_npm_dependencies(pkg_data: dict[str, Any]) -> set[str]:
        deps: set[str] = set()
        for key in ("dependencies", "devDependencies", "peerDependencies"):
            section = pkg_data.get(key)
            if isinstance(section, dict):
                deps.update(str(k).lower() for k in section)
        return deps

    @staticmethod
    def _collect_npm_scripts(pkg_data: dict[str, Any]) -> dict[str, str]:
        scripts = pkg_data.get("scripts")
        if not isinstance(scripts, dict):
            return {}
        return {str(k): str(v) for k, v in scripts.items()}

    def _pyproject_mentions_pytest(self, project_id: str, file_paths: set[str]) -> bool:
        if "pyproject.toml" not in file_paths:
            return False
        content = self._read_text_safe(project_id, "pyproject.toml") or ""
        return "pytest" in content.lower()

    def _has_pytest_signal(
        self, project_id: str, file_paths: set[str], py_tests: list[str]
    ) -> bool:
        if file_paths & {"pytest.ini", "conftest.py"}:
            return True
        for cfg in ("pyproject.toml", "requirements.txt", "requirements-dev.txt", "setup.cfg"):
            if cfg in file_paths:
                content = (self._read_text_safe(project_id, cfg) or "").lower()
                if "pytest" in content:
                    return True
        for test_path in py_tests[:25]:
            content = (self._read_text_safe(project_id, test_path) or "").lower()
            if "import pytest" in content or "from pytest" in content:
                return True
            if re.search(r"^\s*(async\s+)?def\s+test_", content, flags=re.MULTILINE):
                return True
        return False

    def _has_unittest_signal(self, project_id: str, py_tests: list[str]) -> bool:
        for test_path in py_tests[:25]:
            content = self._read_text_safe(project_id, test_path) or ""
            if "unittest" in content:
                return True
        return False

    @staticmethod
    def _coerce_framework(framework: TestFramework | str | None) -> TestFramework | None:
        if framework is None:
            return None
        if isinstance(framework, TestFramework):
            return framework
        normalized = framework.strip().lower()
        if normalized in {"", "auto"}:
            return None
        try:
            return TestFramework(normalized)
        except ValueError as exc:
            raise TestFrameworkNotFoundError(
                f"Unknown test framework '{framework}'",
                details={"framework": framework},
            ) from exc

    # ------------------------------------------------------------------
    # Result analysis, output parsing, and AI feedback generation
    # ------------------------------------------------------------------

    def _analyze_execution_result(
        self,
        check: TestCommandSpec,
        exec_res: ExecutionResult,
    ) -> TestResult:
        if exec_res.timed_out or exec_res.status == "TIMEOUT":
            return TestResult(
                execution_id=exec_res.execution_id,
                name=check.name,
                kind=check.kind,
                framework=check.framework,
                command=exec_res.command,
                status=TestStatus.TIMEOUT,
                total=None,
                passed=None,
                failed=None,
                skipped=None,
                counts_known=False,
                exit_code=exec_res.exit_code,
                stdout=exec_res.stdout,
                stderr=exec_res.stderr,
                duration_ms=exec_res.duration_ms,
                timed_out=True,
                infrastructure_error=False,
                error_code="EXECUTION_TIMEOUT",
                error_message=exec_res.stderr or "Test execution timed out",
                executed_at=exec_res.completed_at,
            )

        combined = f"{exec_res.stdout}\n{exec_res.stderr}"
        parsed = _parse_framework_output(check.framework, combined)
        failures = _extract_failures(check.framework, combined)

        if exec_res.exit_code == 0:
            if parsed["counts_known"] and parsed["total"] == parsed["skipped"] and (parsed["total"] or 0) > 0:
                status = TestStatus.SKIPPED
            else:
                status = TestStatus.PASSED
        elif exec_res.status == "ERROR":
            status = TestStatus.ERROR
        elif check.framework == TestFramework.PYTEST and exec_res.exit_code in {2, 3, 4}:
            # pytest exit codes 2/3/4 indicate interrupted/internal/CLI errors rather than normal assertion failure.
            status = TestStatus.ERROR
        else:
            status = TestStatus.FAILED

        return TestResult(
            execution_id=exec_res.execution_id,
            name=check.name,
            kind=check.kind,
            framework=check.framework,
            command=exec_res.command,
            status=status,
            total=parsed["total"],
            passed=parsed["passed"],
            failed=parsed["failed"],
            skipped=parsed["skipped"],
            counts_known=parsed["counts_known"],
            exit_code=exec_res.exit_code,
            stdout=exec_res.stdout,
            stderr=exec_res.stderr,
            duration_ms=exec_res.duration_ms,
            timed_out=False,
            infrastructure_error=False,
            error_message=(
                None
                if status == TestStatus.PASSED
                else (exec_res.stderr.strip() or f"Command exited with code {exec_res.exit_code}")
            ),
            failures=failures,
            executed_at=exec_res.completed_at,
        )

    @staticmethod
    def _make_disallowed_result(check: TestCommandSpec) -> TestResult:
        return TestResult(
            execution_id=uuid4(),
            name=check.name,
            kind=check.kind,
            framework=check.framework,
            command=f"{check.command} {' '.join(check.args)}".strip(),
            status=TestStatus.ERROR,
            counts_known=False,
            exit_code=None,
            stderr=check.disallowed_reason or "Command disallowed by TerminalManager policy",
            duration_ms=0,
            timed_out=False,
            infrastructure_error=True,
            error_code="COMMAND_NOT_ALLOWED",
            error_message=check.disallowed_reason,
            executed_at=datetime.now(UTC),
        )

    @staticmethod
    def _make_infrastructure_error_result(
        check: TestCommandSpec,
        execution_id: UUID,
        exc: Exception,
    ) -> TestResult:
        code = getattr(exc, "code", "EXECUTION_INFRASTRUCTURE_ERROR")
        message = getattr(exc, "message", str(exc))
        return TestResult(
            execution_id=execution_id,
            name=check.name,
            kind=check.kind,
            framework=check.framework,
            command=f"{check.command} {' '.join(check.args)}".strip(),
            status=TestStatus.ERROR,
            counts_known=False,
            exit_code=None,
            stderr=message,
            duration_ms=0,
            timed_out=False,
            infrastructure_error=True,
            error_code=str(code),
            error_message=message,
            executed_at=datetime.now(UTC),
        )

    def _build_no_checks_report(
        self,
        *,
        project_id: str,
        plan: TestPlan,
        retry_attempt: int,
    ) -> TestReport:
        summary = (
            plan.warnings[0]
            if plan.warnings
            else f"No runnable test or build checks discovered for project '{project_id}'."
        )
        feedback = AIFeedbackSummary(
            should_retry=False,
            retry_attempt=retry_attempt,
            max_retries=self.max_retries,
            remaining_retries=max(0, self.max_retries - retry_attempt),
            retry_exhausted=retry_attempt >= self.max_retries,
            status=TestStatus.ERROR,
            project_type=plan.project_type,
            framework=plan.framework,
            summary=summary,
            error_messages=list(plan.warnings),
            suggested_context=[
                "Add explicit test files and framework configuration before running automated tests."
            ],
        )
        return TestReport(
            project_id=project_id,
            workspace_id=project_id,
            project_type=plan.project_type,
            framework=plan.framework,
            status=TestStatus.ERROR,
            passed_overall=False,
            counts_known=False,
            retry_attempt=retry_attempt,
            max_retries=self.max_retries,
            plan=plan,
            results=[],
            ai_feedback=feedback,
        )

    def _aggregate_report(
        self,
        *,
        project_id: str,
        plan: TestPlan,
        results: list[TestResult],
        retry_attempt: int,
    ) -> TestReport:
        timed_out = any(r.timed_out or r.status == TestStatus.TIMEOUT for r in results)
        infra_error = any(r.infrastructure_error for r in results)

        if infra_error:
            overall_status = TestStatus.ERROR
        elif timed_out:
            overall_status = TestStatus.TIMEOUT
        elif any(r.status == TestStatus.ERROR for r in results):
            overall_status = TestStatus.ERROR
        elif any(r.status == TestStatus.FAILED for r in results):
            overall_status = TestStatus.FAILED
        elif results and all(r.status == TestStatus.SKIPPED for r in results):
            overall_status = TestStatus.SKIPPED
        else:
            overall_status = TestStatus.PASSED

        known_results = [r for r in results if r.counts_known]
        all_known = bool(results) and len(known_results) == len(results)
        if all_known:
            total = sum(r.total or 0 for r in known_results)
            passed = sum(r.passed or 0 for r in known_results)
            failed = sum(r.failed or 0 for r in known_results)
            skipped = sum(r.skipped or 0 for r in known_results)
        else:
            total = passed = failed = skipped = None

        total_duration_ms = sum(r.duration_ms for r in results)
        feedback = self._build_ai_feedback(
            plan=plan,
            results=results,
            overall_status=overall_status,
            infra_error=infra_error,
            retry_attempt=retry_attempt,
        )

        return TestReport(
            project_id=project_id,
            workspace_id=project_id,
            project_type=plan.project_type,
            framework=plan.framework,
            status=overall_status,
            passed_overall=overall_status == TestStatus.PASSED,
            total=total,
            passed=passed,
            failed=failed,
            skipped=skipped,
            counts_known=all_known,
            total_duration_ms=total_duration_ms,
            timed_out=timed_out,
            infrastructure_error=infra_error,
            retry_attempt=retry_attempt,
            max_retries=self.max_retries,
            plan=plan,
            results=results,
            ai_feedback=feedback,
        )

    def _build_ai_feedback(
        self,
        *,
        plan: TestPlan,
        results: list[TestResult],
        overall_status: TestStatus,
        infra_error: bool,
        retry_attempt: int,
    ) -> AIFeedbackSummary:
        all_failures: list[TestFailureDetail] = []
        error_messages: list[str] = []
        output_chunks: list[str] = []

        for r in results:
            all_failures.extend(r.failures)
            if r.error_message:
                error_messages.append(f"[{r.name}] {r.error_message}")
            if r.stdout:
                output_chunks.append(f"=== {r.name} stdout ===\n{r.stdout.strip()}")
            if r.stderr:
                output_chunks.append(f"=== {r.name} stderr ===\n{r.stderr.strip()}")

        failed_tests = list(dict.fromkeys(f.test_name for f in all_failures))
        combined_output = "\n\n".join(output_chunks)
        if len(combined_output) > self.feedback_output_chars:
            combined_output = (
                combined_output[: self.feedback_output_chars]
                + f"\n...[truncated at {self.feedback_output_chars} chars]"
            )

        remaining_retries = max(0, self.max_retries - retry_attempt)
        retry_exhausted = retry_attempt >= self.max_retries
        should_retry = (
            overall_status in {TestStatus.FAILED, TestStatus.TIMEOUT}
            and not infra_error
            and not retry_exhausted
        )

        suggested_context: list[str] = []
        if infra_error:
            suggested_context.append(
                "Execution infrastructure error occurred; inspect Docker container availability before modifying source code."
            )
        elif overall_status == TestStatus.TIMEOUT:
            suggested_context.append(
                "Test execution timed out; inspect infinite loops, blocking I/O, or long-running fixtures."
            )
        elif failed_tests:
            suggested_context.append(
                f"Inspect failing test(s): {', '.join(failed_tests[:10])}."
            )
            files = sorted({f.file_path for f in all_failures if f.file_path})
            if files:
                suggested_context.append(f"Relevant test file(s): {', '.join(files[:10])}.")
        elif overall_status in {TestStatus.FAILED, TestStatus.ERROR}:
            suggested_context.append(
                "Review stderr and exit codes to diagnose syntax, import, or configuration errors."
            )

        if overall_status == TestStatus.PASSED:
            summary = f"All executed checks passed using {plan.framework.value}."
        elif infra_error:
            summary = f"Execution infrastructure error interrupted {plan.framework.value} checks."
        elif overall_status == TestStatus.TIMEOUT:
            summary = f"Checks timed out while running {plan.framework.value}."
        else:
            summary = (
                f"Checks finished with status {overall_status.value} "
                f"({len(failed_tests)} parsed failure(s))."
            )

        return AIFeedbackSummary(
            should_retry=should_retry,
            retry_attempt=retry_attempt,
            max_retries=self.max_retries,
            remaining_retries=remaining_retries,
            retry_exhausted=retry_exhausted,
            status=overall_status,
            project_type=plan.project_type,
            framework=plan.framework,
            summary=summary,
            failed_tests=failed_tests,
            failures=all_failures,
            error_messages=error_messages,
            relevant_output=combined_output,
            suggested_context=suggested_context,
        )


# ----------------------------------------------------------------------
# Path & output parsing helpers
# ----------------------------------------------------------------------


def _is_ignored_path(rel_posix: str) -> bool:
    parts = PurePosixPath(rel_posix).parts
    return any(part in _IGNORED_DIR_NAMES for part in parts)


def _is_integration_path(rel_posix: str) -> bool:
    lower = rel_posix.lower()
    return any(hint in lower for hint in _INTEGRATION_HINTS)


def _parse_framework_output(framework: TestFramework, output: str) -> dict[str, Any]:
    """Parse test counts from runner output; never invent counts if unparseable."""
    if framework == TestFramework.PYTEST:
        return _parse_pytest_counts(output)
    if framework == TestFramework.UNITTEST:
        return _parse_unittest_counts(output)
    if framework == TestFramework.VITEST:
        return _parse_vitest_counts(output)
    if framework == TestFramework.JEST:
        return _parse_jest_counts(output)
    if framework == TestFramework.NODE_TEST:
        return _parse_node_test_counts(output)
    return {"counts_known": False, "total": None, "passed": None, "failed": None, "skipped": None}


def _parse_pytest_counts(output: str) -> dict[str, Any]:
    # Matches pytest summary lines such as:
    # "=== 3 passed, 1 failed, 1 skipped in 0.42s ===" or "no tests ran in 0.01s"
    if re.search(r"\bno tests ran in\b", output):
        return {"counts_known": True, "total": 0, "passed": 0, "failed": 0, "skipped": 0}

    summary_lines = [
        line
        for line in output.splitlines()
        if re.search(r"\bin\s+\d+(\.\d+)?s\b", line)
        and re.search(r"\b(passed|failed|skipped|errors?|xfailed|xpassed)\b", line)
    ]
    if not summary_lines:
        return {"counts_known": False, "total": None, "passed": None, "failed": None, "skipped": None}

    line = summary_lines[-1]

    def _extract(pattern: str) -> int:
        match = re.search(pattern, line)
        return int(match.group(1)) if match else 0

    passed = _extract(r"(\d+)\s+passed") + _extract(r"(\d+)\s+xpassed")
    failed = _extract(r"(\d+)\s+failed") + _extract(r"(\d+)\s+errors?")
    skipped = _extract(r"(\d+)\s+skipped") + _extract(r"(\d+)\s+xfailed")
    total = passed + failed + skipped
    return {
        "counts_known": True,
        "total": total,
        "passed": passed,
        "failed": failed,
        "skipped": skipped,
    }


def _parse_unittest_counts(output: str) -> dict[str, Any]:
    ran_match = re.search(r"Ran\s+(\d+)\s+tests?\s+in\s+\d+(?:\.\d+)?s", output)
    if not ran_match:
        return {"counts_known": False, "total": None, "passed": None, "failed": None, "skipped": None}

    total = int(ran_match.group(1))
    failures = 0
    errors = 0
    skipped = 0

    fail_match = re.search(r"failures=(\d+)", output)
    err_match = re.search(r"errors=(\d+)", output)
    skip_match = re.search(r"skipped=(\d+)", output)
    if fail_match:
        failures = int(fail_match.group(1))
    if err_match:
        errors = int(err_match.group(1))
    if skip_match:
        skipped = int(skip_match.group(1))

    if not re.search(r"^(OK|FAILED)\b", output, flags=re.MULTILINE):
        return {"counts_known": False, "total": None, "passed": None, "failed": None, "skipped": None}

    failed = failures + errors
    passed = max(0, total - failed - skipped)
    return {
        "counts_known": True,
        "total": total,
        "passed": passed,
        "failed": failed,
        "skipped": skipped,
    }


def _parse_vitest_counts(output: str) -> dict[str, Any]:
    # Matches "Tests  1 failed | 4 passed | 1 skipped (6)" or "Tests  4 passed (4)"
    match = re.search(r"^\s*Tests\s+(.+)\((\d+)\)\s*$", output, flags=re.MULTILINE)
    if not match:
        return {"counts_known": False, "total": None, "passed": None, "failed": None, "skipped": None}
    body, total_str = match.group(1), match.group(2)

    def _extract(label: str) -> int:
        m = re.search(rf"(\d+)\s+{label}\b", body)
        return int(m.group(1)) if m else 0

    return {
        "counts_known": True,
        "total": int(total_str),
        "passed": _extract("passed"),
        "failed": _extract("failed"),
        "skipped": _extract("skipped") + _extract("todo"),
    }


def _parse_jest_counts(output: str) -> dict[str, Any]:
    match = re.search(r"^\s*Tests:\s+(.+)$", output, flags=re.MULTILINE)
    if not match:
        return {"counts_known": False, "total": None, "passed": None, "failed": None, "skipped": None}
    body = match.group(1)
    total_match = re.search(r"(\d+)\s+total\b", body)
    if not total_match:
        return {"counts_known": False, "total": None, "passed": None, "failed": None, "skipped": None}

    def _extract(label: str) -> int:
        m = re.search(rf"(\d+)\s+{label}\b", body)
        return int(m.group(1)) if m else 0

    return {
        "counts_known": True,
        "total": int(total_match.group(1)),
        "passed": _extract("passed"),
        "failed": _extract("failed"),
        "skipped": _extract("skipped") + _extract("pending") + _extract("todo"),
    }


def _parse_node_test_counts(output: str) -> dict[str, Any]:
    tests_m = re.search(r"^#\s+tests\s+(\d+)\s*$", output, flags=re.MULTILINE)
    pass_m = re.search(r"^#\s+pass\s+(\d+)\s*$", output, flags=re.MULTILINE)
    fail_m = re.search(r"^#\s+fail\s+(\d+)\s*$", output, flags=re.MULTILINE)
    skip_m = re.search(r"^#\s+skipped\s+(\d+)\s*$", output, flags=re.MULTILINE)
    if not (tests_m and pass_m and fail_m):
        return {"counts_known": False, "total": None, "passed": None, "failed": None, "skipped": None}
    return {
        "counts_known": True,
        "total": int(tests_m.group(1)),
        "passed": int(pass_m.group(1)),
        "failed": int(fail_m.group(1)),
        "skipped": int(skip_m.group(1)) if skip_m else 0,
    }


def _extract_failures(framework: TestFramework, output: str) -> list[TestFailureDetail]:
    failures: list[TestFailureDetail] = []
    if framework == TestFramework.PYTEST:
        for match in re.finditer(
            r"^(?:FAILED|ERROR)\s+([^\s:]+)::([^\s-]+)(?:\s+-\s+(.*))?$",
            output,
            flags=re.MULTILINE,
        ):
            file_path, test_name, msg = match.group(1), match.group(2), (match.group(3) or "").strip()
            failures.append(
                TestFailureDetail(
                    test_name=test_name,
                    file_path=file_path,
                    error_message=msg or "Test failed",
                )
            )
    elif framework == TestFramework.UNITTEST:
        for match in re.finditer(
            r"^(?:FAIL|ERROR):\s+([^\s]+)\s+\(([^)]+)\)",
            output,
            flags=re.MULTILINE,
        ):
            failures.append(
                TestFailureDetail(
                    test_name=match.group(1),
                    file_path=match.group(2),
                    error_message="unittest failure",
                )
            )
    elif framework == TestFramework.VITEST:
        for match in re.finditer(
            r"^\s*FAIL\s+([^\s>]+)\s*>\s*(.+)$",
            output,
            flags=re.MULTILINE,
        ):
            failures.append(
                TestFailureDetail(
                    test_name=match.group(2).strip(),
                    file_path=match.group(1).strip(),
                    error_message="Vitest failure",
                )
            )
    elif framework == TestFramework.JEST:
        for match in re.finditer(
            r"^\s*●\s+(.+)$",
            output,
            flags=re.MULTILINE,
        ):
            title = match.group(1).strip()
            if title:
                failures.append(
                    TestFailureDetail(
                        test_name=title,
                        error_message="Jest failure",
                    )
                )
    return failures


# Prevent pytest from collecting domain models/enums whose names begin with "Test"
for _non_test_cls in (
    TestFramework,
    TestStatus,
    TestingError,
    TestDiscoveryError,
    TestFrameworkNotFoundError,
    TestExecutionError,
    TestCommandSpec,
    TestPlan,
    TestFailureDetail,
    TestResult,
    TestReport,
    TestingManager,
):
    setattr(_non_test_cls, "__test__", False)
