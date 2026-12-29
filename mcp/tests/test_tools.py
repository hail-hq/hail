"""Unit tests for the MCP tool wrappers.

Tests target the tool callables in :mod:`hailhq.mcp.tools`,
exercising local validation, HTTP request shape, and error mapping.
The MCPServer transport layer is not covered here — that's framework
territory; we trust the registered tools dispatch to the same callables
we test directly.
"""

from __future__ import annotations

import base64
import importlib
import json
import re
from uuid import uuid4

import httpx
import pytest
import respx
from hailhq.mcp import tools
from hailhq.mcp.hail_client import HailClient
from jsonschema import Draft202012Validator

_BASE_URL = "http://hail-test"
_API_KEY = "test-key"
_UUID_RE = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")


@pytest.fixture()
async def client() -> HailClient:
    c = HailClient(base_url=_BASE_URL, api_key=_API_KEY)
    try:
        yield c
    finally:
        await c.aclose()


def _call_response(call_id: str | None = None, status: str = "dialing") -> dict:
    """Return a minimal CallResponse-shaped dict for mocked 201s."""
    cid = call_id or str(uuid4())
    return {
        "id": cid,
        "organization_id": str(uuid4()),
        "from_e164": "+14155551234",
        "to_e164": "+14155559999",
        "direction": "outbound",
        "status": status,
        "end_reason": None,
        "provider_call_sid": "PA_test",
        "livekit_room": "hail-test",
        "initial_prompt": None,
        "recording_s3_key": None,
        "requested_at": "2026-04-22T00:00:00+00:00",
        "started_at": None,
        "answered_at": None,
        "ended_at": None,
    }


# --------------------------------------------------------------------------- #
# place_call
# --------------------------------------------------------------------------- #


@respx.mock
async def test_place_call_mode_a_happy_path(client: HailClient) -> None:
    captured: dict = {}

    def _handler(request: httpx.Request) -> httpx.Response:
        captured["headers"] = dict(request.headers)
        captured["body"] = request.read().decode("utf-8")
        return httpx.Response(201, json=_call_response())

    respx.post(f"{_BASE_URL}/calls").mock(side_effect=_handler)

    result = await tools.place_call(
        client=client,
        recipient_consent=True,
        to="+14155559999",
        system_prompt="be polite",
    )
    assert "error" not in result, result
    assert result["status"] == "dialing"

    # Auth + Idempotency-Key auto-injected.
    assert captured["headers"]["authorization"] == f"Bearer {_API_KEY}"
    assert _UUID_RE.match(captured["headers"]["idempotency-key"])

    # Mode A: system_prompt on the wire, no llm.
    body = httpx.Response(200, content=captured["body"]).json()
    assert body == {
        "to": "+14155559999",
        "system_prompt": "be polite",
        "recipient_consent": True,
        "message_type": "informational",
    }


@respx.mock
async def test_place_call_language_lands_in_voice_config(client: HailClient) -> None:
    captured: dict = {}

    def _handler(request: httpx.Request) -> httpx.Response:
        captured["body"] = request.read().decode("utf-8")
        return httpx.Response(201, json=_call_response())

    respx.post(f"{_BASE_URL}/calls").mock(side_effect=_handler)

    result = await tools.place_call(
        client=client,
        recipient_consent=True,
        to="+14155559999",
        system_prompt="be polite",
        language="fr",
    )
    assert "error" not in result, result

    body = httpx.Response(200, content=captured["body"]).json()
    assert body["voice_config"] == {"language": "fr"}


@respx.mock
async def test_place_call_ai_disclosure_opt_out(client: HailClient) -> None:
    captured: dict = {}

    def _handler(request: httpx.Request) -> httpx.Response:
        captured["body"] = request.read().decode("utf-8")
        return httpx.Response(201, json=_call_response())

    respx.post(f"{_BASE_URL}/calls").mock(side_effect=_handler)

    result = await tools.place_call(
        client=client,
        recipient_consent=True,
        to="+14155559999",
        system_prompt="be polite",
        ai_disclosure=False,
    )
    assert "error" not in result, result

    body = httpx.Response(200, content=captured["body"]).json()
    assert body["ai_disclosure"] is False


@respx.mock
async def test_place_call_follow_caller_language(client: HailClient) -> None:
    """Sent only when given: omitted, the agent's setting (else the
    workspace's, off unless turned on) holds."""
    bodies: list[dict] = []

    def _handler(request: httpx.Request) -> httpx.Response:
        bodies.append(httpx.Response(200, content=request.read()).json())
        return httpx.Response(201, json=_call_response())

    respx.post(f"{_BASE_URL}/calls").mock(side_effect=_handler)
    for value in (None, False, True):
        result = await tools.place_call(
            client=client,
            recipient_consent=True,
            to="+14155559999",
            system_prompt="be polite",
            follow_caller_language=value,
        )
        assert "error" not in result, result
    assert "follow_caller_language" not in bodies[0]
    assert bodies[1]["follow_caller_language"] is False
    assert bodies[2]["follow_caller_language"] is True


async def test_place_call_rejects_bad_language(client: HailClient) -> None:
    """A non-ISO-639-1 code fails CallCreate validation before any HTTP."""
    result = await tools.place_call(
        client=client,
        recipient_consent=True,
        to="+14155559999",
        system_prompt="be polite",
        language="French",
    )
    assert "error" in result
    assert "language" in result["error"]


@respx.mock
async def test_place_call_rejects_neither_mode(client: HailClient) -> None:
    route = respx.post(f"{_BASE_URL}/calls").mock(
        return_value=httpx.Response(201, json=_call_response())
    )
    result = await tools.place_call(
        client=client, recipient_consent=True, to="+14155559999"
    )
    assert "error" in result
    assert "either system_prompt, llm or agent_id" in result["error"]
    assert not route.called


@respx.mock
async def test_place_call_auto_generates_idempotency_key(client: HailClient) -> None:
    captured: dict = {}

    def _handler(request: httpx.Request) -> httpx.Response:
        captured["key"] = request.headers.get("idempotency-key")
        return httpx.Response(201, json=_call_response())

    respx.post(f"{_BASE_URL}/calls").mock(side_effect=_handler)

    await tools.place_call(
        client=client, recipient_consent=True, to="+14155559999", system_prompt="x"
    )
    assert captured["key"] is not None
    assert _UUID_RE.match(captured["key"]), captured["key"]


@respx.mock
async def test_place_call_returns_idempotency_key_in_response(
    client: HailClient,
) -> None:
    captured: dict = {}

    def _handler(request: httpx.Request) -> httpx.Response:
        captured["key"] = request.headers.get("idempotency-key")
        return httpx.Response(201, json=_call_response())

    respx.post(f"{_BASE_URL}/calls").mock(side_effect=_handler)

    result = await tools.place_call(
        client=client, recipient_consent=True, to="+14155559999", system_prompt="x"
    )
    # The auto-generated key is surfaced so an agent can retry exactly.
    assert "idempotency_key" in result
    assert _UUID_RE.match(result["idempotency_key"])
    assert result["idempotency_key"] == captured["key"]


@respx.mock
async def test_place_call_propagates_explicit_idempotency_key(
    client: HailClient,
) -> None:
    captured: dict = {}

    def _handler(request: httpx.Request) -> httpx.Response:
        captured["key"] = request.headers.get("idempotency-key")
        return httpx.Response(201, json=_call_response())

    respx.post(f"{_BASE_URL}/calls").mock(side_effect=_handler)

    explicit = "deadbeef-dead-beef-dead-beefdeadbeef"
    result = await tools.place_call(
        client=client,
        recipient_consent=True,
        to="+14155559999",
        system_prompt="x",
        idempotency_key=explicit,
    )
    assert captured["key"] == explicit
    assert result["idempotency_key"] == explicit


@respx.mock
async def test_place_call_serializes_from_alias(client: HailClient) -> None:
    captured: dict = {}

    def _handler(request: httpx.Request) -> httpx.Response:
        captured["body"] = request.read().decode("utf-8")
        return httpx.Response(201, json=_call_response())

    respx.post(f"{_BASE_URL}/calls").mock(side_effect=_handler)

    await tools.place_call(
        client=client,
        recipient_consent=True,
        to="+14155559999",
        system_prompt="x",
        from_="+14155550000",
    )
    body = httpx.Response(200, content=captured["body"]).json()
    assert body["from"] == "+14155550000"
    assert "from_" not in body


@respx.mock
async def test_place_call_omits_tools_when_none(client: HailClient) -> None:
    captured: dict = {}

    def _handler(request: httpx.Request) -> httpx.Response:
        captured["body"] = request.read().decode("utf-8")
        return httpx.Response(201, json=_call_response())

    respx.post(f"{_BASE_URL}/calls").mock(side_effect=_handler)

    await tools.place_call(
        client=client,
        recipient_consent=True,
        to="+14155559999",
        system_prompt="x",
    )
    body = httpx.Response(200, content=captured["body"]).json()
    assert "tools" not in body


# --------------------------------------------------------------------------- #
# send_email
# --------------------------------------------------------------------------- #


def _email_response(email_id: str | None = None, status: str = "sent") -> dict:
    eid = email_id or str(uuid4())
    return {
        "id": eid,
        "organization_id": str(uuid4()),
        "email_domain_id": str(uuid4()),
        "from_address": "alice+acme@mail.hail.so",
        "to_addresses": ["x@example.com"],
        "cc_addresses": None,
        "bcc_addresses": None,
        "reply_to": None,
        "subject": "hi",
        "body_text": "body",
        "body_html": None,
        "status": status,
        "end_reason": None,
        "provider_message_id": "ses-msg-1",
        "requested_at": "2026-05-17T00:00:00+00:00",
        "sent_at": "2026-05-17T00:00:01+00:00",
        "failed_at": None,
    }


@respx.mock
async def test_send_email_happy_path(client: HailClient) -> None:
    captured: dict = {}

    def _handler(request: httpx.Request) -> httpx.Response:
        captured["headers"] = dict(request.headers)
        captured["body"] = request.read().decode("utf-8")
        return httpx.Response(201, json=_email_response())

    respx.post(f"{_BASE_URL}/emails").mock(side_effect=_handler)

    result = await tools.send_email(
        client=client,
        recipient_consent=True,
        to=["x@example.com"],
        subject="hi",
        body_text="body",
    )
    assert "error" not in result, result
    assert result["status"] == "sent"
    assert captured["headers"]["authorization"] == f"Bearer {_API_KEY}"
    assert _UUID_RE.match(captured["headers"]["idempotency-key"])
    body = httpx.Response(200, content=captured["body"]).json()
    assert body["to"] == ["x@example.com"]
    assert body["subject"] == "hi"
    assert body["body_text"] == "body"


@respx.mock
async def test_send_email_rejects_empty_recipients(client: HailClient) -> None:
    respx.post(f"{_BASE_URL}/emails").mock(return_value=httpx.Response(201, json={}))
    result = await tools.send_email(
        client=client, recipient_consent=True, to=[], subject="hi", body_text="body"
    )
    assert "error" in result
    assert "at least 1" in result["error"]
    # respx records every call; verify no HTTP went out.
    assert not respx.calls.called


@respx.mock
async def test_send_email_requires_a_body(client: HailClient) -> None:
    respx.post(f"{_BASE_URL}/emails").mock(return_value=httpx.Response(201, json={}))
    result = await tools.send_email(
        client=client, recipient_consent=True, to=["x@example.com"], subject="hi"
    )
    assert "body_text or body_html" in result["error"]
    assert not respx.calls.called


@respx.mock
async def test_send_email_serializes_from_alias(client: HailClient) -> None:
    captured: dict = {}

    def _handler(request: httpx.Request) -> httpx.Response:
        captured["body"] = request.read().decode("utf-8")
        return httpx.Response(201, json=_email_response())

    respx.post(f"{_BASE_URL}/emails").mock(side_effect=_handler)

    await tools.send_email(
        client=client,
        recipient_consent=True,
        to=["x@example.com"],
        subject="hi",
        body_text="body",
        from_="alice+acme@mail.hail.so",
    )
    body = httpx.Response(200, content=captured["body"]).json()
    assert body["from"] == "alice+acme@mail.hail.so"
    assert "from_" not in body


@respx.mock
async def test_send_email_forwards_from_name(client: HailClient) -> None:
    captured: dict = {}

    def _handler(request: httpx.Request) -> httpx.Response:
        captured["body"] = request.read().decode("utf-8")
        return httpx.Response(201, json=_email_response())

    respx.post(f"{_BASE_URL}/emails").mock(side_effect=_handler)

    await tools.send_email(
        client=client,
        recipient_consent=True,
        to=["x@example.com"],
        subject="hi",
        body_text="body",
        from_name="Acme Billing",
    )
    body = httpx.Response(200, content=captured["body"]).json()
    assert body["from_name"] == "Acme Billing"


