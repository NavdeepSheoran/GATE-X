"""Structured JSON logging with request ID correlation and secret redaction."""

import contextvars
import json
import logging
import sys
from datetime import datetime, timezone
from typing import Any

request_id_ctx: contextvars.ContextVar[str] = contextvars.ContextVar(
    "request_id", default="-"
)

SENSITIVE_KEYS = frozenset(
    {
        "authorization",
        "x-api-key",
        "x-admin-token",
        "cookie",
        "set-cookie",
        "api_key",
        "secret",
        "password",
        "token",
    }
)


def redact_dict(data: dict[str, Any]) -> dict[str, Any]:
    """Return a shallow copy of data with sensitive values replaced by [REDACTED]."""
    redacted: dict[str, Any] = {}
    for key, value in data.items():
        if key.lower() in SENSITIVE_KEYS:
            redacted[key] = "[REDACTED]"
        else:
            redacted[key] = value
    return redacted


class JsonFormatter(logging.Formatter):
    """Formats log records as single-line JSON with request_id and timestamp."""

    def format(self, record: logging.LogRecord) -> str:
        payload: dict[str, Any] = {
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "level": record.levelname,
            "logger": record.name,
            "request_id": request_id_ctx.get("-"),
            "message": record.getMessage(),
        }
        extra = getattr(record, "extra_fields", None)
        if isinstance(extra, dict):
            payload.update(redact_dict(extra))
        if record.exc_info:
            payload["exception"] = self.formatException(record.exc_info)
        return json.dumps(payload, default=str)


def configure_logging(level: str = "INFO") -> None:
    """Configure root logger for structured JSON output."""
    handler = logging.StreamHandler(sys.stdout)
    handler.setFormatter(JsonFormatter())
    root = logging.getLogger("gatex")
    root.handlers.clear()
    root.addHandler(handler)
    root.setLevel(getattr(logging, level.upper(), logging.INFO))
    root.propagate = False


def get_logger(name: str) -> logging.Logger:
    """Return a namespaced GateX logger."""
    return logging.getLogger(f"gatex.{name}")

