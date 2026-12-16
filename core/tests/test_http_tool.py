"""Customer HTTP tools at run time: signing, SSRF refusal, timeouts and the
text the model gets back. A local aiohttp server stands in for the
customer's API; its loopback address is allowed only where a test says so."""

from __future__ import annotations

import asyncio
import json
import uuid
from datetime import datetime, timedelta, timezone

import pytest
from aiohttp import web
from hailhq.core.agent_tools import http_tool
from hailhq.core.agent_tools.http_tool import (
    BLOCKED,
    Conversation,
    HttpTool,
    PublicOnlyResolver,
    call_http_tool,
    tool_spec,
)
from hailhq.core.agent_tools.spec import Refusal
from hailhq.core.webhooks import sign_payload

SECRET = "hts_test_secret"
# Every method with every body mode it takes (a GET has no envelope).
MODES = [
    ("GET", "arguments"),
    *[(m, b) for m in ("POST", "PUT", "PATCH") for b in ("envelope", "arguments")],
]
BOOKING = {
    "type": "object",
    "properties": {
        "start": {"type": "string"},
        "event": {"type": "string", "enum": ["intro"]},
        "attendee": {
            "type": "object",
            "properties": {
                "name": {"type": "string"},
                "email": {"type": "string"},
                "language": {"type": "string", "enum": ["en"]},
            },
            "required": ["name", "email", "language"],
        },
        "note": {"type": "string"},
    },
    "required": ["start", "event", "attendee"],
}


def _signed(req: dict, payload: bytes) -> bool:
    header = req["headers"]["X-Hail-Signature"]
    ts = int(header.split(",")[0].removeprefix("t="))
    return header == sign_payload(payload, SECRET, timestamp=ts)


def _conv(channel="call") -> Conversation:
    return Conversation(
        channel=channel,
        id=uuid.uuid4(),
        agent_id=uuid.uuid4(),
        organization_id=uuid.uuid4(),
    )


def _tool(url: str, **over) -> HttpTool:
    base = {
        "name": "lookup_order",
        "description": "Find an order.",
        "url": url,
        "parameters": {"type": "object", "properties": {}},
        "headers": {"Authorization": "Bearer customer-token"},
        "timeout_seconds": 2,
        "wait_message": None,
        "secret": SECRET,
    }
    base.update(over)
    return HttpTool(**base)


@pytest.fixture
async def server():
    """Yields (base_url, seen requests, routes to set handlers on)."""
    seen: list[dict] = []
    handlers: dict = {}

    async def handle(request: web.Request) -> web.StreamResponse:
        body = await request.read()
        seen.append(
            {
                "method": request.method,
                "query": request.rel_url.raw_query_string,
                "args": request.query,
                "headers": dict(request.headers),
                "body": body,
            }
        )
        return await handlers[request.path](request)

    app = web.Application()
    app.router.add_route("*", "/{tail:.*}", handle)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    port = site._server.sockets[0].getsockname()[1]  # type: ignore[union-attr]
    try:
        yield f"http://127.0.0.1:{port}", seen, handlers
    finally:
        await runner.cleanup()


@pytest.fixture
def allow_loopback(monkeypatch):
    monkeypatch.setattr(http_tool, "ip_is_public", lambda _ip: True)


async def test_request_is_signed_like_a_webhook(server, allow_loopback) -> None:
    base, seen, handlers = server

    async def ok(_req):
        return web.json_response({"status": "shipped", "eta": "Tuesday"})

    handlers["/orders"] = ok
    conv = _conv()
    out = await call_http_tool(_tool(f"{base}/orders"), conv, {"order_number": "A1"})
    assert json.loads(out) == {"status": "shipped", "eta": "Tuesday"}

    (req,) = seen
    body = req["body"]
    header = req["headers"]["X-Hail-Signature"]
    ts = header.split(",")[0].removeprefix("t=")
    assert header == sign_payload(body, SECRET, timestamp=int(ts))
    payload = json.loads(body)
    assert payload["type"] == "tool.call"
    assert payload["tool"] == "lookup_order"
    assert payload["arguments"] == {"order_number": "A1"}
    assert payload["agent_id"] == str(conv.agent_id)
    assert payload["organization_id"] == str(conv.organization_id)
    assert payload["channel"] == "call"
    assert payload["call_id"] == str(conv.id)
    assert payload["sms_id"] is None and payload["email_id"] is None
    assert req["headers"]["X-Hail-Request"] == payload["id"]
    assert req["headers"]["X-Hail-Tool"] == "lookup_order"
    assert req["headers"]["Authorization"] == "Bearer customer-token"
    assert req["headers"]["Content-Type"] == "application/json"


