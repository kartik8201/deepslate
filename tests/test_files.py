"""Unit and integration tests for the DEEPSLATE Workspace File Management APIs."""

import os
from pathlib import Path, PurePosixPath

import pytest
from httpx import ASGITransport, AsyncClient

from backend.api.errors import AppError
from backend.config import Settings
from backend.main import create_app
from backend.services import file_service
from tests.conftest import auth_header, register_and_get_token


# ---------------------------------------------------------------------------
# Integration Tests
# ---------------------------------------------------------------------------


async def test_file_listing_and_reading_success(test_settings: Settings) -> None:
    """Verify listing workspace files and reading file content match API_CONTRACTS.md."""
    app = create_app(test_settings)
    async with app.router.lifespan_context(app):
        async with AsyncClient(
            transport=ASGITransport(app=app), base_url="http://testserver"
        ) as client:
            token = await register_and_get_token(client, email="files@deepslate.dev")
            headers = auth_header(token)

            proj = (
                await client.post(
                    "/api/v1/projects",
                    json={"name": "Files Project"},
                    headers=headers,
                )
            ).json()["data"]
            ws_dir = test_settings.workspaces_dir / proj["workspace_id"]

            (ws_dir / "src").mkdir(parents=True, exist_ok=True)
            (ws_dir / "tests").mkdir(parents=True, exist_ok=True)
            main_py = "from fastapi import FastAPI\n\napp = FastAPI()\n"
            test_py = "def test_ok():\n    assert True\n"
            (ws_dir / "src" / "main.py").write_bytes(main_py.encode("utf-8"))
            (ws_dir / "tests" / "test_main.py").write_bytes(test_py.encode("utf-8"))

            # List all files from root
            list_resp = await client.get(
                f"/api/v1/projects/{proj['id']}/files", headers=headers
            )
            assert list_resp.status_code == 200
            body = list_resp.json()
            assert body["success"] is True
            assert body["message"] == "Project files listed"
            data = body["data"]
            assert data["project_id"] == proj["id"]
            assert data["root_path"] == ""
            assert data["entries"] == [
                {"path": "src", "name": "src", "type": "directory", "size_bytes": None},
                {
                    "path": "src/main.py",
                    "name": "main.py",
                    "type": "file",
                    "size_bytes": len(main_py.encode("utf-8")),
                },
                {"path": "tests", "name": "tests", "type": "directory", "size_bytes": None},
                {
                    "path": "tests/test_main.py",
                    "name": "test_main.py",
                    "type": "file",
                    "size_bytes": len(test_py.encode("utf-8")),
                },
            ]

            # List scoped to subdirectory
            sub_resp = await client.get(
                f"/api/v1/projects/{proj['id']}/files?path=src", headers=headers
            )
            assert sub_resp.status_code == 200
            assert sub_resp.json()["data"]["root_path"] == "src"
            assert sub_resp.json()["data"]["entries"] == [
                {
                    "path": "src/main.py",
                    "name": "main.py",
                    "type": "file",
                    "size_bytes": len(main_py.encode("utf-8")),
                }
            ]

            # Read file content
            read_resp = await client.get(
                f"/api/v1/projects/{proj['id']}/files/content?path=src/main.py",
                headers=headers,
            )
            assert read_resp.status_code == 200
            read_body = read_resp.json()
            assert read_body["success"] is True
            assert read_body["message"] == "File content retrieved"
            assert read_body["data"] == {
                "project_id": proj["id"],
                "path": "src/main.py",
                "content": main_py,
                "size_bytes": len(main_py.encode("utf-8")),
                "encoding": "utf-8",
            }


async def test_empty_workspace_listing(test_settings: Settings) -> None:
    """Listing an empty project workspace returns an empty entries list."""
    app = create_app(test_settings)
    async with app.router.lifespan_context(app):
        async with AsyncClient(
            transport=ASGITransport(app=app), base_url="http://testserver"
        ) as client:
            token = await register_and_get_token(client, email="empty-ws@deepslate.dev")
            headers = auth_header(token)

            proj = (
                await client.post(
                    "/api/v1/projects",
                    json={"name": "Empty Project"},
                    headers=headers,
                )
            ).json()["data"]

            resp = await client.get(
                f"/api/v1/projects/{proj['id']}/files", headers=headers
            )
            assert resp.status_code == 200
            assert resp.json()["data"] == {
                "project_id": proj["id"],
                "root_path": "",
                "entries": [],
            }


