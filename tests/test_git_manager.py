"""Unit and live-Git integration tests for :mod:`backend.tools.git_manager`."""

from __future__ import annotations

import asyncio
import os
from pathlib import Path
import shutil
import subprocess
from typing import Any
from unittest.mock import patch

import pytest

from backend.tools import (
    ExportManager,
    FilesystemManager,
    GitChangedFile,
    GitCommandOutput,
    GitManager,
    GitOperationError,
    GitRepositoryNotFoundError,
    GitUnavailableError,
    InvalidGitReferenceError,
    InvalidWorkspaceError,
    PathTraversalError,
    RollbackAuthorizationError,
    SymlinkEscapeError,
    UncommittedChangesError,
    WorkspacePermissionError,
)


@pytest.fixture
def fs_manager(tmp_path: Path) -> FilesystemManager:
    fs = FilesystemManager(workspaces_dir=tmp_path / "workspaces")
    fs.create_workspace("proj-alpha")
    fs.create_workspace("proj-beta")
    return fs


def _has_real_git() -> bool:
    return shutil.which("git") is not None


# ---------------------------------------------------------------------------
# Mocked unit tests (security flags, env sanitization, error translation)
# ---------------------------------------------------------------------------


class TestGitManagerUnitMocked:
    def test_hardened_flags_and_sanitized_env_passed_to_runner(
        self,
        fs_manager: FilesystemManager,
    ) -> None:
        recorded: list[tuple[list[str], Path, dict[str, str], int]] = []

        def fake_runner(
            argv: list[str], cwd: Path, env: dict[str, str], timeout: int
        ) -> GitCommandOutput:
            recorded.append((argv, cwd, env, timeout))
            if "rev-parse" in argv and "--is-inside-work-tree" in argv:
                return GitCommandOutput(0, "true\n", "")
            if "rev-parse" in argv and "--abbrev-ref" in argv:
                return GitCommandOutput(0, "main\n", "")
            if "rev-parse" in argv and "HEAD^{commit}" in argv:
                return GitCommandOutput(1, "", "")
            return GitCommandOutput(0, "", "")

        ws_root = fs_manager.get_workspace_path("proj-alpha")
        (ws_root / ".git").mkdir()

        os.environ["GEMINI_API_KEY"] = "secret-gemini-key"
        os.environ["JWT_SECRET_KEY"] = "secret-jwt-key"
        try:
            gm = GitManager(
                filesystem_manager=fs_manager,
                git_executable="git",
                command_runner=fake_runner,
            )
            info = gm.init_repo("proj-alpha")
        finally:
            os.environ.pop("GEMINI_API_KEY", None)
            os.environ.pop("JWT_SECRET_KEY", None)

        assert info.initialized is True
        assert info.already_initialized is True
        assert recorded

        argv, cwd, env, _timeout = recorded[0]
        assert cwd == ws_root
        assert f"core.hooksPath={os.devnull}" in argv
        assert "core.fsmonitor=false" in argv
        assert "core.symlinks=false" in argv
        assert "protocol.allow=never" in argv
        assert "protocol.ext.allow=never" in argv
        assert "commit.gpgsign=false" in argv

        assert "GEMINI_API_KEY" not in env
        assert "JWT_SECRET_KEY" not in env
        assert env["GIT_TERMINAL_PROMPT"] == "0"
        assert env["GIT_CONFIG_NOSYSTEM"] == "1"
        assert env["GIT_CONFIG_GLOBAL"] == os.devnull
        assert env["GIT_ALLOW_PROTOCOL"] == ""

    def test_blocks_forbidden_subcommands(self, fs_manager: FilesystemManager) -> None:
        gm = GitManager(filesystem_manager=fs_manager, git_executable="git")
        ws_root = fs_manager.get_workspace_path("proj-alpha")
        for bad_sub in ("clone", "fetch", "pull", "push", "remote", "submodule"):
            with pytest.raises(GitOperationError, match="not permitted"):
                gm._run_git(ws_root, [bad_sub, "https://evil.example/repo.git"])

    def test_missing_git_executable_raises_git_unavailable(
        self, fs_manager: FilesystemManager
    ) -> None:
        gm = GitManager(filesystem_manager=fs_manager)
        with patch("backend.tools.git_manager.shutil.which", return_value=None):
            with pytest.raises(GitUnavailableError):
                gm.init_repo("proj-alpha")

    def test_timeout_and_os_error_translation(
        self, fs_manager: FilesystemManager
    ) -> None:
        def timeout_runner(*_args: Any) -> GitCommandOutput:
            raise subprocess.TimeoutExpired(cmd="git", timeout=30)

        gm = GitManager(
            filesystem_manager=fs_manager,
            git_executable="git",
            command_runner=timeout_runner,
        )
        with pytest.raises(GitOperationError) as exc_info:
            gm.init_repo("proj-alpha")
        assert exc_info.value.code == "GIT_TIMEOUT"

    def test_ref_and_branch_validation_blocks_injection(
        self, fs_manager: FilesystemManager
    ) -> None:
        gm = GitManager(filesystem_manager=fs_manager, git_executable="git")
        for bad_ref in (
            "",
            "  ",
            "-flag",
            "--upload-pack=evil",
            "main..other",
            "branch with spaces",
            "bad@{0}",
            "bad:ref",
            "ext::sh -c id",
            "bad.lock",
            "a\\b",
            "HEAD",
        ):
            with pytest.raises(InvalidGitReferenceError):
                gm._validate_branch_name(bad_ref)

        with pytest.raises(InvalidGitReferenceError):
            gm._validate_ref_name("--exec=evil")

    def test_symlink_git_dir_rejected(
        self, tmp_path: Path, fs_manager: FilesystemManager
    ) -> None:
        ws_root = fs_manager.get_workspace_path("proj-alpha")
        outside = tmp_path / "outside_git"
        outside.mkdir()
        git_link = ws_root / ".git"
        orig_is_symlink = Path.is_symlink

        def fake_is_symlink(self_path: Path) -> bool:
            if self_path == git_link:
                return True
            return orig_is_symlink(self_path)

        gm = GitManager(filesystem_manager=fs_manager, git_executable="git")
        with patch.object(Path, "is_symlink", fake_is_symlink):
            with pytest.raises(SymlinkEscapeError):
                gm.init_repo("proj-alpha")


