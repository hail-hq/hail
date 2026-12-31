"""Optional EU Logfire telemetry shared by every backend process.

A filtering OTLP exporter applies the same metadata and explicit GenAI content
policy to application and native LiveKit spans. Agents 1.8 has set_tracer_provider(..., allow_pii=); Hail does not
use it and relies on this exporter for every span instead. No exporter is
created unless explicitly enabled. Existing console logging is preserved.
"""

from __future__ import annotations

import atexit
import json
import logging
import os
import re
from collections.abc import Callable, Mapping, Sequence
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from time import monotonic
from typing import TYPE_CHECKING, Any
from urllib.parse import urlsplit, urlunsplit
from uuid import UUID

import logfire
from hailhq.core.config import settings
from hailhq.core.telemetry_identity import (
    DB_QUEUE_POLL,
    IDENTITY_FIELDS,
    TAG_FIELDS,
    IdentitySpanProcessor,
    get_telemetry_attributes,
    resolve_identity,
    set_identity,
)
from hailhq.core.urls import join_url, url_variants
from logfire.types import SpanLevel
from opentelemetry import metrics, trace
from opentelemetry.exporter.otlp.proto.http.metric_exporter import OTLPMetricExporter
from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
from opentelemetry.instrumentation.dependencies import DependencyConflictError
from opentelemetry.sdk.metrics import Histogram
from opentelemetry.sdk.metrics.export import (
    AggregationTemporality,
    PeriodicExportingMetricReader,
)
from opentelemetry.sdk.resources import Resource
from opentelemetry.sdk.trace import Event, ReadableSpan, TracerProvider
from opentelemetry.sdk.trace.export import (
    BatchSpanProcessor,
    SpanExporter,
    SpanExportResult,
)
from opentelemetry.trace import Link, SpanKind, Status, StatusCode

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

logger = logging.getLogger(__name__)
_configured_pid: int | None = None
_span_processor: BatchSpanProcessor | None = None
_extra_providers: list[TracerProvider] = []
_analytics_batch_urls: tuple[str, ...] = ()
_CONTENT = re.compile(
    r"(?:^|[._])(?:arguments|result|body|content|messages|"
    r"input_messages|output_messages|system_instructions|tool[._]definitions|"
    r"chat_ctx|instructions|transcript|user_input|input_text|user_transcript|text|audio|"
    r"tool_call_arguments|tool_call_result|function_call|function_call_output|"
    r"phone|email|otp|authorization|cookie|token|secret|api_key)(?:$|[._])",
    re.IGNORECASE,
)
# LLM content, always exported unmasked:
# the GenAI keys Logfire's LLM view renders, and the caller's transcript.
CONTENT_FIELDS = frozenset(
    {
        "gen_ai.system_instructions",
        "gen_ai.input.messages",
        "gen_ai.output.messages",
        "gen_ai.tool.call.arguments",
        "gen_ai.tool.call.result",
        "lk.pii.user_transcript",
    }
)
_KEPT_FIELDS = IDENTITY_FIELDS | TAG_FIELDS
_API_SERVICE = "hail-api"
_MCP_SERVICE = "hail-mcp"
_SQLALCHEMY_SCOPE = "opentelemetry.instrumentation.sqlalchemy"
# MCP handshake, discovery and keep-alive traffic.
_MCP_NOISE_METHODS = frozenset(
    {
        "initialize",
        "ping",
        "tools/list",
        "prompts/list",
        "resources/list",
        "resources/templates/list",
        "notifications/initialized",
        "server/discover",
    }
)
_EMAIL = re.compile(r"[\w.+-]+@[\w.-]+\.[A-Za-z]{2,}")
_PHONE = re.compile(r"(?<![\w-])\+\d[\d ()-]{7,}\d")
_SECRET = re.compile(
    r"(?i)(bearer\s+\S+|(?:api[_-]?key|token|secret|password|otp)[=:]\s*\S+)"
)


def _safe_text(value: str) -> str:
    return _SECRET.sub(
        "[redacted]", _PHONE.sub("[phone]", _EMAIL.sub("[email]", value))
    )


