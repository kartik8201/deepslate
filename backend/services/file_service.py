"""Workspace file listing and content reading service with strict path security."""

import os
from pathlib import Path, PurePosixPath

from backend.api.errors import AppError
from backend.schemas.project import FileContentResponse, FileEntry

MAX_READ_FILE_BYTES = 1_048_576  # 1 MB per API_CONTRACTS.md Section 8.4
INTERNAL_METADATA_DIR = ".deepslate"


def _validate_relative_posix_path(raw_path: str, *, allow_empty: bool) -> PurePosixPath:
    """Validate and normalize a user-supplied POSIX relative path.

    Rejects null bytes, backslashes, Windows drive letters, leading slashes,
    '.' / '..' traversal segments, and '.deepslate' internal paths.
    """
    if "\x00" in raw_path:
        raise AppError(
            status_code=400,
            code="BAD_REQUEST",
            message="Invalid path: null bytes are not allowed",
        )

    if "\\" in raw_path or ":" in raw_path:
        raise AppError(
            status_code=400,
            code="BAD_REQUEST",
            message="Invalid path: only relative POSIX paths are allowed",
        )

    if raw_path.startswith("/"):
        raise AppError(
            status_code=400,
            code="BAD_REQUEST",
            message="Invalid path: absolute paths are not allowed",
        )

    if raw_path == "":
        if allow_empty:
            return PurePosixPath("")
        raise AppError(
            status_code=400,
            code="BAD_REQUEST",
            message="File path must not be empty",
        )

    segments = raw_path.split("/")
    for seg in segments:
        if seg in ("", ".", ".."):
            raise AppError(
                status_code=400,
                code="BAD_REQUEST",
                message="Invalid path: traversal segments and empty segments are not allowed",
            )

    if segments[0] == INTERNAL_METADATA_DIR:
        raise AppError(
            status_code=400,
            code="BAD_REQUEST",
            message="Access to internal '.deepslate' directory is not allowed",
        )

    return PurePosixPath(*segments)


def _resolve_workspace_root(workspaces_dir: Path, workspace_id: str) -> Path:
    """Resolve and verify the project's workspace root directory."""
    if not workspace_id or workspace_id in (".", "..") or "/" in workspace_id or "\\" in workspace_id:
        raise AppError(
            status_code=404,
            code="NOT_FOUND",
            message="Project workspace not found",
        )
    workspaces_root = workspaces_dir.resolve()
    workspace_root = (workspaces_root / workspace_id).resolve()
    if workspace_root.parent != workspaces_root or not workspace_root.is_dir():
        raise AppError(
            status_code=404,
            code="NOT_FOUND",
            message="Project workspace directory not found",
        )
    return workspace_root


def _resolve_safe_target(workspace_root: Path, rel_path: PurePosixPath) -> Path:
    """Resolve rel_path inside workspace_root and block symlink escapes."""
    if not rel_path.parts:
        return workspace_root

    # Check each component along the path so even broken symlinks escaping
    # the workspace are caught as traversal/escape attempts.
    current = workspace_root
    for part in rel_path.parts:
        current = current / part
        if current.is_symlink():
            resolved_link = current.resolve()
            if not resolved_link.is_relative_to(workspace_root):
                raise AppError(
                    status_code=400,
                    code="BAD_REQUEST",
                    message="Invalid path: symlink escapes project workspace",
                )

    resolved = current.resolve()
    if not resolved.is_relative_to(workspace_root):
        raise AppError(
            status_code=400,
            code="BAD_REQUEST",
            message="Invalid path: path escapes project workspace",
        )
    return resolved


def list_workspace_files(
    workspaces_dir: Path,
    workspace_id: str,
    *,
    subpath: str = "",
) -> tuple[str, list[FileEntry]]:
    """List files and directories in a project workspace, excluding .deepslate/."""
    workspace_root = _resolve_workspace_root(workspaces_dir, workspace_id)
    rel_path = _validate_relative_posix_path(subpath, allow_empty=True)
    target_dir = _resolve_safe_target(workspace_root, rel_path)

    if not target_dir.exists():
        raise AppError(
            status_code=404,
            code="NOT_FOUND",
            message=f"Directory '{subpath}' was not found",
            details={"resource": "directory", "path": subpath},
        )
    if not target_dir.is_dir():
        raise AppError(
            status_code=400,
            code="BAD_REQUEST",
            message=f"Path '{subpath}' is not a directory",
        )

    entries: list[FileEntry] = []

    def _walk(current_dir: Path) -> None:
        try:
            children = sorted(current_dir.iterdir(), key=lambda p: p.name)
        except OSError:
            return

        for child in children:
            if child.name == INTERNAL_METADATA_DIR:
                continue

            # Skip any symlink that escapes the workspace root
            try:
                resolved_child = child.resolve()
            except OSError:
                continue
            if not resolved_child.is_relative_to(workspace_root):
                continue

            posix_rel = resolved_child.relative_to(workspace_root).as_posix()
            # If child is a symlink inside workspace, use its logical relative path
            if child.is_symlink():
                posix_rel = child.relative_to(workspace_root).as_posix()

            if resolved_child.is_dir():
                entries.append(
                    FileEntry(
                        path=posix_rel,
                        name=child.name,
                        type="directory",
                        size_bytes=None,
                    )
                )
                _walk(child)
            elif resolved_child.is_file():
                entries.append(
                    FileEntry(
                        path=posix_rel,
                        name=child.name,
                        type="file",
                        size_bytes=resolved_child.stat().st_size,
                    )
                )

    _walk(target_dir)
    root_label = "" if not rel_path.parts else rel_path.as_posix()
    return root_label, entries


def read_workspace_file(
    workspaces_dir: Path,
    workspace_id: str,
    project_id: str,
    *,
    file_path: str,
) -> FileContentResponse:
    """Read a single UTF-8 text file from inside the project workspace."""
    workspace_root = _resolve_workspace_root(workspaces_dir, workspace_id)
    rel_path = _validate_relative_posix_path(file_path, allow_empty=False)
    target_file = _resolve_safe_target(workspace_root, rel_path)

    if not target_file.exists():
        raise AppError(
            status_code=404,
            code="NOT_FOUND",
            message=f"File '{file_path}' was not found",
            details={"resource": "file", "path": file_path},
        )
    if not target_file.is_file():
        raise AppError(
            status_code=400,
            code="BAD_REQUEST",
            message=f"Path '{file_path}' is not a regular file",
        )

    size_bytes = target_file.stat().st_size
    if size_bytes > MAX_READ_FILE_BYTES:
        raise AppError(
            status_code=400,
            code="BAD_REQUEST",
            message=f"File '{file_path}' exceeds maximum readable size of {MAX_READ_FILE_BYTES} bytes",
        )

    try:
        content = target_file.read_text(encoding="utf-8")
    except UnicodeDecodeError:
        raise AppError(
            status_code=400,
            code="BAD_REQUEST",
            message=f"File '{file_path}' is not valid UTF-8 text",
        )

    from uuid import UUID

    return FileContentResponse(
        project_id=UUID(project_id),
        path=rel_path.as_posix(),
        content=content,
        size_bytes=size_bytes,
        encoding="utf-8",
    )
