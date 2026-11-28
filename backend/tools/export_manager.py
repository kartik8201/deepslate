"""Secure project ZIP export manager for DEEPSLATE Phase 5.

Packages project workspaces into deterministic ZIP archives stored inside each
project's protected ``.deepslate/exports`` directory while excluding VCS state,
virtual environments, caches, credentials, private keys, and escaping symlinks
or Windows junctions.
"""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime
from fnmatch import fnmatch
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import re
import stat
import sys
import tempfile
import threading
from typing import Any
from uuid import uuid4
import zipfile

from pydantic import BaseModel, Field

from backend.tools.filesystem import (
    INTERNAL_METADATA_DIR,
    MAX_WORKSPACE_SIZE_BYTES,
    FilesystemError,
    FilesystemManager,
    PathSecurityError,
    SymlinkEscapeError,
)

EXPORTS_SUBDIR = "exports"
DEFAULT_MAX_ARCHIVE_SIZE_BYTES = 104_857_600  # 100 MiB
DEFAULT_MAX_UNCOMPRESSED_BYTES = MAX_WORKSPACE_SIZE_BYTES  # 500 MiB
DEFAULT_MAX_FILE_COUNT = 5_000
DEFAULT_MAX_SINGLE_FILE_BYTES = 10_485_760  # 10 MiB

DEFAULT_EXCLUDED_DIRS: frozenset[str] = frozenset(
    {
        ".git",
        "node_modules",
        ".venv",
        "venv",
        ".env",
        "__pycache__",
        ".pytest_cache",
        ".mypy_cache",
        ".ruff_cache",
        ".tox",
        ".nox",
        INTERNAL_METADATA_DIR,
        ".ssh",
        ".gnupg",
        ".aws",
    }
)

DEFAULT_EXCLUDED_FILE_NAMES: frozenset[str] = frozenset(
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
        ".ds_store",
        "thumbs.db",
    }
)

DEFAULT_EXCLUDED_FILE_PATTERNS: tuple[str, ...] = (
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
    "*.pyc",
    "*.pyo",
    "*.pyd",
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
_EXPORT_ID_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,127}$")


