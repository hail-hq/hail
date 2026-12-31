"""Check the export boundary with the payload shapes emitted by LiveKit/MCP."""

import logging
from unittest.mock import AsyncMock, Mock

import pytest
from hailhq.core import telemetry
from hailhq.core.db import session_scope
from hailhq.core.outbound_worker import OutboundForwardWorker
from hailhq.core.telemetry_identity import DB_QUEUE_POLL, IdentitySpanProcessor
from hailhq.core.webhook_worker import WebhookWorker
from opentelemetry._logs import SeverityNumber
from opentelemetry.instrumentation.sqlalchemy import SQLAlchemyInstrumentor
from opentelemetry.sdk.metrics import MeterProvider
from opentelemetry.sdk.metrics.export import InMemoryMetricReader
from opentelemetry.sdk.resources import Resource
from opentelemetry.sdk.trace import Event, ReadableSpan, TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from opentelemetry.sdk.util.instrumentation import InstrumentationScope
from opentelemetry.trace import Link, SpanContext, Status, StatusCode, TraceFlags
from sqlalchemy import text


@pytest.mark.parametrize("worker_type", ["webhook", "email-forward"])
async def test_idle_queue_poll_does_not_export_sql_spans(
    db, fresh_db_pools, worker_type
):
    memory = InMemorySpanExporter()
    provider = TracerProvider()
    provider.add_span_processor(IdentitySpanProcessor())
    provider.add_span_processor(
        SimpleSpanProcessor(telemetry.PrivateSpanExporter(memory))
    )
    metrics = InMemoryMetricReader()
    meter_provider = MeterProvider(metric_readers=[metrics])
    instrumentor = SQLAlchemyInstrumentor()
    instrumentor.instrument(
        tracer_provider=provider, meter_provider=meter_provider, skip_dep_check=True
    )
    try:
        if worker_type == "webhook":
            worker = WebhookWorker(
                session_factory=session_scope, http_post=AsyncMock(), decrypt=Mock()
            )
        else:
            worker = OutboundForwardWorker(
                session_factory=session_scope,
                provider_factory=Mock(),
                s3_factory=Mock(),
            )
        assert await worker.tick() == 0
        poll_spans = [span.name for span in memory.get_finished_spans()]

        metric_data = metrics.get_metrics_data()
        assert metric_data is not None
        connection_counts = {
            point.attributes["state"]: point.value
            for resource in metric_data.resource_metrics
            for scope in resource.scope_metrics
            for metric in scope.metrics
            if metric.name == "db.client.connections.usage"
            for point in metric.data.data_points
        }
        assert connection_counts == {"idle": 1, "used": 0}

        memory.clear()
        async with session_scope() as session:
            assert (await session.execute(text("SELECT 1"))).scalar_one() == 1
        assert [span.name for span in memory.get_finished_spans()] == [
            "CONNECT",
            "SELECT",
        ]
        assert poll_spans == []
    finally:
        instrumentor.uninstrument()
        provider.shutdown()
        meter_provider.shutdown()


@pytest.mark.parametrize("resource_override", [False, True])
def test_mcp_export_excludes_content_from_attributes_events_and_links(
    resource_override,
):
    """MCP input/output content is unnecessary for operational diagnostics."""
    context = SpanContext(123, 456, False, TraceFlags(1))
    content = {
        "gen_ai.system_instructions": "PRIVATE-MCP-CONTENT",
        "gen_ai.input.messages": "PRIVATE-MCP-CONTENT",
        "gen_ai.output.messages": "PRIVATE-MCP-CONTENT",
        "gen_ai.tool.call.arguments": "PRIVATE-MCP-CONTENT",
        "gen_ai.tool.call.result": "PRIVATE-MCP-CONTENT",
        "lk.pii.user_transcript": "PRIVATE-MCP-CONTENT",
    }
    original = ReadableSpan(
        "MCP server handle request: tools/call",
        context=context,
        resource=Resource({"service.name": "hail-mcp"}),
        attributes={
            **content,
            "mcp.tool.name": "send_email",
            "gen_ai.usage.input_tokens": 42,
        },
        events=[Event("tool_result", {**content, "exception.type": "ValueError"}, 1)],
        links=[Link(context, {**content, "call_id": "call-123"})],
        status=Status(StatusCode.ERROR, "ValueError: input_value=PRIVATE-MCP-CONTENT"),
        start_time=1,
        end_time=2,
    )
    memory = InMemorySpanExporter()
    override = {"service.name": "hail-mcp"} if resource_override else None
    telemetry.PrivateSpanExporter(memory, override).export([original])
    exported = memory.get_finished_spans()[0]
    assert exported.attributes == {
        "mcp.tool.name": "send_email",
        "gen_ai.usage.input_tokens": 42,
    }
    assert exported.events[0].attributes == {"exception.type": "ValueError"}
    assert exported.links[0].attributes == {"call_id": "call-123"}
    assert exported.status.status_code == StatusCode.ERROR
    assert exported.status.description is None
    assert original.attributes["gen_ai.tool.call.arguments"] == "PRIVATE-MCP-CONTENT"


