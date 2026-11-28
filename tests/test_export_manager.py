"""Comprehensive pytest suite for :mod:`backend.tools.export_manager`."""

from __future__ import annotations

import asyncio
import hashlib
import os
from pathlib import Path
import stat
from typing import Any
from unittest.mock import patch
import zipfile

import pytest

from backend.tools import (
    ExportConfig,
    ExportError,
    ExportLimitExceededError,
    ExportManager,
    ExportMetadata,
    ExportNotFoundError,
    FilesystemManager,
    InvalidWorkspaceError,
    PathSecurityError,
    UnsafeExportEntryError,
    WorkspaceNotFoundError,
)


@pytest.fixture
def fs_manager(tmp_path: Path) -> FilesystemManager:
    fs = FilesystemManager(workspaces_dir=tmp_path / "workspaces")
    fs.create_workspace("proj-alpha")
    fs.create_workspace("proj-beta")
    return fs


@pytest.fixture
def export_manager(fs_manager: FilesystemManager) -> ExportManager:
    return ExportManager(filesystem_manager=fs_manager)


def _try_symlink(link_path: Path, target_path: Path, *, target_is_directory: bool = False) -> None:
    try:
        link_path.symlink_to(target_path, target_is_directory=target_is_directory)
    except OSError as exc:
        pytest.skip(f"Symbolic links are not permitted in this environment: {exc}")


# ---------------------------------------------------------------------------
# Archive generation, directory structure, integrity, and cleanup
# ---------------------------------------------------------------------------


class TestExportArchiveAndIntegrity:
    def test_exports_project_preserving_structure_and_metadata(
        self,
        fs_manager: FilesystemManager,
        export_manager: ExportManager,
    ) -> None:
        fs_manager.create_file("proj-alpha", "README.md", "# Demo\n")
        fs_manager.create_file("proj-alpha", "src/app.py", "print('hello')\n")
        fs_manager.create_file("proj-alpha", "src/utils/math.py", "def add(a, b): return a + b\n")
        fs_manager.create_file("proj-alpha", "tests/test_app.py", "def test_ok(): assert True\n")
        fs_manager.create_file("proj-alpha", ".env.example", "APP_ENV=development\n")

        meta = export_manager.export_project("proj-alpha")
        assert isinstance(meta, ExportMetadata)
        assert meta.project_id == "proj-alpha"
        assert meta.workspace_id == "proj-alpha"
        assert meta.file_name == f"{meta.export_id}.zip"
        assert meta.archive_path == f".deepslate/exports/{meta.export_id}.zip"
        assert meta.file_count == 5
        assert meta.file_size_bytes > 0
        assert meta.uncompressed_size_bytes > 0
        assert len(meta.checksum_sha256) == 64

        archive_path = export_manager.get_export_path("proj-alpha", meta.export_id)
        assert archive_path.is_file()
        assert hashlib.sha256(archive_path.read_bytes()).hexdigest() == meta.checksum_sha256
        assert export_manager.verify_archive("proj-alpha", meta.export_id) is True

        with zipfile.ZipFile(archive_path, "r") as zf:
            names = set(zf.namelist())
            assert names == {
                "README.md",
                "src/app.py",
                "src/utils/math.py",
                "tests/test_app.py",
                ".env.example",
            }
            assert zf.read("src/app.py").decode("utf-8") == "print('hello')\n"

        # Tampering with archive fails verification
        archive_path.write_bytes(b"corrupted-zip-data")
        assert export_manager.verify_archive("proj-alpha", meta.export_id) is False

    def test_cleanup_single_and_retention_exports(
        self,
        fs_manager: FilesystemManager,
        export_manager: ExportManager,
    ) -> None:
        fs_manager.create_file("proj-alpha", "src/main.py", "x = 1\n")
        m1 = export_manager.export_project("proj-alpha", export_id="exp-1")
        m2 = export_manager.export_project("proj-alpha", export_id="exp-2")
        m3 = export_manager.export_project("proj-alpha", export_id="exp-3")

        listed = export_manager.list_exports("proj-alpha")
        assert {m.export_id for m in listed} == {m1.export_id, m2.export_id, m3.export_id}

        # Keep latest 1 -> removes 2 older exports while preserving source files
        removed = export_manager.cleanup_exports("proj-alpha", keep_latest=1)
        assert len(removed) == 2
        assert len(export_manager.list_exports("proj-alpha")) == 1

        remaining_id = export_manager.list_exports("proj-alpha")[0].export_id
        assert export_manager.cleanup_export("proj-alpha", remaining_id) is True
        assert export_manager.cleanup_export("proj-alpha", remaining_id) is False
        assert export_manager.list_exports("proj-alpha") == []
        assert fs_manager.read_file("proj-alpha", "src/main.py")["content"] == "x = 1\n"


