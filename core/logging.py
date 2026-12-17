from __future__ import annotations

import json
import logging
import re
import sys
from datetime import datetime, timezone

from core.config import JETSTREAM_ROLES
from core.failure_reason import FAILURE_REASONS


class JSONFormatter(logging.Formatter):
    """JSON log formatter with structured fields."""

    def format(self, record: logging.LogRecord) -> str:
        log_entry: dict[str, object] = {
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "level": record.levelname,
            "message": record.getMessage(),
            "logger": record.name,
        }
        # Add extra fields if present
        for key in ("plugin_type", "correlation_id"):
            value = getattr(record, key, None)
            if value is not None:
                log_entry[key] = value
        if record.exc_info and record.exc_info[0]:
            log_entry["exception"] = self.formatException(record.exc_info)
        return json.dumps(log_entry)


# Match unformatted templates only; arguments and exception objects are never read.
_JETSTREAM_EVENTS = {
    "Starting virtual-contributor engine with plugin: %s": "worker_starting",
    "Engine ready — consuming": "worker_ready",
    "Shutdown signal received": "shutdown_requested",
    "Shutting down...": "worker_stopping",
    "Shutdown complete": "worker_stopped",
    "Worker configuration failed": "configuration_failed",
    "Worker failed": "worker_failed",
    "Crash-path tracing flush failed": "shutdown_failed",
    "Tracing shutdown exceeded 5s; closing transport anyway": "shutdown_timeout",
    "VC JetStream delivery interrupted": "delivery_interrupted",
    "VC delivery renewal unconfirmed: %s": "delivery_renewal_failed",
    "Invalid VC invocation envelope": "invalid_command",
    "VC worker input unavailable": "input_retry",
    "VC worker input retries exhausted": "input_retries_exhausted",
    "Invalid VC worker input": "invalid_input",
    "VC index delivery superseded": "delivery_superseded",
    "VC index ownership unavailable": "index_retry",
    "VC engine invocation failed: %s": "invocation_failed",
    "VC engine result failed": "invocation_failed",
    "VC completion could not be confirmed by JetStream": "completion_retry",
    "Step '%s' exceeded its storage deadline": "pipeline_storage_timeout",
    "Step '%s' failed": "pipeline_step_failed",
    "Skipping destructive step '%s' due to %d prior error(s)": "pipeline_step_skipped",
    "Index reader release failed: %s": "index_reader_release_failed",
    "Index cleanup deferred: %s": "index_cleanup_retry",
}


class JetStreamFormatter(logging.Formatter):
    """Closed operational schema, shared by every process logging sink."""

    def __init__(self, plugin_type: str) -> None:
        super().__init__()
        role = plugin_type.lower()
        self.role = role if role in JETSTREAM_ROLES else None

    def format(self, record: logging.LogRecord) -> str:
        level = next(name for threshold, name in (
            (logging.CRITICAL, "CRITICAL"), (logging.ERROR, "ERROR"),
            (logging.WARNING, "WARNING"), (logging.INFO, "INFO"),
            (0, "DEBUG"),
        ) if record.levelno >= threshold)
        event = _JETSTREAM_EVENTS.get(record.msg) if type(record.msg) is str else None
        entry = {
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "level": level,
            "event": event or (
                "diagnostic_failure" if record.levelno >= logging.ERROR else "diagnostic_warning"
            ),
        }
        if self.role is not None:
            entry["plugin_type"] = self.role
        correlation = getattr(record, "correlation_id", None)
        if type(correlation) is str and re.fullmatch(
            r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}", correlation,
        ):
            entry["correlation_id"] = correlation
        reason = getattr(record, "reason", None)
        if type(reason) is str and reason in FAILURE_REASONS:
            entry["reason"] = reason
        return json.dumps(entry)


class _JetStreamHandler(logging.StreamHandler):
    def handleError(self, record: logging.LogRecord) -> None:
        # The default reports a failed write by printing the unformatted
        # message and its arguments to stderr, around the formatter.
        pass


def setup_logging(
    level: str = "INFO", plugin_type: str = "", *, messaging_transport: str = "jetstream",
) -> None:
    """Configure stdout JSON; JetStream admits only safe operational fields."""
    root = logging.getLogger()
    root.setLevel(getattr(logging, level.upper(), logging.INFO))
    root.handlers.clear()

    jetstream = messaging_transport == "jetstream"
    handler = (_JetStreamHandler if jetstream else logging.StreamHandler)(sys.stdout)
    if jetstream:
        # Libraries may install their own stderr handlers or stop propagation.
        # Bring existing loggers through the same output boundary at bootstrap.
        for value in list(logging.Logger.manager.loggerDict.values()):
            if isinstance(value, logging.Logger):
                value.handlers.clear()
                value.propagate = True
        handler.setFormatter(JetStreamFormatter(plugin_type))
        handler.addFilter(lambda record: record.levelno >= logging.WARNING or (
            type(record.msg) is str and record.msg in _JETSTREAM_EVENTS
        ))
    else:
        handler.setFormatter(JSONFormatter())
    root.addHandler(handler)

    if plugin_type and messaging_transport != "jetstream":

        class PluginTypeFilter(logging.Filter):
            def filter(self, record: logging.LogRecord) -> bool:
                record.plugin_type = plugin_type  # type: ignore[attr-defined]
                return True

        root.addFilter(PluginTypeFilter())