def test_export_removes_content_but_preserves_trace_and_usage():
    context = SpanContext(123, 456, False, TraceFlags(1))
    original = ReadableSpan(
        "llm.chat",
        context=context,
        parent=context,
        attributes={
            "gen_ai.request.model": "example-model",
            "gen_ai.usage.input_tokens": 42,
            "gen_ai.usage.output_tokens": 10,
            "lk.response.ttft": 0.2,
            "user_email": "actor@example.org",
            "organization_name": "Example Workspace",
            "call_id": "call-123",
            "email_id": "email-123",
            "lk.chat_ctx": "PRIVATE CHAT",
            "lk.user_transcript": "PRIVATE TRANSCRIPT",
            "lk.input_text": "PRIVATE SPEECH",
            "lk.function_tool.arguments": "PRIVATE ARGS",
            "lk.function_tool.output": "PRIVATE OUTPUT",
            "lk.function_tools": "PRIVATE DEFINITIONS",
            "lk.pii.chat_ctx": "PRIVATE NEW SDK CHAT",
            "gen_ai.input.messages": '[{"role": "user"}]',
            "gen_ai.input_messages": "PRIVATE GENAI CHAT",
            "request": "PRIVATE MCP REQUEST",
            "response": "PRIVATE MCP RESPONSE",
            "db.statement": "SELECT 'PRIVATE SQL'",
            "url.full": "https://user:password@example.org/test?otp=123456#private",
            "logfire.msg": "Failed for +447700900456 and person@example.org Bearer abcdef",
        },
        events=[
            Event("gen_ai.user.message", {"anything": "PRIVATE EVENT"}, 1),
            Event(
                "exception",
                {
                    "exception.type": "TimeoutError",
                    "exception.message": "person@example.org",
                },
                2,
            ),
        ],
        start_time=1,
        end_time=2,
    )
    memory = InMemorySpanExporter()
    telemetry.PrivateSpanExporter(memory).export([original])
    exported = memory.get_finished_spans()[0]
    assert exported.context == context
    assert exported.parent == context
    assert exported.attributes["gen_ai.usage.input_tokens"] == 42
    assert exported.attributes["gen_ai.request.model"] == "example-model"
    assert exported.attributes["lk.response.ttft"] == 0.2
    assert exported.attributes["user_email"] == "actor@example.org"
    assert exported.attributes["organization_name"] == "Example Workspace"
    assert exported.attributes["call_id"] == "call-123"
    assert exported.attributes["email_id"] == "email-123"
    assert exported.attributes["url.full"] == "https://example.org/test"
    # LLM content is exported whole; other content keys stay out.
    assert exported.attributes["gen_ai.input.messages"] == '[{"role": "user"}]'
    assert "PRIVATE" not in str(exported.attributes)
    assert "person@example.org" not in str(exported.attributes)
    assert "abcdef" not in str(exported.attributes)
    assert "+447700900456" not in str(exported.attributes)
    assert len(exported.events) == 1
    assert exported.events[0].attributes["exception.type"] == "TimeoutError"
    assert "exception.message" not in exported.events[0].attributes
    assert original.attributes["lk.chat_ctx"] == "PRIVATE CHAT"


def test_disabled_telemetry_does_not_construct_exporter(monkeypatch):
    monkeypatch.setattr(telemetry.settings, "hail_logfire_enabled", False)

    def unexpected(*args, **kwargs):
        raise AssertionError("disabled telemetry must never construct an exporter")

    monkeypatch.setattr(telemetry, "OTLPSpanExporter", unexpected)
    assert telemetry.configure_telemetry("hail-api") is False