# ---------------------------------------------------------------------------
# Exclusions, sensitive files, and configurability
# ---------------------------------------------------------------------------


class TestExclusionsAndConfiguration:
    def test_excludes_sensitive_and_unnecessary_files_by_default(
        self,
        fs_manager: FilesystemManager,
        export_manager: ExportManager,
    ) -> None:
        fs_manager.create_file("proj-alpha", "src/main.py", "print('safe')\n")
        fs_manager.create_file("proj-alpha", ".env.example", "PORT=8000\n")

        ws_root = fs_manager.get_workspace_path("proj-alpha")
        (ws_root / ".git").mkdir(exist_ok=True)
        (ws_root / ".git" / "config").write_text("[core]\n", encoding="utf-8")
        (ws_root / ".env").write_text("GEMINI_API_KEY=secret\n", encoding="utf-8")
        (ws_root / ".env.production").write_text("JWT_SECRET_KEY=secret\n", encoding="utf-8")
        (ws_root / "prod.env").write_text("DB_PASSWORD=secret\n", encoding="utf-8")
        (ws_root / "node_modules" / "pkg").mkdir(parents=True, exist_ok=True)
        (ws_root / "node_modules" / "pkg" / "index.js").write_text("module.exports={}", encoding="utf-8")
        (ws_root / ".venv" / "Lib").mkdir(parents=True, exist_ok=True)
        (ws_root / ".venv" / "Lib" / "site.py").write_text("pass", encoding="utf-8")
        (ws_root / "src" / "__pycache__").mkdir(parents=True, exist_ok=True)
        (ws_root / "src" / "__pycache__" / "main.cpython-311.pyc").write_bytes(b"\x00\x01")
        (ws_root / ".pytest_cache").mkdir(exist_ok=True)
        (ws_root / ".pytest_cache" / "README.md").write_text("cache", encoding="utf-8")
        (ws_root / ".deepslate" / "internal.json").write_text('{"token":"x"}', encoding="utf-8")
        (ws_root / "server.key").write_text("PRIVATE KEY", encoding="utf-8")
        (ws_root / "cert.pem").write_text("PEM DATA", encoding="utf-8")
        (ws_root / "id_rsa").write_text("SSH PRIVATE KEY", encoding="utf-8")
        (ws_root / "credentials.json").write_text('{"secret":"abc"}', encoding="utf-8")
        (ws_root / "app.secrets.yaml").write_text("password: 123", encoding="utf-8")

        meta = export_manager.export_project("proj-alpha")
        assert meta.file_count == 2
        assert set(meta.included_files) == {"src/main.py", ".env.example"}
        assert meta.excluded_count >= 12

        archive = export_manager.get_export_path("proj-alpha", meta.export_id)
        with zipfile.ZipFile(archive, "r") as zf:
            names = set(zf.namelist())
            assert names == {"src/main.py", ".env.example"}

    def test_configurable_extra_exclusions_and_include_patterns(
        self,
        fs_manager: FilesystemManager,
        export_manager: ExportManager,
    ) -> None:
        fs_manager.create_file("proj-alpha", "src/app.py", "a = 1\n")
        fs_manager.create_file("proj-alpha", "docs/notes.md", "notes\n")
        fs_manager.create_file("proj-alpha", "logs/debug.log", "log\n")

        ws_root = fs_manager.get_workspace_path("proj-alpha")
        (ws_root / "credentials.json").write_text('{"k":"v"}', encoding="utf-8")

        cfg = ExportConfig(
            extra_excluded_dirs=("logs",),
            extra_excluded_patterns=("*.md",),
        )
        meta = export_manager.export_project("proj-alpha", config=cfg)
        assert meta.included_files == ["src/app.py"]

        # include_only_patterns still enforces default sensitive file exclusions
        cfg_json = ExportConfig(include_only_patterns=("*.json", "*.py"))
        meta_json = export_manager.export_project("proj-alpha", config=cfg_json)
        assert meta_json.included_files == ["src/app.py"]
        assert "credentials.json" not in meta_json.included_files


