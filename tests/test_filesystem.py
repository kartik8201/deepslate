"""Comprehensive pytest suite for :mod:`backend.tools.filesystem`."""

from __future__ import annotations

import os
import stat
import sys
from pathlib import Path
from unittest.mock import patch

import pytest

from backend.tools import (
    FileSizeLimitError,
    FilesystemManager,
    InvalidFileOperationError,
    InvalidWorkspaceError,
    PathSecurityError,
    PathTraversalError,
    SymlinkEscapeError,
    WorkspaceFileExistsError,
    WorkspaceFileNotFoundError,
    WorkspaceNotFoundError,
    WorkspacePermissionError,
)


@pytest.fixture
def fs_manager(tmp_path: Path) -> FilesystemManager:
    """Provide a FilesystemManager rooted in an isolated temporary directory."""
    manager = FilesystemManager(workspaces_dir=tmp_path / "workspaces")
    manager.create_workspace("project-alpha")
    manager.create_workspace("project-beta")
    return manager


def _try_symlink(link_path: Path, target_path: Path, *, target_is_directory: bool = False) -> None:
    """Create a symlink or skip the test if the host OS denies symlink privilege."""
    try:
        link_path.symlink_to(target_path, target_is_directory=target_is_directory)
    except OSError as exc:
        pytest.skip(f"Symbolic links are not permitted in this environment: {exc}")


# ---------------------------------------------------------------------------
# Workspace lifecycle & multi-workspace isolation
# ---------------------------------------------------------------------------


class TestWorkspaceManagement:
    def test_create_workspace_provisions_standard_directories(self, tmp_path: Path) -> None:
        manager = FilesystemManager(tmp_path / "ws")
        ws_path = manager.create_workspace("proj-123")

        assert ws_path.is_dir()
        assert manager.workspace_exists("proj-123") is True
        assert manager.get_workspace_path("proj-123") == ws_path
        for sub in ("src", "tests", "docs", "generated", ".deepslate"):
            assert (ws_path / sub).is_dir()

    def test_multiple_workspaces_are_completely_isolated(self, fs_manager: FilesystemManager) -> None:
        fs_manager.create_file("project-alpha", "src/config.py", "ENV = 'alpha'\n")
        fs_manager.create_file("project-beta", "src/config.py", "ENV = 'beta'\n")
        fs_manager.create_file("project-alpha", "only_alpha.txt", "secret alpha")

        alpha_read = fs_manager.read_file("project-alpha", "src/config.py")
        beta_read = fs_manager.read_file("project-beta", "src/config.py")

        assert alpha_read["content"] == "ENV = 'alpha'\n"
        assert beta_read["content"] == "ENV = 'beta'\n"

        with pytest.raises(WorkspaceFileNotFoundError):
            fs_manager.read_file("project-beta", "only_alpha.txt")

        beta_files = fs_manager.list_files("project-beta")
        beta_paths = {entry["path"] for entry in beta_files["entries"]}
        assert "only_alpha.txt" not in beta_paths
        assert "src/config.py" in beta_paths

    def test_missing_workspace_raises_workspace_not_found(self, fs_manager: FilesystemManager) -> None:
        with pytest.raises(WorkspaceNotFoundError):
            fs_manager.read_file("nonexistent-ws", "main.py")
        with pytest.raises(WorkspaceNotFoundError):
            fs_manager.create_file("nonexistent-ws", "main.py", "print(1)")
        with pytest.raises(WorkspaceNotFoundError):
            fs_manager.list_files("nonexistent-ws")

    def test_auto_create_workspace_creates_on_create_file(self, tmp_path: Path) -> None:
        manager = FilesystemManager(tmp_path / "ws", auto_create_workspace=True)
        res = manager.create_file("fresh-ws", "app.py", "x = 1\n")
        assert res["created"] is True
        assert manager.workspace_exists("fresh-ws") is True
        assert manager.read_file("fresh-ws", "app.py")["content"] == "x = 1\n"

    @pytest.mark.parametrize(
        "bad_ws_id",
        [
            "",
            ".",
            "..",
            "../other",
            "a/b",
            "a\\b",
            "ws\x00evil",
            "ws with space",
            "-leading-dash",
            "CON",
            "nul.txt",
        ],
    )
    def test_invalid_workspace_ids_are_rejected(
        self, fs_manager: FilesystemManager, bad_ws_id: str
    ) -> None:
        with pytest.raises(InvalidWorkspaceError):
            fs_manager.create_workspace(bad_ws_id)
        with pytest.raises(InvalidWorkspaceError):
            fs_manager.list_files(bad_ws_id)