def test_log_filter_keeps_app_info_and_dependency_errors():
    filter_ = telemetry.BackendLogFilter()

    def record(name, level):
        return logging.LogRecord(name, level, __file__, 1, "test", (), None)

    assert filter_.filter(record("hailhq.api", logging.INFO))
    assert filter_.filter(record("livekit.agents", logging.ERROR))
    assert not filter_.filter(record("httpx", logging.INFO))
    assert not filter_.filter(record("opentelemetry.exporter", logging.ERROR))
    assert not filter_.filter(record("uvicorn.access", logging.INFO))


def test_enabled_export_and_logging_are_idempotent_in_a_fresh_process():
    import os
    import subprocess
    import sys

    script = """
import logging
import logfire
from hailhq.core import telemetry
from opentelemetry.sdk.metrics.export import InMemoryMetricReader
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
memory = InMemorySpanExporter()
telemetry.OTLPSpanExporter = lambda **kwargs: memory
telemetry.OTLPMetricExporter = lambda **kwargs: None
telemetry.PeriodicExportingMetricReader = lambda *args, **kwargs: InMemoryMetricReader()
assert telemetry.configure_telemetry("hail-api")
assert telemetry.configure_telemetry("hail-api")
from hailhq.core import db
db._ensure_initialized()
handlers = [h for h in logging.getLogger().handlers if isinstance(h, logfire.LogfireLoggingHandler)]
assert len(handlers) == 1
from hailhq.core.telemetry_identity import identity_scope
with identity_scope({"user_email": "secret.member@example.org", "organization_name": "Session Team"}), telemetry.operation("test.operation", call_id="test-call"):
    logging.getLogger("hailhq.test").info("Setup INFO log")
telemetry.flush_telemetry()
spans = memory.get_finished_spans()
assert any(s.name == "test.operation" for s in spans)
assert any(s.attributes.get("logfire.msg") == "Setup INFO log" for s in spans)
assert all(s.resource.attributes["service.name"] == "hail-api" for s in spans)
assert not any("SQLAlchemy tracing is off" in str(s.attributes.get("logfire.msg", "")) for s in spans)
inside = [s for s in spans if s.name == "test.operation" or s.attributes.get("logfire.msg") == "Setup INFO log"]
assert len(inside) == 2
assert all(s.attributes.get("user_email") == "secret.member@example.org" for s in inside)
assert all(s.attributes.get("organization_name") == "Session Team" for s in inside)
"""
    result = subprocess.run(
        [sys.executable, "-c", script],
        env={
            **os.environ,
            "HAIL_LOGFIRE_ENABLED": "true",
            "LOGFIRE_TOKEN": "test-only-placeholder",
            "LOGFIRE_BASE_URL": "https://logfire.example.test",
        },
        text=True,
        check=False,
        capture_output=True,
        timeout=20,
    )
    assert result.returncode == 0, result.stderr


def test_metric_reader_exports_only_new_histogram_samples(monkeypatch):
    batches = []

    def capture(_exporter, data, **kwargs):
        batches.append(
            {
                metric.name: metric.data.data_points[0]
                for resource in data.resource_metrics
                for scope in resource.scope_metrics
                for metric in scope.metrics
            }
        )

    monkeypatch.setattr(telemetry.OTLPMetricExporter, "export", capture)
    reader = telemetry._metric_reader("https://logfire.example.test", "test-token")
    provider = MeterProvider(
        metric_readers=[reader], views=telemetry.logfire.MetricsOptions.DEFAULT_VIEWS
    )
    try:
        meter = provider.get_meter("test")
        latency = meter.create_histogram("http.server.duration")
        active = meter.create_up_down_counter("http.server.active_requests")
        active.add(1)
        latency.record(10)
        latency.record(20)
        reader.collect()
        reader.collect()
        latency.record(40)
        reader.collect()
        assert batches[0]["http.server.duration"].count == 2
        assert "http.server.duration" not in batches[1]
        assert batches[2]["http.server.duration"].sum == 40
        assert [b["http.server.active_requests"].value for b in batches] == [1, 1, 1]
    finally:
        provider.shutdown()


