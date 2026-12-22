"""Typed application settings loaded from environment variables (and an optional .env file)."""

from __future__ import annotations

from functools import lru_cache
from pathlib import Path
from typing import Annotated, Literal

from pydantic import Field, SecretStr, field_validator, model_validator
from pydantic_settings import BaseSettings, NoDecode, SettingsConfigDict

Environment = Literal["development", "test", "production"]
LLMProviderName = Literal["gemini", "anthropic"]

# Used when LLM_MODEL is empty. gemini-3.8-flash is the model Google recommends in place of the
# retired 2.5 models (checked against the live model list, 2026-11-19). Model ids change; set
# LLM_MODEL to pin one.
DEFAULT_MODELS: dict[str, str] = {
    "gemini": "gemini-3.8-flash",
    "anthropic": "claude-opus-5-5",
}


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        # Root .env (shared with Docker Compose) first; backend/.env overrides it if present.
        env_file=("../.env", ".env"),
        env_file_encoding="utf-8",
        extra="ignore",
        case_sensitive=False,
    )

    # --- General -------------------------------------------------------------------------
    environment: Environment = "development"
    app_name: str = "Autonomous Data Analyst"
    log_level: Literal["DEBUG", "INFO", "WARNING", "ERROR"] = "INFO"
    enable_api_docs: bool = True

    # --- HTTP ----------------------------------------------------------------------------
    # Browser origins of the frontend. Used for CORS and for the Origin check on state-changing
    # requests (CSRF defence). The Next.js server proxies /api/*, so browsers send its origin.
    allowed_origins: Annotated[list[str], NoDecode] = Field(
        default_factory=lambda: ["http://localhost:3000"]
    )

    # --- Database ------------------------------------------------------------------------
    database_url: str = "postgresql+psycopg://ada@localhost:5432/ada"
    database_pool_size: int = Field(default=5, ge=1, le=50)
    # Server-side cap on any single application query (milliseconds).
    database_statement_timeout_ms: int = Field(default=15_000, ge=100)

    # --- Auth ----------------------------------------------------------------------------
    allow_registration: bool = True
    session_cookie_name: str = "ada_session"
    # Absolute lifetime and inactivity timeout of a login session.
    session_ttl_hours: int = Field(default=24 * 7, ge=1)
    session_idle_timeout_hours: int = Field(default=24, ge=1)
    # None = Secure cookies in production only. Browsers treat http://localhost as secure.
    cookie_secure: bool | None = None
    # Requests per window, per client IP / per account.
    login_attempts_per_ip_per_minute: int = Field(default=20, ge=1)
    login_attempts_per_account_per_15_minutes: int = Field(default=10, ge=1)
    registrations_per_ip_per_hour: int = Field(default=10, ge=1)

    # --- Storage -------------------------------------------------------------------------
    storage_dir: Path = Path("storage")
    # Also keep each dataset file in PostgreSQL and restore it when the local copy is gone: for
    # hosts whose disk is wiped on restart (Render's free plan).
    store_files_in_database: bool = False

    # --- Requests and uploads ------------------------------------------------------------
    # Hard cap on any non-upload request body (JSON).
    max_request_body_bytes: int = Field(default=1024 * 1024, ge=1024)
    max_upload_bytes: int = Field(default=25 * 1024 * 1024, ge=1024)
    max_dataset_rows: int = Field(default=500_000, ge=1)
    max_dataset_columns: int = Field(default=200, ge=1)
    max_dataset_cells: int = Field(default=10_000_000, ge=1)
    # Zip-bomb guard for .xlsx: total uncompressed size of the archive.
    max_xlsx_uncompressed_bytes: int = Field(default=250 * 1024 * 1024, ge=1024)
    max_datasets_per_user: int = Field(default=100, ge=1)
    uploads_per_user_per_hour: int = Field(default=30, ge=1)
    # Parsing is memory-heavy; bound how many uploads are processed at once per process.
    max_concurrent_ingestions: int = Field(default=2, ge=1)

    # --- Analytical engine (DuckDB sandbox) ----------------------------------------------
    query_timeout_seconds: float = Field(default=10.0, gt=0, le=120)
    max_result_rows: int = Field(default=1_000, ge=1, le=50_000)
    analytics_memory_limit: str = Field(default="512MB", pattern=r"^\d+(KB|MB|GB)$")
    analytics_threads: int = Field(default=2, ge=1, le=16)
    # Address-space cap of each analysis engine process (Linux). 0 disables it.
    analytics_process_memory_bytes: int = Field(default=2 * 1024**3, ge=0)

    # --- LLM provider --------------------------------------------------------------------
    # Without an API key for the selected provider the app works for upload and profiling;
    # analysis is disabled.
    llm_provider: LLMProviderName = "gemini"
    gemini_api_key: SecretStr | None = None
    anthropic_api_key: SecretStr | None = None
    # Empty = the provider's default model (see DEFAULT_MODELS).
    llm_model: str | None = None
    # Gemini only: used for the rest of a run when the main model is overloaded or out of quota
    # (HTTP 429/503/504). Empty disables the fallback.
    gemini_fallback_model: str | None = "gemini-3.5-flash-lite"
    # Anthropic only: effort level. Gemini uses the model's default (dynamic) thinking.
    llm_effort: Literal["low", "medium", "high", "xhigh", "max"] = "medium"
    llm_timeout_seconds: float = Field(default=120.0, gt=0, le=600)
    llm_max_retries: int = Field(default=2, ge=0, le=5)
    # Server-side refusal fallback (Anthropic beta): a declined request is re-run on a
    # fallback model inside the same call instead of failing.
    llm_refusal_fallback: bool = True

    # --- Agent bounds --------------------------------------------------------------------
    agent_max_iterations: int = Field(default=6, ge=1, le=20)
    agent_max_tool_calls: int = Field(default=12, ge=1, le=50)
    agent_max_tool_calls_per_turn: int = Field(default=4, ge=1, le=10)
    agent_deadline_seconds: float = Field(default=240.0, ge=10, le=1800)
    analysis_workers: int = Field(default=4, ge=1, le=32)

    # --- Live updates (Server-Sent Events) -----------------------------------------------
    # Open streams per user (each holds a connection); past it, the browser falls back to
    # polling. A stream closes after the max lifetime; the browser then reconnects or polls.
    event_streams_per_user: int = Field(default=4, ge=1, le=50)
    event_stream_max_seconds: float = Field(default=300.0, ge=10, le=3600)
    # Re-read the run at least this often, even without a wake-up (other processes, misses).
    event_stream_check_seconds: float = Field(default=2.0, ge=0.1, le=30)
    # Comment line sent when nothing else was, so proxies keep the connection open.
    event_stream_keepalive_seconds: float = Field(default=15.0, ge=1, le=120)
    analyses_per_user_per_hour: int = Field(default=30, ge=1)
    # Analyses one user can have queued or running, so nobody occupies every worker.
    max_active_analyses_per_user: int = Field(default=2, ge=1)
    # Analyses started in 24 hours by all users together, which bounds the model bill even when
    # anyone can create accounts. 0 = no limit.
    analyses_per_day: int = Field(default=500, ge=0)

    @field_validator("database_url", mode="before")
    @classmethod
    def _use_psycopg_driver(cls, value: object) -> object:
        # Hosted Postgres services hand out postgresql:// (or postgres://) URLs; SQLAlchemy would
        # read those as the psycopg2 driver, which is not installed.
        if isinstance(value, str):
            for prefix in ("postgresql://", "postgres://"):
                if value.startswith(prefix):
                    return "postgresql+psycopg://" + value[len(prefix) :]
        return value

    @field_validator("allowed_origins", mode="before")
    @classmethod
    def _split_origins(cls, value: object) -> object:
        if isinstance(value, str):
            return [origin.strip().rstrip("/") for origin in value.split(",") if origin.strip()]
        return value

    @model_validator(mode="after")
    def _validate_production(self) -> Settings:
        if self.environment != "production":
            return self
        if "*" in self.allowed_origins:
            raise ValueError("ALLOWED_ORIGINS must not contain '*' in production")
        if self.cookie_secure is False:
            raise ValueError("COOKIE_SECURE cannot be false in production")
        return self

    @property
    def is_production(self) -> bool:
        return self.environment == "production"

    @field_validator("llm_model", "gemini_fallback_model", mode="before")
    @classmethod
    def _blank_model_is_default(cls, value: object) -> object:
        if isinstance(value, str) and not value.strip():
            return None
        return value

    @property
    def llm_api_key(self) -> SecretStr | None:
        """The API key of the selected provider."""
        key = self.gemini_api_key if self.llm_provider == "gemini" else self.anthropic_api_key
        if key is None or not key.get_secret_value().strip():
            return None
        return key

    @property
    def resolved_llm_model(self) -> str:
        return self.llm_model or DEFAULT_MODELS[self.llm_provider]

    @property
    def analysis_enabled(self) -> bool:
        return self.llm_api_key is not None

    @property
    def secure_cookies(self) -> bool:
        return self.is_production if self.cookie_secure is None else self.cookie_secure


@lru_cache
def get_settings() -> Settings:
    return Settings()
