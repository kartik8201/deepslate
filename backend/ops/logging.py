"""Structured, secret-redacting application logging configuration."""

from __future__ import annotations

from datetime import UTC, datetime
import json
import logging
from logging.handlers import RotatingFileHandler
from pathlib import Path
from typing import Any

from backend.tools.redaction import redact_string


class RedactingJsonFormatter(logging.Formatter):
    """Formats log records as single-line JSON with secret redaction."""

    def format(self, record: logging.LogRecord) -> str:
        payload: dict[str, Any] = {
            "timestamp": datetime.fromtimestamp(record.created, tz=UTC).isoformat(),
            "level": record.levelname,
            "logger": record.name,
            "message": redact_string(record.getMessage()),
        }
        if record.exc_info:
            payload["exception"] = redact_string(self.formatException(record.exc_info))
        return json.dumps(payload, ensure_ascii=False)


class RedactingTextFormatter(logging.Formatter):
    """Human-readable log formatter that strips accidental secret leaks."""

    def __init__(self) -> None:
        super().__init__("%(asctime)s %(levelname)-8s [%(name)s] %(message)s")

    def format(self, record: logging.LogRecord) -> str:
        return redact_string(super().format(record))


def configure_logging(
    *,
    level: str = "INFO",
    log_format: str = "json",
    logs_dir: Path | None = None,
) -> None:
    """Configure root and application loggers idempotently without exposing secrets."""
    numeric_level = getattr(logging, level.upper(), logging.INFO)
    formatter: logging.Formatter = (
        RedactingJsonFormatter()
        if log_format.lower() == "json"
        else RedactingTextFormatter()
    )

    root_logger = logging.getLogger()
    root_logger.setLevel(numeric_level)

    # Preserve existing non-deepslate handlers (such as pytest caplog) while replacing ours.
    kept_handlers = [
        h for h in root_logger.handlers if not getattr(h, "_deepslate_managed", False)
    ]
    root_logger.handlers = kept_handlers

    stream_handler = logging.StreamHandler()
    stream_handler.setLevel(numeric_level)
    stream_handler.setFormatter(formatter)
    setattr(stream_handler, "_deepslate_managed", True)
    root_logger.addHandler(stream_handler)

    if logs_dir is not None:
        try:
            logs_dir.mkdir(parents=True, exist_ok=True)
            file_handler = RotatingFileHandler(
                logs_dir / "deepslate.log",
                maxBytes=10 * 1024 * 1024,
                backupCount=5,
                encoding="utf-8",
            )
            file_handler.setLevel(numeric_level)
            file_handler.setFormatter(formatter)
            setattr(file_handler, "_deepslate_managed", True)
            root_logger.addHandler(file_handler)
        except OSError:
            root_logger.warning(
                "Unable to initialize file log handler; continuing with stdout logging."
            )