@respx.mock
async def test_send_email_returns_idempotency_key_in_response(
    client: HailClient,
) -> None:
    respx.post(f"{_BASE_URL}/emails").mock(
        return_value=httpx.Response(201, json=_email_response())
    )
    result = await tools.send_email(
        client=client,
        recipient_consent=True,
        to=["x@example.com"],
        subject="hi",
        body_text="body",
    )
    assert _UUID_RE.match(result["idempotency_key"])


@respx.mock
async def test_send_email_propagates_explicit_idempotency_key(
    client: HailClient,
) -> None:
    captured: dict = {}

    def _handler(request: httpx.Request) -> httpx.Response:
        captured["headers"] = dict(request.headers)
        return httpx.Response(201, json=_email_response())

    respx.post(f"{_BASE_URL}/emails").mock(side_effect=_handler)

    result = await tools.send_email(
        client=client,
        recipient_consent=True,
        to=["x@example.com"],
        subject="hi",
        body_text="body",
        idempotency_key="my-key-1",
    )
    assert result["idempotency_key"] == "my-key-1"
    assert captured["headers"]["idempotency-key"] == "my-key-1"


@respx.mock
async def test_send_email_maps_503_to_error_detail(client: HailClient) -> None:
    respx.post(f"{_BASE_URL}/emails").mock(
        return_value=httpx.Response(
            503,
            json={"detail": "hail-mail prefixes are not configured: missing ..."},
        )
    )
    result = await tools.send_email(
        client=client,
        recipient_consent=True,
        to=["x@example.com"],
        subject="hi",
        body_text="body",
    )
    assert "hail-mail prefixes" in result["error"]


@respx.mock
async def test_send_email_passes_attachment_ids(client: HailClient) -> None:
    captured: dict = {}
    aid = str(uuid4())

    def _handler(request: httpx.Request) -> httpx.Response:
        captured["body"] = request.read().decode("utf-8")
        return httpx.Response(201, json=_email_response())

    respx.post(f"{_BASE_URL}/emails").mock(side_effect=_handler)

    await tools.send_email(
        client=client,
        recipient_consent=True,
        to=["x@example.com"],
        subject="hi",
        body_text="body",
        attachment_ids=[aid],
    )
    body = httpx.Response(200, content=captured["body"]).json()
    assert body["attachment_ids"] == [aid]


# --------------------------------------------------------------------------- #
# upload_email_attachment
# --------------------------------------------------------------------------- #


def _attachment_response(attachment_id: str | None = None) -> dict:
    return {
        "id": attachment_id or str(uuid4()),
        "filename": "invoice.pdf",
        "content_type": "application/pdf",
        "size_bytes": 11,
    }


@respx.mock
async def test_upload_email_attachment_happy_path(client: HailClient) -> None:
    aid = str(uuid4())
    captured: dict = {}

    def _handler(request: httpx.Request) -> httpx.Response:
        captured["body"] = request.read()
        captured["content_type"] = request.headers["content-type"]
        return httpx.Response(201, json=_attachment_response(aid))

    respx.post(f"{_BASE_URL}/email-attachments").mock(side_effect=_handler)

    result = await tools.upload_email_attachment(
        client=client,
        content_base64=base64.b64encode(b"hello world").decode("ascii"),
        filename="invoice.pdf",
        content_type="application/pdf",
    )
    assert "error" not in result, result
    assert result["id"] == aid
    assert result["filename"] == "invoice.pdf"
    assert b"hello world" in captured["body"]
    assert captured["content_type"].startswith("multipart/form-data")


@respx.mock
async def test_upload_email_attachment_rejects_invalid_base64(
    client: HailClient,
) -> None:
    result = await tools.upload_email_attachment(
        client=client,
        content_base64="not-valid-base64!!!",
        filename="invoice.pdf",
        content_type="application/pdf",
    )
    assert result == {"error": "content_base64: invalid base64 encoding"}
    assert not respx.calls.called


@respx.mock
async def test_upload_email_attachment_maps_413_to_error_detail(
    client: HailClient,
) -> None:
    respx.post(f"{_BASE_URL}/email-attachments").mock(
        return_value=httpx.Response(
            413, json={"detail": "attachment exceeds 25MB limit"}
        )
    )
    result = await tools.upload_email_attachment(
        client=client,
        content_base64=base64.b64encode(b"hello world").decode("ascii"),
        filename="invoice.pdf",
        content_type="application/pdf",
    )
    assert "25MB" in result["error"]


# --------------------------------------------------------------------------- #
# get_call
# --------------------------------------------------------------------------- #


@respx.mock
async def test_get_call_happy_path(client: HailClient) -> None:
    cid = str(uuid4())
    respx.get(f"{_BASE_URL}/calls/{cid}").mock(
        return_value=httpx.Response(200, json=_call_response(cid, status="completed"))
    )
    result = await tools.get_call(client=client, call_id=cid)
    assert result["id"] == cid
    assert result["status"] == "completed"


@respx.mock
async def test_get_call_returns_the_transcript(client: HailClient) -> None:
    cid = str(uuid4())
    body = _call_response(cid, status="completed")
    body["transcript"] = [
        {"role": "assistant", "text": "Hi, this is Acme.", "at": "2026-11-17T12:00:00Z"}
    ]
    respx.get(f"{_BASE_URL}/calls/{cid}").mock(
        return_value=httpx.Response(200, json=body)
    )
    result = await tools.get_call(client=client, call_id=cid)
    assert result["transcript"] == [
        {
            "role": "assistant",
            "text": "Hi, this is Acme.",
            "at": "2026-11-17T12:00:00Z",
        }
    ]


# --------------------------------------------------------------------------- #
# list_calls
# --------------------------------------------------------------------------- #


@respx.mock
async def test_list_calls_pagination(client: HailClient) -> None:
    captured: dict = {}

    def _handler(request: httpx.Request) -> httpx.Response:
        captured["url"] = str(request.url)
        return httpx.Response(200, json={"items": [], "next_cursor": None})

    respx.get(f"{_BASE_URL}/calls").mock(side_effect=_handler)

    await tools.list_calls(client=client, cursor="cur-abc", limit=25)
    assert "cursor=cur-abc" in captured["url"]
    assert "limit=25" in captured["url"]


# --------------------------------------------------------------------------- #
# send_sms
# --------------------------------------------------------------------------- #


def _sms_response(sms_id: str | None = None, status: str = "sent") -> dict:
    """Return a minimal SmsResponse-shaped dict for mocked 201s."""
    sid = sms_id or str(uuid4())
    return {
        "id": sid,
        "organization_id": str(uuid4()),
        "from_e164": "+14155550000",
        "to_e164": "+14155551234",
        "direction": "outbound",
        "status": status,
        "body": "hi",
        "provider_message_sid": "SM_test",
        "segment_count": 1,
        "error_code": None,
        "requested_at": "2026-07-08T00:00:00+00:00",
        "sent_at": None,
    }


@respx.mock
async def test_send_sms_happy_path(client: HailClient) -> None:
    captured: dict = {}

    def _handler(request: httpx.Request) -> httpx.Response:
        captured["headers"] = dict(request.headers)
        captured["body"] = request.read().decode("utf-8")
        return httpx.Response(201, json=_sms_response())

    respx.post(f"{_BASE_URL}/sms").mock(side_effect=_handler)

    result = await tools.send_sms(
        client=client,
        to="+14155551234",
        body="hi",
        recipient_consent=True,
    )
    assert "error" not in result, result
    assert result["status"] == "sent"

    # Auth + Idempotency-Key auto-injected.
    assert captured["headers"]["authorization"] == f"Bearer {_API_KEY}"
    assert _UUID_RE.match(captured["headers"]["idempotency-key"])

    body = httpx.Response(200, content=captured["body"]).json()
    assert body == {
        "to": "+14155551234",
        "body": "hi",
        "recipient_consent": True,
        "message_type": "informational",
    }


@respx.mock
async def test_send_sms_returns_idempotency_key_in_response(client: HailClient) -> None:
    captured: dict = {}

    def _handler(request: httpx.Request) -> httpx.Response:
        captured["key"] = request.headers.get("idempotency-key")
        return httpx.Response(201, json=_sms_response())

    respx.post(f"{_BASE_URL}/sms").mock(side_effect=_handler)

    result = await tools.send_sms(
        client=client, to="+14155551234", body="hi", recipient_consent=True
    )
    assert "idempotency_key" in result
    assert result["idempotency_key"] == captured["key"]


@respx.mock
async def test_send_sms_propagates_explicit_idempotency_key(client: HailClient) -> None:
    captured: dict = {}

    def _handler(request: httpx.Request) -> httpx.Response:
        captured["key"] = request.headers.get("idempotency-key")
        return httpx.Response(201, json=_sms_response())

    respx.post(f"{_BASE_URL}/sms").mock(side_effect=_handler)

    explicit = "deadbeef-dead-beef-dead-beefdeadbeef"
    result = await tools.send_sms(
        client=client,
        to="+14155551234",
        body="hi",
        recipient_consent=True,
        idempotency_key=explicit,
    )
    assert captured["key"] == explicit
    assert result["idempotency_key"] == explicit


@respx.mock
async def test_send_sms_serializes_from_alias(client: HailClient) -> None:
    captured: dict = {}

    def _handler(request: httpx.Request) -> httpx.Response:
        captured["body"] = request.read().decode("utf-8")
        return httpx.Response(201, json=_sms_response())

    respx.post(f"{_BASE_URL}/sms").mock(side_effect=_handler)

    await tools.send_sms(
        client=client,
        to="+14155551234",
        body="hi",
        recipient_consent=True,
        from_="+14155550000",
    )
    body = httpx.Response(200, content=captured["body"]).json()
    assert body["from"] == "+14155550000"
    assert "from_" not in body


@respx.mock
async def test_send_sms_rejects_bad_e164(client: HailClient) -> None:
    route = respx.post(f"{_BASE_URL}/sms").mock(
        return_value=httpx.Response(201, json=_sms_response())
    )
    result = await tools.send_sms(
        client=client, to="not-a-number", body="hi", recipient_consent=True
    )
    assert "error" in result
    assert not route.called  # short-circuited before HTTP


@respx.mock
async def test_send_sms_api_error(client: HailClient) -> None:
    respx.post(f"{_BASE_URL}/sms").mock(
        return_value=httpx.Response(403, json={"detail": "blocked"})
    )
    result = await tools.send_sms(
        client=client, to="+14155551234", body="hi", recipient_consent=True
    )
    assert result == {"error": "hail api error 403: blocked"}


# --------------------------------------------------------------------------- #
# get_sms
# --------------------------------------------------------------------------- #


@respx.mock
async def test_get_sms_happy_path(client: HailClient) -> None:
    sid = str(uuid4())
    respx.get(f"{_BASE_URL}/sms/{sid}").mock(
        return_value=httpx.Response(200, json=_sms_response(sid, status="delivered"))
    )
    result = await tools.get_sms(client=client, sms_id=sid)
    assert result["id"] == sid
    assert result["status"] == "delivered"


@respx.mock
async def test_get_sms_maps_404_to_not_found(client: HailClient) -> None:
    sid = str(uuid4())
    respx.get(f"{_BASE_URL}/sms/{sid}").mock(
        return_value=httpx.Response(404, json={"detail": "sms not found"})
    )
    result = await tools.get_sms(client=client, sms_id=sid)
    assert result == {"error": "resource not found"}


# --------------------------------------------------------------------------- #
# list_sms
# --------------------------------------------------------------------------- #


@respx.mock
async def test_list_sms_pagination(client: HailClient) -> None:
    captured: dict = {}

    def _handler(request: httpx.Request) -> httpx.Response:
        captured["url"] = str(request.url)
        return httpx.Response(200, json={"items": [], "next_cursor": None})

    respx.get(f"{_BASE_URL}/sms").mock(side_effect=_handler)

    result = await tools.list_sms(client=client, cursor="cur-abc", limit=25)
    assert result["items"] == []
    assert "cursor=cur-abc" in captured["url"]
    assert "limit=25" in captured["url"]


# --------------------------------------------------------------------------- #
# get_email
# --------------------------------------------------------------------------- #


@respx.mock
async def test_get_email_happy_path(client: HailClient) -> None:
    eid = str(uuid4())
    respx.get(f"{_BASE_URL}/emails/{eid}").mock(
        return_value=httpx.Response(200, json=_email_response(eid, status="received"))
    )
    result = await tools.get_email(client=client, email_id=eid)
    assert "error" not in result, result
    assert result["id"] == eid
    assert result["status"] == "received"
    # The full row carries the body so an agent can read a reply directly.
    assert result["body_text"] == "body"


@respx.mock
async def test_get_email_maps_404_to_not_found(client: HailClient) -> None:
    eid = str(uuid4())
    respx.get(f"{_BASE_URL}/emails/{eid}").mock(
        return_value=httpx.Response(404, json={"detail": "email not found"})
    )
    result = await tools.get_email(client=client, email_id=eid)
    assert result == {"error": "resource not found"}


# --------------------------------------------------------------------------- #
# list_emails
# --------------------------------------------------------------------------- #