async def test_text_answer_is_truncated(server, allow_loopback) -> None:
    base, _seen, handlers = server

    async def big(_req):
        return web.Response(text="x" * 100_000)

    handlers["/big"] = big
    out = await call_http_tool(_tool(f"{base}/big"), _conv("sms"), {})
    # The note comes first, so the model reads it before the cut answer.
    assert out == f"{http_tool.CUT_NOTE}\n" + "x" * http_tool.MODEL_CAP_CHARS


@pytest.mark.parametrize("days", [7, 60])  # 60: also over READ_CAP_BYTES
async def test_a_cut_json_answer_says_so_and_ends_on_a_whole_value(
    server, allow_loopback, days
) -> None:
    base, _seen, handlers = server
    start = datetime(2026, 1, 5, 9, tzinfo=timezone.utc)
    slots = {
        f"day-{d}": [
            {"start": (start + timedelta(days=d, minutes=15 * i)).isoformat()}
            for i in range(40)
        ]
        for d in range(days)
    }

    async def handler(_req):
        return web.json_response({"data": slots})

    handlers["/slots"] = handler
    out = await call_http_tool(_tool(f"{base}/slots"), _conv(), {})
    note, _, answer = out.partition("\n")
    assert note == http_tool.CUT_NOTE
    assert len(answer) <= http_tool.MODEL_CAP_CHARS
    assert answer.endswith('"}')


async def test_a_cut_json_answer_keeps_its_one_long_text(
    server, allow_loopback
) -> None:
    base, _seen, handlers = server

    async def handler(_req):
        return web.json_response({"ok": True, "text": "x" * 9000})

    handlers["/long"] = handler
    out = await call_http_tool(_tool(f"{base}/long"), _conv(), {})
    _, _, answer = out.partition("\n")
    assert len(answer) == http_tool.MODEL_CAP_CHARS


async def test_a_whole_answer_has_no_note(server, allow_loopback) -> None:
    base, _seen, handlers = server

    async def fits(_req):
        return web.Response(text="x" * http_tool.MODEL_CAP_CHARS)

    handlers["/fits"] = fits
    out = await call_http_tool(_tool(f"{base}/fits"), _conv(), {})
    assert out == "x" * http_tool.MODEL_CAP_CHARS


async def test_error_status_and_empty_body(server, allow_loopback) -> None:
    base, _seen, handlers = server

    async def missing(_req):
        return web.json_response({"error": "no such order"}, status=404)

    async def empty(_req):
        return web.Response(status=204)

    async def redirect(_req):
        raise web.HTTPFound("https://example.com/")

    handlers["/missing"] = missing
    handlers["/empty"] = empty
    handlers["/redirect"] = redirect
    out = await call_http_tool(_tool(f"{base}/missing"), _conv(), {})
    assert out == 'That tool failed with HTTP 404: {"error":"no such order"}'
    # The server turned the request down: nothing was done.
    assert isinstance(out, Refusal)
    assert await call_http_tool(_tool(f"{base}/empty"), _conv(), {}) == (
        http_tool.NO_CONTENT
    )
    # Redirects are not followed: a public URL cannot bounce to a private one.
    out = await call_http_tool(_tool(f"{base}/redirect"), _conv(), {})
    assert out.startswith("That tool failed with HTTP 302")
    # A redirect after a POST often means the server acted.
    assert not isinstance(out, Refusal)


async def test_a_server_error_is_not_a_refusal(server, allow_loopback) -> None:
    """A 5xx can come after the server already acted, so the run is not
    marked as one that did nothing."""
    base, _seen, handlers = server

    async def broken(_req):
        return web.Response(text="upstream down", status=502)

    handlers["/broken"] = broken
    out = await call_http_tool(_tool(f"{base}/broken"), _conv(), {})
    assert out == "That tool failed with HTTP 502: upstream down"
    assert not isinstance(out, Refusal)


async def test_timeout_returns_a_sentence(server, allow_loopback) -> None:
    base, _seen, handlers = server

    async def slow(_req):
        await asyncio.sleep(2)
        return web.Response(text="late")

    handlers["/slow"] = slow
    out = await call_http_tool(_tool(f"{base}/slow", timeout_seconds=1), _conv(), {})
    assert out == "That tool did not answer within 1 seconds."
    # The request reached the server, which may have acted: not a Refusal.
    assert not isinstance(out, Refusal)


