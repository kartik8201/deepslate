"""Application configuration loaded and validated from environment variables."""

from functools import lru_cache
from pathlib import Path
import re
from typing import Literal

from pydantic import Field, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

_INSECURE_SECRET_MARKERS: tuple[str, ...] = (
    "replace-with-",
    "changeme",
    "test-secret-key",
    "default-secret",
    "insecure",
    "password",
    "12345678",
)
_MEMORY_LIMIT_PATTERN = re.compile(r"^\d+(?:\.\d+)?[bkmgBKMG]?$")


class Settings(BaseSettings):
    """Validated runtime settings for DEEPSLATE development, test, and production."""

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
        case_sensitive=False,
    )

    # Application
    app_env: Literal["development", "production", "test"] = "development"
    app_version: str = "1.0.0"
    host: str = "0.0.0.0"
    port: int = Field(default=8000, ge=1, le=65535)
    log_level: Literal["DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"] = "INFO"
    log_format: Literal["json", "text"] | None = None

    # Database
    database_url: str = "sqlite:///./deepslate.db"

    # Authentication & JWT
    jwt_secret_key: str = Field(..., min_length=32)
    jwt_algorithm: Literal["HS256", "HS384", "HS512"] = "HS256"
    jwt_expire_minutes: int = Field(default=1440, ge=5, le=43200)

    # CORS
    cors_origins: str = "http://localhost:5173"

    # Storage & Retention
    workspaces_dir: Path = Path("./workspaces")
    artifacts_dir: Path = Path("./artifacts")
    backups_dir: Path = Path("./backups")
    logs_dir: Path = Path("./logs")
    artifact_retention_hours: int = Field(default=168, ge=1, le=8760)
    max_exports_per_project: int = Field(default=20, ge=1, le=500)

    # Docker & Sandbox
    docker_sandbox_image: str = "deepslate-sandbox:latest"
    docker_host: str | None = None
    docker_host_workspaces_dir: str | None = None
    docker_require_available_in_production: bool = True
    sandbox_cpu_cores: float = Field(default=2.0, gt=0.0, le=16.0)
    sandbox_memory_limit: str = "2g"
    sandbox_pids_limit: int = Field(default=128, ge=16, le=2048)
    execution_timeout_seconds: int = Field(default=120, ge=1, le=300)

    # Worker & Shutdown
    task_timeout_seconds: int = Field(default=900, ge=30, le=7200)
    max_concurrent_tasks: int = Field(default=1, ge=1, le=8)
    graceful_shutdown_timeout_seconds: int = Field(default=30, ge=1, le=300)
    max_operation_retries: int = Field(default=3, ge=1)
    max_debug_cycles: int = Field(default=3, ge=1)

    # API Protection
    max_request_body_bytes: int = Field(default=10_485_760, ge=1024, le=104_857_600)
    rate_limit_requests_per_minute: int = Field(default=120, ge=1, le=10000)

    # LLM Providers
    llm_default_provider: Literal["gemini", "groq", "ollama", "auto"] = "auto"
    gemini_api_key: str | None = None
    groq_api_key: str | None = None
    ollama_base_url: str = "http://localhost:11434"

    @field_validator("cors_origins")
    @classmethod
    def validate_cors_origins(cls, value: str) -> str:
        """Disallow wildcard or malformed CORS origins when credentials are enabled."""
        origins = [origin.strip() for origin in value.split(",") if origin.strip()]
        if "*" in origins:
            raise ValueError("Wildcard '*' is prohibited in CORS_ORIGINS")
        if not origins:
            raise ValueError("CORS_ORIGINS must contain at least one origin")
        for origin in origins:
            if not (origin.startswith("http://") or origin.startswith("https://")):
                raise ValueError(
                    f"CORS origin '{origin}' must start with http:// or https://"
                )
        return ",".join(origins)

    @field_validator("sandbox_memory_limit")
    @classmethod
    def validate_sandbox_memory_limit(cls, value: str) -> str:
        cleaned = value.strip()
        if not _MEMORY_LIMIT_PATTERN.match(cleaned):
            raise ValueError(
                "SANDBOX_MEMORY_LIMIT must be a valid Docker memory value (e.g. '512m', '2g')"
            )
        return cleaned

    @field_validator("docker_sandbox_image")
    @classmethod
    def validate_sandbox_image(cls, value: str) -> str:
        cleaned = value.strip()
        if not cleaned or any(ch.isspace() for ch in cleaned):
            raise ValueError("DOCKER_SANDBOX_IMAGE must be a non-empty image reference")
        return cleaned

    @model_validator(mode="after")
    def validate_production_constraints(self) -> "Settings":
        """Enforce strict secret and infrastructure checks when APP_ENV == 'production'."""
        if self.app_env != "production":
            return self

        secret_lower = self.jwt_secret_key.strip().lower()
        if not secret_lower or any(marker in secret_lower for marker in _INSECURE_SECRET_MARKERS):
            raise ValueError(
                "Production JWT_SECRET_KEY cannot use a placeholder or default test secret"
            )
        if len(set(self.jwt_secret_key.strip())) < 10:
            raise ValueError(
                "Production JWT_SECRET_KEY lacks character entropy (require >= 10 unique characters)"
            )

        db_lower = self.database_url.strip().lower()
        if not db_lower or ":memory:" in db_lower:
            raise ValueError("Production DATABASE_URL must point to persistent storage, not :memory:")

        has_cloud_key = bool(
            (self.gemini_api_key and self.gemini_api_key.strip())
            or (self.groq_api_key and self.groq_api_key.strip())
        )
        if self.llm_default_provider == "gemini" and not (
            self.gemini_api_key and self.gemini_api_key.strip()
        ):
            raise ValueError("GEMINI_API_KEY is required when LLM_DEFAULT_PROVIDER=gemini")
        if self.llm_default_provider == "groq" and not (
            self.groq_api_key and self.groq_api_key.strip()
        ):
            raise ValueError("GROQ_API_KEY is required when LLM_DEFAULT_PROVIDER=groq")
        if not has_cloud_key and self.llm_default_provider != "ollama":
            raise ValueError(
                "Production requires GEMINI_API_KEY or GROQ_API_KEY unless LLM_DEFAULT_PROVIDER=ollama"
            )
        if self.llm_default_provider == "ollama" and not self.ollama_base_url.strip():
            raise ValueError("OLLAMA_BASE_URL must be configured when LLM_DEFAULT_PROVIDER=ollama")

        return self

    @property
    def cors_origin_list(self) -> list[str]:
        """Return parsed list of allowed CORS origins."""
        return [origin.strip() for origin in self.cors_origins.split(",") if origin.strip()]

    @property
    def resolved_log_format(self) -> Literal["json", "text"]:
        """Return structured JSON logging by default in production and text otherwise."""
        if self.log_format is not None:
            return self.log_format
        return "json" if self.app_env == "production" else "text"

    @property
    def sandbox_nano_cpus(self) -> int:
        """Convert CPU cores setting to Docker nano_cpus integer."""
        return int(round(self.sandbox_cpu_cores * 1_000_000_000))


@lru_cache
def get_settings() -> Settings:
    """Return cached application settings loaded from environment / .env."""
    return Settings()
