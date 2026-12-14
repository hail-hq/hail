"""Tests for the carrier-verification tools.

The MCP server only reads and cancels registrations. Filing, identity
documents and carrier codes happen in the console, so results carry a
``console_url`` and no tool takes those inputs.
"""

from __future__ import annotations

import json
from uuid import uuid4

import httpx
import pytest
import respx
from hailhq.core.config import settings
from hailhq.mcp import tools
from hailhq.mcp.hail_client import HailClient

_BASE_URL = "http://hail-test"
_API_KEY = "test-key"
_MIB = 1024 * 1024
_UPLOAD = "5a0e0c2e-0000-4000-8000-0000000000aa"
_LINK = {
    "id": _UPLOAD,
    "purpose": "email_attachment",
    "upload_url": f"https://api.example.test/v1/uploads/{_UPLOAD}?token=TOK-_1",
    "method": "PUT",
    "content_type": "image/jpeg",
    "max_bytes": 10 * _MIB,
    "expires_at": "2026-11-09T18:15:00Z",
}


@pytest.fixture()
async def client() -> HailClient:
    c = HailClient(base_url=_BASE_URL, api_key=_API_KEY)
    try:
        yield c
    finally:
        await c.aclose()


def _verification(vid: str | None = None, state: str = "submitted", **extra) -> dict:
    return {
        "id": vid or str(uuid4()),
        "country_code": "GB",
        "number_type": "mobile",
        "subject_type": "person",
        "purpose": "number",
        "state": state,
        "rejection_reason": None,
        "created_at": "2026-10-01T10:00:00+00:00",
        "updated_at": "2026-10-01T10:00:00+00:00",
        "submitted_at": "2026-10-01T10:00:01+00:00",
        "approved_at": None,
        **extra,
    }


@respx.mock
async def test_list_verifications(client: HailClient) -> None:
    rows = [_verification(), _verification(state="approved")]
    route = respx.get(f"{_BASE_URL}/verifications").mock(
        return_value=httpx.Response(200, json=rows)
    )
    result = await tools.list_verifications(client=client)
    assert route.called
    assert [r["state"] for r in result["items"]] == ["submitted", "approved"]


@respx.mock
async def test_get_verification(client: HailClient) -> None:
    vid = str(uuid4())
    route = respx.get(f"{_BASE_URL}/verifications/{vid}").mock(
        return_value=httpx.Response(
            200, json=_verification(vid, state="rejected", rejection_reason="blurry")
        )
    )
    result = await tools.get_verification(client=client, verification_id=vid)
    assert route.called
    assert result["state"] == "rejected"
    assert result["rejection_reason"] == "blurry"


@respx.mock
async def test_get_verification_404(client: HailClient) -> None:
    vid = str(uuid4())
    respx.get(f"{_BASE_URL}/verifications/{vid}").mock(
        return_value=httpx.Response(404, json={"detail": "not found"})
    )
    result = await tools.get_verification(client=client, verification_id=vid)
    assert result == {"error": "resource not found"}


@respx.mock
async def test_cancel_verification(client: HailClient) -> None:
    vid = str(uuid4())
    route = respx.delete(f"{_BASE_URL}/verifications/{vid}").mock(
        return_value=httpx.Response(200, json=_verification(vid, state="cancelled"))
    )
    result = await tools.cancel_verification(client=client, verification_id=vid)
    assert route.called
    assert result["state"] == "cancelled"


@respx.mock
async def test_cancel_verification_409_under_review(client: HailClient) -> None:
    vid = str(uuid4())
    respx.delete(f"{_BASE_URL}/verifications/{vid}").mock(
        return_value=httpx.Response(
            409,
            json={"detail": "this verification is under review; wait for the result"},
        )
    )
    result = await tools.cancel_verification(client=client, verification_id=vid)
    assert result == {"error": "this verification is under review; wait for the result"}


@respx.mock
async def test_get_verification_204_returns_a_fixed_error(client: HailClient) -> None:
    vid = str(uuid4())
    respx.get(f"{_BASE_URL}/verifications/{vid}").mock(return_value=httpx.Response(204))
    result = await tools.get_verification(client=client, verification_id=vid)
    assert result == {"error": "unexpected error; try again"}


@respx.mock
async def test_get_verification_bad_json_returns_a_fixed_error(
    client: HailClient,
) -> None:
    vid = str(uuid4())
    respx.get(f"{_BASE_URL}/verifications/{vid}").mock(
        return_value=httpx.Response(200, text="SENTINEL_BODY not json")
    )
    result = await tools.get_verification(client=client, verification_id=vid)
    assert result == {"error": "unexpected error; try again"}


@respx.mock
@pytest.mark.parametrize("tool", ["get_verification", "cancel_verification"])
async def test_verification_id_tools_map_transport_errors(
    client: HailClient, tool: str
) -> None:
    vid = str(uuid4())
    respx.route().mock(side_effect=httpx.ReadTimeout("SENTINEL_TIMEOUT_TEXT"))
    result = await getattr(tools, tool)(client=client, verification_id=vid)
    assert result == {"error": "request timed out or failed; try again"}


@respx.mock
async def test_list_verifications_maps_transport_and_decode_errors(
    client: HailClient,
) -> None:
    route = respx.get(f"{_BASE_URL}/verifications")
    route.mock(side_effect=httpx.ConnectError("SENTINEL_TEXT"))
    assert await tools.list_verifications(client=client) == {
        "error": "request timed out or failed; try again"
    }
    route.mock(return_value=httpx.Response(200, text="SENTINEL_BODY"))
    assert await tools.list_verifications(client=client) == {
        "error": "unexpected error; try again"
    }