# ---------------------------------------------------------------------------
# File CRUD operations
# ---------------------------------------------------------------------------


class TestFileOperations:
    def test_create_and_read_file_preserves_utf8_and_newlines(self, fs_manager: FilesystemManager) -> None:
        content = "# Title\nline 2 — unicode 🚀\nline 3\n"
        created = fs_manager.create_file("project-alpha", "src/nested/main.py", content)

        assert created == {
            "path": "src/nested/main.py",
            "size_bytes": len(content.encode("utf-8")),
            "created": True,
        }

        read_back = fs_manager.read_file("project-alpha", "src/nested/main.py")
        assert read_back == {
            "path": "src/nested/main.py",
            "content": content,
            "total_lines": 3,
            "size_bytes": len(content.encode("utf-8")),
        }

    def test_create_file_refuses_overwrite_unless_enabled(self, fs_manager: FilesystemManager) -> None:
        fs_manager.create_file("project-alpha", "src/app.py", "v1")

        with pytest.raises(WorkspaceFileExistsError):
            fs_manager.create_file("project-alpha", "src/app.py", "v2", overwrite=False)

        assert fs_manager.read_file("project-alpha", "src/app.py")["content"] == "v1"

        res = fs_manager.create_file("project-alpha", "src/app.py", "v2", overwrite=True)
        assert res["created"] is True
        assert fs_manager.read_file("project-alpha", "src/app.py")["content"] == "v2"

    def test_read_file_line_ranges(self, fs_manager: FilesystemManager) -> None:
        fs_manager.create_file("project-alpha", "notes.txt", "L1\nL2\nL3\nL4\n")

        sliced = fs_manager.read_file("project-alpha", "notes.txt", start_line=2, end_line=3)
        assert sliced["content"] == "L2\nL3\n"
        assert sliced["total_lines"] == 4

        from_start = fs_manager.read_file("project-alpha", "notes.txt", end_line=2)
        assert from_start["content"] == "L1\nL2\n"

        to_end = fs_manager.read_file("project-alpha", "notes.txt", start_line=3)
        assert to_end["content"] == "L3\nL4\n"

    @pytest.mark.parametrize(
        ("start_line", "end_line"),
        [
            (0, None),
            (-1, 2),
            (None, 0),
            (3, 2),
            (True, None),  # type: ignore[arg-type]
        ],
    )
    def test_read_file_invalid_line_ranges(
        self, fs_manager: FilesystemManager, start_line: int | None, end_line: int | None
    ) -> None:
        fs_manager.create_file("project-alpha", "notes.txt", "L1\nL2\n")
        with pytest.raises(InvalidFileOperationError):
            fs_manager.read_file("project-alpha", "notes.txt", start_line=start_line, end_line=end_line)

    def test_update_file_replaces_existing_and_fails_on_missing(self, fs_manager: FilesystemManager) -> None:
        with pytest.raises(WorkspaceFileNotFoundError):
            fs_manager.update_file("project-alpha", "src/missing.py", "x = 1")

        fs_manager.create_file("project-alpha", "src/mod.py", "x = 1\n")
        updated = fs_manager.update_file("project-alpha", "src/mod.py", "x = 2\ny = 3\n")

        assert updated == {
            "path": "src/mod.py",
            "size_bytes": len(b"x = 2\ny = 3\n"),
            "updated": True,
        }
        assert fs_manager.read_file("project-alpha", "src/mod.py")["content"] == "x = 2\ny = 3\n"

    def test_edit_file_full_content_and_targeted_replace(self, fs_manager: FilesystemManager) -> None:
        fs_manager.create_file("project-alpha", "src/calc.py", "def add(a, b):\n    return a - b\n")

        patch_res = fs_manager.edit_file(
            "project-alpha",
            "src/calc.py",
            old_text="return a - b",
            new_text="return a + b",
        )
        assert patch_res["updated"] is True
        assert patch_res["replacements"] == 1
        assert "return a + b" in fs_manager.read_file("project-alpha", "src/calc.py")["content"]

        full_res = fs_manager.edit_file("project-alpha", "src/calc.py", content="def add(a, b): return a + b\n")
        assert full_res["updated"] is True
        assert fs_manager.read_file("project-alpha", "src/calc.py")["content"] == "def add(a, b): return a + b\n"

    def test_edit_file_replace_all_and_error_cases(self, fs_manager: FilesystemManager) -> None:
        fs_manager.create_file("project-alpha", "dup.txt", "foo\nbar\nfoo\n")

        with pytest.raises(InvalidFileOperationError, match="matched 2 times"):
            fs_manager.edit_file("project-alpha", "dup.txt", old_text="foo", new_text="baz")

        res = fs_manager.edit_file(
            "project-alpha", "dup.txt", old_text="foo", new_text="baz", replace_all=True
        )
        assert res["replacements"] == 2
        assert fs_manager.read_file("project-alpha", "dup.txt")["content"] == "baz\nbar\nbaz\n"

        with pytest.raises(InvalidFileOperationError, match="not found"):
            fs_manager.edit_file("project-alpha", "dup.txt", old_text="missing", new_text="x")

        with pytest.raises(InvalidFileOperationError):
            fs_manager.edit_file("project-alpha", "dup.txt", old_text="", new_text="x")

        with pytest.raises(InvalidFileOperationError):
            fs_manager.edit_file("project-alpha", "dup.txt")

        with pytest.raises(InvalidFileOperationError):
            fs_manager.edit_file("project-alpha", "dup.txt", content="abc", old_text="a", new_text="b")

    def test_delete_file_removes_file_and_rejects_directories(self, fs_manager: FilesystemManager) -> None:
        fs_manager.create_file("project-alpha", "src/temp.py", "temp")
        deleted = fs_manager.delete_file("project-alpha", "src/temp.py")
        assert deleted == {"path": "src/temp.py", "deleted": True}

        with pytest.raises(WorkspaceFileNotFoundError):
            fs_manager.read_file("project-alpha", "src/temp.py")
        with pytest.raises(WorkspaceFileNotFoundError):
            fs_manager.delete_file("project-alpha", "src/temp.py")
        with pytest.raises(InvalidFileOperationError):
            fs_manager.delete_file("project-alpha", "src")

    def test_list_files_recursive_and_non_recursive_excludes_internal(
        self, fs_manager: FilesystemManager
    ) -> None:
        fs_manager.create_file("project-alpha", "README.md", "hi")
        fs_manager.create_file("project-alpha", "src/main.py", "print('ok')")
        fs_manager.create_file("project-alpha", "src/utils/helpers.py", "pass")

        # Internal metadata created directly on disk should stay hidden by default.
        ws_root = fs_manager.get_workspace_path("project-alpha")
        (ws_root / ".deepslate" / "state.json").write_text("{}", encoding="utf-8")

        recursive = fs_manager.list_files("project-alpha", "", recursive=True)
        assert recursive["root"] == ""
        paths = [e["path"] for e in recursive["entries"]]
        assert "README.md" in paths
        assert "src" in paths
        assert "src/main.py" in paths
        assert "src/utils" in paths
        assert "src/utils/helpers.py" in paths
        assert not any(p.startswith(".deepslate") for p in paths)

        non_rec = fs_manager.list_files("project-alpha", "src", recursive=False)
        assert non_rec["root"] == "src"
        assert [e["path"] for e in non_rec["entries"]] == ["src/main.py", "src/utils"]

        with_internal = fs_manager.list_files("project-alpha", "", recursive=True, include_internal=True)
        internal_paths = [e["path"] for e in with_internal["entries"]]
        assert ".deepslate" in internal_paths
        assert ".deepslate/state.json" in internal_paths


