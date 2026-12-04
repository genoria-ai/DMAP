"""Unified configuration shared by `api_service` and `agent_worker`."""

import os

from pydantic import model_validator

from pydantic_settings import BaseSettings, SettingsConfigDict


def is_dev() -> bool:
    env = os.getenv("APP_ENV", "development")
    return env == "development"


class Settings(BaseSettings):
    """Runtime configuration shared by `api_service` and `agent_worker`."""

    if os.getenv("APP_ENV") == "development" or not os.getenv("APP_ENV"):
        model_config = SettingsConfigDict(
            env_file=".env", env_ignore_empty=True, extra="ignore"
        )
    if os.getenv("APP_ENV") == "production":
        model_config = SettingsConfigDict(
            env_file=(".env.prod", ".env.production", "/app/.env.prod"),
            env_ignore_empty=True,
            extra="ignore",
        )

    APP_ENV: str = os.getenv("APP_ENV", "development")
    ROUTER_PREFIX: str = "/api/v1"
    DEV_PORT: int = 8000

    # Auth0
    AUTH_ENABLED: bool | None = None
    AUTH0_DOMAIN: str = os.getenv("AUTH0_DOMAIN", "")
    AUTH0_AUDIENCE: str = os.getenv("AUTH0_AUDIENCE", "")

    # PostgreSQL
    DB_HOST: str = os.getenv("DB_HOST", "localhost")
    DB_PORT: int = int(os.getenv("DB_PORT", "5432"))
    DB_USER: str = os.getenv("DB_USER", "postgres")
    DB_PASSWORD: str = os.getenv("DB_PASSWORD", "")
    DB_NAME: str = os.getenv("DB_NAME", "bio_agent")
    DB_ECHO: bool = bool(os.getenv("DB_ECHO", ""))

    # Redis
    REDIS_HOST: str = os.getenv("REDIS_HOST", "localhost")
    REDIS_PORT: int = int(os.getenv("REDIS_PORT", "6379"))
    REDIS_PASSWORD: str = os.getenv("REDIS_PASSWORD", "")
    REDIS_DB: int = int(os.getenv("REDIS_DB", "0"))

    # S3-compatible storage: local MinIO or cloud R2, selected by endpoint.
    S3_ENDPOINT_URL: str = os.getenv("S3_ENDPOINT_URL", "http://minio:9000")
    S3_PUBLIC_ENDPOINT_URL: str = os.getenv("S3_PUBLIC_ENDPOINT_URL", "")
    R2_ACCESS_KEY_ID: str = os.getenv("R2_ACCESS_KEY_ID", "minioadmin")
    R2_SECRET_ACCESS_KEY: str = os.getenv("R2_SECRET_ACCESS_KEY", "minioadmin")
    CLOUDEFLARE_ACCOUNT_ID: str = os.getenv("CLOUDEFLARE_ACCOUNT_ID", "")
    # One global bucket with object-prefix isolation by user and session.
    R2_GLOBAL_BUCKET: str = os.getenv("R2_GLOBAL_BUCKET", "bio-agent-storage")

    # Public-web security and upload policy (Phase 6).
    PUBLIC_WEB_ORIGINS: str = os.getenv("PUBLIC_WEB_ORIGINS", "")
    TRUSTED_HOSTS: str = os.getenv("TRUSTED_HOSTS", "")
    MAX_UPLOAD_SIZE_GB: int = int(os.getenv("MAX_UPLOAD_SIZE_GB", "10"))
    MAX_API_REQUEST_SIZE_MB: int = int(os.getenv("MAX_API_REQUEST_SIZE_MB", "256"))

    # MinerU precision-parsing API (Phase 6).
    MINERU_API_TOKEN: str = os.getenv("MINERU_API_TOKEN", "")
    MINERU_BASE_URL: str = os.getenv("MINERU_BASE_URL", "https://mineru.net")
    MINERU_LANGUAGE_MODE: str = os.getenv("MINERU_LANGUAGE_MODE", "auto")
    MINERU_FALLBACK_LANGUAGE: str = os.getenv("MINERU_FALLBACK_LANGUAGE", "ch")
    MINERU_DEFAULT_MODEL_VERSION: str = os.getenv(
        "MINERU_DEFAULT_MODEL_VERSION", "vlm"
    )
    MINERU_ENABLE_TABLE: bool = (
        os.getenv("MINERU_ENABLE_TABLE", "true").lower() == "true"
    )
    MINERU_ENABLE_FORMULA: bool = (
        os.getenv("MINERU_ENABLE_FORMULA", "true").lower() == "true"
    )
    MINERU_OCR_MODE: str = os.getenv("MINERU_OCR_MODE", "auto")
    MINERU_POLL_INTERVAL_SECONDS: int = int(
        os.getenv("MINERU_POLL_INTERVAL_SECONDS", "5")
    )
    MINERU_TIMEOUT_SECONDS: int = int(os.getenv("MINERU_TIMEOUT_SECONDS", "1800"))
    MINERU_DOWNLOAD_RETRIES: int = int(os.getenv("MINERU_DOWNLOAD_RETRIES", "5"))
    MINERU_DOWNLOAD_BACKOFF_SECONDS: float = float(
        os.getenv("MINERU_DOWNLOAD_BACKOFF_SECONDS", "2")
    )
    MINERU_MAX_DIRECT_FILE_MB: int = int(
        os.getenv("MINERU_MAX_DIRECT_FILE_MB", "180")
    )
    MINERU_MAX_DIRECT_PAGES: int = int(os.getenv("MINERU_MAX_DIRECT_PAGES", "180"))

    # Sandbox idle-retention policy.
    SANDBOX_IDLE_TIMEOUT_MINUTES: int = int(
        os.getenv("SANDBOX_IDLE_TIMEOUT_MINUTES", "30")
    )
    SANDBOX_PAUSE_KILL_HOURS: int = int(os.getenv("SANDBOX_PAUSE_KILL_HOURS", "2"))
    SANDBOX_MAX_PER_USER: int = int(os.getenv("SANDBOX_MAX_PER_USER", "3"))
    SANDBOX_CLEANUP_INTERVAL_SECONDS: int = int(
        os.getenv("SANDBOX_CLEANUP_INTERVAL_SECONDS", "300")
    )
    # Only worker-labelled containers are eligible for orphan reconciliation.
    # Unknown managed containers younger than this grace are preserved so a
    # concurrent worker has time to persist its DB binding.
    SANDBOX_ORPHAN_CONTAINER_TTL_MINUTES: int = int(
        os.getenv("SANDBOX_ORPHAN_CONTAINER_TTL_MINUTES", "120")
    )
    # The known Chromium BrowserMetrics path is mounted on a bounded tmpfs even
    # though the worker-managed profile disables Chromium. This is a secondary
    # guard for older base images that might ignore the disable flag.
    SANDBOX_BROWSER_TMPFS_SIZE_MB: int = int(
        os.getenv("SANDBOX_BROWSER_TMPFS_SIZE_MB", "64")
    )
    # Optional Docker writable-layer quota (for example, "20G"). Leave empty on
    # overlay2 installations whose backing filesystem lacks project-quota support.
    # If configured and unsupported, Docker rejects sandbox creation; the worker
    # never silently drops an operator-requested size bound.
    SANDBOX_WRITABLE_LAYER_SIZE: str = os.getenv(
        "SANDBOX_WRITABLE_LAYER_SIZE", ""
    )
    # Hard ceiling for one sandbox command/code execution. The in-container
    # `timeout` command terminates frozen OMEGA/BLAST processes or deadlocks and
    # returns a structured timeout observation instead of blocking a run forever.
    SANDBOX_COMMAND_TIMEOUT_SECONDS: int = int(
        os.getenv("SANDBOX_COMMAND_TIMEOUT_SECONDS", "900")
    )
    # Heartbeat interval during long tool execution, so multi-minute
    # run_command/run_code calls remain visibly alive in the frontend.
    SANDBOX_COMMAND_HEARTBEAT_SECONDS: int = int(
        os.getenv("SANDBOX_COMMAND_HEARTBEAT_SECONDS", "20")
    )
    # Minimum refresh interval for the run activity timestamp. Event updates are
    # throttled to avoid one DB write per token while keeping orphan/idle checks
    # from misclassifying an actively streaming run.
    RUN_ACTIVITY_REFRESH_SECONDS: int = int(
        os.getenv("RUN_ACTIVITY_REFRESH_SECONDS", "20")
    )
    RUN_STALLED_NO_EVENT_SECONDS: int = int(
        os.getenv("RUN_STALLED_NO_EVENT_SECONDS", "120")
    )
    WORKER_HEARTBEAT_INTERVAL_SECONDS: int = int(
        os.getenv("WORKER_HEARTBEAT_INTERVAL_SECONDS", "10")
    )
    WORKER_HEARTBEAT_TTL_SECONDS: int = int(
        os.getenv("WORKER_HEARTBEAT_TTL_SECONDS", "45")
    )
    RUN_ORPHAN_RECOVERY_SECONDS: int = int(
        os.getenv("RUN_ORPHAN_RECOVERY_SECONDS", "120")
    )
    # Orphan recovery must rescan periodically. A run interrupted by restart or
    # crash is still inside RUN_ORPHAN_RECOVERY_SECONDS at startup, so a one-shot
    # scan necessarily misses it.
    RUN_ORPHAN_RECOVERY_INTERVAL_SECONDS: int = int(
        os.getenv("RUN_ORPHAN_RECOVERY_INTERVAL_SECONDS", "60")
    )
    # Redis stream TTL for runs paused on review cards (INTERRUPT_WAITING). It must
    # be at least the review grace period (A1.1 aligns both to 30 days); otherwise
    # the stream can expire before resume, breaking sequence seeding and reconnect
    # filtering.
    RUN_PAUSED_STREAM_TTL_SECONDS: int = int(
        os.getenv("RUN_PAUSED_STREAM_TTL_SECONDS", "2592000")
    )
    # Orphan recovery uses a separate, longer grace period for INTERRUPT_WAITING
    # runs so it closes only abandoned reviews. A1.1 extends this from 7 to 30
    # days because active research decisions commonly span multiple days.
    RUN_INTERRUPT_WAITING_GRACE_SECONDS: int = int(
        os.getenv("RUN_INTERRUPT_WAITING_GRACE_SECONDS", "2592000")
    )
    # A1.2: emit review_expiring_soon once per run inside this finalization window.
    RUN_INTERRUPT_PREWARN_SECONDS: int = int(
        os.getenv("RUN_INTERRUPT_PREWARN_SECONDS", "86400")
    )

    # AIO device Runtime Service. The main API provides proxying and authentication;
    # aio_runtime_service owns long-lived device TCP connections.
    AIO_RUNTIME_BASE_URL: str = os.getenv(
        "AIO_RUNTIME_BASE_URL", "http://127.0.0.1:8091"
    )
    AIO_RUNTIME_TIMEOUT_SECONDS: float = float(
        os.getenv("AIO_RUNTIME_TIMEOUT_SECONDS", "30")
    )
    # Retained only for legacy deployment-file compatibility. The current release
    # does not connect to a physical AlphaTool or use this value for HTTP delivery;
    # automation artifacts support only offline export and dry-run.
    ALPHATOOL_DEVICE_ENDPOINT: str = os.getenv("ALPHATOOL_DEVICE_ENDPOINT", "")

    # Automation capability gates. The first usable release permits only trusted
    # protocol to human-reviewed manual SOP. Stage 2 (device SOP) and Stage 3
    # (AlphaTool offline export) require separate opt-in, and Stage 3 depends on
    # Stage 2. Physical-device HTTP delivery remains disabled regardless.
    LAB_AUTOMATION_DEVICE_SOP_ENABLED: bool = os.getenv(
        "LAB_AUTOMATION_DEVICE_SOP_ENABLED", "0"
    ).strip().lower() in {"1", "true", "yes", "on"}
    # Temporary release-readiness gate. Keep disabled until review, hardware,
    # action-draft, and resume confirmations are all persisted as receipts and
    # verified against their originating completed runs at the API boundary.
    LAB_AUTOMATION_VERIFIED_CONFIRMATION_RECEIPTS_ENABLED: bool = os.getenv(
        "LAB_AUTOMATION_VERIFIED_CONFIRMATION_RECEIPTS_ENABLED", "0"
    ).strip().lower() in {"1", "true", "yes", "on"}
    LAB_AUTOMATION_ALPHATOOL_EXPORT_ENABLED: bool = os.getenv(
        "LAB_AUTOMATION_ALPHATOOL_EXPORT_ENABLED", "0"
    ).strip().lower() in {"1", "true", "yes", "on"}

    # AI — DashScope
    DASHSCOPE_API_KEY: str = os.getenv("DASHSCOPE_API_KEY", "")
    DASHSCOPE_BASE_URL: str = "https://dashscope.aliyuncs.com/compatible-mode/v1"
    DASHSCOPE_MODEL: str = "qwen3-max"
    DASHSCOPE_TIMEOUT: int = 300

    @model_validator(mode="after")
    def validate_runtime_security(self) -> "Settings":
        """Apply environment-sensitive defaults and fail closed in production."""
        if self.AUTH_ENABLED is None:
            self.AUTH_ENABLED = self.APP_ENV == "production"

        if self.APP_ENV == "production":
            if not self.AUTH_ENABLED:
                raise ValueError(
                    "AUTH_ENABLED=false is not allowed when APP_ENV=production. "
                    "Use APP_ENV=development for local bypass mode."
                )
            missing = [
                name
                for name, value in {
                    "AUTH0_DOMAIN": self.AUTH0_DOMAIN,
                    "AUTH0_AUDIENCE": self.AUTH0_AUDIENCE,
                }.items()
                if not value
            ]
            if missing:
                raise ValueError(
                    "Production auth requires: " + ", ".join(sorted(missing))
                )
        if (
            self.LAB_AUTOMATION_DEVICE_SOP_ENABLED
            and not self.LAB_AUTOMATION_VERIFIED_CONFIRMATION_RECEIPTS_ENABLED
        ):
            raise ValueError(
                "LAB_AUTOMATION_DEVICE_SOP_ENABLED requires "
                "LAB_AUTOMATION_VERIFIED_CONFIRMATION_RECEIPTS_ENABLED"
            )
        if (
            self.LAB_AUTOMATION_ALPHATOOL_EXPORT_ENABLED
            and not self.LAB_AUTOMATION_DEVICE_SOP_ENABLED
        ):
            raise ValueError(
                "LAB_AUTOMATION_ALPHATOOL_EXPORT_ENABLED requires "
                "LAB_AUTOMATION_DEVICE_SOP_ENABLED"
            )
        return self

    @property
    def DB_URL(self) -> str:
        return f"postgresql://{self.DB_USER}:{self.DB_PASSWORD}@{self.DB_HOST}:{self.DB_PORT}/{self.DB_NAME}"

    @property
    def ASYNC_DB_URL(self) -> str:
        return f"postgresql+asyncpg://{self.DB_USER}:{self.DB_PASSWORD}@{self.DB_HOST}:{self.DB_PORT}/{self.DB_NAME}"

    @property
    def REDIS_URL(self) -> str:
        if self.REDIS_PASSWORD:
            return f"redis://:{self.REDIS_PASSWORD}@{self.REDIS_HOST}:{self.REDIS_PORT}/{self.REDIS_DB}"
        return f"redis://{self.REDIS_HOST}:{self.REDIS_PORT}/{self.REDIS_DB}"

    @property
    def R2_ENDPOINT_URL(self) -> str:
        """Return S3_ENDPOINT_URL for MinIO, falling back to the R2 endpoint."""
        if self.S3_ENDPOINT_URL:
            return self.S3_ENDPOINT_URL
        return f"https://{self.CLOUDEFLARE_ACCOUNT_ID}.r2.cloudflarestorage.com"


settings = Settings()