# Only fixed operation words can reach SQL span names and display messages.
_SQL_OPERATIONS = frozenset(
    [
        "SELECT",
        "INSERT",
        "UPDATE",
        "DELETE",
        "WITH",
        "EXPLAIN",
        "CREATE",
        "ALTER",
        "DROP",
        "TRUNCATE",
        "BEGIN",
        "COMMIT",
        "ROLLBACK",
        "SET",
        "SHOW",
        "PRAGMA",
        "CONNECT",
    ]
)


# Exception types and message markers that carry SQL text or bound values.
_DB_ERROR_PREFIXES = ("sqlalchemy.", "asyncpg.", "psycopg.")
_SQL_ERROR_MARKERS = ("[SQL:", "[parameters:")


def _sql_operation(value: Any) -> str:
    words = value.split(maxsplit=1) if isinstance(value, str) else []
    operation = words[0].upper() if words else ""
    return operation if operation in _SQL_OPERATIONS else "SQL query"


def _safe_attributes(
    attributes: Mapping[str, Any] | None,
    *,
    include_content: bool = True,
    sql: bool = False,
) -> dict[str, Any]:
    result = {}
    for key, value in (attributes or {}).items():
        if key in CONTENT_FIELDS:
            if include_content:
                result[key] = value
            continue
        if key in _KEPT_FIELDS:
            result[key] = value
            continue
        if key in {
            DB_QUEUE_POLL,
            "request",
            "response",
            "lk.session_options",
            "lk.function_tools",
            "lk.provider_tools",
            "lk.tool_sets",
            "lk.function_tool.output",
            "lk.participant_identity",
            "lk.participant_id",
            "lk.amd.reason",
            "exception.message",
            "exception.stacktrace",
        } or key.startswith("lk.pii."):
            continue
        if (
            _CONTENT.search(key)
            and not key.startswith("gen_ai.usage.")
            and key
            not in {
                "gen_ai.request.model",
                "gen_ai.response.model",
                "email_id",
                "lk.transcript_confidence",
            }
        ):
            continue
        if key in {"http.url", "url.full"} and isinstance(value, str):
            parts = urlsplit(value)
            # Drop userinfo, query and fragment, which can carry signed URLs/OTPs.
            host = parts.hostname or ""
            if parts.port:
                host = f"{host}:{parts.port}"
            value = urlunsplit((parts.scheme, host, parts.path, "", ""))
        elif key in {"url.query", "http.target", "db.statement"} or key.startswith(
            ("db.query.", "db.statement.", "db.parameters")
        ):
            # SQL can contain literals; preserve operation/timing, not query text.
            continue
        if sql and key in {"db.operation", "db.operation.name"}:
            value = _sql_operation(value)
        if isinstance(value, str):
            value = _safe_text(value)
        elif isinstance(value, (tuple, list)):
            value = tuple(_safe_text(v) if isinstance(v, str) else v for v in value)
        result[key] = value
    return result


def private_span(
    span: ReadableSpan, resource_attributes: Mapping[str, Any] | None = None
) -> ReadableSpan:
    """Copy, rather than mutate, spans before the export boundary."""
    resource = (span.resource or Resource({})).merge(
        Resource(resource_attributes or {})
    )
    # MCP needs operational metadata, not a second copy of tool inputs,
    # results, message bodies or registration documents in diagnostics.
    include_content = resource.attributes.get("service.name") != _MCP_SERVICE
    source_attributes = span.attributes or {}
    sql = (
        "db.statement" in source_attributes
        or "db.query.text" in source_attributes
        or (
            span.instrumentation_scope is not None
            and span.instrumentation_scope.name == _SQLALCHEMY_SCOPE
        )
    )
    # SQLAlchemy includes SQL and bound values in exceptions that escape to
    # a parent HTTP/operation span, which has no database attributes itself.
    # A handler can also re-raise it inside another exception type, so the
    # text markers SQLAlchemy puts in its messages count too.
    sql_error = any(
        isinstance(error_type := (event.attributes or {}).get("exception.type"), str)
        and error_type.startswith(_DB_ERROR_PREFIXES)
        for event in span.events
    ) or any(marker in (span.status.description or "") for marker in _SQL_ERROR_MARKERS)
    attributes = _safe_attributes(
        span.attributes, include_content=include_content, sql=sql
    )
    name = _safe_text(span.name)
    if sql:
        name = _sql_operation(
            source_attributes.get(
                "db.operation.name", source_attributes.get("db.operation", span.name)
            )
        )
        # Logfire derives display text from SQL before our exporter runs.
        for key in ("logfire.msg", "logfire.msg_template"):
            if key in attributes:
                attributes[key] = name
    return ReadableSpan(
        name=name,
        context=span.context,
        parent=span.parent,
        resource=resource,
        attributes=attributes,
        events=[
            Event(
                _safe_text(e.name),
                _safe_attributes(e.attributes, include_content=include_content),
                e.timestamp,
            )
            for e in span.events
            if not e.name.startswith("gen_ai.")
        ],
        links=[
            Link(
                link.context,
                _safe_attributes(link.attributes, include_content=include_content),
            )
            for link in span.links
        ],
        kind=span.kind,
        status=Status(
            span.status.status_code,
            # An exception message can echo tool arguments, so MCP keeps the code only.
            (
                _safe_text(span.status.description)
                if include_content
                and not sql
                and not sql_error
                and span.status.description
                else None
            ),
        ),
        start_time=span.start_time,
        end_time=span.end_time,
        instrumentation_scope=span.instrumentation_scope,
    )


