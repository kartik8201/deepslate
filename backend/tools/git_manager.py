"""Narrowly scoped, hardened Git repository manager for DEEPSLATE Phase 5.

Provides project-isolated Git initialization, status inspection, commits,
checkpoints, history, diffs, branch management, and explicitly authorized
checkpoint restoration while disabling hooks, external helpers, symlinks, and
remote/network protocols.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable
import configparser
from dataclasses import dataclass
from datetime import UTC, datetime
from fnmatch import fnmatch
import os
from pathlib import Path, PurePosixPath
import re
import shutil
import stat
import subprocess
import sys
import threading
from typing import Any, Literal
from uuid import uuid4

from pydantic import BaseModel, Field

from backend.tools.filesystem import (
    INTERNAL_METADATA_DIR,
    FilesystemError,
    FilesystemManager,
    InvalidWorkspaceError,
    PathSecurityError,
    SymlinkEscapeError,
    WorkspaceNotFoundError,
)

DEFAULT_GIT_TIMEOUT_SECONDS = 30
DEFAULT_BRANCH_NAME = "main"
DEFAULT_AUTHOR_NAME = "DEEPSLATE"
DEFAULT_AUTHOR_EMAIL = "deepslate@local"
CHECKPOINT_TAG_PREFIX = "checkpoint/"
BACKUP_TAG_PREFIX = "deepslate-backup/"

_ALLOWED_GIT_SUBCOMMANDS: frozenset[str] = frozenset(
    {
        "init",
        "status",
        "add",
        "commit",
        "log",
        "rev-parse",
        "show",
        "diff",
        "branch",
        "switch",
        "checkout",
        "reset",
        "clean",
        "config",
        "tag",
    }
)

_FORBIDDEN_GIT_SUBCOMMANDS: frozenset[str] = frozenset(
    {
        "clone",
        "fetch",
        "pull",
        "push",
        "remote",
        "submodule",
        "daemon",
        "upload-pack",
        "receive-pack",
        "credential",
        "filter-branch",
    }
)

_BRANCH_NAME_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._/-]{0,127}$")
_REF_NAME_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._/-]{0,199}$")
_SAFE_SLUG_PATTERN = re.compile(r"[^A-Za-z0-9._-]+")

_EXCLUDE_BLOCK_START = "# BEGIN DEEPSLATE MANAGED EXCLUDES"
_EXCLUDE_BLOCK_END = "# END DEEPSLATE MANAGED EXCLUDES"
_GIT_EXCLUDED_PATTERNS: tuple[str, ...] = (
    f"{INTERNAL_METADATA_DIR}/",
    ".env",
    ".env.*",
    "*.env",
    "!.env.example",
    "!.env.sample",
    "!.env.template",
    "*.pem",
    "*.key",
    "*.p12",
    "*.pfx",
    "*.p8",
    "*.jks",
    "*.keystore",
    "*.ppk",
    "*.kdbx",
    "id_rsa",
    "id_ed25519",
    "id_ecdsa",
    "id_dsa",
    "credentials.json",
    "service-account.json",
    "service_account.json",
    "*credentials*.json",
    "*secret*.json",
    "*secret*.yaml",
    "*secret*.yml",
    "*secret*.toml",
    ".npmrc",
    ".pypirc",
    ".netrc",
    ".htpasswd",
    ".dockercfg",
    "kubeconfig",
    "node_modules/",
    ".venv/",
    "venv/",
    "__pycache__/",
    ".pytest_cache/",
    ".mypy_cache/",
    ".ruff_cache/",
)
_SENSITIVE_FILE_NAMES: frozenset[str] = frozenset(
    {
        ".env",
        ".npmrc",
        ".pypirc",
        ".netrc",
        ".htpasswd",
        ".dockercfg",
        "id_rsa",
        "id_ed25519",
        "id_ecdsa",
        "id_dsa",
        "credentials.json",
        "service-account.json",
        "service_account.json",
        "secrets.json",
        "secrets.yaml",
        "secrets.yml",
        "secrets.toml",
        "kubeconfig",
    }
)
_SENSITIVE_FILE_GLOBS: tuple[str, ...] = (
    "*.env",
    "*.pem",
    "*.key",
    "*.p12",
    "*.pfx",
    "*.p8",
    "*.jks",
    "*.keystore",
    "*.ppk",
    "*.kdbx",
    "*.secret",
    "*.secrets",
    "*credentials*.json",
    "*secret*.json",
    "*secret*.yaml",
    "*secret*.yml",
    "*secret*.toml",
)
_SAFE_ENV_TEMPLATES: frozenset[str] = frozenset(
    {".env.example", ".env.sample", ".env.template"}
)
_ALLOWED_CORE_CONFIG_KEYS: frozenset[str] = frozenset(
    {
        "repositoryformatversion",
        "filemode",
        "bare",
        "logallrefupdates",
        "ignorecase",
        "precomposeunicode",
        "symlinks",
        "fsmonitor",
        "hookspath",
        "autocrlf",
        "eol",
        "quotepath",
    }
)


@dataclass(frozen=True)
class GitCommandOutput:
    """Raw output from a single scoped Git invocation."""

    returncode: int
    stdout: str
    stderr: str


GitCommandRunner = Callable[[list[str], Path, dict[str, str], int], GitCommandOutput]


class GitError(Exception):
    """Base exception raised by :class:`GitManager`."""

    def __init__(
        self,
        message: str,
        *,
        code: str = "GIT_ERROR",
        details: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.details = details or {}


class GitUnavailableError(GitError):
    """Raised when the Git executable is missing or cannot run."""

    def __init__(
        self,
        message: str = "Git executable is not available",
        *,
        details: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(message, code="GIT_UNAVAILABLE", details=details)


class GitRepositoryNotFoundError(GitError):
    """Raised when a workspace has not been initialized as a Git repository."""

    def __init__(
        self,
        message: str,
        *,
        details: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(message, code="GIT_REPO_NOT_FOUND", details=details)


class InvalidGitReferenceError(GitError, ValueError):
    """Raised when a Git branch name, tag, or commit reference is invalid or missing."""

    def __init__(
        self,
        message: str,
        *,
        details: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(message, code="INVALID_GIT_REFERENCE", details=details)


class UncommittedChangesError(GitError):
    """Raised when an operation would affect uncommitted changes without consent."""

    def __init__(
        self,
        message: str,
        *,
        details: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(message, code="UNCOMMITTED_CHANGES", details=details)


class RollbackAuthorizationError(GitError, PermissionError):
    """Raised when checkpoint restoration is attempted without explicit authorization."""

    def __init__(
        self,
        message: str = "Checkpoint rollback requires explicit authorization",
        *,
        details: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(message, code="ROLLBACK_AUTHORIZATION_REQUIRED", details=details)


class GitOperationError(GitError):
    """Raised when a validated Git operation fails during execution."""

    def __init__(
        self,
        message: str,
        *,
        code: str = "GIT_OPERATION_FAILED",
        details: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(message, code=code, details=details)


class GitChangedFile(BaseModel):
    """Changed file entry reported by ``git status``."""

    path: str
    index_status: str
    worktree_status: str
    change_type: Literal["added", "modified", "deleted", "renamed", "copied", "untracked", "conflicted"]


class GitRepoInfo(BaseModel):
    """Metadata returned when initializing or inspecting a project Git repository."""

    project_id: str
    workspace_id: str
    initialized: bool
    already_initialized: bool = False
    default_branch: str
    head_commit: str | None = None


class GitStatusResult(BaseModel):
    """Structured repository status summary."""

    project_id: str
    workspace_id: str
    branch: str
    head_commit: str | None = None
    is_clean: bool
    staged_files: list[str] = Field(default_factory=list)
    modified_files: list[str] = Field(default_factory=list)
    untracked_files: list[str] = Field(default_factory=list)
    deleted_files: list[str] = Field(default_factory=list)
    changed_files: list[GitChangedFile] = Field(default_factory=list)


class GitCommitInfo(BaseModel):
    """Metadata describing a single Git commit."""

    commit_hash: str
    short_hash: str
    author_name: str
    author_email: str
    committed_at: datetime
    message: str


class GitCommitResult(BaseModel):
    """Structured outcome from creating a commit."""

    project_id: str
    workspace_id: str
    created: bool
    commit_hash: str | None = None
    short_hash: str | None = None
    branch: str
    message: str
    changed_files: list[str] = Field(default_factory=list)
    committed_at: datetime | None = None


class GitCheckpointResult(BaseModel):
    """Structured outcome from creating an automatic checkpoint."""

    checkpoint_id: str
    project_id: str
    workspace_id: str
    tag: str
    commit_hash: str
    short_hash: str
    branch: str
    created_new_commit: bool
    message: str
    created_at: datetime


class GitDiffResult(BaseModel):
    """Structured diff result for a repository or single file."""

    project_id: str
    workspace_id: str
    path: str | None = None
    base_ref: str | None = None
    target_ref: str | None = None
    staged: bool = False
    has_changes: bool
    files_changed: list[str] = Field(default_factory=list)
    diff_text: str = ""


class GitBranchResult(BaseModel):
    """Structured outcome from creating or switching a branch."""

    project_id: str
    workspace_id: str
    branch: str
    previous_branch: str | None = None
    head_commit: str | None = None
    created: bool = False
    switched: bool = False


class GitRestoreResult(BaseModel):
    """Structured outcome from restoring a repository to a validated checkpoint."""

    project_id: str
    workspace_id: str
    target_ref: str
    restored_commit_hash: str
    previous_commit_hash: str | None = None
    backup_tag: str | None = None
    discarded_changes: bool = False
    restored_at: datetime


class GitManager:
    """Thread-safe, async-friendly Git manager scoped strictly to project workspaces."""

    def __init__(
        self,
        *,
        filesystem_manager: FilesystemManager | None = None,
        workspaces_dir: str | Path | None = None,
        git_executable: str | None = None,
        command_runner: GitCommandRunner | None = None,
        command_timeout_seconds: int = DEFAULT_GIT_TIMEOUT_SECONDS,
        author_name: str = DEFAULT_AUTHOR_NAME,
        author_email: str = DEFAULT_AUTHOR_EMAIL,
    ) -> None:
        if command_timeout_seconds <= 0:
            raise ValueError("command_timeout_seconds must be positive")
        self.filesystem = filesystem_manager or FilesystemManager(
            workspaces_dir=workspaces_dir
        )
        self._git_executable = git_executable
        self._command_runner = command_runner or self._default_command_runner
        self.command_timeout_seconds = command_timeout_seconds
        self.author_name = author_name
        self.author_email = author_email
        self._locks_guard = threading.Lock()
        self._project_locks: dict[str, threading.RLock] = {}

    # ------------------------------------------------------------------
    # Synchronous public API
    # ------------------------------------------------------------------

    def init_repo(
        self,
        project_id: str,
        *,
        default_branch: str = DEFAULT_BRANCH_NAME,
    ) -> GitRepoInfo:
        """Initialize a hardened Git repository inside the project's workspace."""
        branch = self._validate_branch_name(default_branch)
        with self._project_lock(project_id):
            ws_root = self._resolve_workspace(project_id)
            git_dir = ws_root / ".git"
            if _is_symlink_or_junction(git_dir):
                raise SymlinkEscapeError(
                    "Workspace '.git' entry cannot be a symbolic link",
                    details={"project_id": project_id},
                )

            already_initialized = self._is_git_repo(ws_root)
            if already_initialized:
                self._validate_repo_security(ws_root, project_id=project_id)
            if not already_initialized:
                res = self._run_git(ws_root, ["init", "-b", branch])
                if res.returncode != 0:
                    # Fallback for older Git versions lacking `init -b`.
                    fallback = self._run_git(ws_root, ["init"])
                    if fallback.returncode != 0:
                        raise GitOperationError(
                            f"Failed to initialize Git repository: {fallback.stderr.strip() or res.stderr.strip()}",
                            details={"project_id": project_id},
                        )
                    self._run_git(ws_root, ["symbolic-ref", "HEAD", f"refs/heads/{branch}"])

            self._harden_repo_config(ws_root)
            self._ensure_internal_exclude(ws_root)
            head_commit = self._resolve_head_commit_or_none(ws_root)
            active_branch = self._get_current_branch_name(ws_root) or branch

            return GitRepoInfo(
                project_id=project_id,
                workspace_id=project_id,
                initialized=True,
                already_initialized=already_initialized,
                default_branch=active_branch,
                head_commit=head_commit,
            )

    def get_status(self, project_id: str) -> GitStatusResult:
        """Return structured working tree and staging status for a project repository."""
        with self._project_lock(project_id):
            ws_root = self._require_repo(project_id)
            res = self._run_git(ws_root, ["status", "--porcelain=v1", "-uall", "-z", "-b"])
            if res.returncode != 0:
                raise GitOperationError(
                    f"Failed to inspect Git status: {res.stderr.strip()}",
                    details={"project_id": project_id},
                )

            branch, changed_files = _parse_porcelain_z_status(res.stdout)
            staged = [f.path for f in changed_files if f.index_status not in {" ", "?"}]
            modified = [
                f.path
                for f in changed_files
                if f.worktree_status == "M" or f.index_status == "M"
            ]
            untracked = [f.path for f in changed_files if f.change_type == "untracked"]
            deleted = [f.path for f in changed_files if f.change_type == "deleted"]

            return GitStatusResult(
                project_id=project_id,
                workspace_id=project_id,
                branch=branch or self._get_current_branch_name(ws_root) or DEFAULT_BRANCH_NAME,
                head_commit=self._resolve_head_commit_or_none(ws_root),
                is_clean=len(changed_files) == 0,
                staged_files=sorted(set(staged)),
                modified_files=sorted(set(modified)),
                untracked_files=sorted(set(untracked)),
                deleted_files=sorted(set(deleted)),
                changed_files=changed_files,
            )

    def get_changed_files(self, project_id: str) -> list[GitChangedFile]:
        """Return the list of changed and untracked files in the project repository."""
        return self.get_status(project_id).changed_files

    def create_commit(
        self,
        project_id: str,
        message: str,
        *,
        paths: list[str] | None = None,
        stage_all: bool = True,
        allow_empty: bool = False,
        author_name: str | None = None,
        author_email: str | None = None,
    ) -> GitCommitResult:
        """Stage validated workspace changes and create a Git commit."""
        clean_msg = self._validate_commit_message(message)
        with self._project_lock(project_id):
            ws_root = self._require_repo(project_id)
            self._ensure_internal_exclude(ws_root)

            if paths is not None:
                validated_paths = [self._validate_repo_relative_path(ws_root, p) for p in paths]
                if not validated_paths:
                    raise GitOperationError("At least one valid path is required when paths is provided")
                for rel_p in validated_paths:
                    if _is_sensitive_git_path(rel_p):
                        raise GitOperationError(
                            f"Refusing to commit sensitive file '{rel_p}'",
                            code="SENSITIVE_FILE_EXCLUDED",
                            details={"path": rel_p},
                        )
                add_res = self._run_git(ws_root, ["add", "--", *validated_paths])
                if add_res.returncode != 0:
                    raise GitOperationError(
                        f"Failed to stage files: {add_res.stderr.strip()}",
                        details={"paths": validated_paths},
                    )
            elif stage_all:
                add_res = self._run_git(ws_root, ["add", "-A", "--", "."])
                if add_res.returncode != 0:
                    raise GitOperationError(f"Failed to stage changes: {add_res.stderr.strip()}")

            staged_check = self._run_git(ws_root, ["diff", "--cached", "--name-only", "-z"])
            if staged_check.returncode == 0 and staged_check.stdout:
                for staged_path in staged_check.stdout.split("\x00"):
                    if staged_path and _is_sensitive_git_path(staged_path):
                        self._run_git(ws_root, ["reset", "-q", "HEAD", "--", staged_path])
                        raise GitOperationError(
                            f"Refusing to commit staged sensitive file '{staged_path}'",
                            code="SENSITIVE_FILE_EXCLUDED",
                            details={"path": staged_path},
                        )

            status_before = self.get_status(project_id)
            if not status_before.staged_files and not allow_empty:
                raise GitOperationError(
                    "No staged changes to commit",
                    code="NOTHING_TO_COMMIT",
                    details={"project_id": project_id},
                )

            name = _validate_git_identity(author_name or self.author_name, field="author_name")
            email = _validate_git_identity(author_email or self.author_email, field="author_email")
            commit_args = [
                "-c",
                f"user.name={name}",
                "-c",
                f"user.email={email}",
                "commit",
                "-m",
                clean_msg,
            ]
            if allow_empty:
                commit_args.append("--allow-empty")

            commit_res = self._run_git(ws_root, commit_args)
            if commit_res.returncode != 0:
                raise GitOperationError(
                    f"Failed to create commit: {commit_res.stderr.strip() or commit_res.stdout.strip()}",
                    details={"project_id": project_id},
                )

            head = self.get_current_commit(project_id)
            if head is None:
                raise GitOperationError("Commit succeeded but HEAD could not be resolved")

            return GitCommitResult(
                project_id=project_id,
                workspace_id=project_id,
                created=True,
                commit_hash=head.commit_hash,
                short_hash=head.short_hash,
                branch=self._get_current_branch_name(ws_root) or DEFAULT_BRANCH_NAME,
                message=head.message,
                changed_files=status_before.staged_files,
                committed_at=head.committed_at,
            )

    def create_checkpoint(
        self,
        project_id: str,
        label: str = "auto",
        *,
        description: str | None = None,
        allow_clean: bool = True,
    ) -> GitCheckpointResult:
        """Create an automatic checkpoint commit (if dirty) and immutable checkpoint tag."""
        slug = _sanitize_slug(label)
        with self._project_lock(project_id):
            ws_root = self._require_repo(project_id)
            status = self.get_status(project_id)
            created_new_commit = False

            commit_message = f"chore(checkpoint): {label.strip()}"
            if description and description.strip():
                commit_message = f"{commit_message}\n\n{description.strip()}"

            if not status.is_clean:
                commit_res = self.create_commit(project_id, commit_message, stage_all=True)
                assert commit_res.commit_hash is not None
                target_hash = commit_res.commit_hash
                short_hash = commit_res.short_hash or target_hash[:7]
                branch = commit_res.branch
                created_new_commit = True
            else:
                if not allow_clean:
                    raise GitOperationError(
                        "Cannot create checkpoint on clean workspace when allow_clean=False",
                        code="NOTHING_TO_COMMIT",
                        details={"project_id": project_id},
                    )
                head = self.get_current_commit(project_id)
                if head is None:
                    commit_res = self.create_commit(
                        project_id,
                        commit_message,
                        stage_all=False,
                        allow_empty=True,
                    )
                    assert commit_res.commit_hash is not None
                    target_hash = commit_res.commit_hash
                    short_hash = commit_res.short_hash or target_hash[:7]
                    branch = commit_res.branch
                    created_new_commit = True
                else:
                    target_hash = head.commit_hash
                    short_hash = head.short_hash
                    branch = status.branch

            now = datetime.now(UTC)
            checkpoint_id = f"{slug}-{now.strftime('%Y%m%d%H%M%S')}-{uuid4().hex[:6]}"
            tag_name = f"{CHECKPOINT_TAG_PREFIX}{checkpoint_id}"
            self._validate_ref_name(tag_name)

            tag_res = self._run_git(ws_root, ["tag", tag_name, target_hash])
            if tag_res.returncode != 0:
                raise GitOperationError(
                    f"Failed to tag checkpoint '{tag_name}': {tag_res.stderr.strip()}",
                    details={"project_id": project_id, "tag": tag_name},
                )

            return GitCheckpointResult(
                checkpoint_id=checkpoint_id,
                project_id=project_id,
                workspace_id=project_id,
                tag=tag_name,
                commit_hash=target_hash,
                short_hash=short_hash,
                branch=branch,
                created_new_commit=created_new_commit,
                message=commit_message,
                created_at=now,
            )

    def get_history(
        self,
        project_id: str,
        *,
        limit: int = 20,
        branch: str | None = None,
    ) -> list[GitCommitInfo]:
        """Retrieve commit history (newest first) for a project repository."""
        if isinstance(limit, bool) or not isinstance(limit, int) or limit < 1 or limit > 500:
            raise ValueError("limit must be an integer between 1 and 500")

        with self._project_lock(project_id):
            ws_root = self._require_repo(project_id)
            ref = self._validate_ref_name(branch) if branch is not None else None

            if ref is None and self._resolve_head_commit_or_none(ws_root) is None:
                return []

            if ref is not None:
                self._resolve_commit_ref(ws_root, ref)

            fmt = "%H%x1f%h%x1f%an%x1f%ae%x1f%aI%x1f%B%x1e"
            args = ["log", f"-n{limit}", f"--format={fmt}"]
            if ref is not None:
                args.append(ref)

            res = self._run_git(ws_root, args)
            if res.returncode != 0:
                raise GitOperationError(
                    f"Failed to retrieve commit history: {res.stderr.strip()}",
                    details={"project_id": project_id},
                )
            return _parse_git_log_records(res.stdout)

    def get_current_commit(self, project_id: str) -> GitCommitInfo | None:
        """Return metadata for the current HEAD commit, or ``None`` if no commits exist."""
        with self._project_lock(project_id):
            ws_root = self._require_repo(project_id)
            if self._resolve_head_commit_or_none(ws_root) is None:
                return None
            history = self.get_history(project_id, limit=1)
            return history[0] if history else None

    def get_diff(
        self,
        project_id: str,
        *,
        path: str | None = None,
        base_ref: str | None = None,
        target_ref: str | None = None,
        staged: bool = False,
    ) -> GitDiffResult:
        """Generate a unified diff for the repository or a validated relative file."""
        if staged and (base_ref is not None or target_ref is not None):
            raise ValueError("staged=True cannot be combined with base_ref or target_ref")
        if target_ref is not None and base_ref is None:
            raise ValueError("base_ref must be provided when target_ref is specified")

        with self._project_lock(project_id):
            ws_root = self._require_repo(project_id)
            rel_path = (
                self._validate_repo_relative_path(ws_root, path)
                if path is not None
                else None
            )

            args = ["diff", "--no-ext-diff", "--no-textconv", "--no-color"]
            if staged:
                args.append("--cached")
            if base_ref is not None:
                clean_base = self._validate_ref_name(base_ref)
                self._resolve_commit_ref(ws_root, clean_base)
                args.append(clean_base)
            if target_ref is not None:
                clean_target = self._validate_ref_name(target_ref)
                self._resolve_commit_ref(ws_root, clean_target)
                args.append(clean_target)

            if rel_path is not None:
                args.extend(["--", rel_path])

            diff_res = self._run_git(ws_root, args)
            if diff_res.returncode != 0:
                raise GitOperationError(
                    f"Failed to compute diff: {diff_res.stderr.strip()}",
                    details={"project_id": project_id, "path": rel_path},
                )

            name_args = [args[0], "--name-only", *args[1:]]
            names_res = self._run_git(ws_root, name_args)
            files_changed = (
                [line.strip() for line in names_res.stdout.splitlines() if line.strip()]
                if names_res.returncode == 0
                else []
            )

            return GitDiffResult(
                project_id=project_id,
                workspace_id=project_id,
                path=rel_path,
                base_ref=base_ref,
                target_ref=target_ref,
                staged=staged,
                has_changes=bool(diff_res.stdout.strip()),
                files_changed=files_changed,
                diff_text=diff_res.stdout,
            )

    def create_branch(
        self,
        project_id: str,
        branch_name: str,
        *,
        start_point: str | None = None,
        checkout: bool = False,
    ) -> GitBranchResult:
        """Create a validated branch in the project repository."""
        clean_branch = self._validate_branch_name(branch_name)
        with self._project_lock(project_id):
            ws_root = self._require_repo(project_id)
            if self._resolve_head_commit_or_none(ws_root) is None:
                raise GitOperationError(
                    "Cannot create a branch before the initial commit exists",
                    code="UNBORN_HEAD",
                    details={"project_id": project_id},
                )

            previous_branch = self._get_current_branch_name(ws_root)
            if self._branch_exists(ws_root, clean_branch):
                raise GitOperationError(
                    f"Branch '{clean_branch}' already exists",
                    code="BRANCH_EXISTS",
                    details={"project_id": project_id, "branch": clean_branch},
                )

            start_ref = self._validate_ref_name(start_point) if start_point is not None else None
            if start_ref is not None:
                self._resolve_commit_ref(ws_root, start_ref)

            if checkout:
                status = self.get_status(project_id)
                if not status.is_clean:
                    raise UncommittedChangesError(
                        "Cannot create and switch branches with uncommitted changes present",
                        details={"project_id": project_id, "branch": clean_branch},
                    )
                args = ["checkout", "-b", clean_branch]
                if start_ref is not None:
                    args.append(start_ref)
            else:
                args = ["branch", clean_branch]
                if start_ref is not None:
                    args.append(start_ref)

            res = self._run_git(ws_root, args)
            if res.returncode != 0:
                raise GitOperationError(
                    f"Failed to create branch '{clean_branch}': {res.stderr.strip()}",
                    details={"project_id": project_id, "branch": clean_branch},
                )

            return GitBranchResult(
                project_id=project_id,
                workspace_id=project_id,
                branch=clean_branch,
                previous_branch=previous_branch,
                head_commit=self._resolve_head_commit_or_none(ws_root),
                created=True,
                switched=checkout,
            )

    def switch_branch(
        self,
        project_id: str,
        branch_name: str,
        *,
        discard_uncommitted: bool = False,
        authorized: bool = False,
    ) -> GitBranchResult:
        """Switch to an existing branch without silently discarding uncommitted changes."""
        clean_branch = self._validate_branch_name(branch_name)
        with self._project_lock(project_id):
            ws_root = self._require_repo(project_id)
            if not self._branch_exists(ws_root, clean_branch):
                raise InvalidGitReferenceError(
                    f"Branch '{clean_branch}' does not exist",
                    details={"project_id": project_id, "branch": clean_branch},
                )

            previous_branch = self._get_current_branch_name(ws_root)
            if previous_branch == clean_branch:
                return GitBranchResult(
                    project_id=project_id,
                    workspace_id=project_id,
                    branch=clean_branch,
                    previous_branch=previous_branch,
                    head_commit=self._resolve_head_commit_or_none(ws_root),
                    created=False,
                    switched=False,
                )

            status = self.get_status(project_id)
            if not status.is_clean:
                if not (discard_uncommitted and authorized):
                    raise UncommittedChangesError(
                        "Uncommitted changes prevent branch switch; commit/checkpoint changes "
                        "or explicitly authorize discard_uncommitted=True with authorized=True",
                        details={"project_id": project_id, "branch": clean_branch},
                    )
                self._discard_worktree_changes(ws_root)

            res = self._run_git(ws_root, ["checkout", clean_branch])
            if res.returncode != 0:
                raise GitOperationError(
                    f"Failed to switch to branch '{clean_branch}': {res.stderr.strip()}",
                    details={"project_id": project_id, "branch": clean_branch},
                )

            return GitBranchResult(
                project_id=project_id,
                workspace_id=project_id,
                branch=clean_branch,
                previous_branch=previous_branch,
                head_commit=self._resolve_head_commit_or_none(ws_root),
                created=False,
                switched=True,
            )

    def restore_checkpoint(
        self,
        project_id: str,
        checkpoint_ref: str,
        *,
        authorized: bool = False,
        discard_uncommitted: bool = False,
        create_backup_tag: bool = True,
    ) -> GitRestoreResult:
        """Restore a project repository to a validated checkpoint or commit reference.

        Requires ``authorized=True`` and refuses to silently discard uncommitted
        changes unless ``discard_uncommitted=True`` is also supplied.
        """
        if not authorized:
            raise RollbackAuthorizationError(
                "Checkpoint restoration requires explicit authorization (authorized=True)",
                details={"project_id": project_id, "checkpoint_ref": checkpoint_ref},
            )

        clean_ref = self._validate_ref_name(checkpoint_ref)
        with self._project_lock(project_id):
            ws_root = self._require_repo(project_id)
            target_commit = self._resolve_commit_ref(ws_root, clean_ref)
            previous_commit = self._resolve_head_commit_or_none(ws_root)

            status = self.get_status(project_id)
            had_uncommitted = not status.is_clean
            if had_uncommitted and not discard_uncommitted:
                raise UncommittedChangesError(
                    "Cannot restore checkpoint while uncommitted changes exist; commit/checkpoint "
                    "changes or set discard_uncommitted=True",
                    details={"project_id": project_id, "checkpoint_ref": checkpoint_ref},
                )

            backup_tag: str | None = None
            if create_backup_tag and previous_commit is not None:
                now_tag = datetime.now(UTC).strftime("%Y%m%d%H%M%S")
                backup_tag = f"{BACKUP_TAG_PREFIX}{now_tag}-{uuid4().hex[:6]}"
                self._run_git(ws_root, ["tag", backup_tag, previous_commit])

            reset_res = self._run_git(ws_root, ["reset", "--hard", target_commit])
            if reset_res.returncode != 0:
                raise GitOperationError(
                    f"Failed to reset to '{clean_ref}': {reset_res.stderr.strip()}",
                    details={"project_id": project_id, "checkpoint_ref": clean_ref},
                )

            if had_uncommitted and discard_uncommitted:
                clean_res = self._run_git(
                    ws_root, ["clean", "-fd", "-e", f"{INTERNAL_METADATA_DIR}/"]
                )
                if clean_res.returncode != 0:
                    raise GitOperationError(
                        f"Failed to clean untracked files during restore: {clean_res.stderr.strip()}",
                        details={"project_id": project_id},
                    )

            return GitRestoreResult(
                project_id=project_id,
                workspace_id=project_id,
                target_ref=clean_ref,
                restored_commit_hash=target_commit,
                previous_commit_hash=previous_commit,
                backup_tag=backup_tag,
                discarded_changes=had_uncommitted and discard_uncommitted,
                restored_at=datetime.now(UTC),
            )

    # ------------------------------------------------------------------
    # Asynchronous wrappers (non-blocking for FastAPI event loop)
    # ------------------------------------------------------------------

    async def ainit_repo(
        self, project_id: str, *, default_branch: str = DEFAULT_BRANCH_NAME
    ) -> GitRepoInfo:
        return await asyncio.to_thread(
            self.init_repo, project_id, default_branch=default_branch
        )

    async def aget_status(self, project_id: str) -> GitStatusResult:
        return await asyncio.to_thread(self.get_status, project_id)

    async def aget_changed_files(self, project_id: str) -> list[GitChangedFile]:
        return await asyncio.to_thread(self.get_changed_files, project_id)

    async def acreate_commit(
        self,
        project_id: str,
        message: str,
        *,
        paths: list[str] | None = None,
        stage_all: bool = True,
        allow_empty: bool = False,
        author_name: str | None = None,
        author_email: str | None = None,
    ) -> GitCommitResult:
        return await asyncio.to_thread(
            self.create_commit,
            project_id,
            message,
            paths=paths,
            stage_all=stage_all,
            allow_empty=allow_empty,
            author_name=author_name,
            author_email=author_email,
        )

    async def acreate_checkpoint(
        self,
        project_id: str,
        label: str = "auto",
        *,
        description: str | None = None,
        allow_clean: bool = True,
    ) -> GitCheckpointResult:
        return await asyncio.to_thread(
            self.create_checkpoint,
            project_id,
            label,
            description=description,
            allow_clean=allow_clean,
        )

    async def aget_history(
        self,
        project_id: str,
        *,
        limit: int = 20,
        branch: str | None = None,
    ) -> list[GitCommitInfo]:
        return await asyncio.to_thread(
            self.get_history, project_id, limit=limit, branch=branch
        )

    async def aget_current_commit(self, project_id: str) -> GitCommitInfo | None:
        return await asyncio.to_thread(self.get_current_commit, project_id)

    async def aget_diff(
        self,
        project_id: str,
        *,
        path: str | None = None,
        base_ref: str | None = None,
        target_ref: str | None = None,
        staged: bool = False,
    ) -> GitDiffResult:
        return await asyncio.to_thread(
            self.get_diff,
            project_id,
            path=path,
            base_ref=base_ref,
            target_ref=target_ref,
            staged=staged,
        )

    async def acreate_branch(
        self,
        project_id: str,
        branch_name: str,
        *,
        start_point: str | None = None,
        checkout: bool = False,
    ) -> GitBranchResult:
        return await asyncio.to_thread(
            self.create_branch,
            project_id,
            branch_name,
            start_point=start_point,
            checkout=checkout,
        )

    async def aswitch_branch(
        self,
        project_id: str,
        branch_name: str,
        *,
        discard_uncommitted: bool = False,
        authorized: bool = False,
    ) -> GitBranchResult:
        return await asyncio.to_thread(
            self.switch_branch,
            project_id,
            branch_name,
            discard_uncommitted=discard_uncommitted,
            authorized=authorized,
        )

    async def arestore_checkpoint(
        self,
        project_id: str,
        checkpoint_ref: str,
        *,
        authorized: bool = False,
        discard_uncommitted: bool = False,
        create_backup_tag: bool = True,
    ) -> GitRestoreResult:
        return await asyncio.to_thread(
            self.restore_checkpoint,
            project_id,
            checkpoint_ref,
            authorized=authorized,
            discard_uncommitted=discard_uncommitted,
            create_backup_tag=create_backup_tag,
        )

    # ------------------------------------------------------------------
    # Internal validation, locking, and scoped Git execution
    # ------------------------------------------------------------------

    def _project_lock(self, project_id: str) -> threading.RLock:
        return self.filesystem.workspace_lock(project_id)

    def _resolve_workspace(self, project_id: str) -> Path:
        ws_root = self.filesystem.get_workspace_path(project_id)
        if _is_symlink_or_junction(ws_root) or not ws_root.is_dir():
            raise InvalidWorkspaceError(
                f"Workspace for '{project_id}' is not a valid directory",
                details={"project_id": project_id},
            )
        return ws_root

    def _require_repo(self, project_id: str) -> Path:
        ws_root = self._resolve_workspace(project_id)
        git_dir = ws_root / ".git"
        if _is_symlink_or_junction(git_dir):
            raise SymlinkEscapeError(
                "Workspace '.git' entry cannot be a symbolic link",
                details={"project_id": project_id},
            )
        if not self._is_git_repo(ws_root):
            raise GitRepositoryNotFoundError(
                f"Project '{project_id}' does not have an initialized Git repository",
                details={"project_id": project_id},
            )
        self._validate_repo_security(ws_root, project_id=project_id)
        return ws_root

    def _is_git_repo(self, ws_root: Path) -> bool:
        git_dir = ws_root / ".git"
        if not git_dir.exists() or _is_symlink_or_junction(git_dir):
            return False
        res = self._run_git(ws_root, ["rev-parse", "--is-inside-work-tree"])
        return res.returncode == 0 and res.stdout.strip().lower() == "true"

    def _validate_repo_security(self, ws_root: Path, *, project_id: str) -> None:
        """Inspect repository-controlled Git files to block host-side code execution."""
        git_dir = ws_root / ".git"
        critical_paths = (
            git_dir,
            git_dir / "config",
            git_dir / "HEAD",
            git_dir / "index",
            git_dir / "refs",
            git_dir / "objects",
            git_dir / "hooks",
            git_dir / "info",
            git_dir / "info" / "exclude",
            git_dir / "info" / "attributes",
            ws_root / ".gitmodules",
        )
        for path in critical_paths:
            if path.exists() and _is_symlink_or_junction(path):
                raise SymlinkEscapeError(
                    f"Repository Git entry '{path.name}' cannot be a symbolic link or junction",
                    details={"project_id": project_id, "path": str(path.relative_to(ws_root))},
                )

        if (ws_root / ".gitmodules").exists():
            raise GitOperationError(
                "Git submodules (.gitmodules) are prohibited in sandbox repositories",
                code="UNSAFE_GIT_CONFIG",
                details={"project_id": project_id},
            )

        alternates_file = git_dir / "objects" / "info" / "alternates"
        if alternates_file.exists():
            raise GitOperationError(
                "Git object alternates are prohibited in sandbox repositories",
                code="UNSAFE_GIT_CONFIG",
                details={"project_id": project_id},
            )

        hooks_dir = git_dir / "hooks"
        if hooks_dir.is_dir():
            for hook_entry in hooks_dir.iterdir():
                if _is_symlink_or_junction(hook_entry) or (
                    hook_entry.is_file() and not hook_entry.name.endswith(".sample")
                ):
                    raise GitOperationError(
                        f"Custom Git hook '{hook_entry.name}' is prohibited in sandbox repositories",
                        code="UNSAFE_GIT_HOOK",
                        details={"project_id": project_id, "hook": hook_entry.name},
                    )

        config_file = git_dir / "config"
        if config_file.is_file():
            _validate_git_config_file(config_file, project_id=project_id)

    def _harden_repo_config(self, ws_root: Path) -> None:
        settings = (
            ("user.name", self.author_name),
            ("user.email", self.author_email),
            ("core.hooksPath", os.devnull),
            ("core.fsmonitor", "false"),
            ("core.symlinks", "false"),
            ("protocol.allow", "never"),
            ("protocol.ext.allow", "never"),
            ("commit.gpgsign", "false"),
            ("tag.gpgsign", "false"),
        )
        for key, value in settings:
            self._run_git(ws_root, ["config", "--local", key, value])

    def _ensure_internal_exclude(self, ws_root: Path) -> None:
        info_dir = ws_root / ".git" / "info"
        if not (ws_root / ".git").is_dir():
            return
        info_dir.mkdir(parents=True, exist_ok=True)
        exclude_file = info_dir / "exclude"
        existing = exclude_file.read_text(encoding="utf-8") if exclude_file.exists() else ""

        managed_block = "\n".join(
            [_EXCLUDE_BLOCK_START, *_GIT_EXCLUDED_PATTERNS, _EXCLUDE_BLOCK_END]
        )
        if _EXCLUDE_BLOCK_START in existing and _EXCLUDE_BLOCK_END in existing:
            before, remainder = existing.split(_EXCLUDE_BLOCK_START, 1)
            _, after = remainder.split(_EXCLUDE_BLOCK_END, 1)
            updated = f"{before.rstrip()}\n{managed_block}{after}".lstrip("\n")
        else:
            prefix = "" if (not existing or existing.endswith("\n")) else "\n"
            updated = f"{existing}{prefix}{managed_block}\n"

        if updated != existing:
            exclude_file.write_text(updated if updated.endswith("\n") else f"{updated}\n", encoding="utf-8")

    def _validate_repo_relative_path(self, ws_root: Path, raw_path: str) -> str:
        resolved, rel_posix = self.filesystem._resolve_workspace_path(
            ws_root,
            raw_path,
            allow_root=False,
            allow_internal=False,
        )
        self.filesystem._check_ancestors_for_symlink_escape(ws_root, resolved, rel_posix)
        if resolved.is_symlink():
            self.filesystem._ensure_symlink_safe(ws_root, resolved, rel_posix)
        return rel_posix

    @staticmethod
    def _validate_branch_name(branch_name: str) -> str:
        if not isinstance(branch_name, str):
            raise InvalidGitReferenceError("Branch name must be a string")
        cleaned = branch_name.strip()
        if (
            not cleaned
            or "\x00" in cleaned
            or cleaned.startswith("-")
            or cleaned.startswith("/")
            or cleaned.endswith("/")
            or cleaned.endswith(".")
            or cleaned.endswith(".lock")
            or ".." in cleaned
            or "//" in cleaned
            or "@{" in cleaned
            or "\\" in cleaned
            or any(ch in cleaned for ch in (" ", "\t", "\n", "\r", "~", "^", ":", "?", "*", "["))
            or not _BRANCH_NAME_PATTERN.fullmatch(cleaned)
        ):
            raise InvalidGitReferenceError(
                f"Invalid Git branch name '{branch_name}'",
                details={"branch": branch_name},
            )
        if cleaned == "HEAD":
            raise InvalidGitReferenceError("Branch name cannot be 'HEAD'")
        return cleaned

    @staticmethod
    def _validate_ref_name(ref: str) -> str:
        if not isinstance(ref, str):
            raise InvalidGitReferenceError("Git reference must be a string")
        cleaned = ref.strip()
        if (
            not cleaned
            or "\x00" in cleaned
            or cleaned.startswith("-")
            or cleaned.startswith("/")
            or cleaned.endswith("/")
            or cleaned.endswith(".lock")
            or ".." in cleaned
            or "//" in cleaned
            or "@{" in cleaned
            or "\\" in cleaned
            or "ext::" in cleaned.lower()
            or any(ch in cleaned for ch in (" ", "\t", "\n", "\r", "~", "^", ":", "?", "*", "["))
            or not _REF_NAME_PATTERN.fullmatch(cleaned)
        ):
            raise InvalidGitReferenceError(
                f"Invalid Git reference '{ref}'",
                details={"ref": ref},
            )
        return cleaned

    @staticmethod
    def _validate_commit_message(message: str) -> str:
        if not isinstance(message, str) or "\x00" in message or not message.strip():
            raise GitOperationError("Commit message must be a non-empty string without null bytes")
        cleaned = message.strip()
        if len(cleaned) > 4000:
            raise GitOperationError("Commit message exceeds maximum length of 4000 characters")
        return cleaned

    def _resolve_head_commit_or_none(self, ws_root: Path) -> str | None:
        res = self._run_git(ws_root, ["rev-parse", "--verify", "--quiet", "HEAD^{commit}"])
        if res.returncode != 0:
            return None
        return res.stdout.strip() or None

    def _resolve_commit_ref(self, ws_root: Path, ref: str) -> str:
        res = self._run_git(
            ws_root, ["rev-parse", "--verify", "--end-of-options", f"{ref}^{{commit}}"]
        )
        if res.returncode != 0 or not res.stdout.strip():
            raise InvalidGitReferenceError(
                f"Git reference '{ref}' does not resolve to a valid commit",
                details={"ref": ref},
            )
        return res.stdout.strip()

    def _get_current_branch_name(self, ws_root: Path) -> str | None:
        res = self._run_git(ws_root, ["rev-parse", "--abbrev-ref", "HEAD"])
        if res.returncode != 0:
            return None
        branch = res.stdout.strip()
        if not branch or branch == "HEAD":
            return None
        return branch

    def _branch_exists(self, ws_root: Path, branch_name: str) -> bool:
        res = self._run_git(
            ws_root, ["rev-parse", "--verify", "--quiet", f"refs/heads/{branch_name}"]
        )
        return res.returncode == 0

    def _discard_worktree_changes(self, ws_root: Path) -> None:
        reset_res = self._run_git(ws_root, ["reset", "--hard", "HEAD"])
        if reset_res.returncode != 0:
            raise GitOperationError(f"Failed to reset worktree: {reset_res.stderr.strip()}")
        clean_res = self._run_git(
            ws_root, ["clean", "-fd", "-e", f"{INTERNAL_METADATA_DIR}/"]
        )
        if clean_res.returncode != 0:
            raise GitOperationError(f"Failed to clean untracked files: {clean_res.stderr.strip()}")

    def _get_git_executable(self) -> str:
        if self._git_executable:
            return self._git_executable
        resolved = shutil.which("git")
        if not resolved:
            raise GitUnavailableError("Git executable was not found on PATH")
        self._git_executable = resolved
        return resolved

    def _run_git(self, ws_root: Path, subcommand_and_args: list[str]) -> GitCommandOutput:
        subcommand = _extract_subcommand(subcommand_and_args)
        if subcommand in _FORBIDDEN_GIT_SUBCOMMANDS or subcommand not in _ALLOWED_GIT_SUBCOMMANDS:
            raise GitOperationError(
                f"Git subcommand '{subcommand}' is not permitted",
                code="GIT_SUBCOMMAND_NOT_ALLOWED",
                details={"subcommand": subcommand},
            )

        for arg in subcommand_and_args:
            if "\x00" in arg:
                raise InvalidGitReferenceError("Git argument contains null byte")

        hardened_flags = [
            "--no-pager",
            "-c",
            f"core.hooksPath={os.devnull}",
            "-c",
            "core.fsmonitor=false",
            "-c",
            "core.symlinks=false",
            "-c",
            "core.askPass=",
            "-c",
            "core.sshCommand=false",
            "-c",
            "core.editor=false",
            "-c",
            "sequence.editor=false",
            "-c",
            f"core.attributesFile={os.devnull}",
            "-c",
            f"core.excludesFile={os.devnull}",
            "-c",
            "protocol.allow=never",
            "-c",
            "protocol.ext.allow=never",
            "-c",
            "credential.helper=",
            "-c",
            "commit.gpgsign=false",
            "-c",
            "tag.gpgsign=false",
            "-c",
            "gpg.program=false",
            "-c",
            "diff.external=",
            "-c",
            "diff.guitool=false",
            "-c",
            "merge.tool=false",
            "-c",
            "browser.command=false",
            "-c",
            "core.pager=cat",
            "-c",
            "gc.auto=0",
        ]

        git_bin = self._get_git_executable()
        argv = [git_bin, *hardened_flags, *subcommand_and_args]
        env = _build_sanitized_git_env()

        try:
            return self._command_runner(argv, ws_root, env, self.command_timeout_seconds)
        except GitError:
            raise
        except subprocess.TimeoutExpired as exc:
            raise GitOperationError(
                f"Git command '{subcommand}' timed out after {self.command_timeout_seconds}s",
                code="GIT_TIMEOUT",
                details={"subcommand": subcommand},
            ) from exc
        except FileNotFoundError as exc:
            raise GitUnavailableError(f"Git executable not found: {exc}") from exc
        except OSError as exc:
            raise GitOperationError(
                f"OS error running Git '{subcommand}': {exc}",
                details={"subcommand": subcommand},
            ) from exc

    @staticmethod
    def _default_command_runner(
        argv: list[str],
        cwd: Path,
        env: dict[str, str],
        timeout_seconds: int,
    ) -> GitCommandOutput:
        completed = subprocess.run(
            argv,
            cwd=cwd,
            env=env,
            shell=False,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout_seconds,
        )
        return GitCommandOutput(
            returncode=completed.returncode,
            stdout=completed.stdout,
            stderr=completed.stderr,
        )


