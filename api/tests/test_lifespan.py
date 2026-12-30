"""Boot resilience: a deployment without HAIL_WEBHOOK_SECRET_KEY must start."""

from __future__ import annotations

import httpx
import pytest
from hailhq.api.main import app, lifespan
from hailhq.core.config import settings
from sqlalchemy.ext.asyncio import AsyncSession

from .conftest import insert_org_and_key


@pytest.fixture(autouse=True)
def _no_integrations(monkeypatch: pytest.MonkeyPatch) -> None:
    """Starting the API asks Nango which tools are set up: never from a test."""
    monkeypatch.setattr(settings, "nango_secret_key", "")


@pytest.mark.asyncio
async def test_lifespan_starts_without_webhook_secret_key(
    monkeypatch: pytest.MonkeyPatch,
    async_session: AsyncSession,  # pins session_scope() to the test DB
):
    monkeypatch.setattr(settings, "hail_webhook_secret_key", "")
    async with lifespan(app):
        pass  # boot + teardown without raising


@pytest.mark.asyncio
async def test_webhook_routes_503_without_secret_key(
    client: httpx.AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
    async_session: AsyncSession,
):
    monkeypatch.setattr(settings, "hail_webhook_secret_key", "")
    _, _, plain = await insert_org_and_key(async_session)
    resp = await client.post(
        "/webhooks",
        json={
            "target_url": "https://example.com/hook",
            "event_types": ["email.received"],
        },
        headers={"Authorization": f"Bearer {plain}"},
    )
    assert resp.status_code == 503


@pytest.mark.parametrize("value", ["twillio", "didww", ""])
async def test_lifespan_refuses_a_wrong_sender_id_sms_carrier(
    monkeypatch: pytest.MonkeyPatch, async_session: AsyncSession, value: str
):
    """``didww`` is a carrier but sends no SMS; the others are not carriers."""
    monkeypatch.setattr(settings, "sender_id_sms_carrier", value)
    with pytest.raises(RuntimeError, match="SENDER_ID_SMS_CARRIER") as exc:
        async with lifespan(app):
            pass
    assert "twilio, telnyx" in str(exc.value)


@pytest.mark.parametrize("value", ["twilio", "telnyx"])
async def test_lifespan_starts_with_an_sms_carrier(
    monkeypatch: pytest.MonkeyPatch, async_session: AsyncSession, value: str
):
    monkeypatch.setattr(settings, "sender_id_sms_carrier", value)
    async with lifespan(app):
        pass


@pytest.mark.asyncio
async def test_lifespan_waits_for_pending_sms_refusal_audits(
    monkeypatch: pytest.MonkeyPatch, async_session: AsyncSession
):
    """A refusal audit queued before shutdown must finish before the engine closes."""
    import asyncio

    from hailhq.api import sms_registration

    finished = asyncio.Event()

    async def slow_audit() -> None:
        await asyncio.sleep(0.05)
        finished.set()

    task = asyncio.create_task(slow_audit())
    sms_registration._audit_tasks.add(task)
    task.add_done_callback(sms_registration._audit_tasks.discard)
    async with lifespan(app):
        pass
    assert finished.is_set()


@pytest.mark.asyncio
async def test_lifespan_starts_every_job_on_the_background_pool(
    monkeypatch: pytest.MonkeyPatch, async_session: AsyncSession
):
    """A job started with a plain ``asyncio.create_task`` would share the
    request pool again, so a slow carrier could starve requests."""
    import asyncio

    from hailhq.core import db as core_db

    before = asyncio.all_tasks()
    async with lifespan(app):
        started = asyncio.all_tasks() - before
        assert started
        on_request_pool = [
            task.get_name()
            for task in started
            if not task.get_context().get(core_db._in_background)
        ]
        assert on_request_pool == []