async def test_timeout_before_the_request_is_sent_is_a_refusal(
    monkeypatch, allow_loopback
) -> None:
    async def slow_lookup(self, host, port=0, family=0):
        await asyncio.sleep(2)
        return []

    monkeypatch.setattr(PublicOnlyResolver, "resolve", slow_lookup)
    out = await call_http_tool(
        _tool("http://slow-dns.example/x", timeout_seconds=1), _conv(), {}
    )
    assert out == "That tool did not answer within 1 seconds."
    assert isinstance(out, Refusal)


async def test_a_failure_after_the_request_was_sent_is_not_a_refusal(
    server, allow_loopback
) -> None:
    """The server got the request (and may have acted) but the answer broke:
    after a status (a body cut short) or before one (the connection closed)."""
    base, seen, handlers = server

    async def cut_short(req):
        resp = web.StreamResponse()
        resp.content_length = 1000
        await resp.prepare(req)
        await resp.write(b"abc")
        req.transport.close()
        return resp

    async def hang_up(req):
        req.transport.close()
        return web.Response(text="never sent")

    handlers["/cut"] = cut_short
    handlers["/hangup"] = hang_up
    for path in ("/cut", "/hangup"):
        out = await call_http_tool(_tool(f"{base}{path}"), _conv(), {})
        assert out == http_tool.UNREAD
        assert not isinstance(out, Refusal)
    assert len(seen) == 2


async def test_a_4xx_whose_body_breaks_is_still_a_refusal(
    server, allow_loopback
) -> None:
    """The server turned the request down (4xx) before its body broke off
    or stalled: it did nothing, whatever happened to the body."""
    base, _seen, handlers = server

    async def cut_short(req):
        resp = web.StreamResponse(status=422)
        resp.content_length = 1000
        await resp.prepare(req)
        await resp.write(b"abc")
        req.transport.close()
        return resp

    async def stall(req):
        resp = web.StreamResponse(status=404)
        resp.content_length = 1000
        await resp.prepare(req)
        await resp.write(b"abc")
        await asyncio.sleep(3)
        return resp

    handlers["/cut"] = cut_short
    handlers["/stall"] = stall
    out = await call_http_tool(_tool(f"{base}/cut"), _conv(), {})
    assert out == "That tool failed with HTTP 422." and isinstance(out, Refusal)
    out = await call_http_tool(_tool(f"{base}/stall", timeout_seconds=1), _conv(), {})
    assert out == "That tool failed with HTTP 404." and isinstance(out, Refusal)


async def test_unreachable_returns_a_sentence(allow_loopback) -> None:
    out = await call_http_tool(_tool("http://127.0.0.1:1/x"), _conv(), {})
    assert out == http_tool.UNREACHABLE
    # Never connected, so nothing was sent.
    assert isinstance(out, Refusal)


@pytest.mark.parametrize(
    "url",
    [
        "https://127.0.0.1/x",
        "https://10.0.0.5/x",
        "https://169.254.169.254/latest/meta-data/",
        "https://[::1]/x",
        "https://[::ffff:127.0.0.1]/x",
        "https://100.64.0.1/x",
        "https://127.1/x",
        "https://2130706433/x",
        "https://0x7f.1/x",
    ],
)
@pytest.mark.parametrize("method, body_mode", MODES)
async def test_private_ip_literal_is_refused(url, method, body_mode) -> None:
    tool = _tool(url, method=method, body_mode=body_mode)
    assert await call_http_tool(tool, _conv(), {}) == BLOCKED


async def test_url_that_cannot_be_parsed_never_raises() -> None:
    out = await call_http_tool(_tool("https://example.com:99999/x"), _conv(), {})
    assert out == http_tool.UNREACHABLE


@pytest.mark.parametrize("method, body_mode", MODES)
async def test_host_resolving_to_loopback_is_refused(server, method, body_mode) -> None:
    """localhost resolves to loopback: the resolver refuses it at connect
    time, so a name that changes its answer after a save is still caught."""
    base, seen, handlers = server
    port = base.rsplit(":", 1)[1]

    async def ok(_req):
        return web.Response(text="must not be reached")

    handlers["/x"] = ok
    tool = _tool(f"http://localhost:{port}/x", method=method, body_mode=body_mode)
    out = await call_http_tool(tool, _conv(), {})
    assert out == BLOCKED
    assert seen == []


