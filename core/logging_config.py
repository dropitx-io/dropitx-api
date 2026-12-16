"""Structured JSON logging for production observability."""

import json
import logging
import sys
from datetime import datetime, timezone
from contextvars import ContextVar

# Request ID context variable — set per-request by middleware
request_id_var: ContextVar[str] = ContextVar("request_id", default="")


def _database_error_line(exc: BaseException) -> str | None:
    """A one-line summary for an exception that carries a `sqlstate` (asyncpg's
    errors): its class name, its SQLSTATE and its constraint name when it has
    one (`constraint_name`, the attribute asyncpg sets) — never its message or
    detail, which for a failed row write contains the whole failing row
    (delete token, wrapped keys, password hash). Any other exception answers
    None and is formatted as today."""
    sqlstate = getattr(exc, "sqlstate", None)
    if not sqlstate:
        return None
    parts = [f"{type(exc).__name__} (SQLSTATE {sqlstate})"]
    constraint = getattr(exc, "constraint_name", None)
    if constraint:
        parts.append(f"constraint {constraint}")
    return " ".join(parts)


def _database_errors_in_chain(exc: BaseException) -> list[BaseException]:
    """Every exception in `exc`'s chain that carries a `sqlstate`.

    The chain is walked `__cause__` first, then `__context__`, each exception
    once: a failed row write that a handler re-raises (or that was raised
    inside another `except`) is the *cause* or *context* of the exception a
    logger sees, and its message carries the row."""
    found: list[BaseException] = []
    seen: set[int] = set()

    def walk(current: BaseException | None) -> None:
        while current is not None and id(current) not in seen:
            seen.add(id(current))
            if getattr(current, "sqlstate", None):
                found.append(current)
            cause = current.__cause__
            if cause is not None:
                walk(cause)
            current = current.__context__

    walk(exc)
    return found


class JSONFormatter(logging.Formatter):
    """Emit log records as one JSON line per entry."""

    def formatException(self, ei) -> str:
        errors = _database_errors_in_chain(ei[1])
        if errors:
            # Every database error in the chain, as its one safe line — never
            # a traceback, whose messages carry the failing rows.
            return "\n".join(_database_error_line(e) for e in errors) + "\n"
        return super().formatException(ei)

    def format(self, record: logging.LogRecord) -> str:
        log_entry: dict = {
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "level": record.levelname,
            "logger": record.name,
            "message": record.getMessage(),
            "module": record.module,
            "function": record.funcName,
            "line": record.lineno,
        }

        req_id = request_id_var.get("")
        if req_id:
            log_entry["request_id"] = req_id

        if record.exc_info and record.exc_info[1]:
            log_entry["exception"] = self.formatException(record.exc_info)

        # Carry structured extras from middleware / route handlers
        for key in ("status_code", "method", "path", "duration_ms", "client_ip"):
            val = getattr(record, key, None)
            if val is not None:
                log_entry[key] = val

        return json.dumps(log_entry, ensure_ascii=False)


class ReadableFormatter(logging.Formatter):
    """Human-friendly formatter for local development."""

    def formatException(self, ei) -> str:
        line = _database_error_line(ei[1])
        if line is not None:
            return line + "\n"
        return super().formatException(ei)

    def format(self, record: logging.LogRecord) -> str:
        req_id = request_id_var.get("")
        rid = f" [{req_id}]" if req_id else ""
        return (
            f"{datetime.now().strftime('%H:%M:%S')} "
            f"{record.levelname:<8}{rid} "
            f"{record.name} — {record.getMessage()}"
        )


def sanitize_uvicorn_error_handler() -> None:
    """Put the app's sanitizing formatter on the `uvicorn` logger's handlers.

    The "Exception in ASGI application" traceback is logged on the `uvicorn`
    logger, whose own StreamHandler (stderr, from uvicorn's LOGGING_CONFIG)
    prints it with the stock formatter — a failed row write that no handler
    catches prints its whole failing row there. The handlers stay where
    uvicorn put them; only the formatter changes. The access logger keeps its
    own handler and its own line."""
    for handler in logging.getLogger("uvicorn").handlers:
        handler.setFormatter(JSONFormatter())


def setup_logging(*, level: str = "INFO", json_format: bool = True) -> None:
    """Configure application logging.

    Args:
        level:      Log level name (DEBUG, INFO, WARNING, ERROR).
        json_format: True → JSON lines (production); False → readable (dev).
    """
    root = logging.getLogger()
    root.setLevel(getattr(logging, level.upper(), logging.INFO))

    # Clear existing handlers to avoid duplicate output on reload
    root.handlers.clear()

    handler = logging.StreamHandler(sys.stdout)
    handler.setFormatter(JSONFormatter() if json_format else ReadableFormatter())
    root.addHandler(handler)

    # Suppress noisy third-party loggers
    for noisy in ("httpx", "httpcore", "uvicorn.access", "uvicorn.error"):
        logging.getLogger(noisy).setLevel(logging.WARNING)