def test_native_provider_keeps_its_exporter_and_mirrors_private_spans(monkeypatch):
    import os

    from opentelemetry.sdk.resources import Resource
    from opentelemetry.sdk.trace import TracerProvider
    from opentelemetry.sdk.trace.export import SimpleSpanProcessor

    original = InMemorySpanExporter()
    mirror = InMemorySpanExporter()
    provider = TracerProvider(resource=Resource({"service.name": "livekit-agents"}))
    provider.add_span_processor(SimpleSpanProcessor(original))
    processor = SimpleSpanProcessor(
        telemetry.PrivateSpanExporter(mirror, {"service.name": "hail-voicebot"})
    )
    monkeypatch.setattr(telemetry, "_configured_pid", os.getpid())
    monkeypatch.setattr(telemetry, "_span_processor", processor)
    monkeypatch.setattr(telemetry, "_extra_providers", [])
    telemetry.share_native_provider(provider)
    telemetry.share_native_provider(provider)
    with provider.get_tracer("livekit-agents").start_as_current_span(
        "turn", attributes={"lk.user_input": "PRIVATE", "call_id": "test-call"}
    ):
        pass
    assert len(mirror.get_finished_spans()) == 1
    assert original.get_finished_spans()[0].attributes["lk.user_input"] == "PRIVATE"
    assert "lk.user_input" not in mirror.get_finished_spans()[0].attributes
    assert (
        mirror.get_finished_spans()[0].resource.attributes["service.name"]
        == "hail-voicebot"
    )
    provider.shutdown()


def test_export_drops_livekit_tool_definitions():
    context = SpanContext(111, 222, False, TraceFlags(1))
    original = ReadableSpan(
        "llm_request",
        context=context,
        attributes={
            "gen_ai.tool.definitions": "PRIVATE TOOL DEFINITIONS",
            "tool.definitions": "PRIVATE TOOL DEFINITIONS",
            "gen_ai.tool.name": "lookup",
            "gen_ai.tool.call.id": "call-1",
        },
        start_time=1,
        end_time=2,
    )
    memory = InMemorySpanExporter()
    telemetry.PrivateSpanExporter(memory).export([original])
    exported = memory.get_finished_spans()[0]
    assert "PRIVATE" not in str(exported.attributes)
    assert exported.attributes["gen_ai.tool.name"] == "lookup"
    assert exported.attributes["gen_ai.tool.call.id"] == "call-1"


def test_export_drops_mcp_tool_call_arguments_by_design():
    """The private exporter, not per-tool redaction, keeps tool arguments out."""
    sentinel = "SENTINEL-VERIFICATION-DETAILS"
    context = SpanContext(321, 654, False, TraceFlags(1))
    original = ReadableSpan(
        "MCP request: tools/call",
        context=context,
        attributes={
            "arguments": {"fields": sentinel},
            "mcp.tool.arguments": sentinel,
            "request": f'{{"params": {{"arguments": "{sentinel}"}}}}',
            "response": f'{{"content": "{sentinel}"}}',
            "exception.message": sentinel,
            "mcp.tool.name": "submit_verification",
        },
        events=[
            Event(
                "exception",
                {"exception.type": "ValueError", "exception.message": sentinel},
                2,
            )
        ],
        start_time=1,
        end_time=2,
    )
    memory = InMemorySpanExporter()
    telemetry.PrivateSpanExporter(memory).export([original])
    exported = memory.get_finished_spans()[0]
    assert sentinel not in str(exported.attributes)
    assert sentinel not in str(exported.events[0].attributes)
    assert exported.attributes["mcp.tool.name"] == "submit_verification"


def test_instrument_turns_off_tracing_instead_of_failing(caplog):
    from hailhq.core.telemetry import instrument

    def refuse():
        raise RuntimeError("unsupported library version")

    instrument("Example", refuse)
    assert "Example tracing is off" in caplog.text


def test_instrument_turns_off_tracing_when_a_module_is_missing(caplog):
    from hailhq.core.telemetry import instrument

    def missing():
        raise ModuleNotFoundError("No module named 'mcp.shared.session'")

    instrument("Missing", missing)
    assert "Missing tracing is off" in caplog.text


def test_instrument_raises_a_mistake_in_our_own_call():
    from hailhq.core.telemetry import instrument

    def setup(*, engine):
        return engine

    with pytest.raises(TypeError):
        instrument("Example", setup, engin=None)