async def test_deepslate_internal_dir_excluded_and_blocked(
    test_settings: Settings,
) -> None:
    """.deepslate/ internal files are excluded from listings and blocked from reads."""
    app = create_app(test_settings)
    async with app.router.lifespan_context(app):
        async with AsyncClient(
            transport=ASGITransport(app=app), base_url="http://testserver"
        ) as client:
            token = await register_and_get_token(client, email="internal@deepslate.dev")
            headers = auth_header(token)

            proj = (
                await client.post(
                    "/api/v1/projects",
                    json={"name": "Internal Dir Project"},
                    headers=headers,
                )
            ).json()["data"]
            ws_dir = test_settings.workspaces_dir / proj["workspace_id"]

            (ws_dir / ".deepslate").mkdir(parents=True, exist_ok=True)
            (ws_dir / ".deepslate" / "meta.json").write_text(
                '{"secret": true}', encoding="utf-8"
            )
            (ws_dir / "README.md").write_text("# Public\n", encoding="utf-8")

            list_resp = await client.get(
                f"/api/v1/projects/{proj['id']}/files", headers=headers
            )
            assert list_resp.status_code == 200
            paths = [e["path"] for e in list_resp.json()["data"]["entries"]]
            assert paths == ["README.md"]
            assert all(".deepslate" not in p for p in paths)

            # Direct access to .deepslate/ in listing or content must be rejected
            dir_resp = await client.get(
                f"/api/v1/projects/{proj['id']}/files?path=.deepslate", headers=headers
            )
            assert dir_resp.status_code == 400
            assert dir_resp.json()["error"]["code"] == "BAD_REQUEST"

            read_resp = await client.get(
                f"/api/v1/projects/{proj['id']}/files/content?path=.deepslate/meta.json",
                headers=headers,
            )
            assert read_resp.status_code == 400
            assert read_resp.json()["error"]["code"] == "BAD_REQUEST"


async def test_missing_file_and_directory_return_404(test_settings: Settings) -> None:
    """Missing file or directory returns standardized 404 NOT_FOUND."""
    app = create_app(test_settings)
    async with app.router.lifespan_context(app):
        async with AsyncClient(
            transport=ASGITransport(app=app), base_url="http://testserver"
        ) as client:
            token = await register_and_get_token(client, email="missing@deepslate.dev")
            headers = auth_header(token)

            proj = (
                await client.post(
                    "/api/v1/projects",
                    json={"name": "Missing File Project"},
                    headers=headers,
                )
            ).json()["data"]

            missing_file = await client.get(
                f"/api/v1/projects/{proj['id']}/files/content?path=does_not_exist.py",
                headers=headers,
            )
            assert missing_file.status_code == 404
            assert missing_file.json()["error"]["code"] == "NOT_FOUND"

            missing_dir = await client.get(
                f"/api/v1/projects/{proj['id']}/files?path=missing_dir",
                headers=headers,
            )
            assert missing_dir.status_code == 404
            assert missing_dir.json()["error"]["code"] == "NOT_FOUND"


async def test_file_endpoints_require_auth_and_ownership(
    test_settings: Settings,
) -> None:
    """Unauthenticated requests get 401; other users get 403 FORBIDDEN."""
    app = create_app(test_settings)
    async with app.router.lifespan_context(app):
        async with AsyncClient(
            transport=ASGITransport(app=app), base_url="http://testserver"
        ) as client:
            owner_token = await register_and_get_token(
                client, email="file-owner@deepslate.dev"
            )
            other_token = await register_and_get_token(
                client, email="file-other@deepslate.dev"
            )
            owner_headers = auth_header(owner_token)
            other_headers = auth_header(other_token)

            proj = (
                await client.post(
                    "/api/v1/projects",
                    json={"name": "Private Files Project"},
                    headers=owner_headers,
                )
            ).json()["data"]
            ws_dir = test_settings.workspaces_dir / proj["workspace_id"]
            (ws_dir / "secret.py").write_text("KEY = 'abc'\n", encoding="utf-8")

            # Missing JWT -> 401
            assert (
                await client.get(f"/api/v1/projects/{proj['id']}/files")
            ).status_code == 401
            assert (
                await client.get(
                    f"/api/v1/projects/{proj['id']}/files/content?path=secret.py"
                )
            ).status_code == 401

            # Non-owner -> 403
            forbidden_list = await client.get(
                f"/api/v1/projects/{proj['id']}/files", headers=other_headers
            )
            assert forbidden_list.status_code == 403
            assert forbidden_list.json()["error"]["code"] == "FORBIDDEN"

            forbidden_read = await client.get(
                f"/api/v1/projects/{proj['id']}/files/content?path=secret.py",
                headers=other_headers,
            )
            assert forbidden_read.status_code == 403
            assert forbidden_read.json()["error"]["code"] == "FORBIDDEN"