# ---------------------------------------------------------------------------
# Live Git integration tests (using real git CLI on isolated temp workspaces)
# ---------------------------------------------------------------------------


@pytest.mark.integration
@pytest.mark.skipif(not _has_real_git(), reason="git executable not available")
class TestGitManagerLiveIntegration:
    def test_init_status_commit_history_and_diff_lifecycle(
        self, fs_manager: FilesystemManager
    ) -> None:
        gm = GitManager(filesystem_manager=fs_manager)

        with pytest.raises(GitRepositoryNotFoundError):
            gm.get_status("proj-alpha")

        repo = gm.init_repo("proj-alpha")
        assert repo.initialized is True
        assert repo.already_initialized is False
        assert repo.default_branch == "main"
        assert gm.get_current_commit("proj-alpha") is None
        assert gm.get_history("proj-alpha") == []

        # Idempotent re-init
        repo_again = gm.init_repo("proj-alpha")
        assert repo_again.already_initialized is True

        # .deepslate metadata must stay ignored by Git
        ws_root = fs_manager.get_workspace_path("proj-alpha")
        (ws_root / ".deepslate" / "internal.json").write_text("{}", encoding="utf-8")

        fs_manager.create_file("proj-alpha", "src/app.py", "def greet():\n    return 'v1'\n")
        status1 = gm.get_status("proj-alpha")
        assert status1.is_clean is False
        assert "src/app.py" in status1.untracked_files
        assert not any(f.startswith(".deepslate") for f in status1.untracked_files)

        c1 = gm.create_commit("proj-alpha", "feat: initial app")
        assert c1.created is True
        assert c1.commit_hash is not None
        assert "src/app.py" in c1.changed_files

        # Modify file and inspect diff
        fs_manager.update_file("proj-alpha", "src/app.py", "def greet():\n    return 'v2'\n")
        status2 = gm.get_status("proj-alpha")
        assert "src/app.py" in status2.modified_files
        assert isinstance(gm.get_changed_files("proj-alpha")[0], GitChangedFile)

        diff = gm.get_diff("proj-alpha", path="src/app.py")
        assert diff.has_changes is True
        assert "-    return 'v1'" in diff.diff_text
        assert "+    return 'v2'" in diff.diff_text

        c2 = gm.create_commit("proj-alpha", "feat: update greeting")
        assert c2.commit_hash != c1.commit_hash

        commit_diff = gm.get_diff("proj-alpha", base_ref=c1.commit_hash, target_ref=c2.commit_hash)
        assert commit_diff.has_changes is True
        assert "src/app.py" in commit_diff.files_changed

        history = gm.get_history("proj-alpha", limit=10)
        assert len(history) == 2
        assert history[0].commit_hash == c2.commit_hash
        assert history[1].commit_hash == c1.commit_hash
        assert gm.get_current_commit("proj-alpha").commit_hash == c2.commit_hash  # type: ignore[union-attr]

    def test_branches_checkpoints_and_authorized_rollback_protection(
        self, fs_manager: FilesystemManager
    ) -> None:
        gm = GitManager(filesystem_manager=fs_manager)
        gm.init_repo("proj-alpha")
        fs_manager.create_file("proj-alpha", "src/main.py", "VERSION = 1\n")
        cp1 = gm.create_checkpoint("proj-alpha", "baseline", description="Initial working state")
        assert cp1.created_new_commit is True
        assert cp1.tag.startswith("checkpoint/baseline-")

        # Clean checkpoint reuses HEAD commit and tags it
        cp_clean = gm.create_checkpoint("proj-alpha", "clean-snap")
        assert cp_clean.created_new_commit is False
        assert cp_clean.commit_hash == cp1.commit_hash

        # Create & switch branch
        br = gm.create_branch("proj-alpha", "feature/v2", checkout=True)
        assert br.created is True
        assert br.switched is True
        assert br.branch == "feature/v2"

        fs_manager.update_file("proj-alpha", "src/main.py", "VERSION = 2\n")
        c_v2 = gm.create_commit("proj-alpha", "feat: bump version to 2")

        # Uncommitted change blocks branch switch without explicit authorization
        fs_manager.create_file("proj-alpha", "src/wip.py", "WIP = True\n")
        with pytest.raises(UncommittedChangesError):
            gm.switch_branch("proj-alpha", "main")

        # Rollback without explicit authorization must fail
        with pytest.raises(RollbackAuthorizationError):
            gm.restore_checkpoint("proj-alpha", cp1.tag, authorized=False)

        # Rollback with authorization but dirty working tree must not silently discard changes
        with pytest.raises(UncommittedChangesError):
            gm.restore_checkpoint("proj-alpha", cp1.tag, authorized=True, discard_uncommitted=False)

        # Invalid commit reference must fail cleanly
        with pytest.raises(InvalidGitReferenceError):
            gm.restore_checkpoint("proj-alpha", "nonexistent-ref-xyz", authorized=True)

        # Authorized rollback with explicit discard_uncommitted restores checkpoint and keeps .deepslate
        ws_root = fs_manager.get_workspace_path("proj-alpha")
        (ws_root / ".deepslate" / "keep.json").write_text('{"keep":true}', encoding="utf-8")

        restored = gm.restore_checkpoint(
            "proj-alpha",
            cp1.tag,
            authorized=True,
            discard_uncommitted=True,
        )
        assert restored.restored_commit_hash == cp1.commit_hash
        assert restored.previous_commit_hash == c_v2.commit_hash
        assert restored.backup_tag is not None
        assert restored.discarded_changes is True
        assert fs_manager.read_file("proj-alpha", "src/main.py")["content"] == "VERSION = 1\n"
        assert (ws_root / ".deepslate" / "keep.json").exists()

    def test_cross_project_isolation_and_path_traversal_protection(
        self, fs_manager: FilesystemManager
    ) -> None:
        gm = GitManager(filesystem_manager=fs_manager)
        gm.init_repo("proj-alpha")
        fs_manager.create_file("proj-alpha", "a.py", "A = 1\n")
        gm.create_commit("proj-alpha", "init alpha")

        # proj-beta is not initialized even though proj-alpha is
        with pytest.raises(GitRepositoryNotFoundError):
            gm.get_status("proj-beta")

        for bad_id in ("", "..", "../proj-beta", "a/b", "CON"):
            with pytest.raises(InvalidWorkspaceError):
                gm.init_repo(bad_id)

        for bad_path in ("../proj-beta/secret.py", "/etc/passwd", ".deepslate/internal.json"):
            exc_type = (
                WorkspacePermissionError
                if ".deepslate" in bad_path
                else PathTraversalError
            )
            with pytest.raises(exc_type):
                gm.get_diff("proj-alpha", path=bad_path)

    async def test_concurrent_and_async_git_operations(
        self, fs_manager: FilesystemManager
    ) -> None:
        gm = GitManager(filesystem_manager=fs_manager)
        await asyncio.gather(gm.ainit_repo("proj-alpha"), gm.ainit_repo("proj-beta"))

        fs_manager.create_file("proj-alpha", "file1.py", "x = 1\n")
        fs_manager.create_file("proj-alpha", "file2.py", "y = 2\n")
        fs_manager.create_file("proj-beta", "beta.py", "z = 3\n")

        # Concurrent commits inside the same repo serialize via per-project lock
        c1, c2, c_beta = await asyncio.gather(
            gm.acreate_commit("proj-alpha", "commit file1", paths=["file1.py"], stage_all=False),
            gm.acreate_commit("proj-alpha", "commit file2", paths=["file2.py"], stage_all=False),
            gm.acreate_commit("proj-beta", "commit beta"),
        )
        assert c1.commit_hash != c2.commit_hash
        assert len(await gm.aget_history("proj-alpha")) == 2
        assert len(await gm.aget_history("proj-beta")) == 1
        assert c_beta.created is True

    def test_blocks_malicious_repo_controlled_git_config_hooks_and_submodules(
        self, fs_manager: FilesystemManager
    ) -> None:
        gm = GitManager(filesystem_manager=fs_manager)
        gm.init_repo("proj-alpha")
        ws_root = fs_manager.get_workspace_path("proj-alpha")
        config_path = ws_root / ".git" / "config"
        original_config = config_path.read_text(encoding="utf-8")

        for evil_snippet in (
            '\n[filter "pwn"]\n\tclean = whoami\n',
            '\n[alias]\n\tst = !id\n',
            '\n[include]\n\tpath = /etc/passwd\n',
            '\n[diff "evil"]\n\ttextconv = cat\n',
            '\n[core]\n\tfsmonitor = evil.sh\n',
            '\n[core]\n\tsymlinks = true\n',
        ):
            config_path.write_text(original_config + evil_snippet, encoding="utf-8")
            with pytest.raises(GitOperationError) as exc_info:
                gm.get_status("proj-alpha")
            assert exc_info.value.code == "UNSAFE_GIT_CONFIG"

        config_path.write_text(original_config, encoding="utf-8")

        # Active custom hook in .git/hooks must be rejected
        hook_file = ws_root / ".git" / "hooks" / "pre-commit"
        hook_file.write_text("#!/bin/sh\necho pwn\n", encoding="utf-8")
        try:
            with pytest.raises(GitOperationError) as exc_info:
                gm.get_status("proj-alpha")
            assert exc_info.value.code == "UNSAFE_GIT_HOOK"
        finally:
            hook_file.unlink()

        # .gitmodules and alternates must be rejected
        gitmodules = ws_root / ".gitmodules"
        gitmodules.write_text("[submodule \"x\"]\n\turl = ext::sh -c id\n", encoding="utf-8")
        try:
            with pytest.raises(GitOperationError) as exc_info:
                gm.get_status("proj-alpha")
            assert exc_info.value.code == "UNSAFE_GIT_CONFIG"
        finally:
            gitmodules.unlink()

    def test_excludes_secrets_from_git_commits_and_checkpoints(
        self, fs_manager: FilesystemManager
    ) -> None:
        gm = GitManager(filesystem_manager=fs_manager)
        gm.init_repo("proj-alpha")
        ws_root = fs_manager.get_workspace_path("proj-alpha")

        fs_manager.create_file("proj-alpha", "src/app.py", "APP = True\n")
        fs_manager.create_file("proj-alpha", ".env.example", "PORT=8000\n")
        (ws_root / ".env").write_text("GEMINI_API_KEY=secret\n", encoding="utf-8")
        (ws_root / ".env.local").write_text("JWT_SECRET_KEY=secret\n", encoding="utf-8")
        (ws_root / "prod.env").write_text("DB_PASSWORD=secret\n", encoding="utf-8")
        (ws_root / "server.key").write_text("PRIVATE KEY", encoding="utf-8")
        (ws_root / "credentials.json").write_text('{"token":"123"}', encoding="utf-8")
        (ws_root / "secrets.yaml").write_text("secret: xyz\n", encoding="utf-8")

        cp = gm.create_checkpoint("proj-alpha", "with-secrets-present")
        assert cp.created_new_commit is True

        # Only safe files are committed; secrets remain untracked/excluded from Git history
        show_res = gm._run_git(ws_root, ["show", "--name-only", "--format=", cp.commit_hash])
        committed_files = {line.strip() for line in show_res.stdout.splitlines() if line.strip()}
        assert committed_files == {"src/app.py", ".env.example"}

        # Explicitly naming a secret in paths must also be rejected
        with pytest.raises(GitOperationError) as exc_info:
            gm.create_commit("proj-alpha", "attempt leak", paths=[".env"], stage_all=False)
        assert exc_info.value.code == "SENSITIVE_FILE_EXCLUDED"

    async def test_shared_workspace_lock_across_filesystem_git_and_export_managers(
        self, fs_manager: FilesystemManager
    ) -> None:
        fs_other = FilesystemManager(workspaces_dir=fs_manager.workspaces_dir)
        gm = GitManager(filesystem_manager=fs_manager)
        em = ExportManager(filesystem_manager=fs_other)

        assert fs_manager.workspace_lock("proj-alpha") is fs_other.workspace_lock("proj-alpha")
        assert gm._project_lock("proj-alpha") is em._project_lock("proj-alpha")

        await gm.ainit_repo("proj-alpha")
        fs_manager.create_file("proj-alpha", "src/mod.py", "VAL = 0\n")
        await gm.acreate_checkpoint("proj-alpha", "seed")

        async def write_task() -> None:
            for idx in range(1, 4):
                await asyncio.to_thread(
                    fs_manager.update_file, "proj-alpha", "src/mod.py", f"VAL = {idx}\n"
                )

        m1, m2, _ = await asyncio.gather(
            em.aexport_project("proj-alpha"),
            gm.acreate_checkpoint("proj-alpha", "concurrent-cp"),
            write_task(),
        )
        assert await em.averify_archive("proj-alpha", m1.export_id) is True
        assert m2.commit_hash

