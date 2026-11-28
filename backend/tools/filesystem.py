"""Workspace-isolated filesystem manager for DEEPSLATE execution tools.

Provides safe CRUD and directory listing operations across multiple project
workspaces while enforcing strict path canonicalization, symlink containment,
protected metadata isolation, and file/workspace size quotas.
"""

from __future__ import annotations

import errno
import os
from pathlib import Path, PurePosixPath, PureWindowsPath
import re
import tempfile
import threading
from typing import Any, Literal

DEFAULT_WORKSPACES_DIR = Path("workspaces")
MAX_FILE_SIZE_BYTES = 1_048_576  # 1 MiB
MAX_WORKSPACE_SIZE_BYTES = 524_288_000  # 500 MiB
INTERNAL_METADATA_DIR = ".deepslate"

_WORKSPACE_LOCKS_GUARD = threading.Lock()
_WORKSPACE_LOCKS: dict[str, threading.RLock] = {}


def get_workspace_lock(workspace_path: Path) -> threading.RLock:
    """Return a shared re-entrant lock for ``workspace_path`` across all managers."""
    key = os.path.normcase(str(workspace_path.resolve(strict=False)))
    with _WORKSPACE_LOCKS_GUARD:
        lock = _WORKSPACE_LOCKS.get(key)
        if lock is None:
            lock = threading.RLock()
            _WORKSPACE_LOCKS[key] = lock
        return lock

_WORKSPACE_ID_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
_WINDOWS_RESERVED_NAMES = frozenset(
    {
        "CON",
        "PRN",
        "AUX",
        "NUL",
        *(f"COM{i}" for i in range(1, 10)),
        *(f"LPT{i}" for i in range(1, 10)),
    }
)