@pytest.mark.parametrize(
    "malicious_path",
    [
        "../outside.txt",
        "../../etc/passwd",
        "src/../../outside.txt",
        "..",
        ".",
        "src//main.py",
        "src\\main.py",
        "/etc/passwd",
        "/src/main.py",
        "C:/Windows/win.ini",
        "src/main.py\x00.txt",
    ],
)
async def test_path_traversal_and_absolute_paths_rejected(
    test_settings: Settings, malicious_path: str
) -> None:
    """Traversal, absolute, backslash, drive-letter, and null-byte paths return 400."""
    app = create_app(test_settings)
    async with app.router.lifespan_context(app):
        async with AsyncClient(
            transport=ASGITransport(app=app), base_url="http://testserver"
        ) as client:
            token = await register_and_get_token(
                client, email="traversal@deepslate.dev"
            )
            headers = auth_header(token)

            proj = (
                await client.post(
                    "/api/v1/projects",
                    json={"name": "Traversal Test Project"},
                    headers=headers,
                )
            ).json()["data"]

            read_resp = await client.get(
                f"/api/v1/projects/{proj['id']}/files/content",
                params={"path": malicious_path},
                headers=headers,
            )
            assert read_resp.status_code == 400
            assert read_resp.json()["error"]["code"] == "BAD_REQUEST"

            list_resp = await client.get(
                f"/api/v1/projects/{proj['id']}/files",
                params={"path": malicious_path},
                headers=headers,
            )
            assert list_resp.status_code == 400
            assert list_resp.json()["error"]["code"] == "BAD_REQUEST"


async def test_symlink_escape_rejected(
    test_settings: Settings, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Symlinks pointing outside the project workspace are excluded and rejected."""
    outside_file = tmp_path / "outside_secret.txt"
    outside_file.write_text("TOP SECRET", encoding="utf-8")

    app = create_app(test_settings)
    async with app.router.lifespan_context(app):
        async with AsyncClient(
            transport=ASGITransport(app=app), base_url="http://testserver"
        ) as client:
            token = await register_and_get_token(client, email="symlink@deepslate.dev")
            headers = auth_header(token)

            proj = (
                await client.post(
                    "/api/v1/projects",
                    json={"name": "Symlink Project"},
                    headers=headers,
                )
            ).json()["data"]
            ws_dir = test_settings.workspaces_dir / proj["workspace_id"]
            (ws_dir / "safe.txt").write_text("ok", encoding="utf-8")
            escape_link = ws_dir / "escape.txt"

            symlink_created = False
            try:
                os.symlink(outside_file, escape_link)
                symlink_created = True
            except OSError:
                # Windows without Developer Mode raises WinError 1314 for os.symlink;
                # simulate a symlink whose resolve() escapes workspace_root.
                escape_link.write_text("placeholder", encoding="utf-8")
                orig_is_symlink = Path.is_symlink
                orig_resolve = Path.resolve

                def fake_is_symlink(self: Path) -> bool:
                    if self.name == "escape.txt":
                        return True
                    return orig_is_symlink(self)

                def fake_resolve(self: Path, strict: bool = False) -> Path:
                    if self.name == "escape.txt":
                        return outside_file.resolve()
                    return orig_resolve(self, strict=strict)

                monkeypatch.setattr(Path, "is_symlink", fake_is_symlink)
                monkeypatch.setattr(Path, "resolve", fake_resolve)

            # Listing must exclude the escaping symlink
            list_resp = await client.get(
                f"/api/v1/projects/{proj['id']}/files", headers=headers
            )
            assert list_resp.status_code == 200
            listed_paths = [e["path"] for e in list_resp.json()["data"]["entries"]]
            assert "safe.txt" in listed_paths
            assert "escape.txt" not in listed_paths

            # Direct content read of the escaping symlink must return 400 BAD_REQUEST
            read_resp = await client.get(
                f"/api/v1/projects/{proj['id']}/files/content",
                params={"path": "escape.txt"},
                headers=headers,
            )
            assert read_resp.status_code == 400
            assert read_resp.json()["error"]["code"] == "BAD_REQUEST"

            # Also verify unit-level _resolve_safe_target guard directly
            with pytest.raises(AppError) as exc_info:
                file_service._resolve_safe_target(
                    ws_dir.resolve(), PurePosixPath("escape.txt")
                )
            assert exc_info.value.status_code == 400
            assert exc_info.value.code == "BAD_REQUEST"
            if symlink_created and escape_link.is_symlink():
                escape_link.unlink()
