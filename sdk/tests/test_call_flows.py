"""End-to-end client tests for call flows and phone checks."""

from __future__ import annotations

import json
from uuid import uuid4

import httpx
import pytest
import respx
from hail import (
    Client,
    HailAPIError,
    HailIdempotencyConflict,
    HailNotFoundError,
    HailValidationError,
    HailVersionConflict,
)
from pydantic import ValidationError

NUMBER_ID = uuid4()
AGENT_ID = uuid4()
CHECK_ID = uuid4()

START = {"key": "start", "kind": "start"}
AGENT = {"key": "agent", "kind": "agent", "agent_id": str(AGENT_ID)}
RING = {
    "key": "ring",
    "kind": "ring",
    "ring_seconds": 20,
    "targets": ["member:abc"],
}


def _flow(**over: object) -> dict:
    flow = {
        "nodes": [START, AGENT],
        "edges": [{"from_key": "start", "to_key": "agent", "kind": "next"}],
        "layout": {},
        "show_caller_number": True,
        "recording_enabled": False,
        "language": "en",
        "version": 1,
    }
    flow.update(over)
    return flow


def _check(**over: object) -> dict:
    check = {
        "id": str(CHECK_ID),
        "phone_e164": "+12025550123",
        "method": "sms",
        "status": "pending",
        "verified_at": None,
        "last_send": "sent",
        "created_at": "2026-12-01T10:00:00Z",
    }
    check.update(over)
    return check


# --------------------------------------------------------------------------- #
# call flow
# --------------------------------------------------------------------------- #


@respx.mock
async def test_get_call_flow(base_url: str, api_key: str) -> None:
    respx.get(f"{base_url}/numbers/{NUMBER_ID}/call-flow").mock(
        return_value=httpx.Response(200, json=_flow(version=3))
    )
    async with Client(api_key=api_key, base_url=base_url) as c:
        flow = await c.numbers.get_call_flow(NUMBER_ID)
    assert flow.version == 3
    assert [n.kind for n in flow.nodes] == ["start", "agent"]
    assert flow.nodes[1].agent_id == AGENT_ID
    assert flow.edges[0].kind == "next"
    assert flow.nodes[0].needs_targets is False


@respx.mock
async def test_get_call_flow_404(base_url: str, api_key: str) -> None:
    respx.get(f"{base_url}/numbers/{NUMBER_ID}/call-flow").mock(
        return_value=httpx.Response(404, json={"detail": "no call flow"})
    )
    async with Client(api_key=api_key, base_url=base_url) as c:
        with pytest.raises(HailNotFoundError):
            await c.numbers.get_call_flow(NUMBER_ID)


@respx.mock
async def test_set_call_flow_first_flow_omits_version(
    base_url: str, api_key: str
) -> None:
    route = respx.put(f"{base_url}/numbers/{NUMBER_ID}/call-flow").mock(
        return_value=httpx.Response(200, json=_flow())
    )
    async with Client(api_key=api_key, base_url=base_url) as c:
        flow = await c.numbers.set_call_flow(
            NUMBER_ID,
            nodes=[START, AGENT],
            edges=[{"from_key": "start", "to_key": "agent", "kind": "next"}],
        )
    assert flow.version == 1
    body = json.loads(route.calls.last.request.content)
    assert "version" not in body
    assert body["nodes"] == [START, AGENT]
    assert body["edges"] == [{"from_key": "start", "to_key": "agent", "kind": "next"}]
    assert body["language"] == "en"
    assert body["show_caller_number"] is True
    assert body["recording_enabled"] is False


@respx.mock
async def test_set_call_flow_sends_version_and_handover(
    base_url: str, api_key: str
) -> None:
    route = respx.put(f"{base_url}/numbers/{NUMBER_ID}/call-flow").mock(
        return_value=httpx.Response(200, json=_flow(version=4))
    )
    async with Client(api_key=api_key, base_url=base_url) as c:
        await c.numbers.set_call_flow(
            NUMBER_ID,
            nodes=[START, AGENT, RING],
            edges=[
                {"from_key": "start", "to_key": "agent", "kind": "next"},
                {"from_key": "agent", "to_key": "ring", "kind": "handover"},
            ],
            version=3,
            recording_enabled=True,
        )
    body = json.loads(route.calls.last.request.content)
    assert body["version"] == 3
    assert body["recording_enabled"] is True
    assert body["nodes"][2]["targets"] == ["member:abc"]
    assert body["edges"][1]["kind"] == "handover"