class FilesystemError(Exception):
    """Base exception raised by :class:`FilesystemManager`."""

    def __init__(
        self,
        message: str,
        *,
        code: str = "FILESYSTEM_ERROR",
        details: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.details = details or {}


class InvalidWorkspaceError(FilesystemError, ValueError):
    """Raised when a workspace identifier is malformed or unsafe."""

    def __init__(
        self,
        message: str,
        *,
        details: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(message, code="INVALID_WORKSPACE", details=details)


class WorkspaceNotFoundError(FilesystemError, FileNotFoundError):
    """Raised when the target project workspace directory does not exist."""

    def __init__(
        self,
        message: str,
        *,
        details: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(message, code="WORKSPACE_NOT_FOUND", details=details)


class PathSecurityError(FilesystemError, PermissionError):
    """Raised when a path violates workspace containment or security rules."""

    def __init__(
        self,
        message: str,
        *,
        code: str = "PATH_SECURITY_ERROR",
        details: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(message, code=code, details=details)


class PathTraversalError(PathSecurityError):
    """Raised on directory traversal or absolute/external path attempts."""

    def __init__(
        self,
        message: str,
        *,
        details: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(message, code="PATH_TRAVERSAL_DENIED", details=details)


class SymlinkEscapeError(PathSecurityError):
    """Raised when a symlink targets a location outside the workspace."""

    def __init__(
        self,
        message: str,
        *,
        details: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(message, code="SYMLINK_ESCAPE_DENIED", details=details)


class WorkspacePermissionError(FilesystemError, PermissionError):
    """Raised on OS permission denial or protected metadata access."""

    def __init__(
        self,
        message: str,
        *,
        details: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(message, code="PERMISSION_DENIED", details=details)


class WorkspaceFileNotFoundError(FilesystemError, FileNotFoundError):
    """Raised when a requested file or directory does not exist."""

    def __init__(
        self,
        message: str,
        *,
        details: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(message, code="NOT_FOUND", details=details)


class WorkspaceFileExistsError(FilesystemError, FileExistsError):
    """Raised when creating a file that already exists and overwrite is False."""

    def __init__(
        self,
        message: str,
        *,
        details: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(message, code="FILE_EXISTS", details=details)


class FileSizeLimitError(FilesystemError, ValueError):
    """Raised when a file or workspace exceeds configured size limits."""

    def __init__(
        self,
        message: str,
        *,
        details: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(message, code="FILE_SIZE_LIMIT_EXCEEDED", details=details)


class InvalidFileOperationError(FilesystemError, ValueError):
    """Raised for invalid arguments or incompatible target types."""

    def __init__(
        self,
        message: str,
        *,
        details: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(message, code="INVALID_FILE_OPERATION", details=details)


class FilesystemManager:
    """Manages isolated filesystem operations across multiple project workspaces.

    All paths are interpreted relative to ``workspaces_dir / workspace_id``.
    Directory traversal (``..``), absolute paths, drive-qualified paths, null
    bytes, symlink escapes, and unauthorized access to ``.deepslate`` metadata
    are rejected before any filesystem mutation or read occurs.
    """

    def __init__(
        self,
        workspaces_dir: str | Path | None = None,
        *,
        auto_create_workspace: bool = False,
        max_file_size_bytes: int = MAX_FILE_SIZE_BYTES,
        max_workspace_size_bytes: int = MAX_WORKSPACE_SIZE_BYTES,
        allow_internal_access: bool = False,
    ) -> None:
        """Initialize the filesystem manager.

        Args:
            workspaces_dir: Base directory containing per-project workspace
                folders. Defaults to ``WORKSPACES_DIR`` env var or ``./workspaces``.
            auto_create_workspace: If ``True``, automatically creates missing
                workspace directories on write operations. Defaults to ``False``.
            max_file_size_bytes: Maximum allowed size of a single file in bytes.
            max_workspace_size_bytes: Maximum cumulative file bytes per workspace.
            allow_internal_access: Whether ``.deepslate`` metadata paths may be
                accessed directly by default.
        """
        if max_file_size_bytes <= 0:
            raise ValueError("max_file_size_bytes must be positive")
        if max_workspace_size_bytes <= 0:
            raise ValueError("max_workspace_size_bytes must be positive")

        if workspaces_dir is None:
            env_dir = os.environ.get("WORKSPACES_DIR")
            base = Path(env_dir) if env_dir else DEFAULT_WORKSPACES_DIR
        else:
            base = Path(workspaces_dir)

        self.workspaces_dir = base.resolve()
        self.auto_create_workspace = auto_create_workspace
        self.max_file_size_bytes = max_file_size_bytes
        self.max_workspace_size_bytes = max_workspace_size_bytes
        self.allow_internal_access = allow_internal_access

    # ------------------------------------------------------------------
    # Workspace management
    # ------------------------------------------------------------------

    def workspace_lock(self, workspace_id: str) -> threading.RLock:
        """Return the shared per-workspace re-entrant lock for ``workspace_id``."""
        ws_candidate = self._validate_workspace_id(workspace_id)
        return get_workspace_lock(ws_candidate)

    def create_workspace(
        self,
        workspace_id: str,
        *,
        create_standard_dirs: bool = True,
    ) -> Path:
        """Provision an isolated workspace directory for a project.

        Args:
            workspace_id: Unique workspace identifier (e.g., project UUID).
            create_standard_dirs: Whether to create ``src``, ``tests``,
                ``docs``, ``generated``, and ``.deepslate`` subdirectories.

        Returns:
            Resolved ``Path`` to the workspace root directory.
        """
        ws_root = self._validate_workspace_id(workspace_id)
        with get_workspace_lock(ws_root):
            try:
                self.workspaces_dir.mkdir(parents=True, exist_ok=True)
                if ws_root.is_symlink():
                    raise SymlinkEscapeError(
                        "Workspace root cannot be a symbolic link",
                        details={"workspace_id": workspace_id},
                    )
                ws_root.mkdir(parents=False, exist_ok=True)
                resolved_ws = ws_root.resolve()
                self._ensure_within(resolved_ws, self.workspaces_dir, workspace_id=workspace_id)

                if create_standard_dirs:
                    for subdir in ("src", "tests", "docs", "generated", INTERNAL_METADATA_DIR):
                        (resolved_ws / subdir).mkdir(exist_ok=True)
            except FilesystemError:
                raise
            except OSError as exc:
                raise self._translate_os_error(exc, path=workspace_id, operation="create_workspace") from exc

            return resolved_ws

    def workspace_exists(self, workspace_id: str) -> bool:
        """Return ``True`` if the workspace directory exists and is valid."""
        ws_root = self._validate_workspace_id(workspace_id)
        if ws_root.is_symlink() or not ws_root.exists() or not ws_root.is_dir():
            return False
        resolved_ws = ws_root.resolve()
        return resolved_ws.is_relative_to(self.workspaces_dir) and resolved_ws != self.workspaces_dir

    def get_workspace_path(self, workspace_id: str) -> Path:
        """Return the resolved root path for an existing workspace."""
        return self._resolve_workspace(workspace_id, allow_create=False)

    # ------------------------------------------------------------------
    # Public file operations
    # ------------------------------------------------------------------

    def create_file(
        self,
        workspace_id: str,
        path: str,
        content: str,
        overwrite: bool = False,
    ) -> dict[str, Any]:
        """Create a UTF-8 text file inside the specified workspace.

        Args:
            workspace_id: Target workspace identifier.
            path: Workspace-relative POSIX path for the new file.
            content: UTF-8 string content to write.
            overwrite: When ``True``, replace an existing file; otherwise raise
                :class:`WorkspaceFileExistsError` if the file already exists.

        Returns:
            Dictionary matching ``create_file`` contract:
            ``{"path": str, "size_bytes": int, "created": True}``.
        """
        if not isinstance(content, str):
            raise InvalidFileOperationError(
                "File content must be a string",
                details={"path": path},
            )

        with self.workspace_lock(workspace_id):
            ws_root = self._resolve_workspace(workspace_id, allow_create=self.auto_create_workspace)
            target, rel_posix = self._resolve_workspace_path(
                ws_root,
                path,
                allow_root=False,
                allow_internal=self.allow_internal_access,
            )

            encoded = content.encode("utf-8")
            self._check_single_file_limit(encoded, rel_posix)

            try:
                self._check_ancestors_for_symlink_escape(ws_root, target, rel_posix)

                if target.exists() or target.is_symlink():
                    if target.is_symlink():
                        # Target itself may be an internal symlink or dangling symlink;
                        # _resolve_workspace_path already verified resolution if target existed,
                        # but check lstat/is_symlink explicitly for dangling internal/external links.
                        self._ensure_symlink_safe(ws_root, target, rel_posix)
                    if target.is_dir():
                        raise InvalidFileOperationError(
                            f"Cannot create file '{rel_posix}': path is an existing directory",
                            details={"path": rel_posix},
                        )
                    if not overwrite:
                        raise WorkspaceFileExistsError(
                            f"File '{rel_posix}' already exists",
                            details={"path": rel_posix},
                        )
                    existing_size = target.stat().st_size
                else:
                    existing_size = 0

                self._check_workspace_quota(ws_root, new_bytes=len(encoded), replaced_bytes=existing_size)

                target.parent.mkdir(parents=True, exist_ok=True)
                self._atomic_write_bytes(target, encoded)
            except FilesystemError:
                raise
            except OSError as exc:
                raise self._translate_os_error(exc, path=rel_posix, operation="create_file") from exc

            return {
                "path": rel_posix,
                "size_bytes": len(encoded),
                "created": True,
            }

    def read_file(
        self,
        workspace_id: str,
        path: str,
        start_line: int | None = None,
        end_line: int | None = None,
        *,
        include_internal: bool | None = None,
    ) -> dict[str, Any]:
        """Read a UTF-8 text file (or a 1-based inclusive line range) from a workspace.

        Args:
            workspace_id: Target workspace identifier.
            path: Workspace-relative POSIX path to the file.
            start_line: Optional 1-based inclusive starting line number.
            end_line: Optional 1-based inclusive ending line number.
            include_internal: Override whether ``.deepslate`` files can be read.

        Returns:
            Dictionary matching ``read_file`` contract:
            ``{"path": str, "content": str, "total_lines": int, "size_bytes": int}``.
        """
        self._validate_line_range(start_line, end_line)
        allow_internal = self.allow_internal_access if include_internal is None else include_internal

        with self.workspace_lock(workspace_id):
            ws_root = self._resolve_workspace(workspace_id, allow_create=False)
            target, rel_posix = self._resolve_workspace_path(
                ws_root,
                path,
                allow_root=False,
                allow_internal=allow_internal,
            )

            try:
                self._check_ancestors_for_symlink_escape(ws_root, target, rel_posix)
                if target.is_symlink():
                    self._ensure_symlink_safe(ws_root, target, rel_posix)

                if not target.exists():
                    raise WorkspaceFileNotFoundError(
                        f"File '{rel_posix}' does not exist",
                        details={"path": rel_posix},
                    )
                if target.is_dir():
                    raise InvalidFileOperationError(
                        f"Path '{rel_posix}' is a directory, not a file",
                        details={"path": rel_posix},
                    )

                file_size = target.stat().st_size
                if file_size > self.max_file_size_bytes:
                    raise FileSizeLimitError(
                        f"File '{rel_posix}' exceeds maximum readable size of {self.max_file_size_bytes} bytes",
                        details={"path": rel_posix, "size_bytes": file_size, "limit_bytes": self.max_file_size_bytes},
                    )

                raw_bytes = target.read_bytes()
            except FilesystemError:
                raise
            except OSError as exc:
                raise self._translate_os_error(exc, path=rel_posix, operation="read_file") from exc

            try:
                full_text = raw_bytes.decode("utf-8")
            except UnicodeDecodeError as exc:
                raise InvalidFileOperationError(
                    f"File '{rel_posix}' is not valid UTF-8 text",
                    details={"path": rel_posix},
                ) from exc

            lines_with_endings = full_text.splitlines(keepends=True)
            total_lines = len(full_text.splitlines())

            if start_line is not None or end_line is not None:
                start_idx = (start_line - 1) if start_line is not None else 0
                end_idx = end_line if end_line is not None else len(lines_with_endings)
                sliced_content = "".join(lines_with_endings[start_idx:end_idx])
            else:
                sliced_content = full_text

            return {
                "path": rel_posix,
                "content": sliced_content,
                "total_lines": total_lines,
                "size_bytes": len(raw_bytes),
            }

    def update_file(
        self,
        workspace_id: str,
        path: str,
        content: str,
    ) -> dict[str, Any]:
        """Replace the full content of an existing file inside a workspace.

        Args:
            workspace_id: Target workspace identifier.
            path: Workspace-relative POSIX path to an existing file.
            content: New UTF-8 string content.

        Returns:
            Dictionary matching ``update_file`` contract:
            ``{"path": str, "size_bytes": int, "updated": True}``.
        """
        if not isinstance(content, str):
            raise InvalidFileOperationError(
                "File content must be a string",
                details={"path": path},
            )

        with self.workspace_lock(workspace_id):
            ws_root = self._resolve_workspace(workspace_id, allow_create=False)
            target, rel_posix = self._resolve_workspace_path(
                ws_root,
                path,
                allow_root=False,
                allow_internal=self.allow_internal_access,
            )

            encoded = content.encode("utf-8")
            self._check_single_file_limit(encoded, rel_posix)

            try:
                self._check_ancestors_for_symlink_escape(ws_root, target, rel_posix)
                if target.is_symlink():
                    self._ensure_symlink_safe(ws_root, target, rel_posix)

                if not target.exists():
                    raise WorkspaceFileNotFoundError(
                        f"Cannot update missing file '{rel_posix}'",
                        details={"path": rel_posix},
                    )
                if target.is_dir():
                    raise InvalidFileOperationError(
                        f"Cannot update directory '{rel_posix}' as a file",
                        details={"path": rel_posix},
                    )

                existing_size = target.stat().st_size
                self._check_workspace_quota(ws_root, new_bytes=len(encoded), replaced_bytes=existing_size)
                self._atomic_write_bytes(target, encoded)
            except FilesystemError:
                raise
            except OSError as exc:
                raise self._translate_os_error(exc, path=rel_posix, operation="update_file") from exc

            return {
                "path": rel_posix,
                "size_bytes": len(encoded),
                "updated": True,
            }

    def edit_file(
        self,
        workspace_id: str,
        path: str,
        content: str | None = None,
        *,
        old_text: str | None = None,
        new_text: str | None = None,
        replace_all: bool = False,
    ) -> dict[str, Any]:
        """Edit an existing file via full replacement or targeted text substitution.

        Provide either ``content`` to replace the full file content, or both
        ``old_text`` and ``new_text`` to perform a targeted edit.

        Args:
            workspace_id: Target workspace identifier.
            path: Workspace-relative POSIX path to an existing file.
            content: Full replacement content (mutually exclusive with
                ``old_text``/``new_text``).
            old_text: Existing substring to replace.
            new_text: Replacement substring.
            replace_all: If ``False`` (default), require ``old_text`` to match
                exactly once; if ``True``, replace all occurrences.

        Returns:
            Dictionary with ``path``, ``size_bytes``, ``updated``, and
            (for targeted edits) ``replacements``.
        """
        has_content = content is not None
        has_patch = old_text is not None or new_text is not None

        if has_content and has_patch:
            raise InvalidFileOperationError(
                "Specify either 'content' or ('old_text', 'new_text'), not both",
                details={"path": path},
            )
        if not has_content and (old_text is None or new_text is None):
            raise InvalidFileOperationError(
                "Provide either 'content' or both 'old_text' and 'new_text'",
                details={"path": path},
            )

        if has_content:
            assert content is not None
            return self.update_file(workspace_id, path, content)

        assert old_text is not None and new_text is not None
        if not isinstance(old_text, str) or not isinstance(new_text, str):
            raise InvalidFileOperationError(
                "'old_text' and 'new_text' must be strings",
                details={"path": path},
            )
        if old_text == "":
            raise InvalidFileOperationError(
                "'old_text' must not be empty",
                details={"path": path},
            )

        with self.workspace_lock(workspace_id):
            current = self.read_file(workspace_id, path, include_internal=self.allow_internal_access)
            current_text: str = current["content"]

            occurrences = current_text.count(old_text)
            if occurrences == 0:
                raise InvalidFileOperationError(
                    f"Target text not found in '{current['path']}'",
                    details={"path": current["path"]},
                )
            if occurrences > 1 and not replace_all:
                raise InvalidFileOperationError(
                    f"Target text matched {occurrences} times in '{current['path']}'; "
                    "provide more context or set replace_all=True",
                    details={"path": current["path"], "occurrences": occurrences},
                )

            if replace_all:
                updated_text = current_text.replace(old_text, new_text)
                replacements = occurrences
            else:
                updated_text = current_text.replace(old_text, new_text, 1)
                replacements = 1

            result = self.update_file(workspace_id, path, updated_text)
            result["replacements"] = replacements
            return result

    def delete_file(
        self,
        workspace_id: str,
        path: str,
    ) -> dict[str, Any]:
        """Delete an existing file inside the specified workspace.

        Refuses to delete the workspace root, directories, symlinks pointing
        outside the workspace, or protected ``.deepslate`` metadata files.

        Args:
            workspace_id: Target workspace identifier.
            path: Workspace-relative POSIX path to the file to delete.

        Returns:
            Dictionary matching ``delete_file`` contract:
            ``{"path": str, "deleted": True}``.
        """
        with self.workspace_lock(workspace_id):
            ws_root = self._resolve_workspace(workspace_id, allow_create=False)
            target, rel_posix = self._resolve_workspace_path(
                ws_root,
                path,
                allow_root=False,
                allow_internal=self.allow_internal_access,
            )

            try:
                self._check_ancestors_for_symlink_escape(ws_root, target, rel_posix)
                if target.is_symlink():
                    self._ensure_symlink_safe(ws_root, target, rel_posix)

                if not target.exists() and not target.is_symlink():
                    raise WorkspaceFileNotFoundError(
                        f"File '{rel_posix}' does not exist",
                        details={"path": rel_posix},
                    )
                if target.is_dir() and not target.is_symlink():
                    raise InvalidFileOperationError(
                        f"Cannot delete directory '{rel_posix}' with delete_file",
                        details={"path": rel_posix},
                    )

                target.unlink()
            except FilesystemError:
                raise
            except OSError as exc:
                raise self._translate_os_error(exc, path=rel_posix, operation="delete_file") from exc

            return {
                "path": rel_posix,
                "deleted": True,
            }

    def list_files(
        self,
        workspace_id: str,
        path: str = "",
        recursive: bool = True,
        *,
        include_internal: bool = False,
    ) -> dict[str, Any]:
        """List files and directories inside a workspace directory.

        Args:
            workspace_id: Target workspace identifier.
            path: Optional workspace-relative directory path (default ``""`` for
                workspace root).
            recursive: Whether to traverse subdirectories recursively.
            include_internal: Whether to include ``.deepslate`` metadata entries.

        Returns:
            Dictionary matching ``list_files`` contract:
            ``{"root": str, "entries": list[{"path", "name", "type", "size_bytes"}]}``.
        """
        with self.workspace_lock(workspace_id):
            ws_root = self._resolve_workspace(workspace_id, allow_create=False)
            target, rel_posix = self._resolve_workspace_path(
                ws_root,
                path,
                allow_root=True,
                allow_internal=include_internal or self.allow_internal_access,
            )

            try:
                self._check_ancestors_for_symlink_escape(ws_root, target, rel_posix)
                if target.is_symlink():
                    self._ensure_symlink_safe(ws_root, target, rel_posix)

                if not target.exists():
                    raise WorkspaceFileNotFoundError(
                        f"Directory '{rel_posix or '.'}' does not exist",
                        details={"path": rel_posix},
                    )
                if not target.is_dir():
                    raise InvalidFileOperationError(
                        f"Path '{rel_posix}' is a file, not a directory",
                        details={"path": rel_posix},
                    )

                entries: list[dict[str, Any]] = []
                self._collect_entries(
                    ws_root=ws_root,
                    directory=target,
                    recursive=recursive,
                    include_internal=include_internal or self.allow_internal_access,
                    entries=entries,
                )
            except FilesystemError:
                raise
            except OSError as exc:
                raise self._translate_os_error(exc, path=rel_posix, operation="list_files") from exc

            entries.sort(key=lambda item: item["path"])
            return {
                "root": rel_posix,
                "entries": entries,
            }

    # ------------------------------------------------------------------
    # Internal validation and containment helpers
    # ------------------------------------------------------------------

    def _validate_workspace_id(self, workspace_id: str) -> Path:
        if not isinstance(workspace_id, str) or not workspace_id:
            raise InvalidWorkspaceError(
                "Workspace ID must be a non-empty string",
                details={"workspace_id": workspace_id},
            )
        if "\x00" in workspace_id:
            raise InvalidWorkspaceError(
                "Workspace ID contains null byte",
                details={"workspace_id": workspace_id},
            )
        if workspace_id in {".", ".."} or "/" in workspace_id or "\\" in workspace_id:
            raise InvalidWorkspaceError(
                "Workspace ID must be a single safe directory name",
                details={"workspace_id": workspace_id},
            )
        if not _WORKSPACE_ID_PATTERN.fullmatch(workspace_id):
            raise InvalidWorkspaceError(
                "Workspace ID contains unsupported characters",
                details={"workspace_id": workspace_id},
            )
        if workspace_id.split(".", 1)[0].upper() in _WINDOWS_RESERVED_NAMES:
            raise InvalidWorkspaceError(
                "Workspace ID uses a reserved device name",
                details={"workspace_id": workspace_id},
            )
        candidate = self.workspaces_dir / workspace_id
        # Lexical containment check against workspaces_dir.
        if candidate.parent.resolve() != self.workspaces_dir:
            raise InvalidWorkspaceError(
                "Workspace ID escapes workspaces root",
                details={"workspace_id": workspace_id},
            )
        return candidate

    def _resolve_workspace(self, workspace_id: str, *, allow_create: bool) -> Path:
        ws_root = self._validate_workspace_id(workspace_id)
        if ws_root.is_symlink():
            raise SymlinkEscapeError(
                "Workspace root cannot be a symbolic link",
                details={"workspace_id": workspace_id},
            )
        if not ws_root.exists():
            if allow_create:
                return self.create_workspace(workspace_id, create_standard_dirs=False)
            raise WorkspaceNotFoundError(
                f"Workspace '{workspace_id}' does not exist",
                details={"workspace_id": workspace_id},
            )
        if not ws_root.is_dir():
            raise InvalidWorkspaceError(
                f"Workspace path for '{workspace_id}' is not a directory",
                details={"workspace_id": workspace_id},
            )
        resolved = ws_root.resolve()
        self._ensure_within(resolved, self.workspaces_dir, workspace_id=workspace_id)
        return resolved

    def _resolve_workspace_path(
        self,
        ws_root: Path,
        raw_path: str,
        *,
        allow_root: bool,
        allow_internal: bool,
    ) -> tuple[Path, str]:
        """Validate and canonicalize a workspace-relative path.

        Returns ``(candidate_path, normalized_posix_relative_path)``.
        """
        if not isinstance(raw_path, str):
            raise PathTraversalError("Path must be a string")
        if "\x00" in raw_path:
            raise PathTraversalError("Path contains null byte")

        stripped = raw_path.strip()
        if stripped == "" or stripped == ".":
            if allow_root:
                return ws_root, ""
            raise InvalidFileOperationError("File path cannot be empty or workspace root")

        # Reject absolute paths (POSIX '/', Windows '\\', drive letters like 'C:foo' or 'C:/foo').
        if raw_path.startswith("/") or raw_path.startswith("\\"):
            raise PathTraversalError(
                f"Absolute paths are not permitted: '{raw_path}'",
                details={"path": raw_path},
            )
        win_pure = PureWindowsPath(raw_path)
        if win_pure.drive or win_pure.is_absolute() or PurePosixPath(raw_path).is_absolute():
            raise PathTraversalError(
                f"Absolute or drive-qualified paths are not permitted: '{raw_path}'",
                details={"path": raw_path},
            )

        # Normalize separators to inspect individual path components uniformly across OSes.
        normalized = raw_path.replace("\\", "/")
        raw_parts = [part for part in normalized.split("/") if part not in ("", ".")]

        if not raw_parts:
            if allow_root:
                return ws_root, ""
            raise InvalidFileOperationError("File path cannot resolve to workspace root")

        for part in raw_parts:
            if part == "..":
                raise PathTraversalError(
                    f"Directory traversal ('..') is not permitted: '{raw_path}'",
                    details={"path": raw_path},
                )
            if ":" in part:
                # Blocks Windows drive syntax and NTFS alternate data streams (file.txt:stream).
                raise PathTraversalError(
                    f"Invalid character ':' in path segment '{part}'",
                    details={"path": raw_path},
                )
            stem = part.split(".", 1)[0].upper()
            if stem in _WINDOWS_RESERVED_NAMES:
                raise PathSecurityError(
                    f"Reserved device name '{part}' is not permitted",
                    details={"path": raw_path},
                )

        if not allow_internal and raw_parts[0] == INTERNAL_METADATA_DIR:
            raise WorkspacePermissionError(
                f"Access to protected internal directory '{INTERNAL_METADATA_DIR}' is denied",
                details={"path": "/".join(raw_parts)},
            )

        rel_posix = "/".join(raw_parts)
        candidate = ws_root.joinpath(*raw_parts)

        # Canonicalize (resolves existing symlinks and verifies strict containment).
        resolved_candidate = candidate.resolve(strict=False)
        if not resolved_candidate.is_relative_to(ws_root):
            # Distinguish symlink escape vs traversal if an existing prefix is a symlink.
            if self._has_symlink_component(ws_root, raw_parts):
                raise SymlinkEscapeError(
                    f"Symlink escapes workspace boundary: '{rel_posix}'",
                    details={"path": rel_posix},
                )
            raise PathTraversalError(
                f"Resolved path escapes workspace boundary: '{rel_posix}'",
                details={"path": rel_posix},
            )

        if not allow_root and resolved_candidate == ws_root:
            raise InvalidFileOperationError(
                "Operation cannot target the workspace root directory",
                details={"path": raw_path},
            )

        if not allow_internal and resolved_candidate != ws_root:
            resolved_parts = resolved_candidate.relative_to(ws_root).parts
            if resolved_parts and resolved_parts[0] == INTERNAL_METADATA_DIR:
                raise WorkspacePermissionError(
                    f"Access to protected internal directory '{INTERNAL_METADATA_DIR}' is denied",
                    details={"path": rel_posix},
                )

        return candidate, rel_posix

    def _has_symlink_component(self, ws_root: Path, parts: list[str]) -> bool:
        current = ws_root
        for part in parts:
            current = current / part
            try:
                if current.is_symlink():
                    return True
            except OSError:
                return False
        return False

    def _check_ancestors_for_symlink_escape(
        self,
        ws_root: Path,
        target: Path,
        rel_posix: str,
    ) -> None:
        """Ensure no existing ancestor component is a symlink pointing outside ws_root."""
        rel_parts = target.relative_to(ws_root).parts
        current = ws_root
        for part in rel_parts[:-1]:
            current = current / part
            if current.is_symlink():
                self._ensure_symlink_safe(ws_root, current, rel_posix)

    def _ensure_symlink_safe(
        self,
        ws_root: Path,
        link_path: Path,
        rel_posix: str,
    ) -> None:
        resolved = link_path.resolve(strict=False)
        if not resolved.is_relative_to(ws_root):
            raise SymlinkEscapeError(
                f"Symbolic link '{rel_posix}' points outside workspace",
                details={"path": rel_posix},
            )

    def _ensure_within(
        self,
        path: Path,
        root: Path,
        *,
        workspace_id: str,
    ) -> None:
        if not path.is_relative_to(root) or path == root:
            raise PathTraversalError(
                f"Workspace '{workspace_id}' resolved outside workspaces root",
                details={"workspace_id": workspace_id},
            )

    def _check_single_file_limit(self, encoded: bytes, rel_posix: str) -> None:
        size = len(encoded)
        if size > self.max_file_size_bytes:
            raise FileSizeLimitError(
                f"File '{rel_posix}' ({size} bytes) exceeds maximum file size of "
                f"{self.max_file_size_bytes} bytes",
                details={
                    "path": rel_posix,
                    "size_bytes": size,
                    "limit_bytes": self.max_file_size_bytes,
                },
            )

    def _check_workspace_quota(
        self,
        ws_root: Path,
        *,
        new_bytes: int,
        replaced_bytes: int,
    ) -> None:
        current_total = self._calculate_workspace_size(ws_root)
        projected = current_total - replaced_bytes + new_bytes
        if projected > self.max_workspace_size_bytes:
            raise FileSizeLimitError(
                f"Workspace quota exceeded ({projected} > {self.max_workspace_size_bytes} bytes)",
                details={
                    "projected_bytes": projected,
                    "limit_bytes": self.max_workspace_size_bytes,
                },
            )

    def _calculate_workspace_size(self, ws_root: Path) -> int:
        total = 0
        stack: list[Path] = [ws_root]
        while stack:
            current = stack.pop()
            try:
                for entry in current.iterdir():
                    if entry.is_symlink():
                        continue
                    if entry.is_dir():
                        stack.append(entry)
                    elif entry.is_file():
                        total += entry.stat().st_size
            except OSError:
                continue
        return total

    def _collect_entries(
        self,
        *,
        ws_root: Path,
        directory: Path,
        recursive: bool,
        include_internal: bool,
        entries: list[dict[str, Any]],
    ) -> None:
        for child in directory.iterdir():
            if not include_internal and child.name == INTERNAL_METADATA_DIR:
                continue

            if child.is_symlink():
                resolved_child = child.resolve(strict=False)
                if not resolved_child.is_relative_to(ws_root):
                    # Never expose symlinks pointing outside the workspace.
                    continue
                # Even for internal symlinks, do not recurse to avoid cycles and
                # report only regular non-escaping entries.
                entry_type: Literal["file", "directory"] = (
                    "directory" if child.is_dir() else "file"
                )
                rel_path = child.relative_to(ws_root).as_posix()
                size_bytes = child.stat().st_size if entry_type == "file" and child.exists() else None
                entries.append(
                    {
                        "path": rel_path,
                        "name": child.name,
                        "type": entry_type,
                        "size_bytes": size_bytes,
                    }
                )
                continue

            rel_path = child.relative_to(ws_root).as_posix()
            if child.is_dir():
                entries.append(
                    {
                        "path": rel_path,
                        "name": child.name,
                        "type": "directory",
                        "size_bytes": None,
                    }
                )
                if recursive:
                    self._collect_entries(
                        ws_root=ws_root,
                        directory=child,
                        recursive=True,
                        include_internal=include_internal,
                        entries=entries,
                    )
            elif child.is_file():
                entries.append(
                    {
                        "path": rel_path,
                        "name": child.name,
                        "type": "file",
                        "size_bytes": child.stat().st_size,
                    }
                )

    def _atomic_write_bytes(self, target: Path, data: bytes) -> None:
        """Write bytes atomically within ``target.parent`` without newline mangling."""
        if target.exists() and not os.access(target, os.W_OK):
            raise WorkspacePermissionError(
                f"Permission denied writing '{target.name}'",
                details={"path": target.name},
            )

        tmp_path: Path | None = None
        try:
            with tempfile.NamedTemporaryFile(
                mode="wb",
                dir=target.parent,
                prefix=f".{target.name}.",
                suffix=".tmp",
                delete=False,
            ) as tmp_file:
                tmp_path = Path(tmp_file.name)
                tmp_file.write(data)
                tmp_file.flush()
            os.replace(tmp_path, target)
            tmp_path = None
        finally:
            if tmp_path is not None and tmp_path.exists():
                try:
                    tmp_path.unlink()
                except OSError:
                    pass

    @staticmethod
    def _validate_line_range(start_line: int | None, end_line: int | None) -> None:
        if start_line is not None and (isinstance(start_line, bool) or not isinstance(start_line, int) or start_line < 1):
            raise InvalidFileOperationError(
                "start_line must be an integer >= 1",
                details={"start_line": start_line},
            )
        if end_line is not None and (isinstance(end_line, bool) or not isinstance(end_line, int) or end_line < 1):
            raise InvalidFileOperationError(
                "end_line must be an integer >= 1",
                details={"end_line": end_line},
            )
        if start_line is not None and end_line is not None and end_line < start_line:
            raise InvalidFileOperationError(
                "end_line must be greater than or equal to start_line",
                details={"start_line": start_line, "end_line": end_line},
            )

    @staticmethod
    def _translate_os_error(
        exc: OSError,
        *,
        path: str,
        operation: str,
    ) -> FilesystemError:
        if isinstance(exc, PermissionError) or exc.errno in {errno.EACCES, errno.EPERM}:
            return WorkspacePermissionError(
                f"Permission denied during {operation} on '{path}'",
                details={"path": path, "operation": operation},
            )
        if isinstance(exc, FileNotFoundError) or exc.errno == errno.ENOENT:
            return WorkspaceFileNotFoundError(
                f"Path not found during {operation}: '{path}'",
                details={"path": path, "operation": operation},
            )
        if isinstance(exc, FileExistsError) or exc.errno == errno.EEXIST:
            return WorkspaceFileExistsError(
                f"File already exists during {operation}: '{path}'",
                details={"path": path, "operation": operation},
            )
        return FilesystemError(
            f"Filesystem error during {operation} on '{path}': {exc}",
            details={"path": path, "operation": operation},
        )