def _email_summary(email_id: str | None = None, direction: str = "inbound") -> dict:
    """Return a minimal EmailSummary-shaped dict (no body) for list mocks."""
    eid = email_id or str(uuid4())
    return {
        "id": eid,
        "organization_id": str(uuid4()),
        "email_domain_id": str(uuid4()),
        "direction": direction,
        "from_address": "sender@example.com",
        "to_addresses": ["alice+acme@mail.hail.so"],
        "cc_addresses": None,
        "bcc_addresses": None,
        "reply_to": None,
        "subject": "re: hi",
        "status": "received",
        "end_reason": None,
        "provider_message_id": "ses-in-1",
        "requested_at": "2026-06-13T00:00:00+00:00",
        "sent_at": None,
        "failed_at": None,
    }


@respx.mock
async def test_list_emails_filters_inbound(client: HailClient) -> None:
    captured: dict = {}

    def _handler(request: httpx.Request) -> httpx.Response:
        captured["url"] = str(request.url)
        return httpx.Response(
            200, json={"items": [_email_summary()], "next_cursor": None}
        )

    respx.get(f"{_BASE_URL}/emails").mock(side_effect=_handler)

    result = await tools.list_emails(
        client=client, direction="inbound", status="received"
    )
    assert "error" not in result, result
    assert result["items"][0]["direction"] == "inbound"
    # The filters that close the inbound-reply blind spot reach the wire.
    assert "direction=inbound" in captured["url"]
    assert "status=received" in captured["url"]


@respx.mock
async def test_list_emails_pagination(client: HailClient) -> None:
    captured: dict = {}

    def _handler(request: httpx.Request) -> httpx.Response:
        captured["url"] = str(request.url)
        return httpx.Response(200, json={"items": [], "next_cursor": None})

    respx.get(f"{_BASE_URL}/emails").mock(side_effect=_handler)

    await tools.list_emails(client=client, cursor="cur-xyz", limit=10)
    assert "cursor=cur-xyz" in captured["url"]
    assert "limit=10" in captured["url"]


# --------------------------------------------------------------------------- #
# get_email_raw
# --------------------------------------------------------------------------- #

_PRESIGNED = (
    "https://s3.eu-west-1.amazonaws.com/hail-inbound/raw/abc"
    "?X-Amz-Signature=deadbeef&X-Amz-Expires=300"
)


@respx.mock
async def test_get_email_raw_returns_presigned_url(client: HailClient) -> None:
    eid = str(uuid4())
    respx.get(f"{_BASE_URL}/emails/{eid}/raw").mock(
        return_value=httpx.Response(302, headers={"location": _PRESIGNED})
    )
    result = await tools.get_email_raw(client=client, email_id=eid)
    assert "error" not in result, result
    # The tool returns the presigned URL, not the bytes — no redirect follow.
    assert result["url"] == _PRESIGNED


@respx.mock
async def test_get_email_raw_maps_404_to_not_found(client: HailClient) -> None:
    eid = str(uuid4())
    respx.get(f"{_BASE_URL}/emails/{eid}/raw").mock(
        return_value=httpx.Response(404, json={"detail": "raw MIME not available"})
    )
    result = await tools.get_email_raw(client=client, email_id=eid)
    assert result == {"error": "resource not found"}


@respx.mock
async def test_get_email_raw_redirect_without_location_errors(
    client: HailClient,
) -> None:
    # Defensive: a 3xx with no Location header must surface an error, never
    # a {"url": None}. Production always sets Location; this guards the path.
    eid = str(uuid4())
    respx.get(f"{_BASE_URL}/emails/{eid}/raw").mock(return_value=httpx.Response(302))
    result = await tools.get_email_raw(client=client, email_id=eid)
    assert "error" in result
    assert "redirect without Location" in result["error"]


# --------------------------------------------------------------------------- #
# get_email_attachment
# --------------------------------------------------------------------------- #


@respx.mock
async def test_get_email_attachment_returns_presigned_url(client: HailClient) -> None:
    eid = str(uuid4())
    aid = str(uuid4())
    respx.get(f"{_BASE_URL}/emails/{eid}/attachments/{aid}").mock(
        return_value=httpx.Response(302, headers={"location": _PRESIGNED})
    )
    result = await tools.get_email_attachment(
        client=client, email_id=eid, attachment_id=aid
    )
    assert "error" not in result, result
    assert result["url"] == _PRESIGNED


@respx.mock
async def test_get_email_attachment_maps_404_to_not_found(client: HailClient) -> None:
    eid = str(uuid4())
    aid = str(uuid4())
    respx.get(f"{_BASE_URL}/emails/{eid}/attachments/{aid}").mock(
        return_value=httpx.Response(404, json={"detail": "attachment not found"})
    )
    result = await tools.get_email_attachment(
        client=client, email_id=eid, attachment_id=aid
    )
    assert result == {"error": "resource not found"}


# --------------------------------------------------------------------------- #
# get_events
# --------------------------------------------------------------------------- #


@respx.mock
async def test_get_events_with_id_filter(client: HailClient) -> None:
    cid = str(uuid4())
    captured: dict = {}

    def _handler(request: httpx.Request) -> httpx.Response:
        captured["url"] = str(request.url)
        return httpx.Response(
            200,
            json={"items": [], "next_cursor": None, "call_status": "in_progress"},
        )

    respx.get(f"{_BASE_URL}/events").mock(side_effect=_handler)

    result = await tools.get_events(client=client, id=f"call:{cid}", limit=200)
    assert "error" not in result
    assert f"id=call%3A{cid}" in captured["url"] or f"id=call:{cid}" in captured["url"]
    assert result["call_status"] == "in_progress"


@respx.mock
async def test_get_events_rejects_malformed_id(client: HailClient) -> None:
    route = respx.get(f"{_BASE_URL}/events").mock(
        return_value=httpx.Response(200, json={"items": [], "next_cursor": None})
    )
    result = await tools.get_events(client=client, id="garbage")
    assert "error" in result
    assert "<type>:<uuid>" in result["error"]
    assert not route.called


@respx.mock
async def test_get_events_accepts_sms_resource_type(client: HailClient) -> None:
    route = respx.get(f"{_BASE_URL}/events").mock(
        return_value=httpx.Response(200, json={"items": [], "next_cursor": None})
    )
    result = await tools.get_events(client=client, id=f"sms:{uuid4()}")
    assert "error" not in result
    assert route.called


@respx.mock
async def test_get_events_rejects_unsupported_type(client: HailClient) -> None:
    route = respx.get(f"{_BASE_URL}/events").mock(
        return_value=httpx.Response(200, json={"items": [], "next_cursor": None})
    )
    result = await tools.get_events(client=client, id=f"fax:{uuid4()}")
    assert "error" in result
    assert "unsupported resource type" in result["error"]
    assert not route.called


# --------------------------------------------------------------------------- #
# get_email_events
# --------------------------------------------------------------------------- #


def _email_event(kind: str = "delivered", email_id: str | None = None) -> dict:
    return {
        "id": str(uuid4()),
        "email_id": email_id or str(uuid4()),
        "kind": kind,
        "payload": {},
        "occurred_at": "2026-06-28T10:00:00+00:00",
    }


@respx.mock
async def test_get_email_events_happy_path(client: HailClient) -> None:
    eid = str(uuid4())
    respx.get(f"{_BASE_URL}/emails/{eid}/events").mock(
        return_value=httpx.Response(
            200, json={"items": [_email_event("delivered", eid)]}
        )
    )
    result = await tools.get_email_events(client=client, email_id=eid)
    assert "error" not in result, result
    assert result["items"][0]["kind"] == "delivered"


@respx.mock
async def test_get_email_events_maps_404_to_not_found(client: HailClient) -> None:
    eid = str(uuid4())
    respx.get(f"{_BASE_URL}/emails/{eid}/events").mock(
        return_value=httpx.Response(404, json={"detail": "email not found"})
    )
    result = await tools.get_email_events(client=client, email_id=eid)
    assert result == {"error": "resource not found"}


@respx.mock
async def test_get_email_events_pagination_params(client: HailClient) -> None:
    eid = str(uuid4())
    route = respx.get(f"{_BASE_URL}/emails/{eid}/events").mock(
        return_value=httpx.Response(200, json={"items": [], "next_cursor": "cur-2"})
    )
    result = await tools.get_email_events(
        client=client, email_id=eid, cursor="cur-1", limit=50
    )
    assert result["next_cursor"] == "cur-2"
    req = route.calls.last.request
    assert req.url.params["cursor"] == "cur-1"
    assert req.url.params["limit"] == "50"

    # Omitted params must not be sent.
    await tools.get_email_events(client=client, email_id=eid)
    req2 = route.calls.last.request
    assert "cursor" not in req2.url.params
    assert "limit" not in req2.url.params


# --------------------------------------------------------------------------- #
# get_email_stats
# --------------------------------------------------------------------------- #


def _email_stats(sent: int = 2) -> dict:
    return {
        "from": "2026-06-28T00:00:00+00:00",
        "to": "2026-06-30T00:00:00+00:00",
        "bucket": "day",
        "totals": {"sent": sent, "delivered": 1},
        "rates": {"delivery": 0.5},
        "series": [],
    }


@respx.mock
async def test_get_email_stats_passthrough(client: HailClient, tools_by_name) -> None:
    respx.get(f"{_BASE_URL}/emails/stats").mock(
        return_value=httpx.Response(200, json=_email_stats(sent=2))
    )
    result = await tools.get_email_stats(client=client)
    assert "error" not in result, result
    assert result["totals"]["sent"] == 2
    schema = tools_by_name["get_email_stats"].output_schema
    assert Draft202012Validator(schema).is_valid(result)
    # The schema names the keys the result uses, not the model's field names.
    assert set(result) == set(schema["anyOf"][0]["properties"])


@respx.mock
async def test_get_email_stats_wires_from_to_bucket_params(client: HailClient) -> None:
    captured: dict = {}

    def _handler(request: httpx.Request) -> httpx.Response:
        captured["url"] = str(request.url)
        return httpx.Response(200, json=_email_stats())

    respx.get(f"{_BASE_URL}/emails/stats").mock(side_effect=_handler)

    await tools.get_email_stats(
        client=client,
        from_="2026-06-28T00:00:00Z",
        to="2026-06-30T00:00:00Z",
        bucket="hour",
    )
    assert "from=2026-06-28T00%3A00%3A00Z" in captured["url"]
    assert "to=2026-06-30T00%3A00%3A00Z" in captured["url"]
    assert "bucket=hour" in captured["url"]
    assert "from_=" not in captured["url"]


@respx.mock
async def test_get_email_stats_defaults_bucket_day(client: HailClient) -> None:
    captured: dict = {}

    def _handler(request: httpx.Request) -> httpx.Response:
        captured["url"] = str(request.url)
        return httpx.Response(200, json=_email_stats())

    respx.get(f"{_BASE_URL}/emails/stats").mock(side_effect=_handler)

    await tools.get_email_stats(client=client)
    assert "bucket=day" in captured["url"]
    assert "from=" not in captured["url"]
    assert "to=" not in captured["url"]


@respx.mock
async def test_get_email_stats_maps_422_to_error_detail(client: HailClient) -> None:
    respx.get(f"{_BASE_URL}/emails/stats").mock(
        return_value=httpx.Response(422, json={"detail": "'from' must be before 'to'"})
    )
    result = await tools.get_email_stats(client=client, from_="bad")
    assert "must be before" in result["error"]


# --------------------------------------------------------------------------- #
# contacts
# --------------------------------------------------------------------------- #


def _contact_entry(
    contact_id: str | None = None,
    kind: str = "manual",
    name: str = "Maya Chen",
    phone_e164: str | None = "+14155551234",
    email: str | None = None,
) -> dict:
    return {
        "id": contact_id or str(uuid4()),
        "kind": kind,
        "name": name,
        "phone_e164": phone_e164,
        "email": email,
        "role": None,
    }


@respx.mock
async def test_list_contacts_calls_get_contacts(client: HailClient) -> None:
    captured: dict = {}

    def _handler(request: httpx.Request) -> httpx.Response:
        captured["url"] = str(request.url)
        return httpx.Response(200, json={"items": [_contact_entry()]})

    respx.get(f"{_BASE_URL}/contacts").mock(side_effect=_handler)

    result = await tools.list_contacts(client=client)
    assert "error" not in result, result
    assert result["items"][0]["name"] == "Maya Chen"
    assert captured["url"] == f"{_BASE_URL}/contacts"


@respx.mock
async def test_lookup_contact_passes_q_and_limit_10(client: HailClient) -> None:
    captured: dict = {}

    def _handler(request: httpx.Request) -> httpx.Response:
        captured["url"] = str(request.url)
        return httpx.Response(200, json={"items": [_contact_entry(name="maya")]})

    respx.get(f"{_BASE_URL}/contacts").mock(side_effect=_handler)

    result = await tools.lookup_contact(client=client, query="maya")
    assert "error" not in result, result
    assert "q=maya" in captured["url"]
    assert "limit=10" in captured["url"]