# ---------------------------------------------------------------------------
# Security: symlinks, junctions, path traversal, cross-project isolation, limits
# ---------------------------------------------------------------------------


class TestSecurityAndLimits:
    def test_cross_project_isolation(
        self,
        fs_manager: FilesystemManager,
        export_manager: ExportManager,
    ) -> None:
        fs_manager.create_file("proj-alpha", "alpha.py", "ALPHA = True\n")
        fs_manager.create_file("proj-beta", "beta.py", "BETA = True\n")

        meta_a = export_manager.export_project("proj-alpha", export_id="alpha-exp")
        assert meta_a.included_files == ["alpha.py"]

        with pytest.raises(ExportNotFoundError):
            export_manager.get_export_metadata("proj-beta", "alpha-exp")
        with pytest.raises(ExportNotFoundError):
            export_manager.get_export_path("proj-beta", "alpha-exp")
        assert export_manager.cleanup_export("proj-beta", "alpha-exp") is False
        assert export_manager.verify_archive("proj-alpha", "alpha-exp") is True

    def test_invalid_ids_and_missing_workspace_errors(
        self,
        export_manager: ExportManager,
    ) -> None:
        for bad_ws in ("", "..", "../other", "a/b", "CON"):
            with pytest.raises(InvalidWorkspaceError):
                export_manager.export_project(bad_ws)

        with pytest.raises(WorkspaceNotFoundError):
            export_manager.export_project("does-not-exist")

        for bad_export_id in ("", "../escape", "a/b", "bad.zip", "exp\x00evil"):
            with pytest.raises(ExportError):
                export_manager.get_export_path("proj-alpha", bad_export_id)

    def test_blocks_real_symlinks_when_os_permits(
        self,
        tmp_path: Path,
        fs_manager: FilesystemManager,
        export_manager: ExportManager,
    ) -> None:
        outside = tmp_path / "outside_secret.txt"
        outside.write_text("TOP SECRET", encoding="utf-8")

        ws_root = fs_manager.get_workspace_path("proj-alpha")
        link = ws_root / "leak.txt"
        _try_symlink(link, outside)

        with pytest.raises(UnsafeExportEntryError):
            export_manager.export_project("proj-alpha")

    def test_blocks_symlinks_and_windows_junctions_deterministically(
        self,
        tmp_path: Path,
        fs_manager: FilesystemManager,
        export_manager: ExportManager,
    ) -> None:
        fs_manager.create_file("proj-alpha", "src/ok.py", "ok = True\n")
        ws_root = fs_manager.get_workspace_path("proj-alpha")
        target_entry = ws_root / "src" / "junction_dir"
        target_entry.mkdir(parents=True, exist_ok=True)

        # Case 1: Symbolic link detected
        orig_is_symlink = Path.is_symlink

        def fake_is_symlink(self_path: Path) -> bool:
            if self_path == target_entry:
                return True
            return orig_is_symlink(self_path)

        with patch.object(Path, "is_symlink", fake_is_symlink):
            with pytest.raises(UnsafeExportEntryError):
                export_manager.export_project("proj-alpha")

        # Case 2: Windows NTFS junction (FILE_ATTRIBUTE_REPARSE_POINT) even when is_symlink() is False
        reparse_flag = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x0400)
        orig_lstat = os.lstat

        class FakeStat:
            def __init__(self, real: os.stat_result) -> None:
                self.st_mode = real.st_mode
                self.st_file_attributes = getattr(real, "st_file_attributes", 0) | reparse_flag

        def fake_lstat(path: Path | str, *args: Any, **kwargs: Any) -> Any:
            real = orig_lstat(path, *args, **kwargs)
            if Path(path) == target_entry:
                return FakeStat(real)
            return real

        with (
            patch("backend.tools.export_manager.sys.platform", "win32"),
            patch("backend.tools.export_manager.os.lstat", fake_lstat),
        ):
            with pytest.raises(UnsafeExportEntryError):
                export_manager.export_project("proj-alpha")

        # Non-strict mode skips internal symlinks safely while still rejecting outside escapes
        outside = (tmp_path / "outside.txt").resolve()
        outside.write_text("SECRET", encoding="utf-8")
        orig_resolve = Path.resolve

        def fake_resolve(self_path: Path, strict: bool = False) -> Path:
            if self_path == target_entry:
                return outside
            return orig_resolve(self_path, strict=strict)

        with (
            patch.object(Path, "is_symlink", fake_is_symlink),
            patch.object(Path, "resolve", fake_resolve),
        ):
            with pytest.raises(UnsafeExportEntryError):
                export_manager.export_project(
                    "proj-alpha", config=ExportConfig(strict_symlinks=False)
                )

    def test_enforces_file_count_and_size_limits_and_cleans_up_temp_files(
        self,
        fs_manager: FilesystemManager,
        export_manager: ExportManager,
    ) -> None:
        fs_manager.create_file("proj-alpha", "f1.txt", "A" * 50)
        fs_manager.create_file("proj-alpha", "f2.txt", "B" * 50)
        fs_manager.create_file("proj-alpha", "f3.txt", "C" * 50)

        with pytest.raises(ExportLimitExceededError, match="max_file_count"):
            export_manager.export_project("proj-alpha", config=ExportConfig(max_file_count=2))

        with pytest.raises(ExportLimitExceededError, match="max_single_file_bytes"):
            export_manager.export_project(
                "proj-alpha", config=ExportConfig(max_single_file_bytes=40)
            )

        with pytest.raises(ExportLimitExceededError, match="Uncompressed export size"):
            export_manager.export_project(
                "proj-alpha", config=ExportConfig(max_uncompressed_bytes=120)
            )

        with pytest.raises(ExportLimitExceededError, match="Generated archive size"):
            export_manager.export_project(
                "proj-alpha", config=ExportConfig(max_archive_size_bytes=10)
            )

        # Ensure no failed export or temp artifacts were persisted
        assert export_manager.list_exports("proj-alpha") == []

    def test_duplicate_export_id_raises_export_exists(
        self,
        fs_manager: FilesystemManager,
        export_manager: ExportManager,
    ) -> None:
        fs_manager.create_file("proj-alpha", "app.py", "x = 1\n")
        export_manager.export_project("proj-alpha", export_id="dup-id")
        with pytest.raises(ExportError) as exc_info:
            export_manager.export_project("proj-alpha", export_id="dup-id")
        assert exc_info.value.code == "EXPORT_EXISTS"


# ---------------------------------------------------------------------------
# Concurrent & asynchronous exports
# ---------------------------------------------------------------------------


class TestAsyncAndConcurrentExports:
    async def test_concurrent_and_async_exports(
        self,
        fs_manager: FilesystemManager,
        export_manager: ExportManager,
    ) -> None:
        fs_manager.create_file("proj-alpha", "a.py", "A = 1\n")
        fs_manager.create_file("proj-beta", "b.py", "B = 2\n")

        m_a1, m_a2, m_b = await asyncio.gather(
            export_manager.aexport_project("proj-alpha"),
            export_manager.aexport_project("proj-alpha"),
            export_manager.aexport_project("proj-beta"),
        )
        assert m_a1.export_id != m_a2.export_id
        assert await export_manager.averify_archive("proj-alpha", m_a1.export_id) is True
        assert await export_manager.averify_archive("proj-alpha", m_a2.export_id) is True
        assert await export_manager.averify_archive("proj-beta", m_b.export_id) is True

        alpha_list = await export_manager.alist_exports("proj-alpha")
        assert len(alpha_list) == 2

        assert await export_manager.acleanup_export("proj-beta", m_b.export_id) is True
        assert await export_manager.alist_exports("proj-beta") == []