@respx.mock
async def test_a_read_flow_saves_back_as_is(base_url: str, api_key: str) -> None:
    """The steps get_call_flow returns save back unchanged, as models or as
    dicts: ``needs_targets`` is read only and is not sent."""
    read = _flow(
        nodes=[
            {**START, "needs_targets": False},
            {**RING, "needs_targets": True, "skipped_targets": RING["targets"]},
        ]
    )
    respx.get(f"{base_url}/numbers/{NUMBER_ID}/call-flow").mock(
        return_value=httpx.Response(200, json=read)
    )
    route = respx.put(f"{base_url}/numbers/{NUMBER_ID}/call-flow").mock(
        return_value=httpx.Response(200, json=read)
    )
    async with Client(api_key=api_key, base_url=base_url) as c:
        flow = await c.numbers.get_call_flow(NUMBER_ID)
        for nodes in (flow.nodes, [n.model_dump() for n in flow.nodes]):
            await c.numbers.set_call_flow(
                NUMBER_ID, nodes=nodes, edges=flow.edges, version=flow.version
            )
            body = json.loads(route.calls.last.request.content)
            assert not any(
                {"needs_targets", "skipped_targets"} & n.keys() for n in body["nodes"]
            )
            assert body["nodes"][1]["targets"] == ["member:abc"]


@respx.mock
async def test_a_read_edge_with_a_new_field_still_saves_back(
    base_url: str, api_key: str
) -> None:
    """A field a newer API adds to an arrow does not break the read, and the
    read arrows save back without it."""
    edge = {"from_key": "start", "to_key": "agent", "kind": "next"}
    respx.get(f"{base_url}/numbers/{NUMBER_ID}/call-flow").mock(
        return_value=httpx.Response(200, json=_flow(edges=[{**edge, "label": "x"}]))
    )
    route = respx.put(f"{base_url}/numbers/{NUMBER_ID}/call-flow").mock(
        return_value=httpx.Response(200, json=_flow())
    )
    async with Client(api_key=api_key, base_url=base_url) as c:
        flow = await c.numbers.get_call_flow(NUMBER_ID)
        await c.numbers.set_call_flow(
            NUMBER_ID, nodes=flow.nodes, edges=flow.edges, version=flow.version
        )
    assert json.loads(route.calls.last.request.content)["edges"] == [edge]


@respx.mock
async def test_set_call_flow_409_is_version_conflict(
    base_url: str, api_key: str
) -> None:
    respx.put(f"{base_url}/numbers/{NUMBER_ID}/call-flow").mock(
        return_value=httpx.Response(409, json={"detail": "call flow changed"})
    )
    async with Client(api_key=api_key, base_url=base_url) as c:
        with pytest.raises(HailVersionConflict) as exc:
            await c.numbers.set_call_flow(NUMBER_ID, nodes=[START], edges=[], version=1)
    assert exc.value.status_code == 409
    assert not isinstance(exc.value, HailIdempotencyConflict)


@respx.mock
async def test_set_call_flow_422_keeps_every_error(base_url: str, api_key: str) -> None:
    errors = [
        {"loc": ["body", "nodes", "ring"], "msg": "needs a target", "type": "x"},
        {"loc": ["body", "nodes", "agent"], "msg": "needs an agent", "type": "x"},
    ]
    respx.put(f"{base_url}/numbers/{NUMBER_ID}/call-flow").mock(
        return_value=httpx.Response(422, json={"detail": errors})
    )
    async with Client(api_key=api_key, base_url=base_url) as c:
        with pytest.raises(HailValidationError) as exc:
            await c.numbers.set_call_flow(NUMBER_ID, nodes=[START], edges=[])
    assert exc.value.detail == errors


async def test_set_call_flow_rejects_bad_edge_kind_locally(
    base_url: str, api_key: str
) -> None:
    async with Client(api_key=api_key, base_url=base_url) as c:
        with pytest.raises(ValidationError):
            await c.numbers.set_call_flow(
                NUMBER_ID,
                nodes=[START],
                edges=[{"from_key": "start", "to_key": "start", "kind": "bogus"}],
            )