@respx.mock
async def test_lookup_contact_blank_query_rejected_before_client(
    client: HailClient,
) -> None:
    """A blank/whitespace query must not hit the API at all — no route
    mocked here, so a request escaping the guard would fail the test."""
    result = await tools.lookup_contact(client=client, query="   ")
    assert result == {
        "error": "query must be a non-empty name, email, or phone fragment"
    }


@respx.mock
async def test_create_contact_posts_body_and_surfaces_409(client: HailClient) -> None:
    captured: dict = {}

    def _handler(request: httpx.Request) -> httpx.Response:
        captured["body"] = request.read().decode("utf-8")
        return httpx.Response(
            409, json={"detail": "a contact with that phone or email already exists"}
        )

    respx.post(f"{_BASE_URL}/contacts").mock(side_effect=_handler)

    result = await tools.create_contact(
        client=client, name="Maya Chen", phone_e164="+14155551234"
    )

    body = httpx.Response(200, content=captured["body"]).json()
    assert body == {"name": "Maya Chen", "phone_e164": "+14155551234"}

    assert result == {"error": "a contact with that phone or email already exists"}


@respx.mock
async def test_create_contact_passes_extension(client: HailClient) -> None:
    captured: dict = {}

    def _handler(request: httpx.Request) -> httpx.Response:
        captured["body"] = request.read().decode("utf-8")
        return httpx.Response(
            201,
            json={
                "id": "4b8f3c1e-0000-0000-0000-000000000001",
                "kind": "manual",
                "name": "Support line",
                "phone_e164": None,
                "email": None,
                "extension": "800",
                "role": None,
            },
        )

    respx.post(f"{_BASE_URL}/contacts").mock(side_effect=_handler)
    result = await tools.create_contact(
        client=client, name="Support line", extension="800"
    )
    body = httpx.Response(200, content=captured["body"]).json()
    assert body == {"name": "Support line", "extension": "800"}
    assert result["extension"] == "800"


# --------------------------------------------------------------------------- #
# Error mapping
# --------------------------------------------------------------------------- #


@respx.mock
async def test_api_error_mapping_401(client: HailClient) -> None:
    respx.post(f"{_BASE_URL}/calls").mock(
        return_value=httpx.Response(401, json={"detail": "bad key"})
    )
    result = await tools.place_call(
        client=client, recipient_consent=True, to="+14155559999", system_prompt="x"
    )
    assert result == {"error": "auth failed: token rejected by Hail API"}


@respx.mock
async def test_api_error_mapping_404(client: HailClient) -> None:
    cid = str(uuid4())
    respx.get(f"{_BASE_URL}/calls/{cid}").mock(
        return_value=httpx.Response(404, json={"detail": "call not found"})
    )
    result = await tools.get_call(client=client, call_id=cid)
    # Generic "resource not found" — the same mapping serves /calls,
    # /emails, /email-domains. Specific resource type is in the request.
    assert result == {"error": "resource not found"}


@respx.mock
async def test_api_error_mapping_422(client: HailClient) -> None:
    respx.post(f"{_BASE_URL}/calls").mock(
        return_value=httpx.Response(422, json={"detail": "phone number not registered"})
    )
    result = await tools.place_call(
        client=client,
        recipient_consent=True,
        to="+14155559999",
        system_prompt="x",
        from_="+14155550000",
    )
    assert result == {"error": "phone number not registered"}


@respx.mock
async def test_api_error_mapping_5xx(client: HailClient) -> None:
    # 502/504 take the generic "hail upstream error: <code>" branch —
    # the body is provider noise the agent can't act on.
    respx.get(f"{_BASE_URL}/events").mock(
        return_value=httpx.Response(502, text="upstream down")
    )
    result = await tools.get_events(client=client)
    assert result == {"error": "hail upstream error: 502"}


@respx.mock
async def test_api_error_mapping_429_includes_retry_after(client: HailClient) -> None:
    # The API's 429 detail says "retry after the Retry-After header", which
    # the agent cannot see — the wait must be in the message itself.
    respx.get(f"{_BASE_URL}/events").mock(
        return_value=httpx.Response(
            429,
            json={"detail": "Rate limit exceeded."},
            headers={"Retry-After": "42"},
        )
    )
    result = await tools.get_events(client=client)
    assert result == {
        "error": "hail api error 429: Rate limit exceeded. (retry after 42 seconds)"
    }


@respx.mock
async def test_api_error_mapping_429_http_date_retry_after_is_not_echoed(
    client: HailClient,
) -> None:
    # Retry-After may be an HTTP-date (a proxy or CDN in front of the API);
    # echoing it as "<date> seconds" would mislead the agent.
    respx.get(f"{_BASE_URL}/events").mock(
        return_value=httpx.Response(
            429,
            json={"detail": "Rate limit exceeded."},
            headers={"Retry-After": "Wed, 21 Oct 2026 07:28:00 GMT"},
        )
    )
    result = await tools.get_events(client=client)
    assert result == {"error": "hail api error 429: Rate limit exceeded."}


@respx.mock
async def test_api_error_mapping_429_without_retry_after_keeps_detail(
    client: HailClient,
) -> None:
    respx.get(f"{_BASE_URL}/events").mock(
        return_value=httpx.Response(429, json={"detail": "slow down"})
    )
    result = await tools.get_events(client=client)
    assert result == {"error": "hail api error 429: slow down"}


@respx.mock
async def test_place_call_422_surfaces_the_message_not_the_list(
    client: HailClient,
) -> None:
    """A validation 422 (a list of {loc, msg, type}) reaches the agent as its
    sentences, so it can act on the next step they name."""
    msg = (
        "Calls need a phone number of your own that can place calls. "
        "Get one at https://hail.so/console/numbers, then place the call again."
    )
    respx.post(f"{_BASE_URL}/calls").mock(
        return_value=httpx.Response(
            422,
            json={
                "detail": [{"loc": ["body", "from"], "msg": msg, "type": "value_error"}]
            },
        )
    )
    result = await tools.place_call(
        client=client, recipient_consent=True, to="+14155559999", system_prompt="x"
    )
    assert result["error"] == f"from: {msg}"


@respx.mock
async def test_schema_422_keeps_the_field_it_names(client: HailClient) -> None:
    """A stock schema error ("Field required") says which field it is about."""
    respx.post(f"{_BASE_URL}/calls").mock(
        return_value=httpx.Response(
            422,
            json={
                "detail": [
                    {"loc": ["body", "to"], "msg": "Field required", "type": "missing"}
                ]
            },
        )
    )
    result = await tools.place_call(
        client=client, recipient_consent=True, to="+14155559999", system_prompt="x"
    )
    assert result["error"] == "to: Field required"


@respx.mock
async def test_api_error_mapping_503_surfaces_detail(client: HailClient) -> None:
    # 503 is reserved for "operator-configurable preconditions failed"
    # (e.g. hail-mail prefixes unset, pool exhausted). The detail tells
    # the agent which knob to turn, so we surface it verbatim.
    respx.post(f"{_BASE_URL}/calls").mock(
        return_value=httpx.Response(
            503, json={"detail": "shared call line pool exhausted; try again shortly"}
        )
    )
    result = await tools.place_call(
        client=client, recipient_consent=True, to="+14155559999", system_prompt="x"
    )
    assert "pool exhausted" in result["error"]


@respx.mock
async def test_api_error_mapping_409_idempotency(client: HailClient) -> None:
    respx.post(f"{_BASE_URL}/calls").mock(
        return_value=httpx.Response(
            409, json={"detail": "Idempotency-Key reused with different payload"}
        )
    )
    result = await tools.place_call(
        client=client, recipient_consent=True, to="+14155559999", system_prompt="x"
    )
    assert "error" in result
    assert "Idempotency-Key" in result["error"]


# --------------------------------------------------------------------------- #
# list_email_domains / whoami — the two discovery tools an agent calls
# before it can address mail as a person.
# --------------------------------------------------------------------------- #


def _email_domain(domain: str = "acme.com", kind: str = "custom") -> dict:
    return {
        "id": str(uuid4()),
        "organization_id": str(uuid4()),
        "kind": kind,
        "domain": domain,
        "local_prefix_workspace": None,
        "local_prefix_name": None,
        "local_prefix_user": None,
        "local_prefix_org": None,
        "verification_status": "verified",
        "dns_records": [],
        "mail_from_domain": None,
        "mail_from_status": None,
        "provider": "ses",
        "verified_at": "2026-01-01T00:00:00Z",
        "inbound_enabled": False,
        "forward_to": None,
        "forward_rate_per_hour": None,
        "created_at": "2026-01-01T00:00:00Z",
        "updated_at": "2026-01-01T00:00:00Z",
    }


@respx.mock
async def test_list_email_domains_surfaces_default_from(client: HailClient) -> None:
    captured: dict = {}

    def _handler(request: httpx.Request) -> httpx.Response:
        captured["url"] = str(request.url)
        return httpx.Response(
            200,
            json={
                "items": [_email_domain()],
                "next_cursor": None,
                "default_from": "noreply@acme.com",
            },
        )

    respx.get(f"{_BASE_URL}/email-domains").mock(side_effect=_handler)

    result = await tools.list_email_domains(client=client)
    assert "error" not in result, result
    assert result["items"][0]["domain"] == "acme.com"
    assert result["default_from"] == "noreply@acme.com"
    assert captured["url"] == f"{_BASE_URL}/email-domains"


@respx.mock
async def test_list_email_domains_null_default_from_on_ambiguity(
    client: HailClient,
) -> None:
    """Null is the signal that send_email needs an explicit from_."""
    respx.get(f"{_BASE_URL}/email-domains").mock(
        return_value=httpx.Response(
            200,
            json={
                "items": [_email_domain(), _email_domain("mail.acme.io")],
                "next_cursor": None,
                "default_from": None,
            },
        )
    )

    result = await tools.list_email_domains(client=client)
    assert "error" not in result, result
    assert result["default_from"] is None


@respx.mock
async def test_whoami_returns_the_caller_email(client: HailClient) -> None:
    captured: dict = {}

    def _handler(request: httpx.Request) -> httpx.Response:
        captured["url"] = str(request.url)
        return httpx.Response(
            200,
            json={
                "auth_kind": "apikey",
                "organization_id": str(uuid4()),
                "user_id": str(uuid4()),
                "email": "sarah@acme.test",
                "name": "Sarah Chen",
            },
        )

    respx.get(f"{_BASE_URL}/whoami").mock(side_effect=_handler)

    result = await tools.whoami(client=client)
    assert "error" not in result, result
    assert result["email"] == "sarah@acme.test"
    assert captured["url"] == f"{_BASE_URL}/whoami"


@respx.mock
async def test_whoami_has_no_human_on_a_shared_key(client: HailClient) -> None:
    respx.get(f"{_BASE_URL}/whoami").mock(
        return_value=httpx.Response(
            200,
            json={
                "auth_kind": "shared",
                "organization_id": str(uuid4()),
                "user_id": None,
                "email": None,
                "name": None,
            },
        )
    )

    result = await tools.whoami(client=client)
    assert "error" not in result, result
    assert result["email"] is None
    assert result["auth_kind"] == "shared"


@respx.mock
async def test_whoami_maps_api_errors(client: HailClient) -> None:
    respx.get(f"{_BASE_URL}/whoami").mock(
        return_value=httpx.Response(401, json={"detail": "invalid api key"})
    )

    result = await tools.whoami(client=client)
    assert "auth failed" in result["error"]


# --------------------------------------------------------------------------- #
# quote_numbers / list_numbers / get_number / release_number
# --------------------------------------------------------------------------- #


def _number_response(number_id: str | None = None, e164: str = "+14155550100") -> dict:
    return {
        "id": number_id or str(uuid4()),
        "e164": e164,
        "country_code": "US",
        "number_type": "local",
        "capabilities": ["voice", "sms"],
        "provisioning_state": "active",
        "is_dedicated": True,
        "voice_agent_id": None,
        "sms_agent_id": None,
        "inbound_registered": False,
    }


def _offer(readiness: str = "ready") -> dict:
    return {
        "e164": "+14155550100",
        "country_code": "US",
        "number_type": "local",
        "capabilities": ["voice", "sms"],
        "monthly_cents": 115,
        "setup_cents": 0,
        "currency": "USD",
        "readiness": readiness,
        "regulatory_friction": "none",
        "requirements": [],
        "quote_id": str(uuid4()),
    }


def _quotes_response() -> dict:
    offer = _offer()
    return {
        "offers": [offer],
        "recommended_quote_id": offer["quote_id"],
        "incomplete": False,
        "expires_at": "2026-10-09T12:10:00+00:00",
    }


