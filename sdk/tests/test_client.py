"""End-to-end client tests using respx-mocked httpx transports."""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from uuid import UUID, uuid4

import httpx
import pytest
import respx
from hail import (
    Client,
    HailAuthError,
    HailConfigError,
    HailConflictError,
    HailIdempotencyConflict,
    HailMalformedResourceId,
    HailNotFoundError,
    HailServerError,
    HailValidationError,
)
from hail._http import _IDEMPOTENCY_CONFLICT_DETAILS, _HailHTTP

from tests.conftest import make_call_response, make_event

# --------------------------------------------------------------------------- #
# Construction
# --------------------------------------------------------------------------- #


def test_client_requires_api_key() -> None:
    with pytest.raises(HailConfigError):
        Client()


def test_client_picks_up_env_key(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HAIL_API_KEY", "sk-from-env")
    monkeypatch.setenv("HAIL_API_URL", "https://api.example.com")
    c = Client()
    assert c.base_url == "https://api.example.com"


# --------------------------------------------------------------------------- #
# calls.create
# --------------------------------------------------------------------------- #


@respx.mock
async def test_calls_create_happy_path_mode_a(base_url: str, api_key: str) -> None:
    payload = make_call_response()
    route = respx.post(f"{base_url}/calls").mock(
        return_value=httpx.Response(201, json=payload)
    )
    async with Client(api_key=api_key, base_url=base_url) as c:
        call = await c.calls.create(
            to="+15555550123",
            system_prompt="be polite",
            recipient_consent=True,
            idempotency_key="idem-fixed",
        )
    assert str(call.id) == payload["id"]
    req = route.calls.last.request
    assert req.headers["Authorization"] == f"Bearer {api_key}"
    assert req.headers["Idempotency-Key"] == "idem-fixed"
    body = json.loads(req.content)
    assert body == {
        "to": "+15555550123",
        "system_prompt": "be polite",
        "recipient_consent": True,
    }


@respx.mock
async def test_calls_create_with_agent_and_context(base_url: str, api_key: str) -> None:
    """A lead call: a saved agent plus this call's details."""
    route = respx.post(f"{base_url}/calls").mock(
        return_value=httpx.Response(201, json=make_call_response())
    )
    agent_id = "33333333-3333-3333-3333-333333333333"
    async with Client(api_key=api_key, base_url=base_url) as c:
        await c.calls.create(
            to="+15555550123",
            recipient_consent=True,
            agent_id=agent_id,
            context="Sam Lee asked about whitening.",
        )
    body = json.loads(route.calls[0].request.content)
    assert body["agent_id"] == agent_id
    assert body["context"] == "Sam Lee asked about whitening."
    assert "system_prompt" not in body


@respx.mock
async def test_calls_create_tools_passthrough(base_url: str, api_key: str) -> None:
    """tools=[] is meaningful (only the tools every call keeps) and must reach the
    body; omitted tools must not appear at all."""
    route = respx.post(f"{base_url}/calls").mock(
        return_value=httpx.Response(201, json=make_call_response())
    )
    async with Client(api_key=api_key, base_url=base_url) as c:
        await c.calls.create(
            to="+15555550123",
            system_prompt="be polite",
            recipient_consent=True,
            tools=[],
        )
        await c.calls.create(
            to="+15555550123",
            system_prompt="be polite",
            recipient_consent=True,
            tools=["end_call", "send_sms"],
        )
        await c.calls.create(
            to="+15555550123",
            system_prompt="be polite",
            recipient_consent=True,
        )
    bodies = [json.loads(call.request.content) for call in route.calls]
    assert bodies[0]["tools"] == []
    assert bodies[1]["tools"] == ["end_call", "send_sms"]
    assert "tools" not in bodies[2]


@respx.mock
async def test_calls_create_language_lands_in_voice_config(
    base_url: str, api_key: str
) -> None:
    """language= lands in voice_config; omitted -> no voice_config key."""
    route = respx.post(f"{base_url}/calls").mock(
        return_value=httpx.Response(201, json=make_call_response())
    )
    async with Client(api_key=api_key, base_url=base_url) as c:
        await c.calls.create(
            to="+15555550123",
            system_prompt="be polite",
            recipient_consent=True,
            language="fr",
        )
        await c.calls.create(
            to="+15555550123",
            system_prompt="be polite",
            recipient_consent=True,
        )
    bodies = [json.loads(call.request.content) for call in route.calls]
    assert bodies[0]["voice_config"] == {"language": "fr"}
    assert "voice_config" not in bodies[1]


@respx.mock
async def test_calls_create_ai_disclosure_opt_out(base_url: str, api_key: str) -> None:
    """ai_disclosure=False lands in the body; default -> key omitted."""
    route = respx.post(f"{base_url}/calls").mock(
        return_value=httpx.Response(201, json=make_call_response())
    )
    async with Client(api_key=api_key, base_url=base_url) as c:
        await c.calls.create(
            to="+15555550123",
            system_prompt="be polite",
            recipient_consent=True,
            ai_disclosure=False,
        )
        await c.calls.create(
            to="+15555550123",
            system_prompt="be polite",
            recipient_consent=True,
        )
    bodies = [json.loads(call.request.content) for call in route.calls]
    assert bodies[0]["ai_disclosure"] is False
    assert "ai_disclosure" not in bodies[1]


@respx.mock
async def test_calls_create_follow_caller_language(base_url: str, api_key: str) -> None:
    """Sent only when given: omitted, the agent's setting (else the
    workspace's, off unless turned on) holds."""
    route = respx.post(f"{base_url}/calls").mock(
        return_value=httpx.Response(201, json=make_call_response())
    )
    async with Client(api_key=api_key, base_url=base_url) as c:
        for value in (None, False):
            await c.calls.create(
                to="+15555550123",
                system_prompt="be polite",
                recipient_consent=True,
                follow_caller_language=value,
            )
    bodies = [json.loads(call.request.content) for call in route.calls]
    assert "follow_caller_language" not in bodies[0]
    assert bodies[1]["follow_caller_language"] is False


@respx.mock
async def test_calls_create_sends_consent_fields(base_url: str, api_key: str) -> None:
    route = respx.post(f"{base_url}/calls").mock(
        return_value=httpx.Response(201, json=make_call_response())
    )
    async with Client(api_key=api_key, base_url=base_url) as c:
        await c.calls.create(
            to="+15555550123",
            system_prompt="be polite",
            recipient_consent=True,
            consent_source="signup_form",
            message_type="marketing",
        )
    body = json.loads(route.calls.last.request.content)
    assert body["recipient_consent"] is True
    assert body["consent_source"] == "signup_form"
    assert body["message_type"] == "marketing"


@respx.mock
async def test_calls_create_omits_optional_consent_fields_when_not_passed(
    base_url: str, api_key: str
) -> None:
    route = respx.post(f"{base_url}/calls").mock(
        return_value=httpx.Response(201, json=make_call_response())
    )
    async with Client(api_key=api_key, base_url=base_url) as c:
        await c.calls.create(
            to="+15555550123", system_prompt="be polite", recipient_consent=True
        )
    body = json.loads(route.calls.last.request.content)
    assert body == {
        "to": "+15555550123",
        "system_prompt": "be polite",
        "recipient_consent": True,
    }


@respx.mock
async def test_calls_create_auto_generates_idempotency_key(
    base_url: str, api_key: str
) -> None:
    route = respx.post(f"{base_url}/calls").mock(
        return_value=httpx.Response(201, json=make_call_response())
    )
    async with Client(api_key=api_key, base_url=base_url) as c:
        await c.calls.create(
            to="+15555550123", system_prompt="be polite", recipient_consent=True
        )
    raw = route.calls.last.request.headers["Idempotency-Key"]
    UUID(raw)  # raises if not a valid UUID


@respx.mock
async def test_calls_create_propagates_explicit_idempotency_key(
    base_url: str, api_key: str
) -> None:
    route = respx.post(f"{base_url}/calls").mock(
        return_value=httpx.Response(201, json=make_call_response())
    )
    async with Client(api_key=api_key, base_url=base_url) as c:
        await c.calls.create(
            to="+15555550123",
            system_prompt="be polite",
            recipient_consent=True,
            idempotency_key="caller-supplied",
        )
    assert route.calls.last.request.headers["Idempotency-Key"] == "caller-supplied"


@respx.mock
async def test_calls_create_with_llm_block(base_url: str, api_key: str) -> None:
    route = respx.post(f"{base_url}/calls").mock(
        return_value=httpx.Response(201, json=make_call_response())
    )
    async with Client(api_key=api_key, base_url=base_url) as c:
        await c.calls.create(
            to="+15555550123",
            recipient_consent=True,
            llm={
                "base_url": "https://api.openai.com/v1",
                "api_key": "sk-x",
                "model": "gpt-4o-mini",
            },
        )
    body = json.loads(route.calls.last.request.content)
    assert body["llm"]["model"] == "gpt-4o-mini"
    assert "system_prompt" not in body


# --------------------------------------------------------------------------- #
# calls.get / list
# --------------------------------------------------------------------------- #


@respx.mock
async def test_calls_get_happy_path(base_url: str, api_key: str) -> None:
    payload = make_call_response()
    cid = payload["id"]
    route = respx.get(f"{base_url}/calls/{cid}").mock(
        return_value=httpx.Response(200, json=payload)
    )
    async with Client(api_key=api_key, base_url=base_url) as c:
        call = await c.calls.get(cid)
    assert str(call.id) == cid
    assert route.called
    assert call.transcript is None


@respx.mock
async def test_calls_get_parses_transcript(base_url: str, api_key: str) -> None:
    payload = make_call_response()
    payload["transcript"] = [
        {
            "role": "assistant",
            "text": "Hi, this is Acme.",
            "at": "2026-11-17T12:00:01Z",
        },
        {"role": "user", "text": "Hello!", "at": "2026-11-17T12:00:03Z"},
    ]
    respx.get(f"{base_url}/calls/{payload['id']}").mock(
        return_value=httpx.Response(200, json=payload)
    )
    async with Client(api_key=api_key, base_url=base_url) as c:
        call = await c.calls.get(payload["id"])
    assert [(t.role, t.text) for t in call.transcript] == [
        ("assistant", "Hi, this is Acme."),
        ("user", "Hello!"),
    ]


@respx.mock
async def test_calls_list_with_filters(base_url: str, api_key: str) -> None:
    payload = {"items": [make_call_response()], "next_cursor": None}
    route = respx.get(f"{base_url}/calls").mock(
        return_value=httpx.Response(200, json=payload)
    )
    async with Client(api_key=api_key, base_url=base_url) as c:
        result = await c.calls.list(
            cursor="cursorX",
            limit=25,
            status="completed",
            to="+15555550123",
        )
    assert len(result.items) == 1
    qp = dict(route.calls.last.request.url.params)
    assert qp == {
        "cursor": "cursorX",
        "limit": "25",
        "status": "completed",
        "to": "+15555550123",
    }


# --------------------------------------------------------------------------- #
# events.list / tail
# --------------------------------------------------------------------------- #


@respx.mock
async def test_events_list_with_id_filter(base_url: str, api_key: str) -> None:
    cid = uuid4()
    payload = {"items": [], "next_cursor": None, "call_status": "queued"}
    route = respx.get(f"{base_url}/events").mock(
        return_value=httpx.Response(200, json=payload)
    )
    async with Client(api_key=api_key, base_url=base_url) as c:
        await c.events.list(id=f"call:{cid}")
    assert route.calls.last.request.url.params["id"] == f"call:{cid}"


@respx.mock
async def test_events_tail_yields_then_terminates(base_url: str, api_key: str) -> None:
    cid = uuid4()
    t0 = datetime.now(timezone.utc)
    page1 = {
        "items": [
            make_event(call_id=cid, kind="state_change", occurred_at=t0),
            make_event(
                call_id=cid, kind="agent_turn", occurred_at=t0 + timedelta(seconds=1)
            ),
        ],
        "next_cursor": None,
        "call_status": "in_progress",
    }
    page2 = {
        "items": [
            make_event(
                call_id=cid, kind="state_change", occurred_at=t0 + timedelta(seconds=2)
            ),
        ],
        "next_cursor": None,
        "call_status": "completed",
    }
    respx.get(f"{base_url}/events").mock(
        side_effect=[
            httpx.Response(200, json=page1),
            httpx.Response(200, json=page2),
        ]
    )
    seen = []
    async with Client(api_key=api_key, base_url=base_url) as c:
        async for ev in c.events.tail(id=f"call:{cid}", interval_seconds=0):
            seen.append(ev)
    assert len(seen) == 3
    assert {e.kind for e in seen} == {"state_change", "agent_turn"}


@respx.mock
async def test_events_tail_no_follow_stops_after_one_page(
    base_url: str, api_key: str
) -> None:
    cid = uuid4()
    payload = {
        "items": [make_event(call_id=cid)],
        "next_cursor": None,
        "call_status": "in_progress",
    }
    route = respx.get(f"{base_url}/events").mock(
        return_value=httpx.Response(200, json=payload)
    )
    seen = []
    async with Client(api_key=api_key, base_url=base_url) as c:
        async for ev in c.events.tail(id=f"call:{cid}", follow=False):
            seen.append(ev)
    assert len(seen) == 1
    assert route.call_count == 1


@respx.mock
async def test_events_tail_synthesizes_cursor(base_url: str, api_key: str) -> None:
    """When the server didn't set next_cursor, poll N+1 carries a cursor
    derived from the last event of poll N."""
    cid = uuid4()
    last_id = uuid4()
    last_ts = datetime(2026, 4, 22, 10, 30, 0, tzinfo=timezone.utc)
    page1 = {
        "items": [
            make_event(
                call_id=cid,
                event_id=last_id,
                occurred_at=last_ts,
            ),
        ],
        "next_cursor": None,
        "call_status": "in_progress",
    }
    page2 = {
        "items": [],
        "next_cursor": None,
        "call_status": "completed",
    }
    route = respx.get(f"{base_url}/events").mock(
        side_effect=[
            httpx.Response(200, json=page1),
            httpx.Response(200, json=page2),
        ]
    )
    async with Client(api_key=api_key, base_url=base_url) as c:
        async for _ in c.events.tail(id=f"call:{cid}", interval_seconds=0):
            pass

    # Second request must carry a cursor; first one must not.
    first_qp = dict(route.calls[0].request.url.params)
    second_qp = dict(route.calls[1].request.url.params)
    assert "cursor" not in first_qp
    assert "cursor" in second_qp

    # Decode and assert the synthesized cursor matches (last_ts, last_id).
    import base64

    raw = second_qp["cursor"] + "=" * (-len(second_qp["cursor"]) % 4)
    decoded = base64.urlsafe_b64decode(raw.encode("ascii")).decode("utf-8")
    ts_str, id_str = decoded.split("|", 1)
    assert datetime.fromisoformat(ts_str) == last_ts
    assert id_str == str(last_id)


async def test_events_tail_rejects_malformed_id(base_url: str, api_key: str) -> None:
    """Local-validation must fire BEFORE any HTTP — no respx route needed."""
    async with Client(api_key=api_key, base_url=base_url) as c:
        with pytest.raises(HailMalformedResourceId):
            agen = c.events.tail(id="not-typed")
            await agen.__anext__()


# --------------------------------------------------------------------------- #
# HTTP retries + error mapping
# --------------------------------------------------------------------------- #


async def _no_sleep(_seconds: float) -> None:
    return None


@respx.mock
async def test_http_retries_5xx_then_succeeds(base_url: str, api_key: str) -> None:
    payload = make_call_response()
    cid = payload["id"]
    route = respx.get(f"{base_url}/calls/{cid}").mock(
        side_effect=[
            httpx.Response(503, json={"detail": "try again"}),
            httpx.Response(200, json=payload),
        ]
    )
    # Build the http wrapper directly so we can stub sleep.
    http = _HailHTTP(base_url=base_url, api_key=api_key, sleep=_no_sleep)
    try:
        data = await http.request("GET", f"/calls/{cid}")
    finally:
        await http.aclose()
    assert data["id"] == cid
    assert route.call_count == 2


@respx.mock
async def test_http_does_not_retry_non_idempotent_without_key(
    base_url: str, api_key: str
) -> None:
    route = respx.post(f"{base_url}/calls").mock(
        return_value=httpx.Response(503, json={"detail": "boom"})
    )
    http = _HailHTTP(base_url=base_url, api_key=api_key, sleep=_no_sleep)
    try:
        with pytest.raises(HailServerError):
            # No Idempotency-Key header -> not retried.
            await http.request("POST", "/calls", json={"to": "+15550001111"})
    finally:
        await http.aclose()
    assert route.call_count == 1


@respx.mock
async def test_http_retries_post_with_idempotency_key(
    base_url: str, api_key: str
) -> None:
    """Sanity check: POST + Idempotency-Key IS retried on 5xx."""
    payload = make_call_response()
    route = respx.post(f"{base_url}/calls").mock(
        side_effect=[
            httpx.Response(503, json={"detail": "boom"}),
            httpx.Response(201, json=payload),
        ]
    )
    http = _HailHTTP(base_url=base_url, api_key=api_key, sleep=_no_sleep)
    try:
        data = await http.request(
            "POST",
            "/calls",
            json={"to": "+15555550123", "system_prompt": "x"},
            headers={"Idempotency-Key": "abc"},
        )
    finally:
        await http.aclose()
    assert data["id"] == payload["id"]
    assert route.call_count == 2


@respx.mock
async def test_error_mapping_401(base_url: str, api_key: str) -> None:
    respx.get(f"{base_url}/calls").mock(
        return_value=httpx.Response(401, json={"detail": "bad key"})
    )
    async with Client(api_key=api_key, base_url=base_url) as c:
        with pytest.raises(HailAuthError) as exc:
            await c.calls.list()
    assert exc.value.status_code == 401


@respx.mock
async def test_error_mapping_404(base_url: str, api_key: str) -> None:
    cid = uuid4()
    respx.get(f"{base_url}/calls/{cid}").mock(
        return_value=httpx.Response(404, json={"detail": "call not found"})
    )
    async with Client(api_key=api_key, base_url=base_url) as c:
        with pytest.raises(HailNotFoundError) as exc:
            await c.calls.get(cid)
    assert exc.value.status_code == 404


@respx.mock
async def test_error_mapping_422(base_url: str, api_key: str) -> None:
    detail = [{"loc": ["body", "to"], "msg": "must be E.164", "type": "value_error"}]
    respx.post(f"{base_url}/calls").mock(
        return_value=httpx.Response(422, json={"detail": detail})
    )
    async with Client(api_key=api_key, base_url=base_url) as c:
        with pytest.raises(HailValidationError) as exc:
            await c.calls.create(
                to="+15555550123", system_prompt="hi", recipient_consent=True
            )
    assert exc.value.status_code == 422
    assert exc.value.detail == detail


@respx.mock
@pytest.mark.parametrize("detail", _IDEMPOTENCY_CONFLICT_DETAILS)
async def test_409_from_the_idempotency_layer_is_an_idempotency_conflict(
    base_url: str, api_key: str, detail: str
) -> None:
    respx.post(f"{base_url}/calls").mock(
        return_value=httpx.Response(409, json={"detail": detail})
    )
    async with Client(api_key=api_key, base_url=base_url) as c:
        with pytest.raises(HailIdempotencyConflict) as exc:
            await c.calls.create(
                to="+15555550123", system_prompt="hi", recipient_consent=True
            )
    assert exc.value.status_code == 409
    assert exc.value.detail == detail


@respx.mock
async def test_409_for_a_state_conflict_on_a_keyed_post_is_a_conflict_error(
    base_url: str, api_key: str
) -> None:
    """A keyed POST can also fail on state (a paused agent): not idempotency."""
    detail = "this agent is paused"
    respx.post(f"{base_url}/calls").mock(
        return_value=httpx.Response(409, json={"detail": detail})
    )
    async with Client(api_key=api_key, base_url=base_url) as c:
        with pytest.raises(HailConflictError) as exc:
            await c.calls.create(
                to="+15555550123", system_prompt="hi", recipient_consent=True
            )
    assert not isinstance(exc.value, HailIdempotencyConflict)
    assert exc.value.detail == detail


@respx.mock
async def test_409_from_numbers_route_is_a_conflict_error_with_the_reason(
    base_url: str, api_key: str
) -> None:
    """PATCH sends no Idempotency-Key: its 409 is never an idempotency error,
    even if the text matched."""
    nid = uuid4()
    detail = _IDEMPOTENCY_CONFLICT_DETAILS[0]
    respx.patch(f"{base_url}/numbers/{nid}").mock(
        return_value=httpx.Response(409, json={"detail": detail})
    )
    async with Client(api_key=api_key, base_url=base_url) as c:
        with pytest.raises(HailConflictError) as exc:
            await c.numbers.route(nid, voice_agent_id=uuid4())
    assert not isinstance(exc.value, HailIdempotencyConflict)
    assert exc.value.status_code == 409
    assert exc.value.detail == detail


@respx.mock
async def test_error_mapping_500(base_url: str, api_key: str) -> None:
    """5xx after retry-budget exhaustion surfaces as HailServerError."""
    cid = uuid4()
    respx.get(f"{base_url}/calls/{cid}").mock(
        return_value=httpx.Response(500, json={"detail": "boom"})
    )
    http = _HailHTTP(base_url=base_url, api_key=api_key, sleep=_no_sleep)
    try:
        with pytest.raises(HailServerError) as exc:
            await http.request("GET", f"/calls/{cid}")
    finally:
        await http.aclose()
    assert exc.value.status_code == 500


@respx.mock
async def test_whoami_returns_the_key_owner(base_url: str, api_key: str) -> None:
    org_id = str(uuid4())
    user_id = str(uuid4())
    route = respx.get(f"{base_url}/whoami").mock(
        return_value=httpx.Response(
            200,
            json={
                "auth_kind": "apikey",
                "organization_id": org_id,
                "user_id": user_id,
                "email": "sarah@acme.test",
                "name": "Sarah Chen",
            },
        )
    )
    async with Client(api_key=api_key, base_url=base_url) as c:
        me = await c.whoami()
    assert me.email == "sarah@acme.test"
    assert str(me.organization_id) == org_id
    assert str(me.user_id) == user_id
    assert route.calls.last.request.url.path == "/whoami"


@respx.mock
async def test_whoami_shared_key_has_no_user(base_url: str, api_key: str) -> None:
    respx.get(f"{base_url}/whoami").mock(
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
    async with Client(api_key=api_key, base_url=base_url) as c:
        me = await c.whoami()
    assert me.auth_kind == "shared"
    assert me.user_id is None
    assert me.email is None