def test_upload_link_token_never_reaches_the_export():
    """PUT /v1/uploads/{id}?token=... : the token is the upload credential."""
    token = "UPLOADTOKENabc123-_xyz"
    url = f"https://api.example.org/v1/uploads/0b7c?token={token}"
    original = ReadableSpan(
        "PUT /v1/uploads/{upload_id}",
        context=SpanContext(123, 456, False, TraceFlags(1)),
        attributes={
            "url.full": url,
            "http.url": url,
            "http.target": f"/v1/uploads/0b7c?token={token}",
            "url.query": f"token={token}",
            "http.route": "/v1/uploads/{upload_id}",
            "logfire.msg": f"PUT /v1/uploads/0b7c?token={token}",
        },
        events=[Event("note", {"http.url": url}, 1)],
        start_time=1,
        end_time=2,
    )
    memory = InMemorySpanExporter()
    telemetry.PrivateSpanExporter(memory).export([original])
    exported = memory.get_finished_spans()[0]
    assert token not in str(exported.attributes)
    assert token not in str(exported.events[0].attributes)
    assert token not in exported.name
    assert exported.attributes["url.full"] == "https://api.example.org/v1/uploads/0b7c"
    assert exported.attributes["http.route"] == "/v1/uploads/{upload_id}"


@pytest.mark.parametrize("sql_key", ["db.statement", "db.query.text"])
def test_sql_export_keeps_operation_and_timing_without_display_or_error_content(
    sql_key,
):
    original = ReadableSpan(
        "SELECT PRIVATE-SQL-NAME",
        attributes={
            sql_key: "SELECT 'PRIVATE-SQL-LITERAL'",
            "db.query.summary": "PRIVATE-SQL-SUMMARY",
            "db.query.parameter.value": "PRIVATE-SQL-PARAMETER",
            "db.statement.parameters": "PRIVATE-SQL-PARAMETER",
            "db.operation": "SELECT PRIVATE-SQL-NAME",
            "logfire.msg": "SELECT 'PRIVATE-SQL-LITERAL'",
            "logfire.msg_template": "SELECT 'PRIVATE-SQL-LITERAL'",
            "db.system": "postgresql",
        },
        status=Status(StatusCode.ERROR, "invalid input: PRIVATE-SQL-PARAMETER"),
        start_time=1,
        end_time=2,
    )
    memory = InMemorySpanExporter()
    telemetry.PrivateSpanExporter(memory).export([original])
    exported = memory.get_finished_spans()[0]
    assert exported.name == "SELECT"
    assert exported.attributes == {
        "db.operation": "SELECT",
        "db.system": "postgresql",
        "logfire.msg": "SELECT",
        "logfire.msg_template": "SELECT",
    }
    assert exported.status.status_code == StatusCode.ERROR
    assert exported.status.description is None
    assert (exported.start_time, exported.end_time) == (1, 2)
    assert original.attributes[sql_key] == "SELECT 'PRIVATE-SQL-LITERAL'"


@pytest.mark.parametrize(
    "service_name, span_overrides, keep",
    [
        pytest.param("hail-api", {}, False, id="default-info"),
        pytest.param(
            "hail-api",
            {"end_time": 2_000_000_000},
            False,
            id="slow-info",
        ),
        pytest.param(
            "hail-api",
            {"parent": SpanContext(123, 456, False, TraceFlags(1))},
            False,
            id="child-info",
        ),
        pytest.param(
            "hail-api",
            {"attributes": {"logfire.level_num": SeverityNumber.WARN.value}},
            True,
            id="warning",
        ),
        pytest.param(
            "hail-api",
            {
                "attributes": {
                    "logfire.level_num": SeverityNumber.WARN.value,
                    DB_QUEUE_POLL: True,
                }
            },
            True,
            id="queue-poll-warning",
        ),
        pytest.param(
            "hail-api",
            {
                "attributes": {"logfire.level_num": SeverityNumber.INFO.value},
                "status": Status(StatusCode.ERROR),
            },
            True,
            id="opentelemetry-error",
        ),
        pytest.param(
            "hail-api",
            {"instrumentation_scope": InstrumentationScope("application")},
            True,
            id="application-span",
        ),
        pytest.param("hail-voicebot", {}, True, id="different-service"),
    ],
)
def test_logfire_filters_api_sql_below_warning(service_name, span_overrides, keep):
    span_options = {
        "instrumentation_scope": InstrumentationScope(
            "opentelemetry.instrumentation.sqlalchemy"
        ),
        "start_time": 1_000_000_000,
        "end_time": 1_010_000_000,
    }
    span_options.update(span_overrides)
    span = ReadableSpan("SELECT", **span_options)

    memory = InMemorySpanExporter()
    exporter = telemetry.PrivateSpanExporter(memory, {"service.name": service_name})
    exporter.export([span])

    assert [record.name for record in memory.get_finished_spans()] == (
        ["SELECT"] if keep else []
    )