@respx.mock
async def test_quote_numbers_posts_body_and_returns_offers(
    client: HailClient, tools_by_name
) -> None:
    captured: dict = {}

    def _handler(request: httpx.Request) -> httpx.Response:
        captured["body"] = json.loads(request.read())
        return httpx.Response(200, json=_quotes_response())

    respx.post(f"{_BASE_URL}/numbers/quotes").mock(side_effect=_handler)

    result = await tools.quote_numbers(
        client=client, country_code="us", capabilities=["voice"], number_type="local"
    )

    assert captured["body"] == {
        "country_code": "US",
        "number_type": "local",
        "capabilities": ["voice"],
    }
    assert result["offers"][0]["monthly_cents"] == 115
    assert result["offers"][0]["readiness"] == "ready"
    # Agents never learn which carrier backs an offer.
    assert "provider" not in result["offers"][0]
    assert "verification_id" not in result["offers"][0]
    assert "address_id" not in result["offers"][0]
    assert "unavailable_providers" not in result
    assert result["recommended_quote_id"] == result["offers"][0]["quote_id"]
    assert result["offers"][0]["paperwork"] is None
    validator = Draft202012Validator(tools_by_name["quote_numbers"].output_schema)
    assert validator.is_valid(result)
    assert not validator.is_valid(
        {**result, "offers": [{**result["offers"][0], "paperwork": []}]}
    )


@respx.mock
async def test_quote_numbers_keeps_verification_and_incomplete(
    client: HailClient,
) -> None:
    body = _quotes_response()
    verification = {
        "id": str(uuid4()),
        "state": "submitted",
        "subject_type": "person",
        "subject_name": "Ada Lovelace",
        "held_cents": 0,
    }
    body["offers"][0]["verification"] = verification
    body["offers"][0]["verifications"] = [verification]
    body["offers"][0]["subject_types"] = ["business", "person"]
    body["offers"][0]["approvals"] = {"person": {"row_id": str(uuid4())}}
    body["offers"][0]["verification_id"] = "BU123"
    body["unavailable_providers"] = ["telnyx"]
    body["incomplete"] = True
    respx.post(f"{_BASE_URL}/numbers/quotes").mock(
        return_value=httpx.Response(200, json=body)
    )

    result = await tools.quote_numbers(client=client, country_code="US")

    # Hail's own verification is kept; the carrier's id and names are not.
    assert result["offers"][0]["verification"] == verification
    assert result["offers"][0]["verifications"] == [verification]
    assert result["offers"][0]["subject_types"] == ["business", "person"]
    assert "verification_id" not in result["offers"][0]
    assert "approvals" not in result["offers"][0]
    assert result["incomplete"] is True
    assert "unavailable_providers" not in result


@respx.mock
async def test_quote_numbers_omits_number_type_when_none(client: HailClient) -> None:
    route = respx.post(f"{_BASE_URL}/numbers/quotes").mock(
        return_value=httpx.Response(200, json=_quotes_response())
    )
    await tools.quote_numbers(client=client, country_code="US")
    body = json.loads(route.calls[0].request.read())
    assert body == {
        "country_code": "US",
        "capabilities": ["voice", "sms"],
    }


@respx.mock
async def test_quote_numbers_sends_area_code(client: HailClient) -> None:
    route = respx.post(f"{_BASE_URL}/numbers/quotes").mock(
        return_value=httpx.Response(200, json=_quotes_response())
    )
    await tools.quote_numbers(client=client, country_code="US", area_code="480")
    body = json.loads(route.calls[0].request.read())
    assert body["area_code"] == "480"


@respx.mock
async def test_quote_numbers_sends_city_and_region(client: HailClient) -> None:
    route = respx.post(f"{_BASE_URL}/numbers/quotes").mock(
        return_value=httpx.Response(200, json=_quotes_response())
    )
    await tools.quote_numbers(
        client=client, country_code="US", city="Phoenix", region="AZ"
    )
    body = json.loads(route.calls[0].request.read())
    assert (body["city"], body["region"]) == ("Phoenix", "AZ")


@respx.mock
@pytest.mark.parametrize(
    "search",
    [
        {"contains": "777"},
        {"ends_with": "2026", "area_code": "415"},
        {"e164": "+14155550123"},
    ],
)
async def test_quote_numbers_sends_digit_search(
    client: HailClient, search: dict
) -> None:
    route = respx.post(f"{_BASE_URL}/numbers/quotes").mock(
        return_value=httpx.Response(200, json=_quotes_response())
    )
    await tools.quote_numbers(client=client, country_code="US", **search)
    body = json.loads(route.calls[0].request.read())
    assert {k: body[k] for k in search} == search


@pytest.mark.parametrize(
    "kwargs",
    [
        {"country_code": "USA"},
        {"country_code": "US", "capabilities": []},
        {"country_code": "US", "capabilities": ["fax"]},
        {"country_code": "US", "area_code": "4-80"},
        {"country_code": "US", "region": "AZ"},
        {"country_code": "US", "contains": "7"},
        {"country_code": "US", "ends_with": "20-26"},
        {"country_code": "US", "contains": "77", "ends_with": "26"},
        {"country_code": "US", "e164": "+447911123456"},
        {"country_code": "US", "e164": "+14155550123", "city": "Austin"},
        {"country_code": "US", "e164": "+999123456"},
        {"country_code": "GB", "area_code": "20", "contains": "777"},
    ],
)
async def test_quote_numbers_validation_errors_surface(
    client: HailClient, kwargs: dict
) -> None:
    # No route mocked: a request escaping local validation would fail.
    result = await tools.quote_numbers(client=client, **kwargs)
    assert set(result) == {"error"}
    assert result["error"]


@respx.mock
@pytest.mark.parametrize(
    ("status", "expected"),
    [
        (404, "resource not found"),
        (409, "conflict detail"),
        (422, "conflict detail"),
    ],
)
async def test_quote_numbers_maps_api_errors(
    client: HailClient, status: int, expected: str
) -> None:
    respx.post(f"{_BASE_URL}/numbers/quotes").mock(
        return_value=httpx.Response(status, json={"detail": "conflict detail"})
    )
    result = await tools.quote_numbers(client=client, country_code="US")
    assert result == {"error": expected}


# --------------------------------------------------------------------------- #
# acquire_number
# --------------------------------------------------------------------------- #

_ACQUIRE_ARGS = {
    "quote_id": "8b1f0c2e-0000-4000-8000-000000000001",
    "country_code": "us",
    "number_type": "local",
    "confirm_total_cents": 165,
}


@respx.mock
async def test_acquire_number_sends_expected_total_and_returns_number_and_key(
    client: HailClient,
) -> None:
    captured: dict = {}

    def _handler(request: httpx.Request) -> httpx.Response:
        captured["body"] = json.loads(request.read())
        captured["key"] = request.headers.get("idempotency-key")
        return httpx.Response(201, json=_number_response())

    respx.post(f"{_BASE_URL}/numbers").mock(side_effect=_handler)

    result = await tools.acquire_number(client=client, **_ACQUIRE_ARGS)

    assert captured["body"] == {
        "quote_id": _ACQUIRE_ARGS["quote_id"],
        "country_code": "US",
        "number_type": "local",
        "expected_total_cents": 165,
    }
    assert _UUID_RE.match(captured["key"])
    assert result["e164"] == "+14155550100"
    assert "provider" not in result
    assert result["idempotency_key"] == captured["key"]


@respx.mock
async def test_acquire_number_sends_subject_type(client: HailClient) -> None:
    captured: dict = {}

    def _handler(request: httpx.Request) -> httpx.Response:
        captured["body"] = json.loads(request.read())
        return httpx.Response(
            201, json={**_number_response(), "subject_type": "business"}
        )

    respx.post(f"{_BASE_URL}/numbers").mock(side_effect=_handler)
    result = await tools.acquire_number(
        client=client, subject_type="business", **_ACQUIRE_ARGS
    )
    assert captured["body"]["subject_type"] == "business"
    assert result["subject_type"] == "business"
    result = await tools.acquire_number(
        client=client, subject_type="company", **_ACQUIRE_ARGS
    )
    assert "ask the user" in result["error"]


@respx.mock
async def test_acquire_number_sends_verification_id(client: HailClient) -> None:
    captured: dict = {}
    vid = uuid4()

    def _handler(request: httpx.Request) -> httpx.Response:
        captured["body"] = json.loads(request.read())
        return httpx.Response(
            201,
            json={
                **_number_response(),
                "subject_type": "person",
                "verification_id": str(vid),
                "subject_name": "Ada Lovelace",
            },
        )

    route = respx.post(f"{_BASE_URL}/numbers").mock(side_effect=_handler)
    result = await tools.acquire_number(
        client=client, verification_id=str(vid).upper(), **_ACQUIRE_ARGS
    )
    assert captured["body"]["verification_id"] == str(vid)
    assert result["verification_id"] == str(vid)
    assert result["subject_name"] == "Ada Lovelace"
    calls = route.call_count
    result = await tools.acquire_number(
        client=client, verification_id="Ada Lovelace", **_ACQUIRE_ARGS
    )
    # Never echoed, and nothing is sent.
    assert result == {"error": "verification_id must be a UUID"}
    assert route.call_count == calls


@respx.mock
async def test_acquire_number_propagates_explicit_idempotency_key(
    client: HailClient,
) -> None:
    captured: dict = {}

    def _handler(request: httpx.Request) -> httpx.Response:
        captured["key"] = request.headers.get("idempotency-key")
        return httpx.Response(201, json=_number_response())

    respx.post(f"{_BASE_URL}/numbers").mock(side_effect=_handler)

    result = await tools.acquire_number(
        client=client, idempotency_key="buy-once-1", **_ACQUIRE_ARGS
    )

    assert captured["key"] == "buy-once-1"
    assert result["idempotency_key"] == "buy-once-1"


@respx.mock
async def test_acquire_number_timeout_returns_key_and_sends_one_request(
    client: HailClient,
) -> None:
    route = respx.post(f"{_BASE_URL}/numbers").mock(
        side_effect=httpx.ReadTimeout("slow")
    )
    result = await tools.acquire_number(
        client=client, idempotency_key="buy-once-2", **_ACQUIRE_ARGS
    )
    assert route.call_count == 1
    assert result["idempotency_key"] == "buy-once-2"
    assert "request timed out; the purchase may have completed" in result["error"]
    assert "list_numbers" in result["error"]
    assert "Do not request a new quote" in result["error"]


@respx.mock
async def test_acquire_number_timeout_returns_generated_key(
    client: HailClient,
) -> None:
    respx.post(f"{_BASE_URL}/numbers").mock(side_effect=httpx.ReadTimeout("slow"))
    result = await tools.acquire_number(client=client, **_ACQUIRE_ARGS)
    assert _UUID_RE.match(result["idempotency_key"])


@respx.mock
async def test_acquire_number_4xx_returns_no_key(client: HailClient) -> None:
    # The API caches a 4xx under the key; a retry with it replays the failure.
    respx.post(f"{_BASE_URL}/numbers").mock(
        return_value=httpx.Response(409, json={"detail": "Quote expired"})
    )
    result = await tools.acquire_number(
        client=client, idempotency_key="k-409", **_ACQUIRE_ARGS
    )
    assert result == {"error": "Quote expired"}


@respx.mock
@pytest.mark.parametrize("status", [429, 500, 503])
async def test_acquire_number_retryable_error_returns_the_key(
    client: HailClient, status: int
) -> None:
    # Nothing is cached under the key for these; the same key may be retried.
    respx.post(f"{_BASE_URL}/numbers").mock(
        return_value=httpx.Response(status, json={"detail": "later"})
    )
    result = await tools.acquire_number(
        client=client, idempotency_key="k-retry", **_ACQUIRE_ARGS
    )
    assert "error" in result
    assert result["idempotency_key"] == "k-retry"


@respx.mock
async def test_acquire_number_retry_reuses_key_and_quote(client: HailClient) -> None:
    seen: list[tuple[str | None, dict]] = []

    def _handler(request: httpx.Request) -> httpx.Response:
        seen.append(
            (request.headers.get("idempotency-key"), json.loads(request.read()))
        )
        if len(seen) == 1:
            raise httpx.ReadTimeout("slow")
        return httpx.Response(201, json=_number_response())

    respx.post(f"{_BASE_URL}/numbers").mock(side_effect=_handler)
    first = await tools.acquire_number(client=client, **_ACQUIRE_ARGS)
    second = await tools.acquire_number(
        client=client, idempotency_key=first["idempotency_key"], **_ACQUIRE_ARGS
    )
    assert second["e164"] == "+14155550100"
    assert seen[0][0] == seen[1][0] == first["idempotency_key"]
    assert seen[0][1]["quote_id"] == seen[1][1]["quote_id"]


_NO_FUNDS = (
    "insufficient credits; add at least $1.65 (setup and the first month "
    "cost $1.65 from credits); top up at https://hail.so/console/billing"
)
_PRICE_DIFFERS = (
    "price differs from your expected total: the quote is $1.65 "
    "($1.15 monthly + $0.50 setup); request a new quote"
)


