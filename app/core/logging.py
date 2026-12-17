"""Structured JSON-capable logging setup for production observability."""

import json
import logging
import sys
from datetime import datetime, timezone
from typing import Any


class StructuredFormatter(logging.Formatter):
    """Formats log records as clean single-line JSON in production or readable logs in dev."""

    def __init__(self, json_mode: bool = False) -> None:
        super().__init__()
        self.json_mode = json_mode

    def format(self, record: logging.LogRecord) -> str:
        timestamp = datetime.now(timezone.utc).isoformat(timespec="milliseconds")
        extra_fields: dict[str, Any] = {}
        for key in ("event_id", "stage", "provider", "attempt", "idempotency_key", "channel"):
            value = getattr(record, key, None)
            if value is not None:
                extra_fields[key] = value

        if self.json_mode:
            payload: dict[str, Any] = {
                "ts": timestamp,
                "level": record.levelname,
                "logger": record.name,
                "message": record.getMessage(),
                **extra_fields,
            }
            if record.exc_info:
                payload["exception"] = self.formatException(record.exc_info)
            return json.dumps(payload, default=str)

        context_str = " ".join(f"{k}={v}" for k, v in extra_fields.items())
        suffix = f" | {context_str}" if context_str else ""
        base = f"{timestamp} [{record.levelname:<7}] {record.name}: {record.getMessage()}{suffix}"
        if record.exc_info:
            base = f"{base}\n{self.formatException(record.exc_info)}"
        return base


def configure_logging(log_level: str = "INFO", json_mode: bool = False) -> None:
    """Configure root application logging once at startup."""
    root = logging.getLogger()
    root.setLevel(getattr(logging, log_level.upper(), logging.INFO))

    handler = logging.StreamHandler(sys.stdout)
    handler.setFormatter(StructuredFormatter(json_mode=json_mode))

    root.handlers.clear()
    root.addHandler(handler)

    # Keep noisy third-party loggers under control
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("httpcore").setLevel(logging.WARNING)
    logging.getLogger("uvicorn.access").setLevel(logging.INFO)
