"""File reads and reuse follow the authenticated sender's mail thread. The
person on a call has no such thread: a caller ID proves no email account."""

import uuid
from datetime import datetime, timezone
from unittest.mock import AsyncMock, MagicMock

import pytest
from hailhq.api import agent_email_context, deps
from hailhq.api.routes import emails
from hailhq.core.models import (
    AccountCredit,
    Call,
    Email,
    FileUpload,
    OrganizationMember,
    PhoneNumber,
    User,
)
from sqlalchemy import select

from tests.test_email_run_attachments import file, post
from tests.test_internal_agent_reply_email import (
    _internal_secret,  # noqa: F401 - provider fixture
    _seed,
)

INBOX = "/internal/agent/email-run/inbox"
SEND = "/internal/agent/email-run/send-email"


def _reading(inbound, att, **over):
    return {
        "inbound_email_id": str(inbound.id),
        "attachment_id": str(att.id),
        "attachment_format": "inspection_v1",
        **over,
    }


def _returning(inbound, att):
    return {
        "inbound_email_id": str(inbound.id),
        "tool_invocation_id": str(uuid.uuid4()),
        "recipient_name": "sender",
        "subject": "Your file",
        "body_text": "Here is your file.",
        "reply_to_email_id": str(inbound.id),
        "attachment_ids": [str(att.id)],
    }


@pytest.mark.parametrize("outcome", ["storage_unavailable", "timeout", "storage_error"])
async def test_file_storage_failures_record_safe_error_outcomes(
    client, async_session, monkeypatch, caplog, outcome
):
    _, _, _, inbound = await _seed(async_session)
    att = await file(async_session, inbound)
    private_marker = "private-file-path-and-content"
    s3 = AsyncMock()
    s3.fetch_raw.side_effect = (
        TimeoutError(private_marker)
        if outcome == "timeout"
        else OSError(private_marker)
    )
    monkeypatch.setattr(
        deps,
        "get_s3_mail_optional",
        lambda: None if outcome == "storage_unavailable" else s3,
    )
    span = MagicMock()
    operation = MagicMock()
    operation.return_value.__enter__.return_value = span
    monkeypatch.setattr(agent_email_context, "operation", operation)
    response = await post(client, INBOX, _reading(inbound, att))
    assert response.status_code == 200, response.text
    assert "could not be read" in response.json()["spoken"]
    operation.assert_called_once_with("agent.email.attachment.fetch")
    span.set_attribute.assert_called_once_with("outcome", outcome)
    assert span.set_status.call_args.args[0].name == "ERROR"
    span.record_exception.assert_not_called()
    assert private_marker not in caplog.text and private_marker not in response.text
    assert att.s3_key not in caplog.text


async def test_a_file_over_the_size_limit_is_never_fetched(
    client, async_session, monkeypatch
):
    _, _, _, inbound = await _seed(async_session)
    att = await file(async_session, inbound)
    att.size_bytes = 10 * 1024 * 1024 + 1
    await async_session.commit()
    s3 = AsyncMock()
    monkeypatch.setattr(deps, "get_s3_mail_optional", lambda: s3)
    result = await post(client, INBOX, _reading(inbound, att))
    assert "attachment_data" not in result.json()
    s3.fetch_raw.assert_not_awaited()


async def test_older_worker_never_receives_binary_tool_data(
    client, async_session, monkeypatch
):
    _, _, _, inbound = await _seed(async_session)
    att = await file(async_session, inbound)
    s3 = AsyncMock()
    monkeypatch.setattr(deps, "get_s3_mail_optional", lambda: s3)
    result = await post(client, INBOX, _reading(inbound, att, attachment_format=None))
    assert "attachment_data" not in result.json() and "base64" not in result.text
    s3.fetch_raw.assert_not_awaited()


async def test_text_attachment_rejects_a_cursor_inside_a_utf8_character(
    client, async_session, monkeypatch
):
    _, _, _, inbound = await _seed(async_session)
    att = await file(async_session, inbound)
    raw = "éfinal".encode()
    att.content_type = "text/plain"
    att.size_bytes = len(raw)
    await async_session.commit()
    s3 = AsyncMock()
    s3.fetch_raw.return_value = raw
    monkeypatch.setattr(deps, "get_s3_mail_optional", lambda: s3)
    result = await post(client, INBOX, _reading(inbound, att, text_offset=1))
    assert result.status_code == 200, result.text
    assert "text position" in result.json()["spoken"]
    assert "continuation" not in result.json()


