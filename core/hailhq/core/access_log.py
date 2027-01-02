"""Skip routine health checks and redact tokens in Uvicorn access logs.

An upload link (``PUT /v1/uploads/{id}?token=...``) and an unsubscribe link
(``/unsubscribe?token=...``) carry their only credential in the query. The
access log line prints the request path with its query, so the ``token``
value is replaced before the line is written. Telemetry drops queries on
its own (``hailhq.core.telemetry``).
"""

from __future__ import annotations

import logging
import re

_TOKEN = re.compile(r"([?&])token=[^&\s]*")


class AccessLogFilter(logging.Filter):
    """Keep failed probes and redact credentials on every retained path."""

    def filter(self, record: logging.LogRecord) -> bool:
        args = record.args
        # uvicorn: (client_addr, method, full_path, http_version, status_code)
        if isinstance(args, tuple) and len(args) >= 3 and isinstance(args[2], str):
            # Compose and Caddy both probe the API and MCP. Keep failures.
            if (
                record.levelno == logging.INFO
                and len(args) == 5
                and args[1] == "GET"
                and args[2] == "/healthz"
                and args[4] == 200
            ):
                return False
            record.args = (
                *args[:2],
                _TOKEN.sub(r"\1token=[redacted]", args[2]),
                *args[3:],
            )
        return True


def install() -> None:
    """Add the filter to uvicorn's access logger once."""
    access = logging.getLogger("uvicorn.access")
    if not any(isinstance(f, AccessLogFilter) for f in access.filters):
        access.addFilter(AccessLogFilter())


__all__ = ["AccessLogFilter", "install"]
