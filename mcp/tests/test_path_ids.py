"""Ids go into URL paths. A hostile id must never reach the wire.

httpx resolves dot segments, so ``../numbers/<uuid>`` would turn a call for a
verification into a DELETE on a number and skip its confirm step.
"""

from __future__ import annotations

import inspect
import json
from uuid import uuid4

import pytest
import respx
from hailhq.mcp import tools
from hailhq.mcp.hail_client import HailClient, _path_id

_BASE_URL = "http://hail-test"
_UUID = str(uuid4())

_HOSTILE = [
    f"../numbers/{_UUID}",
    "x/../../agents/y",
    "..",
    ".",
    "",
    "a/b",
    "a\\b",
    "x?admin=1",
    "x#frag",
    "%2e%2e",
    "a b",
    "a\tb",
    "a\nb",
    "a\x00b",
]


@pytest.fixture()
async def client() -> HailClient:
    c = HailClient(base_url=_BASE_URL, api_key="test-key")
    try:
        yield c
    finally:
        await c.aclose()


# --------------------------------------------------------------------------- #
# _path_id
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize("value", [_UUID, "abc123", "email_01HX-9", "a.b", "a~b", "é"])
def test_path_id_accepts_normal_ids(value: str) -> None:
    out = _path_id(value, name="thing_id")
    assert "/" not in out
    assert out == __import__("urllib.parse").parse.quote(value, safe="")


def test_path_id_quotes_odd_but_allowed_characters() -> None:
    assert _path_id("a:b@c+d") == "a%3Ab%40c%2Bd"


@pytest.mark.parametrize("value", _HOSTILE)
def test_path_id_rejects_hostile_ids(value: str) -> None:
    with pytest.raises(ValueError) as exc:
        _path_id(value, name="thing_id")
    assert "thing_id" in str(exc.value)
    assert value.strip() == "" or value not in str(exc.value)


def test_path_id_rejects_non_strings() -> None:
    with pytest.raises(ValueError):
        _path_id(123, name="thing_id")  # type: ignore[arg-type]


# --------------------------------------------------------------------------- #
# Every HailClient method that puts an id in a path
# --------------------------------------------------------------------------- #

# Methods whose *_id parameter goes in a body or query string, not a path.
_BODY_ID_METHODS = {
    "place_call",
    "send_sms",
    "send_email",
    "acquire_number",
    "create_pending_purchase",
    "add_knowledge_document",
}


def _id_methods() -> list[tuple[str, list[str]]]:
    found = []
    for name, fn in inspect.getmembers(HailClient, inspect.iscoroutinefunction):
        if name.startswith("_") or name in _BODY_ID_METHODS:
            continue
        params = [
            p
            for p in inspect.signature(fn).parameters
            if p.endswith("_id") and p not in {"voice_agent_id", "sms_agent_id"}
        ]
        if params:
            found.append((name, params))
    return found


def test_the_id_method_list_is_the_expected_one() -> None:
    assert {n for n, _ in _id_methods()} == {
        "get_knowledge_document",
        "delete_knowledge_document",
        "set_knowledge_document_tags",
        "find_knowledge_document_tags",
        "get_call",
        "route_number",
        "get_call_flow",
        "set_call_flow",
        "delete_call_flow",
        "route_email_domain",
        "set_email_domain_sending",
        "set_hail_mail_address",
        "get_email_domain",
        "verify_email_domain",
        "check_email_domain_dns",
        "delete_email_domain",
        "list_email_inboxes",
        "create_email_inbox",
        "update_email_inbox",
        "delete_email_inbox",
        "get_agent",
        "update_agent",
        "delete_agent",
        "get_number",
        "delete_number",
        "get_sms",
        "get_verification",
        "cancel_verification",
        "cancel_pending_purchase",
        "update_pending_purchase",
        "get_email",
        "get_email_raw",
        "get_email_attachment",
        "get_email_events",
    }


# A valid flow, so the id check (not the body check) is what refuses.
_FLOW = {
    "nodes": [
        {"key": "start", "kind": "start"},
        {"key": "agent", "kind": "agent", "agent_id": _UUID},
    ],
    "edges": [{"from_key": "start", "to_key": "agent", "kind": "next"}],
}

# Other arguments a method needs besides its ids.
_REQUIRED_KWARGS = {
    "set_call_flow": _FLOW,
    "set_knowledge_document_tags": {"type": "brand", "values": []},
    "set_email_domain_sending": {"sends_enabled": False},
    "create_email_inbox": {"name": "support"},
}