async def test_resolver_refuses_any_private_answer(monkeypatch) -> None:
    resolver = PublicOnlyResolver()

    async def fake_resolve(host, port=0, family=0):
        return [
            {"hostname": host, "host": "93.184.216.34", "port": port},
            {"hostname": host, "host": "10.1.2.3", "port": port},
        ]

    monkeypatch.setattr(resolver._inner, "resolve", fake_resolve)
    with pytest.raises(http_tool.BlockedAddressError):
        await resolver.resolve("rebind.example", 443)
    await resolver.close()


async def test_an_unreadable_resolved_address_is_blocked(monkeypatch, caplog) -> None:
    """An address ipaddress cannot read counts as not public, as in the
    save check (url_guard.assert_public_host)."""

    async def fake_resolve(self, host, port=0, family=0):
        return [{"hostname": host, "host": "not-an-ip", "port": port}]

    monkeypatch.setattr(http_tool.DefaultResolver, "resolve", fake_resolve)
    with caplog.at_level("WARNING", logger="hailhq.core.agent_tools"):
        out = await call_http_tool(_tool("https://odd.example/x"), _conv(), {})
    assert out == BLOCKED
    assert "unreadable address 'not-an-ip'" in caplog.text


async def test_spec_carries_the_wait_message_and_never_raises(monkeypatch) -> None:
    spec = tool_spec(_tool("https://127.0.0.1/x", wait_message="One moment."), _conv())
    assert spec.name == "lookup_order"
    assert spec.wait_message == "One moment."
    assert spec.risk_tier == "customer_api"
    assert await spec.execute(None, {}) == BLOCKED  # type: ignore[arg-type]


def test_spec_without_a_description_gives_the_model_the_name() -> None:
    # Some model APIs refuse an empty description.
    spec = tool_spec(_tool("https://127.0.0.1/x", description="  "), _conv())
    assert spec.description == "lookup_order"
    assert (
        tool_spec(_tool("https://127.0.0.1/x"), _conv()).description == "Find an order."
    )


async def _ok(_req):
    return web.json_response({"ok": True})


@pytest.mark.parametrize("method, body_mode", MODES)
async def test_method_and_body_mode(server, allow_loopback, method, body_mode) -> None:
    base, seen, handlers = server
    handlers["/x"] = _ok
    tool = _tool(
        f"{base}/x?team=north",
        method=method,
        body_mode=body_mode,
        parameters={"type": "object", "properties": {"day": {"type": "string"}}},
    )
    out = await call_http_tool(tool, _conv(), {"day": "2026-01-05"})
    assert json.loads(out) == {"ok": True}
    (req,) = seen
    assert req["method"] == method
    assert req["headers"]["X-Hail-Tool"] == "lookup_order"
    assert uuid.UUID(req["headers"]["X-Hail-Request"])
    assert req["headers"]["Authorization"] == "Bearer customer-token"
    if method == "GET":
        assert req["query"] == "team=north&day=2026-01-05"
        assert req["body"] == b""
        assert "Content-Type" not in req["headers"]
        url = f"{base}/x?team=north&day=2026-01-05"
        assert _signed(req, f"GET {url}\n".encode())
        return
    assert req["query"] == "team=north"
    assert req["headers"]["Content-Type"] == "application/json"
    sent = json.loads(req["body"])
    if body_mode == "arguments":
        assert sent == {"day": "2026-01-05"}
        head = f"{method} {base}/x?team=north\n".encode()
        assert _signed(req, head + req["body"])
    else:
        assert _signed(req, req["body"])
        assert sent["type"] == "tool.call"
        assert sent["arguments"] == {"day": "2026-01-05"}


async def test_a_query_string_carries_any_text(server, allow_loopback) -> None:
    base, seen, handlers = server
    handlers["/x"] = _ok
    args = {
        "at": "2026-01-05T09:00:00+01:00",
        "q": "a&b=c d/é?#",
        "tags": ["x", "y"],
        "open": True,
        "limit": 5,
    }
    tool = _tool(
        f"{base}/x",
        method="GET",
        body_mode="arguments",
        parameters={
            "type": "object",
            "properties": {
                "at": {"type": "string"},
                "q": {"type": "string"},
                "tags": {"type": "array", "items": {"type": "string"}},
                "open": {"type": "boolean"},
                "limit": {"type": "integer"},
            },
        },
    )
    await call_http_tool(tool, _conv(), args)
    (req,) = seen
    assert req["args"]["at"] == args["at"]
    assert req["args"]["q"] == args["q"]
    assert req["args"].getall("tags") == ["x", "y"]
    assert req["args"]["open"] == "true" and req["args"]["limit"] == "5"
    assert _signed(req, f"GET {base}/x?{req['query']}\n".encode())