@respx.mock
async def test_cancel_verification_bad_body_returns_a_fixed_error(
    client: HailClient,
) -> None:
    vid = str(uuid4())
    respx.delete(f"{_BASE_URL}/verifications/{vid}").mock(
        return_value=httpx.Response(200, json={"id": "SENTINEL_ID"})
    )
    result = await tools.cancel_verification(client=client, verification_id=vid)
    assert result == {"error": "unexpected error; try again"}


@respx.mock
async def test_list_verifications_sends_purpose(client: HailClient) -> None:
    route = respx.get(f"{_BASE_URL}/verifications").mock(
        return_value=httpx.Response(200, json=[])
    )
    await tools.list_verifications(client=client, purpose="sms")
    assert route.calls[0].request.url.params["purpose"] == "sms"
    await tools.list_verifications(client=client)
    assert "purpose" not in route.calls[1].request.url.params


async def test_list_and_get_carry_confirmation(client: HailClient) -> None:
    vid = str(uuid4())
    with respx.mock:
        respx.get(f"{_BASE_URL}/verifications/{vid}").mock(
            return_value=httpx.Response(
                200, json=_verification(vid, purpose="sms", confirmation="code")
            )
        )
        result = await tools.get_verification(client=client, verification_id=vid)
    assert result["confirmation"] == "code"


@respx.mock
async def test_sms_runtime_readiness_survives_mcp_response(client: HailClient) -> None:
    vid = str(uuid4())
    respx.get(f"{_BASE_URL}/verifications/{vid}").mock(
        return_value=httpx.Response(
            200,
            json=_verification(
                vid,
                purpose="sms",
                step="runtime_setup",
                campaign_accepted=True,
                runtime_ready=False,
            ),
        )
    )
    result = await tools.get_verification(client=client, verification_id=vid)
    assert result["step"] == "runtime_setup"
    assert result["campaign_accepted"] is True
    assert result["runtime_ready"] is False


async def test_create_file_upload_checks_the_purpose_locally(
    client: HailClient,
) -> None:
    result = await tools.create_file_upload(
        client=client, purpose="other", filename="a", content_type="a/b"
    )
    assert "purpose" in result["error"]


@respx.mock
async def test_create_file_upload_refuses_a_url_that_would_break_the_shell(
    client: HailClient,
) -> None:
    bad = {**_LINK, "upload_url": "https://x.test/a?token=' ; rm -rf ~ '"}
    respx.post(f"{_BASE_URL}/uploads").mock(return_value=httpx.Response(201, json=bad))
    result = await tools.create_file_upload(
        client=client,
        purpose="email_attachment",
        filename="p.jpg",
        content_type="image/jpeg",
    )
    assert "error" in result
    assert "rm -rf" not in json.dumps(result)


@respx.mock
async def test_create_file_upload_maps_api_errors(client: HailClient) -> None:
    respx.post(f"{_BASE_URL}/uploads").mock(
        return_value=httpx.Response(
            429, json={"detail": "too many unused upload links (50)"}
        )
    )
    result = await tools.create_file_upload(
        client=client,
        purpose="email_attachment",
        filename="a.csv",
        content_type="text/csv",
    )
    assert "429" in result["error"]


@pytest.mark.parametrize("purpose", ["verification_document", "sms_evidence"])
async def test_create_file_upload_refuses_console_only_purposes(
    client: HailClient, purpose: str
) -> None:
    # Identity documents and texting evidence are uploaded in the console.
    with respx.mock(assert_all_called=False) as router:
        route = router.post(f"{_BASE_URL}/uploads")
        result = await tools.create_file_upload(
            client=client,
            purpose=purpose,
            filename="a.pdf",
            content_type="application/pdf",
        )
    assert "purpose" in result["error"]
    assert route.call_count == 0


@respx.mock
async def test_verification_results_link_to_the_console(
    client: HailClient, monkeypatch
) -> None:
    monkeypatch.setattr(settings, "hail_base_url", "https://site.example")
    plain = _verification()
    fixing = _verification(purpose="sms", step="needs_information")
    respx.get(f"{_BASE_URL}/verifications").mock(
        return_value=httpx.Response(200, json=[plain, fixing])
    )
    respx.get(f"{_BASE_URL}/verifications/{fixing['id']}").mock(
        return_value=httpx.Response(200, json=fixing)
    )
    listed = await tools.list_verifications(client=client)
    assert [v["console_url"] for v in listed["items"]] == [
        "https://site.example/console/numbers#number-paperwork",
        f"https://site.example/console/numbers?amend={fixing['id']}#us-texting",
    ]
    one = await tools.get_verification(client=client, verification_id=fixing["id"])
    assert one["console_url"] == listed["items"][1]["console_url"]


@respx.mock
async def test_verification_console_url_is_null_without_a_website(
    client: HailClient, monkeypatch
) -> None:
    monkeypatch.setattr(settings, "hail_base_url", None)
    row = _verification()
    respx.get(f"{_BASE_URL}/verifications/{row['id']}").mock(
        return_value=httpx.Response(200, json=row)
    )
    result = await tools.get_verification(client=client, verification_id=row["id"])
    assert result["console_url"] is None