class ExportError(Exception):
    """Base exception raised by :class:`ExportManager`."""

    def __init__(
        self,
        message: str,
        *,
        code: str = "EXPORT_ERROR",
        details: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.details = details or {}


class ExportNotFoundError(ExportError, FileNotFoundError):
    """Raised when a requested export archive or metadata record does not exist."""

    def __init__(
        self,
        message: str,
        *,
        details: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(message, code="EXPORT_NOT_FOUND", details=details)


class ExportLimitExceededError(ExportError, ValueError):
    """Raised when archive file count or size limits are exceeded."""

    def __init__(
        self,
        message: str,
        *,
        details: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(message, code="EXPORT_LIMIT_EXCEEDED", details=details)


class UnsafeExportEntryError(ExportError, PermissionError):
    """Raised when a symlink, Windows junction, or escaping path is encountered."""

    def __init__(
        self,
        message: str,
        *,
        details: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(message, code="UNSAFE_EXPORT_ENTRY", details=details)


class ExportConfig(BaseModel):
    """Configurable exclusion and resource limit rules for project exports."""

    excluded_dirs: frozenset[str] = DEFAULT_EXCLUDED_DIRS
    excluded_file_names: frozenset[str] = DEFAULT_EXCLUDED_FILE_NAMES
    excluded_patterns: tuple[str, ...] = DEFAULT_EXCLUDED_FILE_PATTERNS
    extra_excluded_dirs: tuple[str, ...] = ()
    extra_excluded_patterns: tuple[str, ...] = ()
    include_only_patterns: tuple[str, ...] = ()
    strict_symlinks: bool = True
    max_file_count: int = Field(default=DEFAULT_MAX_FILE_COUNT, ge=1, le=50_000)
    max_single_file_bytes: int = Field(default=DEFAULT_MAX_SINGLE_FILE_BYTES, ge=1)
    max_uncompressed_bytes: int = Field(default=DEFAULT_MAX_UNCOMPRESSED_BYTES, ge=1)
    max_archive_size_bytes: int = Field(default=DEFAULT_MAX_ARCHIVE_SIZE_BYTES, ge=1)


class ExportMetadata(BaseModel):
    """Structured metadata returned for a generated project ZIP archive."""

    export_id: str
    project_id: str
    workspace_id: str
    file_name: str
    archive_path: str
    file_size_bytes: int = Field(ge=0)
    uncompressed_size_bytes: int = Field(ge=0)
    file_count: int = Field(ge=0)
    excluded_count: int = Field(ge=0)
    checksum_sha256: str
    created_at: datetime
    included_files: list[str] = Field(default_factory=list)


class ExportManager:
    """Thread-safe, async-friendly ZIP export manager scoped to project workspaces."""

    def __init__(
        self,
        *,
        filesystem_manager: FilesystemManager | None = None,
        workspaces_dir: str | Path | None = None,
        default_config: ExportConfig | None = None,
    ) -> None:
        self.filesystem = filesystem_manager or FilesystemManager(
            workspaces_dir=workspaces_dir
        )
        self.default_config = default_config or ExportConfig()
        self._locks_guard = threading.Lock()
        self._project_locks: dict[str, threading.RLock] = {}

    # ------------------------------------------------------------------
    # Public synchronous operations
    # ------------------------------------------------------------------

    def export_project(
        self,
        project_id: str,
        *,
        config: ExportConfig | None = None,
        export_id: str | None = None,
    ) -> ExportMetadata:
        """Package a project workspace into an isolated, verified ZIP archive."""
        cfg = config or self.default_config
        resolved_export_id = self._validate_export_id(export_id or uuid4().hex)

        with self._project_lock(project_id):
            ws_root = self._resolve_workspace(project_id)
            exports_dir = self._ensure_exports_dir(ws_root)

            archive_file = exports_dir / f"{resolved_export_id}.zip"
            meta_file = exports_dir / f"{resolved_export_id}.meta.json"
            if archive_file.exists():
                raise ExportError(
                    f"Export '{resolved_export_id}' already exists for project '{project_id}'",
                    code="EXPORT_EXISTS",
                    details={"project_id": project_id, "export_id": resolved_export_id},
                )

            files_to_pack, excluded_count = self._collect_export_files(ws_root, cfg)

            tmp_zip_path: Path | None = None
            tmp_meta_path: Path | None = None
            uncompressed_total = 0
            try:
                with tempfile.NamedTemporaryFile(
                    mode="wb",
                    dir=exports_dir,
                    prefix=f".{resolved_export_id}.",
                    suffix=".zip.tmp",
                    delete=False,
                ) as tmp_fh:
                    tmp_zip_path = Path(tmp_fh.name)

                with zipfile.ZipFile(
                    tmp_zip_path,
                    mode="w",
                    compression=zipfile.ZIP_DEFLATED,
                    allowZip64=True,
                ) as zf:
                    for host_file, rel_posix in files_to_pack:
                        file_size = host_file.stat().st_size
                        if file_size > cfg.max_single_file_bytes:
                            raise ExportLimitExceededError(
                                f"File '{rel_posix}' ({file_size} bytes) exceeds max_single_file_bytes "
                                f"({cfg.max_single_file_bytes})",
                                details={"path": rel_posix, "size_bytes": file_size},
                            )
                        uncompressed_total += file_size
                        if uncompressed_total > cfg.max_uncompressed_bytes:
                            raise ExportLimitExceededError(
                                f"Uncompressed export size ({uncompressed_total} bytes) exceeds limit "
                                f"({cfg.max_uncompressed_bytes})",
                                details={"uncompressed_bytes": uncompressed_total},
                            )
                        zf.write(host_file, arcname=rel_posix)

                archive_size = tmp_zip_path.stat().st_size
                if archive_size > cfg.max_archive_size_bytes:
                    raise ExportLimitExceededError(
                        f"Generated archive size ({archive_size} bytes) exceeds limit "
                        f"({cfg.max_archive_size_bytes})",
                        details={"archive_size_bytes": archive_size},
                    )

                checksum = _compute_sha256(tmp_zip_path)
                metadata = ExportMetadata(
                    export_id=resolved_export_id,
                    project_id=project_id,
                    workspace_id=project_id,
                    file_name=f"{resolved_export_id}.zip",
                    archive_path=f"{INTERNAL_METADATA_DIR}/{EXPORTS_SUBDIR}/{resolved_export_id}.zip",
                    file_size_bytes=archive_size,
                    uncompressed_size_bytes=uncompressed_total,
                    file_count=len(files_to_pack),
                    excluded_count=excluded_count,
                    checksum_sha256=checksum,
                    created_at=datetime.now(UTC),
                    included_files=[rel for _, rel in files_to_pack],
                )

                with tempfile.NamedTemporaryFile(
                    mode="w",
                    encoding="utf-8",
                    dir=exports_dir,
                    prefix=f".{resolved_export_id}.",
                    suffix=".meta.tmp",
                    delete=False,
                ) as meta_fh:
                    tmp_meta_path = Path(meta_fh.name)
                    meta_fh.write(metadata.model_dump_json(indent=2))

                os.replace(tmp_zip_path, archive_file)
                tmp_zip_path = None
                os.replace(tmp_meta_path, meta_file)
                tmp_meta_path = None
                return metadata
            finally:
                for leftover in (tmp_zip_path, tmp_meta_path):
                    if leftover is not None and leftover.exists():
                        try:
                            leftover.unlink()
                        except OSError:
                            pass

    def get_export_path(self, project_id: str, export_id: str) -> Path:
        """Return the validated host ``Path`` to an existing export ZIP archive."""
        clean_id = self._validate_export_id(export_id)
        with self._project_lock(project_id):
            ws_root = self._resolve_workspace(project_id)
            exports_dir = self._get_existing_exports_dir(ws_root)
            if exports_dir is None:
                raise ExportNotFoundError(
                    f"Export '{clean_id}' not found for project '{project_id}'",
                    details={"project_id": project_id, "export_id": clean_id},
                )
            archive_file = exports_dir / f"{clean_id}.zip"
            if archive_file.is_symlink() or not archive_file.is_file():
                raise ExportNotFoundError(
                    f"Export '{clean_id}' not found for project '{project_id}'",
                    details={"project_id": project_id, "export_id": clean_id},
                )
            resolved = archive_file.resolve()
            if not resolved.is_relative_to(exports_dir):
                raise UnsafeExportEntryError(
                    f"Export path '{clean_id}' escapes exports directory",
                    details={"project_id": project_id, "export_id": clean_id},
                )
            return resolved

    def get_export_metadata(self, project_id: str, export_id: str) -> ExportMetadata:
        """Load persisted metadata for an existing export archive."""
        clean_id = self._validate_export_id(export_id)
        with self._project_lock(project_id):
            archive_file = self.get_export_path(project_id, clean_id)
            meta_file = archive_file.with_name(f"{clean_id}.meta.json")
            if meta_file.is_file() and not meta_file.is_symlink():
                data = json.loads(meta_file.read_text(encoding="utf-8"))
                return ExportMetadata.model_validate(data)

            # Fallback reconstruction if sidecar metadata is absent.
            with zipfile.ZipFile(archive_file, mode="r") as zf:
                names = sorted(zf.namelist())
                uncompressed = sum(info.file_size for info in zf.infolist())
            stat_res = archive_file.stat()
            return ExportMetadata(
                export_id=clean_id,
                project_id=project_id,
                workspace_id=project_id,
                file_name=archive_file.name,
                archive_path=f"{INTERNAL_METADATA_DIR}/{EXPORTS_SUBDIR}/{clean_id}.zip",
                file_size_bytes=stat_res.st_size,
                uncompressed_size_bytes=uncompressed,
                file_count=len(names),
                excluded_count=0,
                checksum_sha256=_compute_sha256(archive_file),
                created_at=datetime.fromtimestamp(stat_res.st_mtime, tz=UTC),
                included_files=names,
            )

    def list_exports(self, project_id: str) -> list[ExportMetadata]:
        """List all generated export archives for a project (newest first)."""
        with self._project_lock(project_id):
            ws_root = self._resolve_workspace(project_id)
            exports_dir = self._get_existing_exports_dir(ws_root)
            if exports_dir is None:
                return []
            items: list[ExportMetadata] = []
            for entry in exports_dir.iterdir():
                if entry.is_symlink() or not entry.is_file() or entry.suffix != ".zip":
                    continue
                export_id = entry.stem
                try:
                    items.append(self.get_export_metadata(project_id, export_id))
                except ExportError:
                    continue
            items.sort(key=lambda m: m.created_at, reverse=True)
            return items

    def verify_archive(self, project_id: str, export_id: str) -> bool:
        """Verify ZIP structural integrity and stored SHA-256 checksum."""
        clean_id = self._validate_export_id(export_id)
        with self._project_lock(project_id):
            archive_file = self.get_export_path(project_id, clean_id)
            meta_file = archive_file.with_name(f"{clean_id}.meta.json")
            expected_checksum: str | None = None
            if meta_file.is_file() and not meta_file.is_symlink():
                meta = self.get_export_metadata(project_id, clean_id)
                expected_checksum = meta.checksum_sha256

            try:
                with zipfile.ZipFile(archive_file, mode="r") as zf:
                    if zf.testzip() is not None:
                        return False
            except (zipfile.BadZipFile, OSError):
                return False

            if expected_checksum is not None:
                return _compute_sha256(archive_file) == expected_checksum
            return True

    def cleanup_export(self, project_id: str, export_id: str) -> bool:
        """Safely delete a single generated export archive and its metadata."""
        clean_id = self._validate_export_id(export_id)
        with self._project_lock(project_id):
            ws_root = self._resolve_workspace(project_id)
            exports_dir = self._get_existing_exports_dir(ws_root)
            if exports_dir is None:
                return False

            archive_file = exports_dir / f"{clean_id}.zip"
            meta_file = exports_dir / f"{clean_id}.meta.json"
            deleted = False
            for candidate in (archive_file, meta_file):
                if candidate.exists() and not candidate.is_symlink() and candidate.is_file():
                    if candidate.resolve().is_relative_to(exports_dir):
                        candidate.unlink()
                        deleted = True
            return deleted

    def cleanup_exports(
        self,
        project_id: str,
        *,
        keep_latest: int = 0,
        max_age_seconds: int | None = None,
    ) -> list[str]:
        """Remove generated export archives matching retention criteria."""
        if keep_latest < 0:
            raise ValueError("keep_latest must be >= 0")
        if max_age_seconds is not None and max_age_seconds < 0:
            raise ValueError("max_age_seconds must be >= 0")

        with self._project_lock(project_id):
            exports = self.list_exports(project_id)
            now = datetime.now(UTC)
            removed: list[str] = []

            for idx, meta in enumerate(exports):
                if idx < keep_latest:
                    continue
                if max_age_seconds is not None:
                    age = (now - meta.created_at).total_seconds()
                    if age < max_age_seconds:
                        continue
                if self.cleanup_export(project_id, meta.export_id):
                    removed.append(meta.export_id)
            return removed

    # ------------------------------------------------------------------
    # Asynchronous wrappers
    # ------------------------------------------------------------------

    async def aexport_project(
        self,
        project_id: str,
        *,
        config: ExportConfig | None = None,
        export_id: str | None = None,
    ) -> ExportMetadata:
        return await asyncio.to_thread(
            self.export_project, project_id, config=config, export_id=export_id
        )

    async def aget_export_path(self, project_id: str, export_id: str) -> Path:
        return await asyncio.to_thread(self.get_export_path, project_id, export_id)

    async def aget_export_metadata(self, project_id: str, export_id: str) -> ExportMetadata:
        return await asyncio.to_thread(self.get_export_metadata, project_id, export_id)

    async def alist_exports(self, project_id: str) -> list[ExportMetadata]:
        return await asyncio.to_thread(self.list_exports, project_id)

    async def averify_archive(self, project_id: str, export_id: str) -> bool:
        return await asyncio.to_thread(self.verify_archive, project_id, export_id)

    async def acleanup_export(self, project_id: str, export_id: str) -> bool:
        return await asyncio.to_thread(self.cleanup_export, project_id, export_id)

    async def acleanup_exports(
        self,
        project_id: str,
        *,
        keep_latest: int = 0,
        max_age_seconds: int | None = None,
    ) -> list[str]:
        return await asyncio.to_thread(
            self.cleanup_exports,
            project_id,
            keep_latest=keep_latest,
            max_age_seconds=max_age_seconds,
        )

    # ------------------------------------------------------------------
    # Internal collection, exclusion, and security helpers
    # ------------------------------------------------------------------

    def _project_lock(self, project_id: str) -> threading.RLock:
        return self.filesystem.workspace_lock(project_id)

    def _resolve_workspace(self, project_id: str) -> Path:
        ws_root = self.filesystem.get_workspace_path(project_id)
        if _is_symlink_or_junction(ws_root):
            raise UnsafeExportEntryError(
                f"Workspace root for '{project_id}' cannot be a symlink or junction",
                details={"project_id": project_id},
            )
        return ws_root

    def _ensure_exports_dir(self, ws_root: Path) -> Path:
        internal_dir = ws_root / INTERNAL_METADATA_DIR
        if _is_symlink_or_junction(internal_dir):
            raise UnsafeExportEntryError("Internal metadata directory cannot be a symlink")
        internal_dir.mkdir(exist_ok=True)

        exports_dir = internal_dir / EXPORTS_SUBDIR
        if _is_symlink_or_junction(exports_dir):
            raise UnsafeExportEntryError("Exports directory cannot be a symlink")
        exports_dir.mkdir(exist_ok=True)
        resolved = exports_dir.resolve()
        if not resolved.is_relative_to(ws_root):
            raise PathSecurityError("Exports directory resolved outside workspace")
        return resolved

    def _get_existing_exports_dir(self, ws_root: Path) -> Path | None:
        exports_dir = ws_root / INTERNAL_METADATA_DIR / EXPORTS_SUBDIR
        if not exports_dir.exists():
            return None
        if _is_symlink_or_junction(exports_dir) or not exports_dir.is_dir():
            raise UnsafeExportEntryError("Exports directory is invalid or a symlink")
        resolved = exports_dir.resolve()
        if not resolved.is_relative_to(ws_root):
            raise PathSecurityError("Exports directory resolved outside workspace")
        return resolved

    def _collect_export_files(
        self,
        ws_root: Path,
        cfg: ExportConfig,
    ) -> tuple[list[tuple[Path, str]], int]:
        excluded_dirs = {d.lower() for d in cfg.excluded_dirs} | {
            d.lower() for d in cfg.extra_excluded_dirs
        }
        # Always protect internal DEEPSLATE metadata and Git state from export leakage.
        excluded_dirs.add(INTERNAL_METADATA_DIR.lower())
        excluded_dirs.add(".git")

        excluded_names = {n.lower() for n in cfg.excluded_file_names}
        excluded_patterns = tuple(
            p.lower() for p in (*cfg.excluded_patterns, *cfg.extra_excluded_patterns)
        )
        include_patterns = tuple(p.lower() for p in cfg.include_only_patterns)

        collected: list[tuple[Path, str]] = []
        excluded_count = 0

        def _walk(directory: Path) -> None:
            nonlocal excluded_count
            try:
                children = sorted(directory.iterdir(), key=lambda p: p.name)
            except OSError as exc:
                raise FilesystemError(
                    f"Unable to read workspace directory '{directory.name}': {exc}"
                ) from exc

            for child in children:
                rel_posix = child.relative_to(ws_root).as_posix()

                if _is_symlink_or_junction(child):
                    resolved_target = child.resolve(strict=False)
                    if cfg.strict_symlinks or not resolved_target.is_relative_to(ws_root):
                        raise UnsafeExportEntryError(
                            f"Symbolic link or junction is prohibited in export: '{rel_posix}'",
                            details={"path": rel_posix},
                        )
                    excluded_count += 1
                    continue

                if child.is_dir():
                    if child.name.lower() in excluded_dirs:
                        excluded_count += 1
                        continue
                    _walk(child)
                    continue

                if not child.is_file():
                    continue

                if _is_sensitive_or_excluded_file(
                    rel_posix=rel_posix,
                    file_name=child.name,
                    excluded_names=excluded_names,
                    excluded_patterns=excluded_patterns,
                    include_patterns=include_patterns,
                ):
                    excluded_count += 1
                    continue

                # Canonical containment check before adding to archive list.
                resolved_file = child.resolve(strict=True)
                if not resolved_file.is_relative_to(ws_root):
                    raise PathSecurityError(
                        f"File resolved outside workspace boundary: '{rel_posix}'",
                        details={"path": rel_posix},
                    )

                if len(collected) >= cfg.max_file_count:
                    raise ExportLimitExceededError(
                        f"Workspace file count exceeds max_file_count ({cfg.max_file_count})",
                        details={"max_file_count": cfg.max_file_count},
                    )
                collected.append((resolved_file, rel_posix))

        _walk(ws_root)
        return collected, excluded_count

    @staticmethod
    def _validate_export_id(export_id: str) -> str:
        if (
            not isinstance(export_id, str)
            or "\x00" in export_id
            or not _EXPORT_ID_PATTERN.fullmatch(export_id)
        ):
            raise ExportError(
                f"Invalid export identifier '{export_id}'",
                code="INVALID_EXPORT_ID",
                details={"export_id": export_id},
            )
        return export_id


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


def _is_sensitive_or_excluded_file(
    *,
    rel_posix: str,
    file_name: str,
    excluded_names: set[str],
    excluded_patterns: tuple[str, ...],
    include_patterns: tuple[str, ...],
) -> bool:
    lower_name = file_name.lower()
    lower_rel = rel_posix.lower()

    if lower_name in excluded_names:
        return True

    # Exclude .env, .env.*, and *.env secret files while preserving harmless templates.
    if (
        lower_name == ".env" or lower_name.startswith(".env.") or lower_name.endswith(".env")
    ) and lower_name not in _SAFE_ENV_TEMPLATES:
        return True

    for pattern in excluded_patterns:
        if fnmatch(lower_name, pattern) or fnmatch(lower_rel, pattern):
            return True

    if include_patterns:
        if not any(
            fnmatch(lower_name, pat) or fnmatch(lower_rel, pat) for pat in include_patterns
        ):
            return True

    return False


def _compute_sha256(file_path: Path) -> str:
    digest = hashlib.sha256()
    with file_path.open("rb") as fh:
        while True:
            chunk = fh.read(65536)
            if not chunk:
                break
            digest.update(chunk)
    return digest.hexdigest()