async def test_a_get_without_arguments_signs_its_url(server, allow_loopback) -> None:
    base, seen, handlers = server
    handlers["/x"] = _ok
    await call_http_tool(
        _tool(f"{base}/x", method="GET", body_mode="arguments"), _conv(), {}
    )
    assert seen[0]["query"] == "" and _signed(seen[0], f"GET {base}/x\n".encode())


@pytest.mark.parametrize("method", ["GET", "POST"])
async def test_a_url_without_a_path_signs_the_url_the_server_sees(
    server, allow_loopback, method
) -> None:
    base, seen, handlers = server
    handlers["/"] = _ok
    await call_http_tool(_tool(base, method=method, body_mode="arguments"), _conv(), {})
    (req,) = seen
    assert _signed(req, f"{method} {base}/\n".encode() + req["body"])


async def test_a_get_never_changes_a_value_of_its_url(server, allow_loopback) -> None:
    """Also when the tool declares no parameters at all."""
    base, seen, handlers = server
    handlers["/x"] = _ok
    tool = _tool(
        f"{base}/x?team=north",
        method="GET",
        body_mode="arguments",
        parameters={"type": "object"},
    )
    await call_http_tool(tool, _conv(), {"team": "south", "more": 1})
    assert seen[0]["query"] == "team=north"


async def test_a_body_gets_fixed_values_and_no_undeclared_ones(
    server, allow_loopback
) -> None:
    base, seen, handlers = server
    handlers["/x"] = _ok
    tool = _tool(f"{base}/x", body_mode="arguments", parameters=BOOKING)
    args = {
        "start": "2026-01-05T09:00:00Z",
        "event": "the model cannot change this",
        "attendee": {"name": "Sam Lee", "email": "sam@example.com", "age": 4},
        "note": None,
        "made_up": 1,
    }
    await call_http_tool(tool, _conv(), args)
    assert json.loads(seen[0]["body"]) == {
        "start": "2026-01-05T09:00:00Z",
        "event": "intro",
        "attendee": {"name": "Sam Lee", "email": "sam@example.com", "language": "en"},
    }


async def test_wrong_arguments_are_named_and_nothing_is_sent(
    server, allow_loopback
) -> None:
    base, seen, handlers = server
    handlers["/x"] = _ok
    tool = _tool(f"{base}/x", body_mode="arguments", parameters=BOOKING)
    out = await call_http_tool(tool, _conv(), {"start": 9, "attendee": {"name": "S"}})
    assert isinstance(out, Refusal)
    assert "start must be text; attendee.email is missing" in out
    assert seen == []


async def test_an_envelope_takes_the_arguments_as_they_are(
    server, allow_loopback
) -> None:
    """Tools saved before body modes: their API checks the arguments."""
    base, seen, handlers = server
    handlers["/x"] = _ok
    await call_http_tool(
        _tool(f"{base}/x", parameters=BOOKING), _conv(), {"made_up": 1}
    )
    assert seen[0]["method"] == "POST"
    assert json.loads(seen[0]["body"])["arguments"] == {"made_up": 1}


async def test_a_get_that_reached_the_server_is_not_a_refusal(
    server, allow_loopback
) -> None:
    base, _seen, handlers = server

    async def slow(_req):
        await asyncio.sleep(2)
        return web.Response(text="late")

    handlers["/slow"] = slow
    tool = _tool(f"{base}/slow", method="GET", body_mode="arguments", timeout_seconds=1)
    out = await call_http_tool(tool, _conv(), {})
    assert out == "That tool did not answer within 1 seconds."
    assert not isinstance(out, Refusal)


def test_the_model_does_not_see_fixed_values() -> None:
    def spec(**over):
        return tool_spec(_tool("https://api.example.com/x", **over), _conv())

    shown = spec(body_mode="arguments", parameters=BOOKING).parameters
    assert list(shown["properties"]) == ["start", "attendee", "note"]
    assert shown["required"] == ["start", "attendee"]
    assert list(shown["properties"]["attendee"]["properties"]) == ["name", "email"]
    assert shown["properties"]["attendee"]["required"] == ["name", "email"]
    # An envelope tool keeps the schema as saved.
    assert spec(parameters=BOOKING).parameters == BOOKING


def test_only_a_get_reads_only() -> None:
    for method, body_mode in MODES:
        tool = _tool("https://api.example.com/x", method=method, body_mode=body_mode)
        assert tool_spec(tool, _conv()).reads_only == (method == "GET")