def _extract_subcommand(args: list[str]) -> str:
    idx = 0
    while idx < len(args):
        tok = args[idx]
        if tok == "-c":
            idx += 2
            continue
        if tok.startswith("-"):
            idx += 1
            continue
        return tok.lower()
    return ""


def _build_sanitized_git_env() -> dict[str, str]:
    env: dict[str, str] = {
        "PATH": os.environ.get("PATH", ""),
        "GIT_TERMINAL_PROMPT": "0",
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_CONFIG_GLOBAL": os.devnull,
        "GIT_ATTR_NOSYSTEM": "1",
        "GIT_ALLOW_PROTOCOL": "",
        "LC_ALL": "C.UTF-8",
    }
    for win_var in ("SYSTEMROOT", "SYSTEMDRIVE", "WINDIR"):
        val = os.environ.get(win_var)
        if val:
            env[win_var] = val
    return env


def _sanitize_slug(label: str) -> str:
    cleaned = _SAFE_SLUG_PATTERN.sub("-", label.strip()).strip(".-")
    return (cleaned or "auto")[:48]


def _parse_porcelain_z_status(raw: str) -> tuple[str | None, list[GitChangedFile]]:
    tokens = raw.split("\x00")
    branch: str | None = None
    changed: list[GitChangedFile] = []

    idx = 0
    while idx < len(tokens):
        entry = tokens[idx]
        idx += 1
        if not entry:
            continue
        if entry.startswith("## "):
            header = entry[3:]
            if header.startswith("No commits yet on "):
                branch = header.removeprefix("No commits yet on ").strip()
            elif header.startswith("Initial commit on "):
                branch = header.removeprefix("Initial commit on ").strip()
            elif header.startswith("HEAD (no branch)"):
                branch = "HEAD"
            else:
                branch = header.split("...", 1)[0].strip()
            continue

        if len(entry) < 4:
            continue
        x = entry[0]
        y = entry[1]
        path = entry[3:]
        if x in {"R", "C"} and idx < len(tokens):
            # In -z mode, rename/copy produces an extra old-path token immediately after.
            idx += 1

        if x == "?" and y == "?":
            change_type: Literal[
                "added", "modified", "deleted", "renamed", "copied", "untracked", "conflicted"
            ] = "untracked"
        elif "U" in (x, y) or (x == "A" and y == "A") or (x == "D" and y == "D"):
            change_type = "conflicted"
        elif "R" in (x, y):
            change_type = "renamed"
        elif "C" in (x, y):
            change_type = "copied"
        elif "D" in (x, y):
            change_type = "deleted"
        elif x == "A":
            change_type = "added"
        else:
            change_type = "modified"

        changed.append(
            GitChangedFile(
                path=path,
                index_status=x,
                worktree_status=y,
                change_type=change_type,
            )
        )

    return branch, changed


