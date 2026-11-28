"""Database-consistent backup, SHA-256 verification, and authorized restoration utilities."""

from __future__ import annotations

import argparse
from datetime import UTC, datetime
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import shutil
import sqlite3
import sys
import tarfile
from typing import Any

from pydantic import BaseModel, Field

from backend.config import Settings, get_settings
from backend.database.database import to_sync_database_url


class BackupError(Exception):
    """Raised when backup creation, verification, or restoration fails."""


class BackupManifest(BaseModel):
    """Integrity metadata recorded inside every DEEPSLATE backup bundle."""

    format_version: str = "1.0.0"
    created_at: datetime = Field(default_factory=lambda: datetime.now(UTC))
    app_version: str = "1.0.0"
    database_filename: str
    database_sha256: str
    workspaces_archive_filename: str
    workspaces_sha256: str
    workspace_file_count: int = 0
    excluded_secret_files: list[str] = Field(default_factory=list)


class RestoreResult(BaseModel):
    """Outcome summary returned after verifying and restoring a backup bundle."""

    backup_dir: str
    target_database_path: str
    target_workspaces_dir: str
    verified: bool
    overwrote_existing: bool
    workspace_files_restored: int


def _compute_file_sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as fh:
        while chunk := fh.read(65536):
            digest.update(chunk)
    return digest.hexdigest()


def _resolve_sqlite_path(database_url: str) -> Path:
    sync_url = to_sync_database_url(database_url)
    if not sync_url.startswith("sqlite:///"):
        raise BackupError(
            "SQLite online backup utility supports sqlite:/// URLs; "
            "use pg_dump/pg_restore for PostgreSQL deployments."
        )
    raw = sync_url[len("sqlite:///") :]
    if raw == ":memory:":
        raise BackupError("Cannot create persistent backup of an in-memory SQLite database")
    return Path(raw).resolve()


def _is_excluded_secret_path(rel_parts: tuple[str, ...]) -> bool:
    name = rel_parts[-1] if rel_parts else ""
    if name == ".env" or name.startswith(".env."):
        return name != ".env.example"
    return False


def _restrict_permissions(path: Path, mode: int) -> None:
    if os.name == "posix":
        try:
            os.chmod(path, mode)
        except OSError:
            pass


def create_backup(
    *,
    database_url: str,
    workspaces_dir: Path,
    backup_root: Path,
    backup_name: str | None = None,
    app_version: str = "1.0.0",
) -> tuple[Path, BackupManifest]:
    """Create a transactionally consistent SQLite backup and checksummed workspaces archive."""
    db_path = _resolve_sqlite_path(database_url)
    if not db_path.exists():
        raise BackupError(f"SQLite database file not found at '{db_path}'")

    stamp = backup_name or datetime.now(UTC).strftime("deepslate-backup-%Y%m%dT%H%M%SZ")
    if any(sep in stamp for sep in ("/", "\\", "..")) or not stamp.strip():
        raise BackupError(f"Invalid backup bundle name '{stamp}'")

    backup_dir = (backup_root / stamp).resolve()
    if backup_dir.exists():
        raise BackupError(f"Backup directory '{backup_dir}' already exists")

    backup_dir.mkdir(parents=True, exist_ok=False)
    _restrict_permissions(backup_dir, 0o700)

    db_backup_name = "deepslate.db"
    db_backup_path = backup_dir / db_backup_name
    ws_archive_name = "workspaces.tar.gz"
    ws_archive_path = backup_dir / ws_archive_name
    manifest_path = backup_dir / "manifest.json"

    src_conn: sqlite3.Connection | None = None
    dst_conn: sqlite3.Connection | None = None
    try:
        # Use SQLite Online Backup API for hot transactional consistency.
        src_conn = sqlite3.connect(f"file:{db_path.as_posix()}?mode=ro", uri=True)
        dst_conn = sqlite3.connect(str(db_backup_path))
        src_conn.backup(dst_conn)
    except Exception as exc:
        shutil.rmtree(backup_dir, ignore_errors=True)
        raise BackupError(f"Consistent SQLite backup failed: {exc}") from exc
    finally:
        if dst_conn is not None:
            dst_conn.close()
        if src_conn is not None:
            src_conn.close()

    excluded: list[str] = []
    file_count = 0
    resolved_ws = workspaces_dir.resolve()
    try:
        with tarfile.open(ws_archive_path, "w:gz") as tar:
            if resolved_ws.exists():
                for item in sorted(resolved_ws.rglob("*")):
                    rel = item.relative_to(resolved_ws)
                    if item.is_symlink():
                        excluded.append(rel.as_posix())
                        continue
                    if _is_excluded_secret_path(rel.parts):
                        excluded.append(rel.as_posix())
                        continue
                    tar.add(item, arcname=rel.as_posix(), recursive=False)
                    if item.is_file():
                        file_count += 1
    except Exception as exc:
        shutil.rmtree(backup_dir, ignore_errors=True)
        raise BackupError(f"Workspaces archive creation failed: {exc}") from exc

    manifest = BackupManifest(
        app_version=app_version,
        database_filename=db_backup_name,
        database_sha256=_compute_file_sha256(db_backup_path),
        workspaces_archive_filename=ws_archive_name,
        workspaces_sha256=_compute_file_sha256(ws_archive_path),
        workspace_file_count=file_count,
        excluded_secret_files=sorted(set(excluded)),
    )
    manifest_path.write_text(manifest.model_dump_json(indent=2), encoding="utf-8")

    _restrict_permissions(db_backup_path, 0o600)
    _restrict_permissions(ws_archive_path, 0o600)
    _restrict_permissions(manifest_path, 0o600)
    return backup_dir, manifest