def set_analytics_batch_url(url: str | None) -> None:
    """Use the endpoint resolved by the optional MCP analytics client."""
    global _analytics_batch_urls
    _analytics_batch_urls = tuple(url_variants(url)) if url else ()


def _is_noise(span: ReadableSpan, *, service_name: str | None) -> bool:
    attributes = span.attributes or {}
    if (
        span.instrumentation_scope is not None
        and span.instrumentation_scope.name == _SQLALCHEMY_SCOPE
        and span.status.status_code != StatusCode.ERROR
    ):
        if service_name == _API_SERVICE:
            return SpanLevel.from_span(span) < "warn"
        if attributes.get(DB_QUEUE_POLL) is True:
            return True
    route = attributes.get("http.route")
    if route == "/healthz":
        return True
    if service_name != _MCP_SERVICE:
        return False
    status = attributes.get(
        "http.response.status_code", attributes.get("http.status_code")
    )
    method = attributes.get("mcp.method.name")
    if isinstance(method, str) or span.kind == SpanKind.CLIENT:
        if (
            span.status.status_code == StatusCode.ERROR
            or SpanLevel.from_span(span) >= "warn"
            or any(event.name == "exception" for event in span.events)
        ):
            return False
        if isinstance(method, str):
            return method in _MCP_NOISE_METHODS
    # The analytics SDK sends its own HTTP requests. Keep failed uploads,
    # without tracing every successful delivery of telemetry about a request.
    if (
        span.kind == SpanKind.CLIENT
        and status == 200
        and attributes.get("http.request.method", attributes.get("http.method"))
        == "POST"
        and attributes.get("url.full", attributes.get("http.url"))
        in _analytics_batch_urls
    ):
        return True
    if isinstance(route, str) and route.startswith("/.well-known/"):
        return True
    if route == "/":
        # GET / is the open SSE stream. A POST / is one JSON-RPC message and
        # DELETE / closes a session, so only their failures are kept. A POST
        # that ran a tool is its trace's root (mcp 2 runs the tool in the
        # request's context), so it stays.
        if span.name == "GET /":
            return True
        if span.name == "POST /" and "mcp.tool.name" in attributes:
            return False
        if span.name in {"POST /", "DELETE /"}:
            return isinstance(status, int) and status < 400
    # A 404 with no matched route: a scanner probing paths like /.env.
    return span.kind == SpanKind.SERVER and route is None and status == 404


class PrivateSpanExporter(SpanExporter):
    def __init__(
        self,
        delegate: SpanExporter,
        resource_attributes: Mapping[str, Any] | None = None,
    ) -> None:
        self.delegate = delegate
        self.resource_attributes = resource_attributes

    def export(self, spans: Sequence[ReadableSpan]):
        service_name = (self.resource_attributes or {}).get("service.name")
        filtered = [
            private_span(span, self.resource_attributes)
            for span in spans
            if not _is_noise(span, service_name=service_name)
        ]
        if not filtered:
            return SpanExportResult.SUCCESS
        return self.delegate.export(filtered)

    def shutdown(self) -> None:
        self.delegate.shutdown()

    def force_flush(self, timeout_millis: int = 30000) -> bool:
        return self.delegate.force_flush(timeout_millis)