def _parse_git_log_records(raw: str) -> list[GitCommitInfo]:
    commits: list[GitCommitInfo] = []
    for record in raw.split("\x1e"):
        record = record.strip("\n\r")
        if not record:
            continue
        parts = record.split("\x1f")
        if len(parts) < 6:
            continue
        commit_hash, short_hash, author_name, author_email, iso_dt, message = parts[:6]
        try:
            committed_at = datetime.fromisoformat(iso_dt.strip().replace("Z", "+00:00"))
        except ValueError:
            committed_at = datetime.now(UTC)
        commits.append(
            GitCommitInfo(
                commit_hash=commit_hash.strip(),
                short_hash=short_hash.strip(),
                author_name=author_name.strip(),
                author_email=author_email.strip(),
                committed_at=committed_at,
                message=message.strip(),
            )
        )
    return commits


def _is_symlink_or_junction(path: Path) -> bool:
    try:
        if path.is_symlink():
            return True
        if sys.platform.startswith("win"):
            reparse_flag = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x0400)
            st = os.lstat(path)
            if getattr(st, "st_file_attributes", 0) & reparse_flag:
                return True
    except OSError:
        return False
    return False


def _is_sensitive_git_path(rel_posix: str) -> bool:
    normalized = rel_posix.replace("\\", "/").lstrip("/")
    parts = [p.lower() for p in PurePosixPath(normalized).parts]
    if not parts:
        return False
    if parts[0] in {INTERNAL_METADATA_DIR.lower(), ".git", ".ssh", ".gnupg", ".aws"}:
        return True
    name = parts[-1]
    if name in _SAFE_ENV_TEMPLATES:
        return False
    if name == ".env" or name.startswith(".env.") or name.endswith(".env"):
        return True
    if name in _SENSITIVE_FILE_NAMES:
        return True
    return any(fnmatch(name, pat) or fnmatch(normalized.lower(), pat) for pat in _SENSITIVE_FILE_GLOBS)