def verify_backup(backup_dir: Path) -> BackupManifest:
    """Validate backup bundle presence and SHA-256 checksums."""
    manifest_path = backup_dir / "manifest.json"
    if not manifest_path.is_file():
        raise BackupError(f"Backup manifest not found in '{backup_dir}'")

    try:
        manifest = BackupManifest.model_validate_json(manifest_path.read_text(encoding="utf-8"))
    except Exception as exc:
        raise BackupError(f"Invalid backup manifest: {exc}") from exc

    db_file = backup_dir / manifest.database_filename
    ws_archive = backup_dir / manifest.workspaces_archive_filename
    if not db_file.is_file() or not ws_archive.is_file():
        raise BackupError("Backup bundle is incomplete (missing database or workspaces archive)")

    if _compute_file_sha256(db_file) != manifest.database_sha256:
        raise BackupError("Database backup SHA-256 verification failed")
    if _compute_file_sha256(ws_archive) != manifest.workspaces_sha256:
        raise BackupError("Workspaces archive SHA-256 verification failed")

    # Verify archive members contain no traversal or symlink payloads
    with tarfile.open(ws_archive, "r:gz") as tar:
        for member in tar.getmembers():
            posix = PurePosixPath(member.name)
            if posix.is_absolute() or ".." in posix.parts:
                raise BackupError(f"Unsafe path in workspaces archive: '{member.name}'")
            if member.issym() or member.islnk():
                raise BackupError(f"Unsafe link entry in workspaces archive: '{member.name}'")

    return manifest