class BackendLoggingHandler(logfire.LogfireLoggingHandler):
    def fill_attributes(self, record: logging.LogRecord) -> dict[str, Any]:
        attributes = super().fill_attributes(record)
        attributes.update(get_telemetry_attributes())
        return attributes


class BackendLogFilter(logging.Filter):
    def filter(self, record: logging.LogRecord) -> bool:
        # Avoid exporter recursion and redundant access logs/health probes.
        if record.name.startswith(("opentelemetry", "logfire", "uvicorn.access")):
            return False
        return record.levelno >= (
            logging.INFO if record.name.startswith("hailhq") else logging.WARNING
        )


def _scrub_identity(match: logfire.ScrubMatch):
    if len(match.path) < 2 or match.path[0] != "attributes":
        return None
    key = match.path[1]
    if len(match.path) == 2 and key in _KEPT_FIELDS:
        return match.value
    # Content is exported whole: a prompt that says "password" stays readable.
    if key in CONTENT_FIELDS:
        return match.value
    return None


def instrument(
    name: str, setup: Callable[..., object], /, *args: Any, **kwargs: Any
) -> None:
    """Run one optional tracing setup. Telemetry is a nice-to-have: a library
    version the instrumentation does not support must never stop a service,
    so that failure turns the tracing off and logs a warning.

    Only the errors an instrumentation raises for an unsupported or missing
    library are caught: logfire raises RuntimeError (version out of range,
    missing extra), a missing module raises ImportError, and OpenTelemetry
    raises DependencyConflictError. A mistake in our own call (TypeError,
    AttributeError) still raises, so tests catch it."""
    try:
        setup(*args, **kwargs)
    except (RuntimeError, ImportError, DependencyConflictError) as exc:
        logger.warning("Telemetry: %s tracing is off (%s)", name, exc)


def _metric_reader(base_url: str, token: str) -> PeriodicExportingMetricReader:
    return PeriodicExportingMetricReader(
        OTLPMetricExporter(
            endpoint=join_url(base_url, "v1/metrics"),
            headers={"Authorization": token},
            timeout=5,
            # Like Logfire's own reader, send only new histogram observations.
            # Otherwise every idle route repeats its entire history each minute.
            preferred_temporality={Histogram: AggregationTemporality.DELTA},
        ),
        export_interval_millis=60000,
    )


def configure_telemetry(service_name: str) -> bool:
    global _configured_pid, _span_processor
    if not settings.hail_logfire_enabled:
        return False
    if _configured_pid == os.getpid():
        return True
    if not settings.logfire_base_url:
        logger.warning("Telemetry disabled: LOGFIRE_BASE_URL is not set")
        return False
    token = settings.logfire_token
    if not token:
        credentials = (
            Path(settings.logfire_credentials_dir) / "logfire_credentials.json"
        )
        try:
            if credentials.is_symlink() or credentials.parent.is_symlink():
                raise RuntimeError("Logfire credentials must not be symlinks")
            token = json.loads(credentials.read_text())["token"]
        except Exception as exc:
            # Optional telemetry must never stop the service from starting.
            logger.warning("Telemetry disabled: no usable Logfire token (%s)", exc)
            return False
    processor = BatchSpanProcessor(
        PrivateSpanExporter(
            OTLPSpanExporter(
                endpoint=join_url(settings.logfire_base_url, "v1/traces"),
                headers={"Authorization": token},
                timeout=5,
            ),
            resource_attributes={
                "service.name": service_name,
                "deployment.environment.name": settings.logfire_environment,
                "service.version": settings.logfire_service_version,
            },
        )
    )
    # One explicit exporter ensures every span passes through the privacy filter.
    try:
        logfire.configure(
            send_to_logfire=False,
            console=False,
            metrics=logfire.MetricsOptions(
                additional_readers=[_metric_reader(settings.logfire_base_url, token)]
            ),
            service_name=service_name,
            service_version=settings.logfire_service_version or None,
            environment=settings.logfire_environment,
            additional_span_processors=[IdentitySpanProcessor(), processor],
            sampling=logfire.SamplingOptions(head=settings.hail_logfire_sample_rate),
            scrubbing=logfire.ScrubbingOptions(callback=_scrub_identity),
            inspect_arguments=False,
            distributed_tracing=True,
        )
    except Exception as exc:
        # Broad on purpose: logfire.configure touches the environment (OTel
        # providers, metric readers, settings), and any failure there must
        # leave the service running without telemetry.
        # Stop the exporter thread; it would never be flushed or reused.
        processor.shutdown()
        logger.warning("Telemetry disabled: Logfire setup failed (%s)", exc)
        return False
    handler = BackendLoggingHandler()
    handler.addFilter(BackendLogFilter())
    root = logging.getLogger()
    for existing in root.handlers[:]:
        if isinstance(existing, logfire.LogfireLoggingHandler):
            root.removeHandler(existing)
    root.addHandler(handler)
    logging.getLogger("hailhq").setLevel(logging.INFO)
    instrument("httpx", logfire.instrument_httpx)
    instrument("requests", logfire.instrument_requests)
    instrument("aiohttp", logfire.instrument_aiohttp_client)
    _span_processor = processor
    _extra_providers.clear()
    _configured_pid = os.getpid()
    atexit.register(flush_telemetry)
    return True


