"""
STRUCTURED LOGGING

Every process (API, workers) logs one JSON object per line, so logs from
many processes can be shipped to one place and searched by field
("all lines for job X", "every retry against switch-3") instead of
grepped as free text.

Usage:
    log = logging.getLogger(__name__)
    log.info("job attempt started", extra={"job_id": job_id, "attempt": 2})

Produces:
    {"ts": "...", "level": "INFO", "service": "worker", "logger": "tasks",
     "msg": "job attempt started", "job_id": "...", "attempt": 2}

Inside an API request, lines also carry that request's request_id, which
is returned to the client in the X-Request-ID header, so a user-reported
problem can be traced to the exact log lines.

LOG_FORMAT=text switches to a readable one-line format for local work;
LOG_LEVEL sets the level (default INFO).
"""

import json
import logging
import os
from datetime import datetime, timezone

# Attributes every LogRecord has. Anything else on a record came from
# `extra=` and is emitted as its own JSON field.
_STANDARD_ATTRS = set(vars(logging.makeLogRecord({}))) | {"message", "asctime", "taskName"}


def _request_id():
    try:
        from flask import g, has_request_context
    except ImportError:
        return None
    if has_request_context():
        return getattr(g, "request_id", None)
    return None


class JsonFormatter(logging.Formatter):
    def __init__(self, service):
        super().__init__()
        self.service = service

    def format(self, record):
        entry = {
            "ts": datetime.fromtimestamp(record.created, timezone.utc).isoformat(timespec="milliseconds"),
            "level": record.levelname,
            "service": self.service,
            "logger": record.name,
            "msg": record.getMessage(),
        }
        request_id = _request_id()
        if request_id:
            entry["request_id"] = request_id
        for key, value in vars(record).items():
            if key not in _STANDARD_ATTRS and not key.startswith("_"):
                entry[key] = value
        if record.exc_info:
            entry["exc"] = self.formatException(record.exc_info)
        return json.dumps(entry, default=str)


class TextFormatter(logging.Formatter):
    def __init__(self, service):
        super().__init__()
        self.service = service

    def format(self, record):
        fields = " ".join(
            f"{k}={v}" for k, v in vars(record).items()
            if k not in _STANDARD_ATTRS and not k.startswith("_")
        )
        line = f"{datetime.now().strftime('%H:%M:%S')} {record.levelname:<7} [{self.service}] {record.getMessage()}"
        if fields:
            line += f"  {fields}"
        if record.exc_info:
            line += "\n" + self.formatException(record.exc_info)
        return line


_HANDLER_NAME = "infra-structured"


def configure_logging(service):
    """Send all logging to stdout in the configured format. Safe to call
    more than once; leaves other handlers (e.g. a test runner's) alone."""
    root = logging.getLogger()
    root.setLevel(os.environ.get("LOG_LEVEL", "INFO").upper())
    if any(h.get_name() == _HANDLER_NAME for h in root.handlers):
        return

    handler = logging.StreamHandler()
    handler.set_name(_HANDLER_NAME)
    if os.environ.get("LOG_FORMAT", "json").lower() == "text":
        handler.setFormatter(TextFormatter(service))
    else:
        handler.setFormatter(JsonFormatter(service))
    root.addHandler(handler)

    # Flask's dev server logs every request in its own format; we log
    # requests ourselves (with timing and request id), so quiet it.
    logging.getLogger("werkzeug").setLevel(logging.WARNING)
