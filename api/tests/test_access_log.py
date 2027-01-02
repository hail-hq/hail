"""Uvicorn skips successful health checks and redacts query tokens."""

from __future__ import annotations

import logging

import hailhq.api.main  # noqa: F401  (installs the filter)
import pytest
from hailhq.core.access_log import AccessLogFilter


def _record(path: str, method: str = "PUT", status: int = 200) -> logging.LogRecord:
    return logging.LogRecord(
        "uvicorn.access",
        logging.INFO,
        __file__,
        1,
        '%s - "%s %s HTTP/%s" %d',
        ("10.0.0.1:5000", method, path, "1.1", status),
        None,
    )


def test_token_query_value_is_redacted() -> None:
    record = _record("/v1/uploads/abc?token=SECRET-tok_en&x=1")
    assert AccessLogFilter().filter(record) is True
    message = record.getMessage()
    assert "SECRET" not in message
    assert "/v1/uploads/abc?token=[redacted]&x=1" in message


def test_other_queries_are_kept() -> None:
    record = _record("/v1/calls?cursor=abc&mytoken=1")
    AccessLogFilter().filter(record)
    assert "/v1/calls?cursor=abc&mytoken=1" in record.getMessage()


def test_the_filter_is_on_the_uvicorn_access_logger() -> None:
    filters = logging.getLogger("uvicorn.access").filters
    assert any(isinstance(f, AccessLogFilter) for f in filters)


@pytest.mark.parametrize(
    ("method", "path", "status", "keep"),
    [
        ("GET", "/healthz", 200, False),
        ("GET", "/healthz", 301, True),
        ("GET", "/healthz", 404, True),
        ("GET", "/healthz", 503, True),
        ("POST", "/healthz", 200, True),
        ("GET", "/healthz?extra=1", 200, True),
        ("GET", "/v1/calls", 200, True),
    ],
)
def test_only_successful_probes_are_quiet(method, path, status, keep) -> None:
    logger = logging.getLogger("uvicorn.access")
    assert bool(logger.filter(_record(path, method, status))) is keep


def test_probe_warnings_are_kept() -> None:
    record = _record("/healthz", "GET")
    record.levelno = logging.WARNING
    assert AccessLogFilter().filter(record)