@respx.mock
@pytest.mark.parametrize("hostile", _HOSTILE)
@pytest.mark.parametrize("method,params", _id_methods())
async def test_hostile_id_raises_before_sending(
    client: HailClient, method: str, params: list[str], hostile: str
) -> None:
    catch_all = respx.route().mock(return_value=__import__("httpx").Response(500))
    for target in params:
        kwargs = {p: (hostile if p == target else _UUID) for p in params}
        kwargs.update(_REQUIRED_KWARGS.get(method, {}))
        with pytest.raises(ValueError):
            await getattr(client, method)(**kwargs)
    assert catch_all.call_count == 0


# --------------------------------------------------------------------------- #
# Tool functions
# --------------------------------------------------------------------------- #

_TOOL_CASES = [
    ("cancel_verification", "verification_id", {}),
    ("get_verification", "verification_id", {}),
    ("cancel_pending_purchase", "purchase_id", {}),
    ("update_pending_purchase", "purchase_id", {"clear_agent": True}),
    (
        "create_pending_purchase",
        "quote_id",
        {"subject_type": "person", "confirm_total_cents": 1},
    ),
    ("release_number", "number_id", {"confirm_e164": "+15550001111"}),
    ("get_number", "number_id", {}),
    ("route_number", "number_id", {"clear_voice": True}),
    ("get_call_flow", "number_id", {}),
    ("set_call_flow", "number_id", _FLOW),
    ("delete_call_flow", "number_id", {}),
    ("route_email_domain", "domain_id", {"clear_agent": True}),
    ("set_email_domain_sending", "domain_id", {"sends_enabled": False}),
    ("set_hail_mail_address", "domain_id", {"remove_name": True}),
    ("get_email_domain", "domain_id", {}),
    ("verify_email_domain", "domain_id", {}),
    ("check_email_domain_dns", "domain_id", {}),
    ("delete_email_domain", "domain_id", {"confirm_domain": "example.com"}),
    ("delete_agent", "agent_id", {"confirm_name": "x"}),
    ("list_email_inboxes", "domain_id", {}),
    ("create_email_inbox", "domain_id", {"name": "support"}),
    ("create_email_inbox", "agent_id", {"domain_id": _UUID, "name": "support"}),
    ("update_email_inbox", "inbox_id", {"name": "x"}),
    ("update_email_inbox", "agent_id", {"inbox_id": _UUID}),
    (
        "delete_email_inbox",
        "inbox_id",
        {"domain_id": _UUID, "confirm_name": "support"},
    ),
    (
        "delete_email_inbox",
        "domain_id",
        {"inbox_id": _UUID, "confirm_name": "support"},
    ),
    ("get_agent", "agent_id", {}),
    ("update_agent", "agent_id", {"name": "x"}),
    (
        "acquire_number",
        "quote_id",
        {"country_code": "us", "number_type": "local", "confirm_total_cents": 1},
    ),
]


@respx.mock
@pytest.mark.parametrize("hostile", _HOSTILE)
@pytest.mark.parametrize("tool,param,extra", _TOOL_CASES)
async def test_uuid_tools_refuse_hostile_ids_without_a_call(
    client: HailClient, tool: str, param: str, extra: dict, hostile: str
) -> None:
    catch_all = respx.route().mock(return_value=__import__("httpx").Response(500))
    result = await getattr(tools, tool)(client=client, **{param: hostile}, **extra)
    assert catch_all.call_count == 0
    assert result == {"error": f"{param} must be a UUID"}
    assert hostile not in json.dumps(result) or hostile == ""


_FREE_ID_CASES = [
    ("get_call", "call_id", {}),
    ("get_sms", "sms_id", {}),
    ("get_email", "email_id", {}),
    ("get_email_raw", "email_id", {}),
    ("get_email_events", "email_id", {}),
    ("get_email_attachment", "email_id", {"attachment_id": "att1"}),
    ("get_email_attachment", "attachment_id", {"email_id": "e1"}),
]


@respx.mock
@pytest.mark.parametrize("hostile", _HOSTILE)
@pytest.mark.parametrize("tool,param,extra", _FREE_ID_CASES)
async def test_other_id_tools_refuse_hostile_ids_without_a_call(
    client: HailClient, tool: str, param: str, extra: dict, hostile: str
) -> None:
    catch_all = respx.route().mock(return_value=__import__("httpx").Response(500))
    result = await getattr(tools, tool)(client=client, **{param: hostile}, **extra)
    assert catch_all.call_count == 0
    assert result == {"error": f"{param} is not a valid id"}