# ---------------------------------------------------------------------------
# Security: directory traversal, outside access, symlinks, protected metadata
# ---------------------------------------------------------------------------


class TestSecurityAndContainment:
    @pytest.mark.parametrize(
        "malicious_path",
        [
            "../secret.txt",
            "../../etc/passwd",
            "src/../../secret.txt",
            "src/../project-beta/secret.txt",
            "..\\..\\Windows\\System32\\drivers\\etc\\hosts",
            "/etc/passwd",
            "\\Windows\\win.ini",
            "\\\\server\\share\\file.txt",
            "C:/secret.txt",
            "C:\\secret.txt",
            "C:relative_drive.txt",
            "src/file.txt\x00.py",
            "src/file.txt:ads_stream",
            "CON",
            "src/NUL.txt",
        ],
    )
    def test_blocks_traversal_and_external_paths_across_all_operations(
        self, fs_manager: FilesystemManager, malicious_path: str
    ) -> None:
        with pytest.raises(PathSecurityError):
            fs_manager.create_file("project-alpha", malicious_path, "evil")
        with pytest.raises(PathSecurityError):
            fs_manager.read_file("project-alpha", malicious_path)
        with pytest.raises(PathSecurityError):
            fs_manager.update_file("project-alpha", malicious_path, "evil")
        with pytest.raises(PathSecurityError):
            fs_manager.edit_file("project-alpha", malicious_path, content="evil")
        with pytest.raises(PathSecurityError):
            fs_manager.delete_file("project-alpha", malicious_path)
        with pytest.raises(PathSecurityError):
            fs_manager.list_files("project-alpha", malicious_path)

    def test_blocks_access_to_root_for_file_operations(self, fs_manager: FilesystemManager) -> None:
        for root_ref in ("", ".", "./"):
            with pytest.raises(InvalidFileOperationError):
                fs_manager.create_file("project-alpha", root_ref, "x")
            with pytest.raises(InvalidFileOperationError):
                fs_manager.read_file("project-alpha", root_ref)
            with pytest.raises(InvalidFileOperationError):
                fs_manager.update_file("project-alpha", root_ref, "x")
            with pytest.raises(InvalidFileOperationError):
                fs_manager.delete_file("project-alpha", root_ref)

    def test_blocks_deepslate_internal_metadata_access(self, fs_manager: FilesystemManager) -> None:
        ws_root = fs_manager.get_workspace_path("project-alpha")
        secret_meta = ws_root / ".deepslate" / "audit.json"
        secret_meta.write_text('{"ok": true}', encoding="utf-8")

        for meta_path in (".deepslate", ".deepslate/audit.json", ".deepslate\\audit.json"):
            with pytest.raises(WorkspacePermissionError):
                fs_manager.create_file("project-alpha", meta_path, "hack")
            with pytest.raises(WorkspacePermissionError):
                fs_manager.read_file("project-alpha", meta_path)
            with pytest.raises(WorkspacePermissionError):
                fs_manager.update_file("project-alpha", meta_path, "hack")
            with pytest.raises(WorkspacePermissionError):
                fs_manager.delete_file("project-alpha", meta_path)
            with pytest.raises(WorkspacePermissionError):
                fs_manager.list_files("project-alpha", meta_path)

    def test_blocks_symlink_escape_for_files_and_parent_dirs(
        self, tmp_path: Path, fs_manager: FilesystemManager
    ) -> None:
        outside_dir = tmp_path / "outside"
        outside_dir.mkdir()
        outside_file = outside_dir / "secret.txt"
        outside_file.write_text("TOP SECRET", encoding="utf-8")

        ws_root = fs_manager.get_workspace_path("project-alpha")
        file_link = ws_root / "src" / "escape.txt"
        dir_link = ws_root / "src" / "escape_dir"
        dangling_link = ws_root / "src" / "dangling.txt"

        _try_symlink(file_link, outside_file)
        _try_symlink(dir_link, outside_dir, target_is_directory=True)
        _try_symlink(dangling_link, outside_dir / "new_outside.txt")

        with pytest.raises(SymlinkEscapeError):
            fs_manager.read_file("project-alpha", "src/escape.txt")
        with pytest.raises(SymlinkEscapeError):
            fs_manager.update_file("project-alpha", "src/escape.txt", "overwrite")
        with pytest.raises(SymlinkEscapeError):
            fs_manager.delete_file("project-alpha", "src/escape.txt")

        with pytest.raises(SymlinkEscapeError):
            fs_manager.create_file("project-alpha", "src/escape_dir/pwn.txt", "evil")
        with pytest.raises(SymlinkEscapeError):
            fs_manager.read_file("project-alpha", "src/escape_dir/secret.txt")
        with pytest.raises(SymlinkEscapeError):
            fs_manager.list_files("project-alpha", "src/escape_dir")

        with pytest.raises(SymlinkEscapeError):
            fs_manager.create_file("project-alpha", "src/dangling.txt", "evil", overwrite=True)
        with pytest.raises(SymlinkEscapeError):
            fs_manager.delete_file("project-alpha", "src/dangling.txt")

        # list_files on parent directory must not leak escaping symlinks.
        listed = fs_manager.list_files("project-alpha", "src")
        listed_paths = {entry["path"] for entry in listed["entries"]}
        assert "src/escape.txt" not in listed_paths
        assert "src/escape_dir" not in listed_paths
        assert "src/dangling.txt" not in listed_paths

        assert outside_file.read_text(encoding="utf-8") == "TOP SECRET"
        assert not (outside_dir / "pwn.txt").exists()
        assert not (outside_dir / "new_outside.txt").exists()

    def test_blocks_symlink_into_deepslate_directory(self, fs_manager: FilesystemManager) -> None:
        ws_root = fs_manager.get_workspace_path("project-alpha")
        internal_file = ws_root / ".deepslate" / "token.txt"
        internal_file.write_text("internal-only", encoding="utf-8")

        sneaky_link = ws_root / "src" / "sneaky.txt"
        _try_symlink(sneaky_link, internal_file)

        with pytest.raises(WorkspacePermissionError):
            fs_manager.read_file("project-alpha", "src/sneaky.txt")
        with pytest.raises(WorkspacePermissionError):
            fs_manager.delete_file("project-alpha", "src/sneaky.txt")

    def test_blocks_symlink_escape_deterministically_via_mock(
        self, tmp_path: Path, fs_manager: FilesystemManager
    ) -> None:
        ws_root = fs_manager.get_workspace_path("project-alpha")
        outside_file = (tmp_path / "outside_secret.txt").resolve()
        outside_file.write_text("TOP SECRET", encoding="utf-8")

        link_target = ws_root / "src" / "escape_mock.txt"
        orig_is_symlink = Path.is_symlink
        orig_resolve = Path.resolve

        def fake_is_symlink(self_path: Path) -> bool:
            if self_path == link_target:
                return True
            return orig_is_symlink(self_path)

        def fake_resolve(self_path: Path, strict: bool = False) -> Path:
            if self_path == link_target:
                return outside_file
            return orig_resolve(self_path, strict=strict)

        with (
            patch.object(Path, "is_symlink", fake_is_symlink),
            patch.object(Path, "resolve", fake_resolve),
        ):
            with pytest.raises(SymlinkEscapeError):
                fs_manager.read_file("project-alpha", "src/escape_mock.txt")
            with pytest.raises(SymlinkEscapeError):
                fs_manager.create_file("project-alpha", "src/escape_mock.txt", "evil", overwrite=True)
            with pytest.raises(SymlinkEscapeError):
                fs_manager.delete_file("project-alpha", "src/escape_mock.txt")

            # list_files must skip symlinks resolving outside the workspace.
            link_target.write_text("placeholder", encoding="utf-8")
            listed = fs_manager.list_files("project-alpha", "src")
            assert all(e["path"] != "src/escape_mock.txt" for e in listed["entries"])