def restore_backup(
    *,
    backup_dir: Path,
    target_database_url: str,
    target_workspaces_dir: Path,
    overwrite_existing: bool = False,
) -> RestoreResult:
    """Verify and restore DB and workspace repositories safely without unintended overwrites."""
    manifest = verify_backup(backup_dir)
    target_db_path = _resolve_sqlite_path(target_database_url)
    target_ws = target_workspaces_dir.resolve()

    has_existing_ws_files = target_ws.exists() and any(
        item.name != ".gitkeep" for item in target_ws.iterdir()
    )
    if (target_db_path.exists() or has_existing_ws_files) and not overwrite_existing:
        raise BackupError(
            "Target database or workspaces directory already contains data; "
            "pass overwrite_existing=True (--authorize-overwrite) to authorize replacement."
        )

    target_db_path.parent.mkdir(parents=True, exist_ok=True)
    target_ws.mkdir(parents=True, exist_ok=True)

    # Restore DB via SQLite backup API into a temporary staging file then replace cleanly.
    staged_db = target_db_path.with_suffix(".restore-tmp")
    src_db = backup_dir / manifest.database_filename
    src_conn: sqlite3.Connection | None = None
    dst_conn: sqlite3.Connection | None = None
    try:
        src_conn = sqlite3.connect(f"file:{src_db.as_posix()}?mode=ro", uri=True)
        dst_conn = sqlite3.connect(str(staged_db))
        src_conn.backup(dst_conn)
    finally:
        if dst_conn is not None:
            dst_conn.close()
        if src_conn is not None:
            src_conn.close()
    staged_db.replace(target_db_path)

    # Stage workspaces into a sibling temporary dir before swapping entries
    staging_ws = target_ws.parent / f".restore-ws-{datetime.now(UTC).strftime('%Y%m%d%H%M%S%f')}"
    staging_ws.mkdir(parents=True, exist_ok=True)
    restored_files = 0
    try:
        ws_archive = backup_dir / manifest.workspaces_archive_filename
        with tarfile.open(ws_archive, "r:gz") as tar:
            for member in tar.getmembers():
                tar.extract(member, path=staging_ws, filter="data")
                if member.isfile():
                    restored_files += 1

        if overwrite_existing:
            for existing in list(target_ws.iterdir()):
                if existing.name == ".gitkeep":
                    continue
                if existing.is_dir() and not existing.is_symlink():
                    shutil.rmtree(existing)
                else:
                    existing.unlink()

        for item in staging_ws.iterdir():
            dest = target_ws / item.name
            shutil.move(str(item), str(dest))
    finally:
        shutil.rmtree(staging_ws, ignore_errors=True)

    return RestoreResult(
        backup_dir=str(backup_dir),
        target_database_path=str(target_db_path),
        target_workspaces_dir=str(target_ws),
        verified=True,
        overwrote_existing=overwrite_existing,
        workspace_files_restored=restored_files,
    )


def _build_cli() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="DEEPSLATE Backup and Restoration CLI")
    sub = parser.add_subparsers(dest="command", required=True)

    create_cmd = sub.add_parser("create", help="Create a verified DB + workspace backup")
    create_cmd.add_argument("--name", default=None, help="Optional backup bundle directory name")

    verify_cmd = sub.add_parser("verify", help="Verify backup manifest and SHA-256 checksums")
    verify_cmd.add_argument("backup_dir", type=Path, help="Path to backup bundle directory")

    restore_cmd = sub.add_parser("restore", help="Restore a verified backup bundle")
    restore_cmd.add_argument("backup_dir", type=Path, help="Path to backup bundle directory")
    restore_cmd.add_argument(
        "--authorize-overwrite",
        action="store_true",
        help="Explicit authorization required to replace existing DB or workspace data",
    )
    return parser


def main(argv: list[str] | None = None, *, settings: Settings | None = None) -> int:
    args = _build_cli().parse_args(argv)
    resolved = settings or get_settings()

    try:
        if args.command == "create":
            bundle_dir, manifest = create_backup(
                database_url=resolved.database_url,
                workspaces_dir=resolved.workspaces_dir,
                backup_root=resolved.backups_dir,
                backup_name=args.name,
                app_version=resolved.app_version,
            )
            print(json.dumps({"backup_dir": str(bundle_dir), **manifest.model_dump(mode="json")}))
            return 0
        if args.command == "verify":
            manifest = verify_backup(args.backup_dir)
            print(json.dumps({"verified": True, **manifest.model_dump(mode="json")}))
            return 0
        if args.command == "restore":
            result = restore_backup(
                backup_dir=args.backup_dir,
                target_database_url=resolved.database_url,
                target_workspaces_dir=resolved.workspaces_dir,
                overwrite_existing=bool(args.authorize_overwrite),
            )
            print(result.model_dump_json())
            return 0
    except BackupError as exc:
        print(json.dumps({"error": str(exc)}), file=sys.stderr)
        return 1
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
