"""Structured logging. Never log seeds or private keys."""

from __future__ import annotations

import logging
import re
from typing import Any

import structlog

_SENSITIVE = re.compile(
    r"(?i)(private[_ ]?key|seed|mnemonic|secret|encryption_key|pin|password|"
    r"authorization|init[_-]?data|api[_-]?token|bot[_-]?token)\s*[:=]\s*\S+"
)
_SENSITIVE_KEYS = {
    "private_key",
    "seed",
    "mnemonic",
    "encryption_key",
    "secret",
    "pin",
    "password",
    "authorization",
    "init_data",
    "initdata",
    "api_token",
    "bot_token",
    "token",
}


def _scrub(logger: Any, method_name: str, event_dict: dict[str, Any]) -> dict[str, Any]:
    del logger, method_name
    for key, value in list(event_dict.items()):
        if key.lower() in _SENSITIVE_KEYS:
            event_dict[key] = "***REDACTED***"
        elif isinstance(value, str):
            event_dict[key] = _SENSITIVE.sub(r"\1=***REDACTED***", value)
    return event_dict


def setup_logging(level: str = "INFO") -> None:
    logging.basicConfig(format="%(message)s", level=getattr(logging, level.upper(), logging.INFO))
    structlog.configure(
        processors=[
            structlog.contextvars.merge_contextvars,
            structlog.processors.add_log_level,
            structlog.processors.TimeStamper(fmt="iso"),
            _scrub,
            structlog.processors.StackInfoRenderer(),
            structlog.dev.ConsoleRenderer(),
        ],
        wrapper_class=structlog.make_filtering_bound_logger(
            getattr(logging, level.upper(), logging.INFO)
        ),
        cache_logger_on_first_use=True,
    )


def get_logger(name: str | None = None) -> structlog.stdlib.BoundLogger:
    return structlog.get_logger(name)