# ---------------------------------------------------------------------------
# Missing files, binary/invalid inputs, size quotas, and permission errors
# ---------------------------------------------------------------------------


class TestErrorHandlingAndLimits:
    def test_missing_file_and_directory_errors(self, fs_manager: FilesystemManager) -> None:
        with pytest.raises(WorkspaceFileNotFoundError):
            fs_manager.read_file("project-alpha", "does_not_exist.py")
        with pytest.raises(WorkspaceFileNotFoundError):
            fs_manager.update_file("project-alpha", "does_not_exist.py", "x")
        with pytest.raises(WorkspaceFileNotFoundError):
            fs_manager.edit_file("project-alpha", "does_not_exist.py", old_text="a", new_text="b")
        with pytest.raises(WorkspaceFileNotFoundError):
            fs_manager.delete_file("project-alpha", "does_not_exist.py")
        with pytest.raises(WorkspaceFileNotFoundError):
            fs_manager.list_files("project-alpha", "missing_dir")

    def test_type_mismatch_and_binary_file_errors(self, fs_manager: FilesystemManager) -> None:
        fs_manager.create_file("project-alpha", "src/file.txt", "hello")

        with pytest.raises(InvalidFileOperationError):
            fs_manager.read_file("project-alpha", "src")
        with pytest.raises(InvalidFileOperationError):
            fs_manager.update_file("project-alpha", "src", "x")
        with pytest.raises(InvalidFileOperationError):
            fs_manager.create_file("project-alpha", "src", "x", overwrite=True)
        with pytest.raises(InvalidFileOperationError):
            fs_manager.list_files("project-alpha", "src/file.txt")

        ws_root = fs_manager.get_workspace_path("project-alpha")
        (ws_root / "binary.bin").write_bytes(b"\xff\xfe\x00\x80")
        with pytest.raises(InvalidFileOperationError, match="UTF-8"):
            fs_manager.read_file("project-alpha", "binary.bin")

    def test_file_and_workspace_size_limits(self, tmp_path: Path) -> None:
        limited = FilesystemManager(
            tmp_path / "limited_ws",
            max_file_size_bytes=100,
            max_workspace_size_bytes=150,
        )
        limited.create_workspace("ws1")

        with pytest.raises(FileSizeLimitError):
            limited.create_file("ws1", "too_big.txt", "a" * 101)

        limited.create_file("ws1", "part1.txt", "a" * 90)
        with pytest.raises(FileSizeLimitError):
            limited.create_file("ws1", "part2.txt", "b" * 70)

        # Updating an existing file accounts for replaced bytes rather than double-counting.
        res = limited.update_file("ws1", "part1.txt", "c" * 95)
        assert res["size_bytes"] == 95

    def test_readonly_file_triggers_workspace_permission_error(
        self, fs_manager: FilesystemManager
    ) -> None:
        fs_manager.create_file("project-alpha", "locked.txt", "initial")
        ws_root = fs_manager.get_workspace_path("project-alpha")
        locked = ws_root / "locked.txt"

        os.chmod(locked, stat.S_IREAD)
        try:
            with pytest.raises(WorkspacePermissionError):
                fs_manager.update_file("project-alpha", "locked.txt", "modified")
            with pytest.raises(WorkspacePermissionError):
                fs_manager.create_file("project-alpha", "locked.txt", "modified", overwrite=True)
            if sys.platform.startswith("win"):
                with pytest.raises(WorkspacePermissionError):
                    fs_manager.delete_file("project-alpha", "locked.txt")
        finally:
            os.chmod(locked, stat.S_IREAD | stat.S_IWRITE)

    def test_os_permission_error_is_translated_on_read_and_list(
        self, fs_manager: FilesystemManager
    ) -> None:
        fs_manager.create_file("project-alpha", "secret.txt", "data")

        with patch.object(Path, "read_bytes", side_effect=PermissionError("Access denied")):
            with pytest.raises(WorkspacePermissionError):
                fs_manager.read_file("project-alpha", "secret.txt")

        with patch.object(Path, "iterdir", side_effect=PermissionError("Access denied")):
            with pytest.raises(WorkspacePermissionError):
                fs_manager.list_files("project-alpha", "")
