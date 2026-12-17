"""Strongly-typed application configuration backed by Pydantic Settings v2."""

from functools import lru_cache
from pathlib import Path
from typing import Literal

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    """Central configuration for AutoFlow AI loaded from environment variables / .env."""

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        case_sensitive=False,
        extra="ignore",
    )

    # Application Identity
    app_name: str = "AutoFlow AI"
    app_version: str = "1.0.0"
    environment: Literal["development", "staging", "production", "test"] = "development"
    log_level: str = "INFO"

    # Database Configuration (SQLite locally, PostgreSQL in Docker/Prod)
    database_url: str = "sqlite:///./data/autoflow.db"

    # AI Extraction Provider Settings
    ai_provider: Literal["auto", "mock", "openai", "anthropic"] = "auto"
    openai_api_key: str = ""
    openai_model: str = "gpt-4o-mini"
    anthropic_api_key: str = ""
    anthropic_model: str = "claude-3-5-sonnet-latest"
    ai_timeout_seconds: float = Field(default=30.0, ge=1.0, le=120.0)

    # Exponential Backoff Retry Configuration
    retry_max_attempts: int = Field(default=3, ge=1, le=10)
    retry_base_delay_seconds: float = Field(default=0.5, ge=0.0, le=30.0)
    retry_max_delay_seconds: float = Field(default=8.0, ge=0.0, le=120.0)
    retry_backoff_factor: float = Field(default=2.0, ge=1.0, le=5.0)

    # Notification Channels (empty = local Webhook Simulator mode)
    slack_webhook_url: str = ""
    telegram_bot_token: str = ""
    telegram_chat_id: str = ""
    notification_timeout_seconds: float = Field(default=10.0, ge=1.0, le=60.0)

    # Optional Webhook Security
    webhook_api_key: str = ""

    # Storage & Limits
    data_dir: str = "./data"
    max_upload_size_mb: int = Field(default=10, ge=1, le=50)
    auto_seed_demo_data: bool = Field(
        default=False,
        description="Automatically populate realistic sample leads, PDF invoices, and DLQ items on boot if DB is empty.",
    )

    # ROI Benchmarks for Executive Dashboard
    minutes_saved_per_event: float = Field(default=12.0, ge=1.0, le=120.0)
    hourly_labor_rate_usd: float = Field(default=45.0, ge=5.0, le=500.0)

    @property
    def resolved_ai_provider(self) -> Literal["openai", "anthropic", "mock"]:
        """Determine the active AI provider based on explicit config and available API keys."""
        if self.ai_provider == "openai" and self.openai_api_key.strip():
            return "openai"
        if self.ai_provider == "anthropic" and self.anthropic_api_key.strip():
            return "anthropic"
        if self.ai_provider == "auto":
            if self.openai_api_key.strip():
                return "openai"
            if self.anthropic_api_key.strip():
                return "anthropic"
        return "mock"

    @property
    def dlq_file_path(self) -> Path:
        """Append-only NDJSON Dead-Letter Queue mirror file."""
        path = Path(self.data_dir) / "dlq" / "dead_letter_queue.jsonl"
        path.parent.mkdir(parents=True, exist_ok=True)
        return path

    @property
    def simulated_notifications_path(self) -> Path:
        """Append-only NDJSON log of simulated Slack/Telegram webhook deliveries."""
        path = Path(self.data_dir) / "notifications" / "simulated_webhooks.jsonl"
        path.parent.mkdir(parents=True, exist_ok=True)
        return path

    @property
    def max_upload_size_bytes(self) -> int:
        return self.max_upload_size_mb * 1024 * 1024

    def ensure_data_dirs(self) -> None:
        """Ensure runtime storage directories exist before DB or file operations."""
        Path(self.data_dir).mkdir(parents=True, exist_ok=True)
        (Path(self.data_dir) / "dlq").mkdir(parents=True, exist_ok=True)
        (Path(self.data_dir) / "notifications").mkdir(parents=True, exist_ok=True)


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    """Return cached singleton Settings instance."""
    settings = Settings()
    settings.ensure_data_dirs()
    return settings