def test_non_sql_spans_keep_their_db_operation():
    original = ReadableSpan(
        "redis GET",
        attributes={"db.system": "redis", "db.operation": "GET"},
        start_time=1,
        end_time=2,
    )
    memory = InMemorySpanExporter()
    telemetry.PrivateSpanExporter(memory).export([original])
    exported = memory.get_finished_spans()[0]
    assert exported.attributes["db.operation"] == "GET"


@pytest.mark.parametrize(
    "description",
    [
        "failed: (sqlalchemy.exc.X) [SQL: SELECT 1] PRIVATE-SQL-PARAMETER",
        "boom [parameters: ('PRIVATE-SQL-PARAMETER',)]",
    ],
)
def test_reraised_sql_error_text_is_dropped_from_parent_status(description):
    original = ReadableSpan(
        "POST /v1/things",
        status=Status(StatusCode.ERROR, description),
        start_time=1,
        end_time=2,
    )
    memory = InMemorySpanExporter()
    telemetry.PrivateSpanExporter(memory).export([original])
    assert memory.get_finished_spans()[0].status.description is None


def test_escaping_sql_exception_keeps_parent_status_without_query_content():
    import os
    import subprocess
    import sys

    script = """
from hailhq.core import db, telemetry
from hailhq.core.telemetry_identity import DB_QUEUE_POLL, db_queue_poll
from opentelemetry.sdk.metrics.export import InMemoryMetricReader
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from opentelemetry.trace import StatusCode
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
import sqlalchemy
memory = InMemorySpanExporter()
telemetry.OTLPSpanExporter = lambda **kwargs: memory
telemetry.OTLPMetricExporter = lambda **kwargs: None
telemetry.PeriodicExportingMetricReader = lambda *args, **kwargs: InMemoryMetricReader()
assert telemetry.configure_telemetry("hail-api")
db._instrument_sqlalchemy()
engine = sqlalchemy.create_engine("sqlite://")
try:
    with telemetry.operation("test.failed-parent"), db_queue_poll():
        with engine.connect() as connection:
            connection.execute(text("SELECT 'PRIVATE-SQL-LITERAL', :value FROM missing"), {"value": "PRIVATE-SQL-PARAMETER"})
except DBAPIError:
    pass
else:
    raise AssertionError("missing table must fail")
finally:
    engine.dispose()
telemetry.flush_telemetry()
spans = memory.get_finished_spans()
parent = next(s for s in spans if s.name == "test.failed-parent")
assert parent.status.status_code == StatusCode.ERROR
assert parent.status.description is None
assert parent.events[0].attributes["exception.type"] == "sqlalchemy.exc.OperationalError"
query = next(s for s in spans if s.name == "SELECT")
assert query.status.status_code == StatusCode.ERROR
assert all(s.name != "CONNECT" for s in spans)
for span in spans:
    assert DB_QUEUE_POLL not in span.attributes
    assert "PRIVATE-SQL" not in str((span.name, span.attributes, span.events, span.status.description))
"""
    result = subprocess.run(
        [sys.executable, "-c", script],
        env={
            **os.environ,
            "HAIL_LOGFIRE_ENABLED": "true",
            "HAIL_LOGFIRE_SAMPLE_RATE": "1",
            "LOGFIRE_TOKEN": "test-only-placeholder",
            "LOGFIRE_BASE_URL": "https://logfire.example.test",
        },
        text=True,
        check=False,
        capture_output=True,
        timeout=20,
    )
    assert result.returncode == 0, result.stdout + result.stderr