def _validate_git_identity(value: str, *, field: str) -> str:
    if not isinstance(value, str) or "\x00" in value or "\n" in value or "\r" in value:
        raise GitOperationError(f"Invalid {field}")
    cleaned = value.strip()
    if not cleaned:
        raise GitOperationError(f"{field} must not be empty")
    return cleaned


def _validate_git_config_file(config_path: Path, *, project_id: str) -> None:
    parser = configparser.RawConfigParser(allow_no_value=True, strict=False)
    try:
        parser.read(config_path, encoding="utf-8")
    except (configparser.Error, OSError, UnicodeDecodeError) as exc:
        raise GitOperationError(
            f"Unable to parse repository .git/config safely: {exc}",
            code="UNSAFE_GIT_CONFIG",
            details={"project_id": project_id},
        ) from exc

    for section in parser.sections():
        sec_lower = section.strip().lower()
        items = {k.strip().lower(): (v or "").strip() for k, v in parser.items(section)}

        if sec_lower == "core":
            for key, val in items.items():
                if key not in _ALLOWED_CORE_CONFIG_KEYS:
                    raise GitOperationError(
                        f"Disallowed key 'core.{key}' in repository .git/config",
                        code="UNSAFE_GIT_CONFIG",
                        details={"project_id": project_id, "key": f"core.{key}"},
                    )
                if key == "symlinks" and val.lower() != "false":
                    raise GitOperationError(
                        "core.symlinks must be 'false' in repository .git/config",
                        code="UNSAFE_GIT_CONFIG",
                        details={"project_id": project_id},
                    )
                if key == "fsmonitor" and val.lower() != "false":
                    raise GitOperationError(
                        "core.fsmonitor must be 'false' in repository .git/config",
                        code="UNSAFE_GIT_CONFIG",
                        details={"project_id": project_id},
                    )
                if key == "hookspath" and val.lower() not in {os.devnull.lower(), "/dev/null", "nul"}:
                    raise GitOperationError(
                        "core.hooksPath cannot point to a directory in repository .git/config",
                        code="UNSAFE_GIT_CONFIG",
                        details={"project_id": project_id, "hookspath": val},
                    )
        elif sec_lower == "user":
            for key in items:
                if key not in {"name", "email"}:
                    raise GitOperationError(
                        f"Disallowed key 'user.{key}' in repository .git/config",
                        code="UNSAFE_GIT_CONFIG",
                        details={"project_id": project_id},
                    )
        elif sec_lower == "protocol":
            for key, val in items.items():
                if key != "allow" or val.lower() != "never":
                    raise GitOperationError(
                        "Disallowed protocol configuration in repository .git/config",
                        code="UNSAFE_GIT_CONFIG",
                        details={"project_id": project_id},
                    )
        elif sec_lower == 'protocol "ext"':
            for key, val in items.items():
                if key != "allow" or val.lower() != "never":
                    raise GitOperationError(
                        "Disallowed ext protocol configuration in repository .git/config",
                        code="UNSAFE_GIT_CONFIG",
                        details={"project_id": project_id},
                    )
        elif sec_lower in {"commit", "tag"}:
            for key, val in items.items():
                if key != "gpgsign" or val.lower() != "false":
                    raise GitOperationError(
                        f"Disallowed key '{sec_lower}.{key}' in repository .git/config",
                        code="UNSAFE_GIT_CONFIG",
                        details={"project_id": project_id},
                    )
        elif sec_lower.startswith('branch "') and sec_lower.endswith('"'):
            for key, val in items.items():
                if key not in {"remote", "merge"}:
                    raise GitOperationError(
                        f"Disallowed branch key '{key}' in repository .git/config",
                        code="UNSAFE_GIT_CONFIG",
                        details={"project_id": project_id},
                    )
                if "ext::" in val.lower() or "://" in val:
                    raise GitOperationError(
                        "External/URL branch configuration is prohibited in repository .git/config",
                        code="UNSAFE_GIT_CONFIG",
                        details={"project_id": project_id},
                    )
        else:
            raise GitOperationError(
                f"Disallowed section '[{section}]' in repository .git/config",
                code="UNSAFE_GIT_CONFIG",
                details={"project_id": project_id, "section": section},
            )
