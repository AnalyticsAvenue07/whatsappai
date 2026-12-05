"""
structured_logger.py — Production JSON Structured Logging

Every log event is a machine-parseable JSON object with:
  - ts          : ISO-8601 UTC timestamp
  - level       : DEBUG | INFO | WARNING | ERROR | CRITICAL
  - logger      : module name
  - event       : structured event name (e.g. PLANNER_DECISION)
  - request_id  : E2E trace ID (when available)
  - + any extra fields passed as kwargs

Usage:
    from app.utils.structured_logger import get_logger
    log = get_logger(__name__)
    log.info("PLANNER_DECISION", request_id="abc", route="ROUTE_RAG_LLM", rag_score=0.87)
"""

from __future__ import annotations

import json
import logging
import os
import sys
import time
from datetime import datetime, timezone
from typing import Any, Dict

# Whether to emit JSON or human-readable logs
_LOG_FORMAT = os.getenv("LOG_FORMAT", "json").lower()


class _JsonFormatter(logging.Formatter):
    """Formats log records as single-line JSON objects."""

    def format(self, record: logging.LogRecord) -> str:  # noqa: D102
        ts = datetime.fromtimestamp(record.created, tz=timezone.utc).isoformat()

        base: Dict[str, Any] = {
            "ts": ts,
            "level": record.levelname,
            "logger": record.name,
        }

        # The first word of the message is treated as the event name
        msg = record.getMessage()
        parts = msg.split(" | ", 1)
        base["event"] = parts[0].strip()
        if len(parts) > 1:
            # Parse structured fields from " | key=value | key=value" format
            for kv in parts[1].split(" | "):
                if "=" in kv:
                    k, _, v = kv.partition("=")
                    base[k.strip()] = _coerce(v.strip())

        # Attach any extra kwargs stored on the record
        if hasattr(record, "_extra"):
            base.update(record._extra)

        if record.exc_info:
            base["exc_info"] = self.formatException(record.exc_info)

        return json.dumps(base, ensure_ascii=False, default=str)


def _coerce(v: str) -> Any:
    """Try to parse numeric/bool values from log string fragments."""
    if v.lower() in ("true", "false"):
        return v.lower() == "true"
    try:
        return int(v)
    except ValueError:
        pass
    try:
        return float(v)
    except ValueError:
        pass
    # Strip surrounding quotes
    if v.startswith(("'", '"')) and v.endswith(("'", '"')):
        return v[1:-1]
    return v


class _StructuredLogger:
    """
    Thin wrapper around stdlib Logger that emits structured JSON fields.

    Usage:
        log = get_logger(__name__)
        log.info("EVENT_NAME", request_id="abc", score=0.87, latency_ms=42)
    """

    def __init__(self, name: str) -> None:
        self._logger = logging.getLogger(name)

    def _emit(self, level: int, event: str, **fields: Any) -> None:
        if not self._logger.isEnabledFor(level):
            return

        if _LOG_FORMAT == "json":
            # Encode extra fields into message using pipe-separated key=value
            extra_str = " | ".join(f"{k}={v}" for k, v in fields.items())
            msg = f"{event} | {extra_str}" if extra_str else event
            record = self._logger.makeRecord(
                self._logger.name, level, "(unknown)", 0, msg, (), None
            )
            self._logger.handle(record)
        else:
            # Human-readable fallback
            parts = [event] + [f"{k}={v}" for k, v in fields.items()]
            self._logger.log(level, " | ".join(parts))

    def debug(self, event: str, **fields: Any) -> None:
        self._emit(logging.DEBUG, event, **fields)

    def info(self, event: str, **fields: Any) -> None:
        self._emit(logging.INFO, event, **fields)

    def warning(self, event: str, **fields: Any) -> None:
        self._emit(logging.WARNING, event, **fields)

    def error(self, event: str, **fields: Any) -> None:
        self._emit(logging.ERROR, event, **fields)

    def critical(self, event: str, **fields: Any) -> None:
        self._emit(logging.CRITICAL, event, **fields)

    # Pass-through so existing logger.info("plain message") still works
    def __getattr__(self, name: str):
        return getattr(self._logger, name)


def configure_logging(level: str = "INFO") -> None:
    """
    Configure root logging to emit JSON or human-readable format.
    Call once at application startup.
    """
    root = logging.getLogger()
    if root.handlers:
        # Already configured — update level only
        root.setLevel(getattr(logging, level.upper(), logging.INFO))
        return

    handler = logging.StreamHandler(sys.stdout)
    if _LOG_FORMAT == "json":
        handler.setFormatter(_JsonFormatter())
    else:
        handler.setFormatter(logging.Formatter(
            "%(asctime)s [%(levelname)s] %(name)s — %(message)s"
        ))

    root.addHandler(handler)
    root.setLevel(getattr(logging, level.upper(), logging.INFO))

    # Suppress noisy third-party loggers
    for noisy in ("httpx", "httpcore", "faiss", "sentence_transformers",
                  "transformers", "huggingface_hub", "PIL", "urllib3"):
        logging.getLogger(noisy).setLevel(logging.WARNING)


def get_logger(name: str) -> _StructuredLogger:
    """Return a structured logger for the given module name."""
    return _StructuredLogger(name)
