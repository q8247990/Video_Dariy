"""Application settings — the single source of truth for env-driven config.

Field names double as environment variable names (pydantic-settings reads
them from the process environment and ``.env``). Notable storage / cache
knobs:

* ``VIDEO_ROOT_PATH``: the NAS video share scanned by the pipeline. The
  application never writes into it.
* ``PLAYBACK_CACHE_ROOT``: the **local-disk** cache root. Three namespaces
  live under it: HLS manifests (``session_<id>/``), sampled frame sets
  (``frames/``) and the merged session playback cache
  (``session_merged/``). Startup logs a non-fatal WARNING when this root
  sits inside ``VIDEO_ROOT_PATH`` (merged caches would inflate the NAS).
* ``MERGED_CACHE_TTL_SECONDS``: idle TTL of merged session videos —
  an entry is deleted when it has neither been produced nor streamed for
  this long (streaming refreshes the entry's mtime). Default 86400 (24h).
* ``MERGED_CACHE_MAX_BYTES``: total-size cap of the ``session_merged/``
  namespace; over the cap the least-recently-used entries are evicted.
  Default 21474836480 (20 GiB).
* ``MERGED_CACHE_GRACE_SECONDS``: in-use guard — entries whose mtime is
  fresher than this are never deleted by the TTL sweep or LRU eviction,
  so a file being streamed / just produced survives. Default 1800 (30m);
  keep it below the TTL for the two guards to agree.
"""

from pydantic import model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class SecretConfigurationError(ValueError):
    """Raised when a production deployment has an unsafe secret configuration."""


_DEVELOPMENT_SECRET_KEY = "supersecretkey_please_change_in_production"
_DEVELOPMENT_MEDIA_SIGNING_KEY = "development-media-signing-key-change-before-production"
_DEVELOPMENT_PROVIDER_KEY_ENCRYPTION_KEY = "v1:QOWWQiHxXhQxyTXkaTPzU5Xx-wYc5yqD1kuWNpCEJDg="
_KNOWN_INSECURE_SECRETS = frozenset(
    {
        "",
        _DEVELOPMENT_SECRET_KEY,
        _DEVELOPMENT_MEDIA_SIGNING_KEY,
        _DEVELOPMENT_PROVIDER_KEY_ENCRYPTION_KEY,
        "change_me_mcp_token",
        "123456",
        "super-secret-key",
    }
)


class Settings(BaseSettings):
    PROJECT_NAME: str = "Home Monitor Video Analysis"
    API_V1_STR: str = "/api/v1"
    DEFAULT_LOCALE: str = "zh-CN"

    # Security
    APP_ENV: str = "development"
    SECRET_KEY: str = _DEVELOPMENT_SECRET_KEY
    MEDIA_SIGNING_KEY: str = _DEVELOPMENT_MEDIA_SIGNING_KEY
    PROVIDER_KEY_ENCRYPTION_KEY: str = _DEVELOPMENT_PROVIDER_KEY_ENCRYPTION_KEY
    MCP_TOKEN: str = "change_me_mcp_token"
    # Empty keeps /metrics and /health/bootstrap open for local development;
    # set a value in production to require the X-Metrics-Token header.
    METRICS_TOKEN: str = ""
    ACCESS_TOKEN_EXPIRE_MINUTES: int = 60 * 24 * 7  # 7 days

    # Bootstrap admin
    DEFAULT_ADMIN_USERNAME: str = "admin"
    DEFAULT_ADMIN_PASSWORD: str = "123456"

    # PostgreSQL Database
    DATABASE_URL: str = "postgresql+psycopg://postgres:123456@localhost:5432/home_monitor"

    @property
    def SQLALCHEMY_DATABASE_URI(self) -> str:
        return self.DATABASE_URL

    # Browser origins allowed to call the API with credentials. Empty means
    # same-origin only (the production nginx setup proxies /api itself).
    CORS_ALLOW_ORIGINS: str = "http://localhost:5173,http://127.0.0.1:5173"

    @property
    def cors_allow_origins(self) -> list[str]:
        return [item.strip() for item in self.CORS_ALLOW_ORIGINS.split(",") if item.strip()]

    # Redis & Celery
    REDIS_URL: str = "redis://localhost:6379/0"

    # Storage
    VIDEO_ROOT_PATH: str = "/data/videos"
    PLAYBACK_CACHE_ROOT: str = "/data/hls"
    ENTITY_IMAGE_ROOT: str = "/data/images"
    LOG_DIR: str = "/data/logs"
    SESSION_PLAYBACK_MODE: str = "merged_stream"

    # Merged playback cache (PLAYBACK_CACHE_ROOT/session_merged): idle TTL,
    # LRU size cap and the in-use grace window. See the module docstring.
    MERGED_CACHE_TTL_SECONDS: int = 24 * 60 * 60
    MERGED_CACHE_MAX_BYTES: int = 20 * 1024 * 1024 * 1024  # 20 GiB
    MERGED_CACHE_GRACE_SECONDS: int = 30 * 60

    # Analysis
    ANALYSIS_LEASE_SECONDS: int = 300
    ANALYSIS_PROGRESS_GRACE_SECONDS: int = 600
    ANALYSIS_PENDING_GRACE_SECONDS: int = 1800
    ANALYSIS_RECOVERY_MAX_ATTEMPTS: int = 3
    PENDING_UNLEASED_TIMEOUT_SECONDS: int = 300

    # DB bootstrap
    DB_INIT_MAX_RETRIES: int = 120
    DB_INIT_RETRY_INTERVAL_SECONDS: int = 2

    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", extra="ignore")

    @model_validator(mode="after")
    def _validate_settings(self) -> "Settings":
        if self.APP_ENV.strip().lower() == "production":
            self._validate_production_secrets()
        return self

    def _validate_production_secrets(self) -> None:
        """Reject missing, known-default, or shared production signing material."""
        invalid_names = [
            name
            for name, value in (
                ("SECRET_KEY", self.SECRET_KEY),
                ("MEDIA_SIGNING_KEY", self.MEDIA_SIGNING_KEY),
                ("PROVIDER_KEY_ENCRYPTION_KEY", self.PROVIDER_KEY_ENCRYPTION_KEY),
            )
            if value.strip() in _KNOWN_INSECURE_SECRETS
        ]
        if invalid_names:
            raise SecretConfigurationError(
                "Production secret configuration is missing or uses an unsafe default: "
                + ", ".join(invalid_names)
            )
        if self.SECRET_KEY == self.MEDIA_SIGNING_KEY:
            raise SecretConfigurationError(
                "Production SECRET_KEY and MEDIA_SIGNING_KEY must be distinct"
            )


settings = Settings()