@respx.mock
@pytest.mark.parametrize(
    ("status", "detail", "expected"),
    [
        (402, _NO_FUNDS, f"hail api error 402: {_NO_FUNDS}"),
        (409, _PRICE_DIFFERS, _PRICE_DIFFERS),
        (
            409,
            "Quote expired; refresh number offers",
            "Quote expired; refresh number offers",
        ),
        (422, "Complete verification first", "Complete verification first"),
    ],
)
async def test_acquire_number_maps_api_errors(
    client: HailClient, status: int, detail: str, expected: str
) -> None:
    respx.post(f"{_BASE_URL}/numbers").mock(
        return_value=httpx.Response(status, json={"detail": detail})
    )
    result = await tools.acquire_number(client=client, **_ACQUIRE_ARGS)
    assert result == {"error": expected}


@pytest.mark.parametrize(
    "override",
    [
        {"confirm_total_cents": -1},
        {"country_code": "USA"},
        {"number_type": "satellite"},
        {"quote_id": "not-a-uuid"},
    ],
)
async def test_acquire_number_validation_errors_make_no_request(
    client: HailClient, override: dict
) -> None:
    # No route mocked: a request escaping local validation would fail.
    result = await tools.acquire_number(client=client, **{**_ACQUIRE_ARGS, **override})
    assert set(result) == {"error"}
    assert result["error"]


async def test_acquire_number_requires_confirm_total_cents_in_the_tool_schema(
    monkeypatch,
) -> None:
    import importlib

    from mcp.server.mcpserver.exceptions import ToolError

    monkeypatch.setattr("hailhq.core.config.settings.hail_auth_url", "")
    monkeypatch.setattr("hailhq.core.config.settings.hail_api_key", "hl_live_test")
    import hailhq.mcp.server as srv

    srv = importlib.reload(srv)
    tool = next(t for t in await srv.mcp_app.list_tools() if t.name == "acquire_number")
    assert set(tool.input_schema["required"]) == {
        "quote_id",
        "country_code",
        "number_type",
        "confirm_total_cents",
    }
    assert tool.input_schema["properties"]["confirm_total_cents"]["type"] == "integer"
    args = {k: v for k, v in _ACQUIRE_ARGS.items() if k != "confirm_total_cents"}
    with pytest.raises(ToolError):
        await srv.mcp_app.call_tool("acquire_number", args)


@respx.mock
async def test_list_number_regions_returns_the_api_list(client: HailClient) -> None:
    region = {"country_code": "US", "code": "AZ", "name": "Arizona"}
    respx.get(f"{_BASE_URL}/numbers/regions").mock(
        return_value=httpx.Response(200, json={"regions": [region]})
    )
    assert await tools.list_number_regions(client=client) == {"regions": [region]}


@respx.mock
async def test_find_number_places_sends_the_search(
    client: HailClient, tools_by_name
) -> None:
    place = {"city": "New York", "region": "NY", "label": "New York, NY, USA"}
    route = respx.get(f"{_BASE_URL}/numbers/places").mock(
        return_value=httpx.Response(200, json={"places": [place], "incomplete": False})
    )
    result = await tools.find_number_places(
        client=client,
        country_code="US",
        query="nyc",
        capabilities=["voice", "voice", "sms"],
    )
    assert result == {"places": [place], "incomplete": False}
    params = route.calls[0].request.url.params
    assert params["country_code"] == "US"
    assert params["query"] == "nyc"
    # Local numbers only; repeats are sent once.
    assert "number_type" not in params
    assert params.get_list("capabilities") == ["voice", "sms"]
    schema = tools_by_name["find_number_places"].output_schema
    assert Draft202012Validator(schema).is_valid(result)
    assert set(result) == set(schema["anyOf"][0]["properties"])


@respx.mock
async def test_find_number_places_passes_on_incomplete(client: HailClient) -> None:
    route = respx.get(f"{_BASE_URL}/numbers/places").mock(
        return_value=httpx.Response(200, json={"places": [], "incomplete": True})
    )
    result = await tools.find_number_places(
        client=client, country_code="GB", query="manchester"
    )
    assert result == {"places": [], "incomplete": True}
    assert "capabilities" not in route.calls[0].request.url.params


async def test_find_number_places_tool_counts_repeated_capabilities_once(
    monkeypatch,
) -> None:
    monkeypatch.setattr("hailhq.core.config.settings.hail_auth_url", "")
    monkeypatch.setattr("hailhq.core.config.settings.hail_api_key", "hl_live_test")
    # Imported here: building the app at import needs the auth settings above.
    import hailhq.mcp.server as srv

    srv = importlib.reload(srv)
    seen = {}

    async def fake(self, **kw):
        seen.update(kw)
        return {"places": [], "incomplete": False}

    monkeypatch.setattr("hailhq.mcp.hail_client.HailClient.find_number_places", fake)
    await srv.mcp_app.call_tool(
        "find_number_places",
        {
            "country_code": "US",
            "query": "nyc",
            "capabilities": ["voice", "voice", "sms"],
        },
    )
    assert seen["capabilities"] == ["voice", "sms"]


@respx.mock
async def test_find_number_places_maps_api_errors(client: HailClient) -> None:
    detail = [
        {
            "loc": ["query", "country_code"],
            "msg": "we don't offer local numbers in ZZ yet",
            "type": "value_error",
        }
    ]
    respx.get(f"{_BASE_URL}/numbers/places").mock(
        return_value=httpx.Response(422, json={"detail": detail})
    )
    result = await tools.find_number_places(
        client=client, country_code="ZZ", query="nyc"
    )
    assert "error" in result
    assert "ZZ" in result["error"]


@respx.mock
async def test_list_numbers_sends_limit_and_cursor(client: HailClient) -> None:
    n = _number_response()
    route = respx.get(f"{_BASE_URL}/numbers").mock(
        return_value=httpx.Response(200, json={"items": [n], "next_cursor": "abc"})
    )
    result = await tools.list_numbers(client=client, limit=5, cursor="zzz")
    params = dict(route.calls[0].request.url.params)
    assert params == {"limit": "5", "cursor": "zzz"}
    assert result["next_cursor"] == "abc"
    assert result["items"][0]["e164"] == "+14155550100"
    assert "provider" not in result["items"][0]


@respx.mock
async def test_list_numbers_omits_cursor_by_default(client: HailClient) -> None:
    route = respx.get(f"{_BASE_URL}/numbers").mock(
        return_value=httpx.Response(200, json={"items": [], "next_cursor": None})
    )
    result = await tools.list_numbers(client=client)
    assert dict(route.calls[0].request.url.params) == {"limit": "50"}
    assert result == {"items": [], "next_cursor": None}


@respx.mock
async def test_list_numbers_maps_422(client: HailClient) -> None:
    respx.get(f"{_BASE_URL}/numbers").mock(
        return_value=httpx.Response(422, json={"detail": "bad cursor"})
    )
    assert await tools.list_numbers(client=client, cursor="x") == {
        "error": "bad cursor"
    }


@respx.mock
async def test_get_number_returns_row(client: HailClient) -> None:
    nid = str(uuid4())
    respx.get(f"{_BASE_URL}/numbers/{nid}").mock(
        return_value=httpx.Response(200, json=_number_response(nid))
    )
    result = await tools.get_number(client=client, number_id=nid)
    assert result["id"] == nid
    assert result["provisioning_state"] == "active"
    assert "provider" not in result
    assert "messaging_service_sid" not in result


@respx.mock
async def test_get_number_maps_404(client: HailClient) -> None:
    nid = str(uuid4())
    respx.get(f"{_BASE_URL}/numbers/{nid}").mock(
        return_value=httpx.Response(404, json={"detail": "no"})
    )
    assert await tools.get_number(client=client, number_id=nid) == {
        "error": "resource not found"
    }


@respx.mock
async def test_release_number_mismatch_makes_no_delete(client: HailClient) -> None:
    nid = str(uuid4())
    respx.get(f"{_BASE_URL}/numbers/{nid}").mock(
        return_value=httpx.Response(200, json=_number_response(nid, "+14155550100"))
    )
    delete = respx.delete(f"{_BASE_URL}/numbers/{nid}").mock(
        return_value=httpx.Response(204)
    )
    result = await tools.release_number(
        client=client, number_id=nid, confirm_e164="+14155550199"
    )
    assert "error" in result
    assert "+14155550100" in result["error"]
    assert delete.call_count == 0


@respx.mock
async def test_release_number_match_deletes(client: HailClient) -> None:
    nid = str(uuid4())
    respx.get(f"{_BASE_URL}/numbers/{nid}").mock(
        return_value=httpx.Response(200, json=_number_response(nid, "+14155550100"))
    )
    delete = respx.delete(f"{_BASE_URL}/numbers/{nid}").mock(
        return_value=httpx.Response(204)
    )
    result = await tools.release_number(
        client=client, number_id=nid, confirm_e164=" +1 415 555 0100 "
    )
    assert result == {"released": True, "number_id": nid, "e164": "+14155550100"}
    assert delete.call_count == 1


@respx.mock
@pytest.mark.parametrize(
    ("status", "expected"),
    [(404, "resource not found"), (500, "hail upstream error: 500")],
)
async def test_release_number_get_failure_makes_no_delete(
    client: HailClient, status: int, expected: str
) -> None:
    nid = str(uuid4())
    respx.get(f"{_BASE_URL}/numbers/{nid}").mock(
        return_value=httpx.Response(status, json={"detail": "no"})
    )
    delete = respx.delete(f"{_BASE_URL}/numbers/{nid}").mock(
        return_value=httpx.Response(204)
    )
    result = await tools.release_number(
        client=client, number_id=nid, confirm_e164="+14155550100"
    )
    assert result == {"error": expected}
    assert delete.call_count == 0


@respx.mock
async def test_release_number_failed_order_reports_dismissed(
    client: HailClient,
) -> None:
    nid = str(uuid4())
    body = _number_response(nid, "+14155550100")
    body["provisioning_state"] = "failed"
    respx.get(f"{_BASE_URL}/numbers/{nid}").mock(
        return_value=httpx.Response(200, json=body)
    )
    delete = respx.delete(f"{_BASE_URL}/numbers/{nid}").mock(
        return_value=httpx.Response(204)
    )
    result = await tools.release_number(
        client=client, number_id=nid, confirm_e164="+14155550100"
    )
    assert result == {"dismissed": True, "number_id": nid, "e164": "+14155550100"}
    assert delete.call_count == 1


@respx.mock
async def test_release_number_maps_delete_409(client: HailClient) -> None:
    nid = str(uuid4())
    respx.get(f"{_BASE_URL}/numbers/{nid}").mock(
        return_value=httpx.Response(200, json=_number_response(nid))
    )
    respx.delete(f"{_BASE_URL}/numbers/{nid}").mock(
        return_value=httpx.Response(409, json={"detail": "order is pending"})
    )
    result = await tools.release_number(
        client=client, number_id=nid, confirm_e164="+14155550100"
    )
    assert result == {"error": "order is pending"}


# --------------------------------------------------------------------------- #
# get_agent / update_agent / delete_agent
# --------------------------------------------------------------------------- #


def _agent_response(agent_id: str | None = None, name: str = "Front desk") -> dict:
    return {
        "id": agent_id or str(uuid4()),
        "organization_id": str(uuid4()),
        "name": name,
        "system_prompt": "Answer politely.",
        "first_message": "Hello",
        "ai_disclosure": True,
        "ai_disclosure_line": None,
        "voice_config": {},
        "tools": None,
        "max_duration_seconds": None,
        "handover_max_duration_seconds": None,
        "voice_enabled": True,
        "sms_enabled": True,
        "status": "live",
        "handover_contacts": [],
        "created_at": "2026-10-09T00:00:00+00:00",
        "updated_at": "2026-10-09T00:00:00+00:00",
    }


@respx.mock
async def test_get_agent_returns_row(client: HailClient) -> None:
    aid = str(uuid4())
    respx.get(f"{_BASE_URL}/agents/{aid}").mock(
        return_value=httpx.Response(200, json=_agent_response(aid))
    )
    result = await tools.get_agent(client=client, agent_id=aid)
    assert result["id"] == aid
    assert result["name"] == "Front desk"


@respx.mock
async def test_get_agent_maps_404(client: HailClient) -> None:
    aid = str(uuid4())
    respx.get(f"{_BASE_URL}/agents/{aid}").mock(
        return_value=httpx.Response(404, json={"detail": "no"})
    )
    assert await tools.get_agent(client=client, agent_id=aid) == {
        "error": "resource not found"
    }


@respx.mock
async def test_update_agent_sends_only_given_fields(client: HailClient) -> None:
    aid = str(uuid4())
    route = respx.patch(f"{_BASE_URL}/agents/{aid}").mock(
        return_value=httpx.Response(200, json=_agent_response(aid, "New"))
    )
    result = await tools.update_agent(
        client=client, agent_id=aid, name="New", status="paused"
    )
    assert json.loads(route.calls[0].request.read()) == {
        "name": "New",
        "status": "paused",
    }
    assert result["name"] == "New"


