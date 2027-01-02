"""Tools whose success results no other test reaches.

``conftest.py`` checks every tool result against the tool's output schema.
These cases give the remaining tools a full API response, so each tool's
schema is checked against a success result.
"""

from __future__ import annotations

from uuid import uuid4

import httpx
import pytest
import respx
from hailhq.mcp import tools
from hailhq.mcp.hail_client import HailClient

from tests.test_tools import _email_domain, _email_inbox, _number_response

_BASE_URL = "http://hail-test"
_ID = str(uuid4())
_DNS_CHECK = {
    "kind": "custom",
    "dns_provider": {
        "id": "cloudflare",
        "name": "Cloudflare",
        "dns_url": "https://dash.cloudflare.com",
        "note": None,
    },
    "zone": "example.com",
    "records": [
        {
            "name": "mail.example.com",
            "value": "feedback-smtp.example.test",
            "type": "MX",
            "priority": 10,
            "observed": True,
        },
        {"name": "x._domainkey.example.com", "value": "x", "observed": None},
    ],
    "dmarc": {
        "present": False,
        "suggested": {"name": "_dmarc.example.com", "value": "v=DMARC1; p=none"},
    },
    "lookup_ok": True,
}
_UPLOAD = {
    "id": _ID,
    "purpose": "knowledge_document",
    "upload_url": "https://uploads.example.test/u/abc?sig=1",
    "method": "PUT",
    "content_type": "application/pdf",
    "max_bytes": 10_000_000,
    "expires_at": "2026-12-24T12:00:00Z",
}

# tool, HTTP method, API path, API response, tool arguments
_CALL_SETTINGS = {
    "follow_caller_language": True,
    "recording_enabled": False,
    "recording_available": True,
    "recording_retention_days": 30,
    "transcript_enabled": False,
    "transcript_retention_days": 30,
    "max_duration_seconds": None,
    "default_max_duration_seconds": 300,
    "ai_disclosure_line": None,
}
_CASES = [
    ("get_call_settings", "GET", "/call-settings", _CALL_SETTINGS, {}),
    (
        "update_call_settings",
        "PATCH",
        "/call-settings",
        _CALL_SETTINGS,
        {"follow_caller_language": True},
    ),
    (
        "get_email_domain",
        "GET",
        f"/email-domains/{_ID}",
        _email_domain(),
        {"domain_id": _ID},
    ),
    (
        "verify_email_domain",
        "POST",
        f"/email-domains/{_ID}/verify",
        _email_domain(),
        {"domain_id": _ID},
    ),
    (
        "check_email_domain_dns",
        "GET",
        f"/email-domains/{_ID}/dns-check",
        _DNS_CHECK,
        {"domain_id": _ID},
    ),
    (
        "route_email_domain",
        "PATCH",
        f"/email-domains/{_ID}",
        _email_domain(),
        {"domain_id": _ID, "clear_agent": True},
    ),
    (
        "set_email_domain_sending",
        "PATCH",
        f"/email-domains/{_ID}",
        _email_domain(),
        {"domain_id": _ID, "sends_enabled": True},
    ),
    (
        "set_hail_mail_address",
        "PATCH",
        f"/email-domains/{_ID}",
        _email_domain(kind="hail_mail"),
        {"domain_id": _ID, "workspace_prefix": "northgate"},
    ),
    (
        "list_email_inboxes",
        "GET",
        f"/email-domains/{_ID}/inboxes",
        {"items": [_email_inbox(str(uuid4()), _ID)]},
        {"domain_id": _ID},
    ),
    (
        "route_number",
        "PATCH",
        f"/numbers/{_ID}",
        _number_response(_ID),
        {"number_id": _ID, "clear_voice": True},
    ),
    (
        "create_file_upload",
        "POST",
        "/uploads",
        _UPLOAD,
        {
            "purpose": "knowledge_document",
            "filename": "manual.pdf",
            "content_type": "application/pdf",
        },
    ),
]


@pytest.mark.parametrize(("tool", "method", "path", "response", "args"), _CASES)
@respx.mock
async def test_success_result_matches_output_schema(
    tool, method, path, response, args
) -> None:
    respx.route(method=method, url=f"{_BASE_URL}{path}").mock(
        return_value=httpx.Response(200, json=response)
    )
    client = HailClient(base_url=_BASE_URL, api_key="test-key")
    try:
        result = await getattr(tools, tool)(client=client, **args)
    finally:
        await client.aclose()
    # conftest.py has checked the result against the output schema.
    assert not isinstance(result.get("error"), str), result