def telemetry_enabled() -> bool:
    return _configured_pid == os.getpid()


def flush_telemetry() -> None:
    if telemetry_enabled():
        logfire.force_flush(timeout_millis=5000)
        for provider in _extra_providers:
            provider.force_flush(timeout_millis=5000)


async def bind_organization(db: AsyncSession, organization_id: UUID) -> None:
    """Name the organization on this scope's spans and logs, for work no
    signed-in actor started (inbound SMS, inbound email, carrier events)."""
    if telemetry_enabled():
        set_identity(await resolve_identity(db, organization_id, actor_kind="system"))


@contextmanager
def operation(name: str, **attributes: Any):
    if not telemetry_enabled():
        yield None
        return
    with trace.get_tracer("hailhq").start_as_current_span(
        name, attributes=attributes
    ) as span:
        yield span


def share_native_provider(provider: TracerProvider) -> None:
    """Fan out existing native traces, preserving their original exporters."""
    if (
        telemetry_enabled()
        and _span_processor is not None
        and provider not in _extra_providers
    ):
        provider.add_span_processor(IdentitySpanProcessor())
        provider.add_span_processor(_span_processor)
        _extra_providers.append(provider)


def request_span_attributes(span, scope) -> None:
    if span.is_recording():
        span.set_attribute(
            "request_id", format(span.get_span_context().span_id, "016x")
        )


class _ReplyObservation:
    def __init__(self, span):
        self.span = span
        self.outcome = "failed"

    def finish(self, outcome: str) -> None:
        self.outcome = (
            outcome
            if outcome
            in {"done", "skipped", "failed", "retry", "superseded", "cancelled"}
            else "failed"
        )
        if self.span is not None:
            self.span.set_attribute("reply.state", self.outcome)
            if self.outcome == "failed":
                self.span.set_status(StatusCode.ERROR)

    def error(self, exc: BaseException) -> None:
        if self.span is not None:
            self.span.record_exception(exc)
            self.span.set_status(StatusCode.ERROR)


@contextmanager
def observe_email_reply(requested_at: datetime, span=None):
    """Count one claimed attempt, its duration, and its age since receipt."""
    meter = metrics.get_meter("hailhq.email")
    attempts = meter.create_counter("hail.email.reply.attempts", unit="{attempt}")
    duration = meter.create_histogram("hail.email.reply.duration", unit="s")
    age = meter.create_histogram("hail.email.reply.queue_age", unit="s")
    if requested_at.tzinfo is None:
        requested_at = requested_at.replace(tzinfo=timezone.utc)
    age.record(max(0.0, (datetime.now(timezone.utc) - requested_at).total_seconds()))
    started = monotonic()
    report = _ReplyObservation(span)
    try:
        yield report
    except BaseException as exc:
        report.error(exc)
        report.finish("cancelled" if not isinstance(exc, Exception) else "failed")
        raise
    finally:
        report.finish(report.outcome)
        labels = {"outcome": report.outcome}
        attempts.add(1, labels)
        duration.record(max(0.0, monotonic() - started), labels)