@respx.mock
async def test_update_agent_folds_language_and_voice_into_voice_config(
    client: HailClient,
) -> None:
    aid = str(uuid4())
    route = respx.patch(f"{_BASE_URL}/agents/{aid}").mock(
        return_value=httpx.Response(200, json=_agent_response(aid))
    )
    await tools.update_agent(client=client, agent_id=aid, language="da", voice_id="v1")
    body = json.loads(route.calls[0].request.read())
    assert set(body) == {"voice_config"}
    assert body["voice_config"]["language"] == "da"
    assert body["voice_config"]["voice_id"] == "v1"


@respx.mock
@pytest.mark.parametrize(
    ("kwargs", "expected"),
    [
        (
            {"language": "da"},
            {"language": "da", "voice_id": "old-voice", "tts": "cartesia"},
        ),
        (
            {"voice_id": "v2"},
            {"language": "en", "voice_id": "v2", "tts": "cartesia"},
        ),
    ],
)
async def test_update_agent_one_voice_value_keeps_the_other(
    client: HailClient, kwargs: dict, expected: dict
) -> None:
    aid = str(uuid4())
    existing = _agent_response(aid)
    existing["voice_config"] = {
        "language": "en",
        "voice_id": "old-voice",
        "tts": "cartesia",
    }
    get = respx.get(f"{_BASE_URL}/agents/{aid}").mock(
        return_value=httpx.Response(200, json=existing)
    )
    patch = respx.patch(f"{_BASE_URL}/agents/{aid}").mock(
        return_value=httpx.Response(200, json=_agent_response(aid))
    )
    await tools.update_agent(client=client, agent_id=aid, **kwargs)
    assert get.call_count == 1
    assert json.loads(patch.calls[0].request.read()) == {"voice_config": expected}


@respx.mock
async def test_update_agent_both_voice_values_make_no_get(client: HailClient) -> None:
    aid = str(uuid4())
    get = respx.get(f"{_BASE_URL}/agents/{aid}").mock(
        return_value=httpx.Response(200, json=_agent_response(aid))
    )
    patch = respx.patch(f"{_BASE_URL}/agents/{aid}").mock(
        return_value=httpx.Response(200, json=_agent_response(aid))
    )
    await tools.update_agent(client=client, agent_id=aid, language="da", voice_id="v1")
    assert get.call_count == 0
    assert json.loads(patch.calls[0].request.read()) == {
        "voice_config": {"language": "da", "voice_id": "v1"}
    }


@respx.mock
async def test_update_agent_get_404_makes_no_patch(client: HailClient) -> None:
    aid = str(uuid4())
    respx.get(f"{_BASE_URL}/agents/{aid}").mock(
        return_value=httpx.Response(404, json={"detail": "no"})
    )
    patch = respx.patch(f"{_BASE_URL}/agents/{aid}").mock(
        return_value=httpx.Response(200, json=_agent_response(aid))
    )
    result = await tools.update_agent(client=client, agent_id=aid, language="da")
    assert result == {"error": "resource not found"}
    assert patch.call_count == 0


@respx.mock
async def test_update_agent_clear_fields_send_explicit_null(
    client: HailClient,
) -> None:
    aid = str(uuid4())
    route = respx.patch(f"{_BASE_URL}/agents/{aid}").mock(
        return_value=httpx.Response(200, json=_agent_response(aid))
    )
    await tools.update_agent(
        client=client,
        agent_id=aid,
        clear_fields=[
            "first_message",
            "max_duration_seconds",
            "handover_max_duration_seconds",
        ],
        voice_enabled=False,
    )
    assert json.loads(route.calls[0].request.read()) == {
        "first_message": None,
        "max_duration_seconds": None,
        "handover_max_duration_seconds": None,
        "voice_enabled": False,
    }


@respx.mock
async def test_update_agent_sends_handover_fields(client: HailClient) -> None:
    aid = str(uuid4())
    cid = str(uuid4())
    route = respx.patch(f"{_BASE_URL}/agents/{aid}").mock(
        return_value=httpx.Response(200, json=_agent_response(aid))
    )
    await tools.update_agent(
        client=client,
        agent_id=aid,
        handover_max_duration_seconds=600,
        handover_contacts=[{"contact_id": cid, "note": "billing"}],
    )
    assert json.loads(route.calls[0].request.read()) == {
        "handover_max_duration_seconds": 600,
        "handover_contacts": [{"contact_id": cid, "note": "billing"}],
    }


@respx.mock
async def test_update_agent_empty_handover_list_removes_all(
    client: HailClient,
) -> None:
    aid = str(uuid4())
    route = respx.patch(f"{_BASE_URL}/agents/{aid}").mock(
        return_value=httpx.Response(200, json=_agent_response(aid))
    )
    await tools.update_agent(client=client, agent_id=aid, handover_contacts=[])
    assert json.loads(route.calls[0].request.read()) == {"handover_contacts": []}


@respx.mock
async def test_update_agent_rejects_unknown_clear_field(client: HailClient) -> None:
    aid = str(uuid4())
    route = respx.patch(f"{_BASE_URL}/agents/{aid}").mock(
        return_value=httpx.Response(200, json=_agent_response(aid))
    )
    result = await tools.update_agent(
        client=client, agent_id=aid, clear_fields=["name"]
    )
    assert "error" in result
    assert "first_message" in result["error"]
    assert route.call_count == 0


@respx.mock
async def test_update_agent_rejects_set_and_clear_of_same_field(
    client: HailClient,
) -> None:
    aid = str(uuid4())
    route = respx.patch(f"{_BASE_URL}/agents/{aid}").mock(
        return_value=httpx.Response(200, json=_agent_response(aid))
    )
    result = await tools.update_agent(
        client=client,
        agent_id=aid,
        first_message="Hi",
        clear_fields=["first_message"],
    )
    assert "error" in result
    assert route.call_count == 0


@respx.mock
async def test_update_agent_validation_error_surfaces(client: HailClient) -> None:
    aid = str(uuid4())
    route = respx.patch(f"{_BASE_URL}/agents/{aid}").mock(
        return_value=httpx.Response(200, json=_agent_response(aid))
    )
    result = await tools.update_agent(client=client, agent_id=aid, status="sleeping")
    assert "error" in result
    assert route.call_count == 0


@respx.mock
@pytest.mark.parametrize(
    ("status", "expected"),
    [(404, "resource not found"), (409, "name taken"), (422, "name taken")],
)
async def test_update_agent_maps_api_errors(
    client: HailClient, status: int, expected: str
) -> None:
    aid = str(uuid4())
    respx.patch(f"{_BASE_URL}/agents/{aid}").mock(
        return_value=httpx.Response(status, json={"detail": "name taken"})
    )
    result = await tools.update_agent(client=client, agent_id=aid, name="X")
    assert result == {"error": expected}


@respx.mock
async def test_delete_agent_mismatch_makes_no_delete(client: HailClient) -> None:
    aid = str(uuid4())
    respx.get(f"{_BASE_URL}/agents/{aid}").mock(
        return_value=httpx.Response(200, json=_agent_response(aid, "Front desk"))
    )
    delete = respx.delete(f"{_BASE_URL}/agents/{aid}").mock(
        return_value=httpx.Response(204)
    )
    result = await tools.delete_agent(
        client=client, agent_id=aid, confirm_name="Back desk"
    )
    assert "error" in result
    assert "Front desk" in result["error"]
    assert delete.call_count == 0


@respx.mock
async def test_delete_agent_match_deletes(client: HailClient) -> None:
    aid = str(uuid4())
    respx.get(f"{_BASE_URL}/agents/{aid}").mock(
        return_value=httpx.Response(200, json=_agent_response(aid, "Front desk"))
    )
    delete = respx.delete(f"{_BASE_URL}/agents/{aid}").mock(
        return_value=httpx.Response(204)
    )
    result = await tools.delete_agent(
        client=client, agent_id=aid, confirm_name="Front desk"
    )
    assert result == {"deleted": True, "agent_id": aid, "name": "Front desk"}
    assert delete.call_count == 1


@respx.mock
@pytest.mark.parametrize(
    ("status", "expected"),
    [(404, "resource not found"), (500, "hail upstream error: 500")],
)
async def test_delete_agent_get_failure_makes_no_delete(
    client: HailClient, status: int, expected: str
) -> None:
    aid = str(uuid4())
    respx.get(f"{_BASE_URL}/agents/{aid}").mock(
        return_value=httpx.Response(status, json={"detail": "no"})
    )
    delete = respx.delete(f"{_BASE_URL}/agents/{aid}").mock(
        return_value=httpx.Response(204)
    )
    result = await tools.delete_agent(
        client=client, agent_id=aid, confirm_name="Front desk"
    )
    assert result == {"error": expected}
    assert delete.call_count == 0


@respx.mock
async def test_delete_agent_maps_delete_409(client: HailClient) -> None:
    aid = str(uuid4())
    respx.get(f"{_BASE_URL}/agents/{aid}").mock(
        return_value=httpx.Response(200, json=_agent_response(aid, "Front desk"))
    )
    respx.delete(f"{_BASE_URL}/agents/{aid}").mock(
        return_value=httpx.Response(409, json={"detail": "agent in use"})
    )
    result = await tools.delete_agent(
        client=client, agent_id=aid, confirm_name="Front desk"
    )
    assert result == {"error": "agent in use"}


async def test_route_email_domain_refuses_an_agent_with_a_clear(
    client: HailClient,
) -> None:
    result = await tools.route_email_domain(
        client=client,
        domain_id="11111111-1111-1111-1111-111111111111",
        email_agent_id="22222222-2222-2222-2222-222222222222",
        clear_agent=True,
    )
    assert result == {"error": "use email_agent_id or clear_agent, not both"}


@pytest.mark.parametrize(
    "kwargs,error",
    [
        (
            {"name_prefix": "sales", "remove_name": True},
            "use name_prefix or remove_name, not both",
        ),
        ({}, "nothing to change: give workspace_prefix, name_prefix or remove_name"),
    ],
)
async def test_set_hail_mail_address_refuses_bad_arguments(
    client: HailClient, kwargs: dict, error: str
) -> None:
    result = await tools.set_hail_mail_address(
        client=client, domain_id="11111111-1111-1111-1111-111111111111", **kwargs
    )
    assert result == {"error": error}


def _custom_domain(did: str, domain: str = "mail.example.com", kind: str = "custom"):
    now = "2026-12-10T00:00:00+00:00"
    return {
        "id": did,
        "organization_id": str(uuid4()),
        "kind": kind,
        "domain": domain,
        "local_prefix_workspace": None,
        "local_prefix_name": None,
        "verification_status": "pending",
        "dns_records": [
            {
                "type": "CNAME",
                "name": "a._domainkey.mail.example.com",
                "value": "a.dkim.example.net",
            }
        ],
        "mail_from_domain": None,
        "provider": "ses",
        "verified_at": None,
        "created_at": now,
        "updated_at": now,
    }


@respx.mock
async def test_add_email_domain_posts_a_custom_domain(client: HailClient) -> None:
    did = str(uuid4())
    post = respx.post(f"{_BASE_URL}/email-domains").mock(
        return_value=httpx.Response(201, json=_custom_domain(did))
    )
    result = await tools.add_email_domain(client=client, domain="mail.example.com")
    assert json.loads(post.calls.last.request.content) == {
        "kind": "custom",
        "domain": "mail.example.com",
    }
    assert result["id"] == did
    assert result["dns_records"][0]["type"] == "CNAME"


@respx.mock
async def test_check_email_domain_sends_the_domain(client: HailClient) -> None:
    route = respx.get(f"{_BASE_URL}/email-domains/check-domain").mock(
        return_value=httpx.Response(
            200,
            json={
                "domain": "example.com",
                "in_use": True,
                "existing_mx": ["mx.example.net"],
                "suggested_domain": "inbox.example.com",
            },
        )
    )
    result = await tools.check_email_domain(client=client, domain="example.com")
    assert route.calls.last.request.url.params["domain"] == "example.com"
    assert result["suggested_domain"] == "inbox.example.com"


@respx.mock
@pytest.mark.parametrize(
    ("kind", "confirm", "needle"),
    [
        ("custom", "other.example.com", "mail.example.com"),
        ("hail_mail", "mail.example.com", "Only a custom domain"),
    ],
    ids=["mismatch", "hail_mail"],
)
async def test_delete_email_domain_refuses_without_a_match(
    client: HailClient, kind: str, confirm: str, needle: str
) -> None:
    did = str(uuid4())
    respx.get(f"{_BASE_URL}/email-domains/{did}").mock(
        return_value=httpx.Response(200, json=_custom_domain(did, kind=kind))
    )
    delete = respx.delete(f"{_BASE_URL}/email-domains/{did}").mock(
        return_value=httpx.Response(204)
    )
    result = await tools.delete_email_domain(
        client=client, domain_id=did, confirm_domain=confirm
    )
    assert needle in result["error"]
    assert delete.call_count == 0