async def test_a_returned_file_is_kept_with_the_sent_email(
    client, async_session, monkeypatch, email_mock
):
    org, _, _, inbound = await _seed(async_session)
    att = await file(async_session, inbound)
    s3 = AsyncMock()
    s3.fetch_raw.return_value = b"pngdata"
    monkeypatch.setattr(emails, "get_s3_mail", lambda: s3)
    result = await post(client, SEND, _returning(inbound, att))
    assert result.json()["ok"] is True, result.text
    kept = (await async_session.execute(select(FileUpload))).scalar_one()
    assert kept.s3_key.startswith(f"outbound-attachments/{org}/")
    assert kept.first_used_at is not None
    s3.put_attachment.assert_awaited_once_with(
        kept.s3_key, b"pngdata", att.content_type
    )


async def test_failed_retained_copy_never_sends_and_remains_collectible(
    client, async_session, monkeypatch, email_mock
):
    _, _, _, inbound = await _seed(async_session)
    att = await file(async_session, inbound)
    s3 = AsyncMock()
    s3.fetch_raw.return_value = b"pngdata"
    s3.put_attachment.side_effect = OSError("storage unavailable")
    monkeypatch.setattr(emails, "get_s3_mail", lambda: s3)
    result = await post(client, SEND, _returning(inbound, att))
    assert result.json()["ok"] is False
    email_mock.send_email.assert_not_called()
    upload = (await async_session.execute(select(FileUpload))).scalar_one()
    assert upload.first_used_at is None and upload.uploaded_at is not None


@pytest.mark.parametrize("transport", ["phone", "browser"])
async def test_a_call_reads_and_returns_no_mail(
    client, async_session, monkeypatch, email_mock, transport
):
    """Not even when the person on it has the sender's phone or address."""
    org, agent, _, inbound = await _seed(async_session)
    att = await file(async_session, inbound)
    now = datetime.now(timezone.utc)
    user = await async_session.scalar(
        select(User).where(User.email == inbound.from_address)
    )
    if user is None:
        user = User(
            id=uuid.uuid4(),
            name="Sam Lee",
            email=inbound.from_address,
            email_verified=True,
            created_at=now,
        )
        async_session.add(user)
        async_session.add(
            OrganizationMember(
                id=uuid.uuid4(),
                user_id=user.id,
                organization_id=org,
                role="owner",
                created_at=now,
            )
        )
    user.phone_number = "+12125550123"
    phone = {}
    if transport == "phone":
        number = PhoneNumber(
            organization_id=org,
            e164="+12125550199",
            country_code="US",
            number_type="local",
            capabilities=["voice"],
            provisioning_state="active",
            provider="twilio",
        )
        async_session.add(number)
        await async_session.flush()
        phone = {
            "from_number_id": number.id,
            "from_e164": number.e164,
            "to_e164": user.phone_number,
            "provider": "twilio",
        }
    call = Call(
        organization_id=org,
        agent_id=agent.id,
        status="in_progress",
        voice_config={},
        answered_at=now,
        **(
            phone
            or {
                "transport": "browser",
                "provider": "browser",
                "direction": "inbound",
                "max_duration_seconds": 300,
                "metadata_": {"browser_contacts": {"email": user.email}},
            }
        ),
    )
    async_session.add_all(
        [
            call,
            AccountCredit(
                organization_id=org,
                kind="credit",
                channel="credit",
                amount_cents=1000,
                source="test",
            ),
        ]
    )
    await async_session.commit()
    s3 = AsyncMock()
    monkeypatch.setattr(deps, "get_s3_mail_optional", lambda: s3)
    monkeypatch.setattr(emails, "get_s3_mail", lambda: s3)

    read = await post(client, "/internal/agent/inbox", {"call_id": str(call.id)})
    assert read.status_code == 200, read.text
    assert "quoted_untrusted_messages" not in read.json()
    sent = await post(
        client,
        "/internal/agent/send-email",
        {
            "call_id": str(call.id),
            "tool_invocation_id": str(uuid.uuid4()),
            "recipient_name": "me",
            "subject": "Original",
            "body_text": "Your file.",
            "reply_to_email_id": str(inbound.id),
            "attachment_ids": [str(att.id)],
        },
    )
    assert sent.status_code == 200 and sent.json()["ok"] is False, sent.text
    s3.fetch_raw.assert_not_awaited()
    email_mock.send_email.assert_not_awaited()
    assert (
        await async_session.scalars(select(Email).where(Email.direction == "outbound"))
    ).all() == []