@respx.mock
async def test_delete_call_flow(base_url: str, api_key: str) -> None:
    route = respx.delete(f"{base_url}/numbers/{NUMBER_ID}/call-flow").mock(
        return_value=httpx.Response(204)
    )
    async with Client(api_key=api_key, base_url=base_url) as c:
        assert await c.numbers.delete_call_flow(NUMBER_ID) is None
    assert route.called


# --------------------------------------------------------------------------- #
# phone checks
# --------------------------------------------------------------------------- #


@respx.mock
async def test_phone_checks_start(base_url: str, api_key: str) -> None:
    route = respx.post(f"{base_url}/phone-checks").mock(
        return_value=httpx.Response(201, json=_check())
    )
    async with Client(api_key=api_key, base_url=base_url) as c:
        check = await c.phone_checks.start(phone_e164="+12025550123", method="sms")
    assert check.id == CHECK_ID
    assert check.status == "pending"
    assert check.last_send == "sent"
    assert json.loads(route.calls.last.request.content) == {
        "phone_e164": "+12025550123",
        "method": "sms",
        "language": "en",
    }


async def test_phone_checks_start_rejects_bad_phone(
    base_url: str, api_key: str
) -> None:
    async with Client(api_key=api_key, base_url=base_url) as c:
        with pytest.raises(ValidationError):
            await c.phone_checks.start(phone_e164="2025550123", method="sms")


@respx.mock
async def test_phone_checks_get(base_url: str, api_key: str) -> None:
    route = respx.get(f"{base_url}/phone-checks/{CHECK_ID}").mock(
        return_value=httpx.Response(
            200, json=_check(methods=["sms"], last_call="failed")
        )
    )
    async with Client(api_key=api_key, base_url=base_url) as c:
        check = await c.phone_checks.get(CHECK_ID)
    assert route.called
    assert (check.methods, check.last_call) == (["sms"], "failed")


@respx.mock
async def test_phone_checks_confirm(base_url: str, api_key: str) -> None:
    route = respx.post(f"{base_url}/phone-checks/{CHECK_ID}/confirm").mock(
        return_value=httpx.Response(
            200,
            json=_check(status="verified", verified_at="2026-12-01T10:01:00Z"),
        )
    )
    async with Client(api_key=api_key, base_url=base_url) as c:
        check = await c.phone_checks.confirm(CHECK_ID, code="123456")
    assert check.status == "verified"
    assert check.verified_at is not None
    assert json.loads(route.calls.last.request.content) == {"code": "123456"}


async def test_phone_checks_confirm_rejects_short_code(
    base_url: str, api_key: str
) -> None:
    async with Client(api_key=api_key, base_url=base_url) as c:
        with pytest.raises(ValidationError):
            await c.phone_checks.confirm(CHECK_ID, code="12")


@respx.mock
async def test_phone_checks_list(base_url: str, api_key: str) -> None:
    list_route = respx.get(f"{base_url}/phone-checks").mock(
        return_value=httpx.Response(
            200, json={"items": [_check()], "next_cursor": "abc"}
        )
    )
    async with Client(api_key=api_key, base_url=base_url) as c:
        page = await c.phone_checks.list(cursor="zzz", limit=10)
    assert page.next_cursor == "abc"
    assert page.items[0].id == CHECK_ID
    params = dict(list_route.calls.last.request.url.params)
    assert params == {"cursor": "zzz", "limit": "10"}


@respx.mock
async def test_phone_checks_stop(base_url: str, api_key: str) -> None:
    route = respx.delete(f"{base_url}/phone-checks/{CHECK_ID}").mock(
        return_value=httpx.Response(200, json=_check(status="stopped"))
    )
    async with Client(api_key=api_key, base_url=base_url) as c:
        check = await c.phone_checks.stop(CHECK_ID)
    assert route.called
    assert check.status == "stopped"


@respx.mock
async def test_set_call_flow_is_not_retried_on_a_5xx(
    base_url: str, api_key: str
) -> None:
    """A 504 may come after the flow saved; a retry would report a stale
    version. The SDK sends the save once."""
    route = respx.put(f"{base_url}/numbers/{NUMBER_ID}/call-flow").mock(
        return_value=httpx.Response(504, json={"detail": "timeout"})
    )
    async with Client(api_key=api_key, base_url=base_url) as c:
        with pytest.raises(HailAPIError):
            await c.numbers.set_call_flow(
                NUMBER_ID,
                nodes=[{"key": "start", "kind": "start"}],
                edges=[],
                version=3,
            )
    assert route.call_count == 1