@respx.mock
async def test_delete_email_domain_match_deletes(client: HailClient) -> None:
    did = str(uuid4())
    respx.get(f"{_BASE_URL}/email-domains/{did}").mock(
        return_value=httpx.Response(200, json=_custom_domain(did))
    )
    delete = respx.delete(f"{_BASE_URL}/email-domains/{did}").mock(
        return_value=httpx.Response(204)
    )
    result = await tools.delete_email_domain(
        client=client, domain_id=did, confirm_domain="Mail.Example.com "
    )
    assert result == {"deleted": True, "domain_id": did, "domain": "mail.example.com"}
    assert delete.call_count == 1


@respx.mock
async def test_delete_email_domain_reports_a_domain_that_has_sent(
    client: HailClient,
) -> None:
    did = str(uuid4())
    respx.get(f"{_BASE_URL}/email-domains/{did}").mock(
        return_value=httpx.Response(200, json=_custom_domain(did))
    )
    respx.delete(f"{_BASE_URL}/email-domains/{did}").mock(
        return_value=httpx.Response(409, json={"detail": "domain has linked emails"})
    )
    result = await tools.delete_email_domain(
        client=client, domain_id=did, confirm_domain="mail.example.com"
    )
    assert result == {"error": "domain has linked emails"}


def _email_inbox(iid: str, did: str, name: str = "support", agent=None) -> dict:
    return {
        "id": iid,
        "email_domain_id": did,
        "name": name,
        "address": f"{name}@mail.example.com",
        "agent_id": agent,
        "agent_scope": "members",
        "created_at": "2026-12-01T00:00:00Z",
    }


@respx.mock
async def test_create_email_inbox_posts_the_body(client: HailClient) -> None:
    did, iid, aid = str(uuid4()), str(uuid4()), str(uuid4())
    route = respx.post(f"{_BASE_URL}/email-domains/{did}/inboxes").mock(
        return_value=httpx.Response(201, json=_email_inbox(iid, did, agent=aid))
    )
    result = await tools.create_email_inbox(
        client=client, domain_id=did, name="Support", agent_id=aid
    )
    assert result["address"] == "support@mail.example.com"
    assert json.loads(route.calls[0].request.content) == {
        "name": "support",
        "agent_id": aid,
        "agent_scope": "members",
    }


@respx.mock
async def test_create_email_inbox_reports_the_plan_limit(client: HailClient) -> None:
    did = str(uuid4())
    respx.post(f"{_BASE_URL}/email-domains/{did}/inboxes").mock(
        return_value=httpx.Response(403, json={"detail": "A bigger plan allows more."})
    )
    result = await tools.create_email_inbox(client=client, domain_id=did, name="ops")
    assert result == {"error": "hail api error 403: A bigger plan allows more."}


@respx.mock
async def test_update_email_inbox_clears_the_agent(client: HailClient) -> None:
    did, iid = str(uuid4()), str(uuid4())
    route = respx.patch(f"{_BASE_URL}/email-inboxes/{iid}").mock(
        return_value=httpx.Response(200, json=_email_inbox(iid, did))
    )
    result = await tools.update_email_inbox(
        client=client, inbox_id=iid, clear_agent=True
    )
    assert result["agent_id"] is None
    assert json.loads(route.calls[0].request.content) == {"agent_id": None}
    both = await tools.update_email_inbox(
        client=client, inbox_id=iid, agent_id=str(uuid4()), clear_agent=True
    )
    assert "not both" in both["error"]


@respx.mock
@pytest.mark.parametrize("confirm", ["billing", ""])
async def test_delete_email_inbox_refuses_without_a_match(
    client: HailClient, confirm: str
) -> None:
    did, iid = str(uuid4()), str(uuid4())
    respx.get(f"{_BASE_URL}/email-domains/{did}/inboxes").mock(
        return_value=httpx.Response(200, json={"items": [_email_inbox(iid, did)]})
    )
    delete = respx.delete(f"{_BASE_URL}/email-inboxes/{iid}").mock(
        return_value=httpx.Response(204)
    )
    result = await tools.delete_email_inbox(
        client=client, domain_id=did, inbox_id=iid, confirm_name=confirm
    )
    assert "Nothing was deleted" in result["error"]
    assert delete.call_count == 0


@respx.mock
async def test_delete_email_inbox_match_deletes(client: HailClient) -> None:
    did, iid = str(uuid4()), str(uuid4())
    respx.get(f"{_BASE_URL}/email-domains/{did}/inboxes").mock(
        return_value=httpx.Response(200, json={"items": [_email_inbox(iid, did)]})
    )
    delete = respx.delete(f"{_BASE_URL}/email-inboxes/{iid}").mock(
        return_value=httpx.Response(204)
    )
    result = await tools.delete_email_inbox(
        client=client, domain_id=did, inbox_id=iid, confirm_name=" Support"
    )
    assert result == {
        "deleted": True,
        "inbox_id": iid,
        "address": "support@mail.example.com",
    }
    assert delete.call_count == 1


# --------------------------------------------------------------------------- #
# Numbers bought once their registration is approved
# --------------------------------------------------------------------------- #

_PURCHASE = {
    "id": "8b1f0c2e-0000-4000-8000-000000000001",
    "e164": "+447700900001",
    "country_code": "GB",
    "number_type": "mobile",
    "locality": None,
    "region": None,
    "subject_type": "person",
    "agreed_cents": 250,
    "state": "waiting",
    "stopped_reason": None,
    "set_aside_cents": 0,
    "number_id": None,
    "created_at": "2026-12-23T00:00:00Z",
}
_PURCHASES_URL = f"{_BASE_URL}/numbers/pending-purchases"


@respx.mock
async def test_create_pending_purchase_sends_the_agreed_price(
    client: HailClient, tools_by_name, monkeypatch
) -> None:
    monkeypatch.setattr(tools.settings, "hail_base_url", "https://hail.example")
    route = respx.post(_PURCHASES_URL).mock(
        return_value=httpx.Response(201, json=_PURCHASE)
    )
    result = await tools.create_pending_purchase(
        client=client,
        quote_id=_PURCHASE["id"],
        subject_type="person",
        confirm_total_cents=250,
    )
    assert json.loads(route.calls.last.request.content) == {
        "quote_id": _PURCHASE["id"],
        "subject_type": "person",
        "expected_total_cents": 250,
    }
    assert result["register_url"] == (
        "https://hail.example/console/numbers?country=GB&type=mobile#get-number"
    )
    Draft202012Validator(
        tools_by_name["create_pending_purchase"].output_schema
    ).validate(result)


@respx.mock
async def test_create_pending_purchase_names_the_agent(client: HailClient) -> None:
    agent_id = "0f8fad5b-d9cb-469f-a165-70867728950e"
    route = respx.post(_PURCHASES_URL).mock(
        return_value=httpx.Response(
            201, json={**_PURCHASE, "connect_agent_id": agent_id}
        )
    )
    args = {
        "client": client,
        "quote_id": _PURCHASE["id"],
        "subject_type": "person",
        "confirm_total_cents": 250,
    }
    result = await tools.create_pending_purchase(**args, connect_agent_id=agent_id)
    sent = json.loads(route.calls.last.request.content)
    assert sent["connect_agent_id"] == agent_id
    assert result["connect_agent_id"] == agent_id
    bad = await tools.create_pending_purchase(**args, connect_agent_id="front desk")
    assert "connect_agent_id" in bad["error"]
    assert route.call_count == 1


@respx.mock
async def test_create_pending_purchase_saves_a_call_flow(
    client: HailClient, tools_by_name
) -> None:
    person = "0f8fad5b-d9cb-469f-a165-70867728950e"
    flow = {
        "nodes": [
            {"key": "start", "kind": "start"},
            {"key": "ring", "kind": "ring", "targets": [person], "ring_seconds": 25},
            {"key": "end", "kind": "end"},
        ],
        "edges": [
            {"from_key": "start", "to_key": "ring", "kind": "next"},
            {"from_key": "ring", "to_key": "end", "kind": "no_answer"},
        ],
    }
    route = respx.post(_PURCHASES_URL).mock(
        return_value=httpx.Response(201, json={**_PURCHASE, "call_flow": flow})
    )
    args = {
        "client": client,
        "quote_id": _PURCHASE["id"],
        "subject_type": "person",
        "confirm_total_cents": 250,
    }
    result = await tools.create_pending_purchase(**args, call_flow=flow)
    sent = json.loads(route.calls.last.request.content)["call_flow"]
    assert [n["key"] for n in sent["nodes"]] == ["start", "ring", "end"]
    assert sent["nodes"][1] == flow["nodes"][1]
    assert sent["edges"] == flow["edges"]
    assert result["call_flow"]["nodes"][1]["targets"] == [person]
    Draft202012Validator(
        tools_by_name["create_pending_purchase"].output_schema
    ).validate(result)
    bad = await tools.create_pending_purchase(**args, call_flow={"nodes": []})
    assert "edges" in bad["error"]
    assert route.call_count == 1


@respx.mock
async def test_create_pending_purchase_errors(client: HailClient) -> None:
    route = respx.post(_PURCHASES_URL)
    args = {"quote_id": _PURCHASE["id"], "confirm_total_cents": 250}
    bad = await tools.create_pending_purchase(client=client, subject_type="me", **args)
    assert "error" in bad and not route.called
    route.mock(return_value=httpx.Response(409, json={"detail": "price differs"}))
    refused = await tools.create_pending_purchase(
        client=client, subject_type="person", **args
    )
    assert "price differs" in refused["error"]
    route.mock(side_effect=httpx.ReadTimeout("slow"))
    late = await tools.create_pending_purchase(
        client=client, subject_type="person", **args
    )
    assert "same quote_id" in late["error"]


@respx.mock
async def test_update_pending_purchase_sends_only_what_changes(
    client: HailClient, tools_by_name
) -> None:
    agent_id = "0f8fad5b-d9cb-469f-a165-70867728950e"
    route = respx.patch(f"{_PURCHASES_URL}/{_PURCHASE['id']}").mock(
        return_value=httpx.Response(
            200, json={**_PURCHASE, "connect_agent_id": agent_id}
        )
    )
    flow = {
        "nodes": [
            {"key": "start", "kind": "start"},
            {"key": "desk", "kind": "agent", "agent_id": agent_id},
        ],
        "edges": [{"from_key": "start", "to_key": "desk", "kind": "next"}],
    }
    args = {"client": client, "purchase_id": _PURCHASE["id"]}
    for given, sent in (
        ({"connect_agent_id": agent_id}, {"connect_agent_id": agent_id}),
        ({"call_flow": flow}, {"call_flow": flow}),
        (
            {"clear_agent": True, "clear_call_flow": True},
            {"connect_agent_id": None, "call_flow": None},
        ),
    ):
        result = await tools.update_pending_purchase(**args, **given)
        assert json.loads(route.calls.last.request.content) == sent
        Draft202012Validator(
            tools_by_name["update_pending_purchase"].output_schema
        ).validate(result)
    for bad in (
        {"connect_agent_id": agent_id, "clear_agent": True},
        {"call_flow": flow, "clear_call_flow": True},
        {"connect_agent_id": "front desk"},
        {"call_flow": {"nodes": []}},
    ):
        assert "error" in await tools.update_pending_purchase(**args, **bad)
    assert route.call_count == 3
    route.mock(return_value=httpx.Response(409, json={"detail": "bought already"}))
    refused = await tools.update_pending_purchase(**args, clear_agent=True)
    assert "bought already" in refused["error"]


@respx.mock
async def test_list_and_cancel_pending_purchases(
    client: HailClient, tools_by_name
) -> None:
    waits = {
        **_PURCHASE,
        "verification_id": "0f8fad5b-d9cb-469f-a165-70867728950e",
        "verification_state": "approved",
        "buys_after": "2026-12-24T00:00:00Z",
    }
    respx.get(_PURCHASES_URL).mock(
        return_value=httpx.Response(200, json={"items": [waits]})
    )
    gone = respx.delete(f"{_PURCHASES_URL}/{_PURCHASE['id']}").mock(
        return_value=httpx.Response(204)
    )
    listed = await tools.list_pending_purchases(client=client)
    assert listed["items"][0]["state"] == "waiting"
    assert listed["items"][0]["buys_after"] == "2026-12-24T00:00:00Z"
    Draft202012Validator(
        tools_by_name["list_pending_purchases"].output_schema
    ).validate(listed)
    result = await tools.cancel_pending_purchase(
        client=client, purchase_id=_PURCHASE["id"]
    )
    assert gone.called
    assert result == {"cancelled": True, "purchase_id": _PURCHASE["id"]}
    gone.mock(
        return_value=httpx.Response(
            409, json={"detail": "This number is bought already."}
        )
    )
    bought = await tools.cancel_pending_purchase(
        client=client, purchase_id=_PURCHASE["id"]
    )
    assert "bought already" in bought["error"]
