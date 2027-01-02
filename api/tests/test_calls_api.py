"""Integration tests for the v1 calls API.

The conftest's ``async_session`` fixture installs the test sessionmaker
into ``hailhq.core.db._sessionmaker`` so ``session_scope()`` (used by
audit-log writes and the LiveKit-failure update path) talks to the test
database without any FastAPI dep override.
"""

from __future__ import annotations

import uuid
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import httpx
import pytest
from hailhq.api.numbers import TRIAL_CALL_HINT, numbers_page
from hailhq.api.routes.calls import apply_agent_defaults
from hailhq.core.billing import CALL_META_BILLED
from hailhq.core.call_limits import (
    HANDOVER_PICKUP_CHECK_SECONDS,
    HANDOVER_SETTLE_SECONDS,
)
from hailhq.core.call_trial import (
    CALL_TRIAL_LIMIT,
    UNDIALED_PER_HOUR,
)
from hailhq.core.config import settings
from hailhq.core.free_tests import FREE_CALL_SECONDS
from hailhq.core.models import (
    Agent,
    ApiKey,
    AuditLog,
    Call,
    CallEvent,
    OrganizationCallSettings,
    OrgProviderConfig,
    PhoneCheck,
    PhoneNumber,
    SipConnection,
    WebhookDelivery,
    WebhookSubscription,
)
from hailhq.core.pool import CALL_META_FROM_POOL
from hailhq.core.prompts import call_details_section
from hailhq.core.schemas import CALL_CONTEXT_MAX_CHARS, CallCreate
from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from .conftest import insert_org_and_key, verify_trial_phone

# --------------------------------------------------------------------------- #
# POST /calls
# --------------------------------------------------------------------------- #


async def test_post_calls_unauthenticated_returns_401(
    client: httpx.AsyncClient,
) -> None:
    resp = await client.post(
        "/calls",
        json={
            "to": "+14155559999",
            "system_prompt": "hi",
            "recipient_consent": True,
        },
    )
    assert resp.status_code == 401


async def test_post_calls_invalid_body_returns_422(
    client: httpx.AsyncClient,
    org_and_key: tuple[str, ApiKey, str],
) -> None:
    _, _, plain = org_and_key
    resp = await client.post(
        "/calls",
        json={"to": "4155559999", "system_prompt": "hi"},  # not E.164
        headers={"Authorization": f"Bearer {plain}"},
    )
    assert resp.status_code == 422


async def test_post_calls_accepts_prompt_and_llm_together(
    client: httpx.AsyncClient,
    async_session: AsyncSession,
    org_and_key: tuple[str, ApiKey, str],
    livekit_mock: AsyncMock,
    add_phone_number,
    monkeypatch,
) -> None:
    """Prompt + BYO endpoint: accepted, and both ride the dispatch metadata
    so the voicebot composes the preamble + prompt for the BYO LLM."""
    from hailhq.core.config import settings

    monkeypatch.setattr(settings, "hail_provider_secret_key", "")

    org_id, _, plain = org_and_key
    await add_phone_number(async_session, org_id)

    resp = await client.post(
        "/calls",
        json={
            "to": "+14155559999",
            "system_prompt": "hi",
            # A resolvable public https host, the route's SSRF guard does
            # real DNS, so a .example.com placeholder would 422 here.
            "llm": {
                "base_url": "https://api.openai.com/v1",
                "api_key": "k",
                "model": "m",
            },
            "recipient_consent": True,
        },
        headers={"Authorization": f"Bearer {plain}"},
    )
    assert resp.status_code == 201, resp.text

    metadata = livekit_mock.dispatch_agent.await_args.kwargs["metadata"]
    assert metadata["system_prompt"] == "hi"
    assert metadata["llm"]["base_url"] == "https://api.openai.com/v1"
    assert metadata["llm"]["model"] == "m"


async def test_post_calls_rejects_neither_prompt_nor_llm(
    client: httpx.AsyncClient,
    org_and_key: tuple[str, ApiKey, str],
) -> None:
    """Neither field is still a 422, the one surviving half of the rule."""
    _, _, plain = org_and_key
    resp = await client.post(
        "/calls",
        json={"to": "+14155559999", "recipient_consent": True},
        headers={"Authorization": f"Bearer {plain}"},
    )
    assert resp.status_code == 422
    assert "either system_prompt, llm or agent_id" in resp.text


# --------------------------------------------------------------------------- #
# Consent attestation / marketing-vs-informational gate
# --------------------------------------------------------------------------- #


async def test_post_calls_rejects_missing_recipient_consent(
    client: httpx.AsyncClient,
    org_and_key: tuple[str, ApiKey, str],
) -> None:
    """``recipient_consent`` is required, omitting it is a 422, not a default."""
    _, _, plain = org_and_key
    resp = await client.post(
        "/calls",
        json={"to": "+14155559999", "system_prompt": "hi"},
        headers={"Authorization": f"Bearer {plain}"},
    )
    assert resp.status_code == 422


async def test_post_calls_rejects_false_recipient_consent(
    client: httpx.AsyncClient,
    async_session: AsyncSession,
    org_and_key: tuple[str, ApiKey, str],
    add_phone_number,
) -> None:
    """``recipient_consent: false`` is rejected before any Call row is created."""
    org_id, _, plain = org_and_key
    await add_phone_number(async_session, org_id)

    resp = await client.post(
        "/calls",
        json={
            "to": "+14155559999",
            "system_prompt": "hi",
            "recipient_consent": False,
        },
        headers={"Authorization": f"Bearer {plain}"},
    )
    assert resp.status_code == 422
    assert "recipient_consent" in resp.json()["detail"][0]["msg"]

    rows = (await async_session.execute(select(Call))).scalars().all()
    assert rows == []


async def test_post_calls_rejects_marketing_without_consent_source(
    client: httpx.AsyncClient,
    async_session: AsyncSession,
    org_and_key: tuple[str, ApiKey, str],
    add_phone_number,
) -> None:
    """Marketing calls need a documented ``consent_source``, not just a bare boolean."""
    org_id, _, plain = org_and_key
    await add_phone_number(async_session, org_id)

    resp = await client.post(
        "/calls",
        json={
            "to": "+14155559999",
            "system_prompt": "hi",
            "recipient_consent": True,
            "message_type": "marketing",
        },
        headers={"Authorization": f"Bearer {plain}"},
    )
    assert resp.status_code == 422
    assert "consent_source" in resp.json()["detail"][0]["msg"]

    rows = (await async_session.execute(select(Call))).scalars().all()
    assert rows == []


async def test_post_calls_marketing_with_consent_source_succeeds(
    client: httpx.AsyncClient,
    org_and_key: tuple[str, ApiKey, str],
    livekit_mock: AsyncMock,
    add_phone_number,
    async_session: AsyncSession,
) -> None:
    org_id, _, plain = org_and_key
    await add_phone_number(async_session, org_id)

    resp = await client.post(
        "/calls",
        json={
            "to": "+14155559999",
            "system_prompt": "hi",
            "recipient_consent": True,
            "message_type": "marketing",
            "consent_source": "signup_form",
            "consent_obtained_at": "2026-01-01T00:00:00Z",
        },
        headers={"Authorization": f"Bearer {plain}"},
    )
    assert resp.status_code == 201, resp.text

    audit = (
        await async_session.execute(
            select(AuditLog).where(AuditLog.action == "call.create")
        )
    ).scalar_one()
    assert audit.payload["recipient_consent"] is True
    assert audit.payload["consent_source"] == "signup_form"
    assert audit.payload["consent_obtained_at"] == "2026-01-01T00:00:00+00:00"
    assert audit.payload["message_type"] == "marketing"


async def test_post_calls_without_a_number_of_its_own_is_refused(
    client: httpx.AsyncClient,
    async_session: AsyncSession,
    free_org_and_key: tuple[str, ApiKey, str],
    livekit_mock: AsyncMock,
    add_phone_number,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A workspace with no number of its own gets 422 with the page where it
    gets one, even when a free pool number exists. Nothing is reserved,
    dispatched or stored, and the send intent check (a paid model call)
    never runs."""
    from hailhq.api.routes import calls as calls_route

    intent = AsyncMock()
    monkeypatch.setattr(calls_route, "check_send_intent_released", intent)
    _, _, plain = free_org_and_key
    pool_pn = await add_phone_number(
        async_session, organization_id=None, e164="+14155550100", is_pool=True
    )
    resp = await client.post(
        "/calls",
        json={"to": "+14155559999", "system_prompt": "hi", "recipient_consent": True},
        headers={"Authorization": f"Bearer {plain}"},
    )
    assert resp.status_code == 422, resp.text
    detail = resp.json()["detail"][0]
    assert detail["loc"] == ["body", "from"]
    assert numbers_page() in detail["msg"]
    # The phone is not proved: the refusal offers the free trial calls.
    assert TRIAL_CALL_HINT in detail["msg"]
    intent.assert_not_awaited()
    livekit_mock.dispatch_agent.assert_not_awaited()
    assert (await async_session.execute(select(func.count(Call.id)))).scalar() == 0
    await async_session.refresh(pool_pn)
    assert pool_pn.reserved_call_id is None


async def test_post_calls_from_a_text_only_number_is_refused(
    client: httpx.AsyncClient,
    async_session: AsyncSession,
    org_and_key: tuple[str, ApiKey, str],
    add_phone_number,
) -> None:
    """A workspace whose only number cannot place calls is refused the same
    way: it has no number that can call."""
    org_id, _, plain = org_and_key
    own = await add_phone_number(async_session, org_id, e164="+14155550111")
    own.capabilities = ["sms"]
    await async_session.commit()
    resp = await client.post(
        "/calls",
        json={"to": "+14155559999", "system_prompt": "hi", "recipient_consent": True},
        headers={"Authorization": f"Bearer {plain}"},
    )
    assert resp.status_code == 422, resp.text
    assert numbers_page() in resp.json()["detail"][0]["msg"]


_TRIAL_PHONE = "+14155559999"
_CALL = {"to": _TRIAL_PHONE, "system_prompt": "hi", "recipient_consent": True}


async def _prove(session: AsyncSession, org_id, phone: str = _TRIAL_PHONE, **check):
    """The workspace typed back a code Hail sent to ``phone``."""
    now = datetime.now(timezone.utc)
    values = {
        "method": "sms",
        "verified_at": now,
        "created_at": now - timedelta(minutes=2),
        **check,
    }
    session.add(PhoneCheck(organization_id=org_id, phone_e164=phone, **values))
    await session.commit()


async def _past_trial_calls(
    session: AsyncSession,
    org_id,
    number: PhoneNumber,
    n: int,
    status="completed",
    end_reason="normal_hangup",
    answered=True,
    dialed=True,
) -> None:
    for _ in range(n):
        session.add(
            Call(
                organization_id=org_id,
                from_number_id=number.id,
                from_e164=number.e164,
                provider=number.provider,
                to_e164=_TRIAL_PHONE,
                direction="outbound",
                status=status,
                end_reason=end_reason,
                answered_at=datetime.now(timezone.utc) if answered else None,
                voice_config={},
                metadata_={
                    "call_trial": "dialed" if dialed else True,
                    CALL_META_FROM_POOL: True,
                },
            )
        )
    await session.commit()


async def test_trial_call_goes_only_to_a_phone_proved_by_code(
    client: httpx.AsyncClient,
    async_session: AsyncSession,
    livekit_mock: AsyncMock,
    add_phone_number,
) -> None:
    """A workspace with no number and no credits places a free trial call
    from a pool number to a phone it proved with a code: not billed, capped
    at the trial's length, the pool number reserved for it. A call to any
    other phone is refused."""
    org_id, _, plain = await insert_org_and_key(async_session, initial_credit_cents=0)
    pool_pn = await add_phone_number(
        async_session, organization_id=None, e164="+14155550100", is_pool=True
    )
    await _prove(async_session, org_id)
    headers = {"Authorization": f"Bearer {plain}"}

    other = await client.post(
        "/calls", json={**_CALL, "to": "+14155550142"}, headers=headers
    )
    assert other.status_code == 422, other.text
    assert TRIAL_CALL_HINT in other.json()["detail"][0]["msg"]

    resp = await client.post("/calls", json=_CALL, headers=headers)
    assert resp.status_code == 201, resp.text
    assert resp.json()["from_e164"] == pool_pn.e164
    call = (await async_session.execute(select(Call))).scalar_one()
    assert call.metadata_["call_trial"] == "dialed"
    assert call.metadata_[CALL_META_FROM_POOL] is True
    assert call.metadata_[CALL_META_BILLED] is False
    assert call.max_duration_seconds == FREE_CALL_SECONDS
    await async_session.refresh(pool_pn)
    assert pool_pn.reserved_call_id == call.id


async def test_trial_call_stays_in_countries_hail_sells_numbers_in(
    client: httpx.AsyncClient,
    async_session: AsyncSession,
    livekit_mock: AsyncMock,
    add_phone_number,
) -> None:
    """A trial texting phone can be in any country Hail can text. It gets free
    trial calls only where Hail sells numbers, like every other code call."""
    org_id, _, plain = await insert_org_and_key(async_session, initial_credit_cents=0)
    await add_phone_number(
        async_session, organization_id=None, e164="+14155550100", is_pool=True
    )
    phone = "+6797012345"  # Fiji: Hail texts it and sells no number there
    await verify_trial_phone(async_session, org_id, phone)
    headers = {"Authorization": f"Bearer {plain}"}

    resp = await client.post("/calls", json={**_CALL, "to": phone}, headers=headers)
    assert resp.status_code == 422, resp.text
    assert "Free trial calls do not reach this country." in (
        resp.json()["detail"][0]["msg"]
    )
    livekit_mock.dispatch_agent.assert_not_awaited()
    assert (await client.get("/calls/trial", headers=headers)).json()["phones"] == []


async def test_a_carried_over_phone_check_gives_no_trial_call(
    client: httpx.AsyncClient,
    async_session: AsyncSession,
    org_and_key: tuple[str, ApiKey, str],
    livekit_mock: AsyncMock,
    add_phone_number,
) -> None:
    """A phone check carried over from before checks existed (no code typed
    back) does not prove the phone."""
    org_id, _, plain = org_and_key
    await add_phone_number(
        async_session, organization_id=None, e164="+14155550100", is_pool=True
    )
    now = datetime.now(timezone.utc)
    await _prove(async_session, org_id, method="existing", created_at=now)
    resp = await client.post(
        "/calls", json=_CALL, headers={"Authorization": f"Bearer {plain}"}
    )
    assert resp.status_code == 422, resp.text
    livekit_mock.dispatch_agent.assert_not_awaited()


async def test_trial_calls_end_at_the_limit(
    client: httpx.AsyncClient,
    async_session: AsyncSession,
    free_org_and_key: tuple[str, ApiKey, str],
    livekit_mock: AsyncMock,
    add_phone_number,
) -> None:
    """A workspace gets CALL_TRIAL_LIMIT trial calls, ever. Calls that failed
    before their dial (Hail's setup, a bad provider key) do not count; a
    failed dial, one answered that then failed, and one that rang unanswered
    do. Then the refusal says the trial is used and where to get a number,
    without offering it again."""
    org_id, _, plain = free_org_and_key
    pool_pn = await add_phone_number(
        async_session, organization_id=None, e164="+14155550100", is_pool=True
    )
    await _prove(async_session, org_id)
    await _past_trial_calls(
        async_session,
        org_id,
        pool_pn,
        3,
        status="failed",
        end_reason="carrier_route_failed",
        answered=False,
        dialed=False,
    )
    await _past_trial_calls(
        async_session,
        org_id,
        pool_pn,
        3,
        status="failed",
        end_reason="provider_key_error",
        answered=False,
        dialed=False,
    )
    await _past_trial_calls(
        async_session,
        org_id,
        pool_pn,
        1,
        status="failed",
        end_reason="llm_endpoint_failed",
    )
    # A failed dial may have rung the phone: it counts.
    await _past_trial_calls(
        async_session,
        org_id,
        pool_pn,
        1,
        status="failed",
        end_reason="sip_participant_failed",
        answered=False,
    )
    await _past_trial_calls(
        async_session,
        org_id,
        pool_pn,
        1,
        status="no_answer",
        end_reason="user_unavailable",
        answered=False,
    )
    await _past_trial_calls(async_session, org_id, pool_pn, CALL_TRIAL_LIMIT - 4)
    headers = {"Authorization": f"Bearer {plain}"}

    last = await client.post("/calls", json=_CALL, headers=headers)
    assert last.status_code == 201, last.text
    await async_session.execute(
        update(Call)
        .where(Call.id == uuid.UUID(last.json()["id"]))
        .values(status="completed", end_reason="normal_hangup")
    )
    await async_session.execute(update(PhoneNumber).values(reserved_call_id=None))
    await async_session.commit()

    resp = await client.post("/calls", json=_CALL, headers=headers)
    assert resp.status_code == 422, resp.text
    msg = resp.json()["detail"][0]["msg"]
    assert "has used its free trial calls" in msg
    assert numbers_page() in msg
    # A call to another phone no longer offers the trial either.
    other = await client.post(
        "/calls", json={**_CALL, "to": "+14155550142"}, headers=headers
    )
    assert TRIAL_CALL_HINT not in other.json()["detail"][0]["msg"]


async def test_trial_calls_to_one_phone_share_one_total(
    client: httpx.AsyncClient,
    async_session: AsyncSession,
    livekit_mock: AsyncMock,
    add_phone_number,
) -> None:
    """One phone gets CALL_TRIAL_LIMIT trial calls across every workspace,
    so new workspaces cannot add up free calls to it."""
    pool_pn = await add_phone_number(
        async_session, organization_id=None, e164="+14155550100", is_pool=True
    )
    first_org, _, _ = await insert_org_and_key(async_session, org_slug="first")
    await _past_trial_calls(async_session, first_org, pool_pn, CALL_TRIAL_LIMIT)
    org_id, _, plain = await insert_org_and_key(
        async_session, org_slug="second", initial_credit_cents=0
    )
    await _prove(async_session, org_id)
    resp = await client.post(
        "/calls", json=_CALL, headers={"Authorization": f"Bearer {plain}"}
    )
    assert resp.status_code == 422, resp.text
    assert "This phone has used all its free trial calls" in (
        resp.json()["detail"][0]["msg"]
    )


async def test_one_trial_call_at_a_time(
    client: httpx.AsyncClient,
    async_session: AsyncSession,
    free_org_and_key: tuple[str, ApiKey, str],
    livekit_mock: AsyncMock,
    add_phone_number,
) -> None:
    """A workspace places one free trial call at a time: the next one gets
    429 until the first ends. A trial call has no one to hand over to and
    keeps its time limit (no extend_call in the voicebot)."""
    org_id, _, plain = free_org_and_key
    await add_phone_number(
        async_session, organization_id=None, e164="+14155550100", is_pool=True
    )
    await add_phone_number(
        async_session, organization_id=None, e164="+14155550101", is_pool=True
    )
    await _prove(async_session, org_id)
    headers = {"Authorization": f"Bearer {plain}"}
    first = await client.post("/calls", json=_CALL, headers=headers)
    assert first.status_code == 201, first.text
    meta = livekit_mock.dispatch_agent.await_args.kwargs["metadata"]
    assert meta["call_trial"] is True
    assert meta["handover_targets"] == []
    second = await client.post("/calls", json=_CALL, headers=headers)
    assert second.status_code == 429, second.text
    assert "still going" in second.json()["detail"]


@pytest.mark.parametrize("other_workspace", [False, True])
@pytest.mark.parametrize("reason", ["provider_key_error", "agent_dispatch_failed"])
async def test_trial_calls_that_keep_failing_wait_an_hour(
    client: httpx.AsyncClient,
    async_session: AsyncSession,
    free_org_and_key: tuple[str, ApiKey, str],
    livekit_mock: AsyncMock,
    add_phone_number,
    reason: str,
    other_workspace: bool,
) -> None:
    """Trial calls that fail before their dial leave the trial unused, but
    after UNDIALED_PER_HOUR in an hour, of the workspace or to the phone from
    another workspace, the next one waits: 429, no dispatch.
    Once the hour has passed, a trial call goes out again."""
    org_id, _, plain = free_org_and_key
    pool_pn = await add_phone_number(
        async_session, organization_id=None, e164="+14155550100", is_pool=True
    )
    await _prove(async_session, org_id)
    failed_org = org_id
    if other_workspace:
        failed_org, _, _ = await insert_org_and_key(async_session, org_slug="other")
    await _past_trial_calls(
        async_session,
        failed_org,
        pool_pn,
        UNDIALED_PER_HOUR,
        status="failed",
        end_reason=reason,
        answered=False,
        dialed=False,
    )
    headers = {"Authorization": f"Bearer {plain}"}
    refused = await client.post("/calls", json=_CALL, headers=headers)
    assert refused.status_code == 429, refused.text
    assert "try again in an hour" in refused.json()["detail"]
    livekit_mock.dispatch_agent.assert_not_awaited()
    trial = (await client.get("/calls/trial", headers=headers)).json()
    assert trial["calls_used"] == 0
    # The console reads when the next trial call can go: an hour after the
    # oldest of those calls, which were made just now.
    assert 3500 < trial["retry_after_seconds"] <= 3600
    if other_workspace:
        # A second phone with no trial calls left does not hide that wait.
        async_session.add_all(
            Call(
                organization_id=failed_org,
                from_number_id=pool_pn.id,
                from_e164=pool_pn.e164,
                provider=pool_pn.provider,
                to_e164="+14155550144",
                direction="outbound",
                status="completed",
                end_reason="normal_hangup",
                voice_config={},
                metadata_={"call_trial": "dialed"},
            )
            for _ in range(CALL_TRIAL_LIMIT)
        )
        await _prove(async_session, org_id, "+14155550144")
        trial = (await client.get("/calls/trial", headers=headers)).json()
        assert "+14155550144" in trial["phones"]
        assert trial["retry_after_seconds"] is not None

    await async_session.execute(
        update(Call).values(created_at=func.now() - timedelta(minutes=61))
    )
    await async_session.commit()
    trial = (await client.get("/calls/trial", headers=headers)).json()
    assert trial["retry_after_seconds"] is None
    placed = await client.post("/calls", json=_CALL, headers=headers)
    assert placed.status_code == 201, placed.text


class _ApiStopped(BaseException):
    """The API process stops mid request: no except branch runs."""


@pytest.mark.parametrize(
    "outcome",
    ["agent_error", "worker_shutdown", "no_worker", "api_stopped", "failed_dial"],
)
async def test_only_a_started_dial_uses_a_trial_call(
    client: httpx.AsyncClient,
    async_session: AsyncSession,
    free_org_and_key: tuple[str, ApiKey, str],
    livekit_mock: AsyncMock,
    add_phone_number,
    outcome: str,
) -> None:
    """A trial call the worker ends before the dial, for any reason, or that
    gets no worker, does not count, even when the API stops before it
    handles the end. A failed dial does: it may have rung."""
    from hailhq.core.livekit import WorkerGaveUp

    org_id, _, plain = free_org_and_key
    await add_phone_number(
        async_session, organization_id=None, e164="+14155550100", is_pool=True
    )
    await _prove(async_session, org_id)

    async def worker_ends_the_call(room_name, *, gave_up):
        await async_session.execute(
            update(Call).values(
                status="failed",
                end_reason="worker_shutdown" if outcome == "api_stopped" else outcome,
                ended_at=func.now(),
            )
        )
        await async_session.commit()
        if outcome == "api_stopped":
            raise _ApiStopped()
        raise WorkerGaveUp(room_name)

    if outcome == "failed_dial":
        livekit_mock.create_sip_participant.side_effect = RuntimeError("no answer")
    elif outcome == "no_worker":
        livekit_mock.wait_for_agent_ready.side_effect = TimeoutError()
    else:
        livekit_mock.wait_for_agent_ready.side_effect = worker_ends_the_call
    headers = {"Authorization": f"Bearer {plain}"}
    if outcome == "api_stopped":
        with pytest.raises(BaseException) as stopped:
            await client.post("/calls", json=_CALL, headers=headers)
        # The test transport may wrap it in the app's task group.
        assert stopped.type is _ApiStopped or stopped.group_contains(_ApiStopped)
    else:
        await client.post("/calls", json=_CALL, headers=headers)
    trial = (await client.get("/calls/trial", headers=headers)).json()
    assert trial["in_progress"] is False
    assert trial["calls_used"] == (1 if outcome == "failed_dial" else 0)


async def test_trial_calls_count_toward_calls_at_once(
    client: httpx.AsyncClient,
    async_session: AsyncSession,
    free_org_and_key: tuple[str, ApiKey, str],
    livekit_mock: AsyncMock,
    add_phone_number,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The plan's limit on calls at once applies to free trial calls too,
    in the check under the workspace lock as well."""
    from hailhq.api.routes import calls as calls_route

    org_id, _, plain = free_org_and_key
    await add_phone_number(
        async_session, organization_id=None, e164="+14155550100", is_pool=True
    )
    await _prove(async_session, org_id)

    async def full(db, organization_id, *, lock=True):
        # Room at the first look; full under the lock.
        return SimpleNamespace(limit=1) if lock else None

    monkeypatch.setattr(calls_route, "call_limit_reached", full)
    resp = await client.post(
        "/calls", json=_CALL, headers={"Authorization": f"Bearer {plain}"}
    )
    assert resp.status_code == 429, resp.text
    assert "too many calls at once" in resp.json()["detail"]


async def test_get_call_trial_shows_what_is_left(
    client: httpx.AsyncClient,
    async_session: AsyncSession,
    free_org_and_key: tuple[str, ApiKey, str],
    livekit_mock: AsyncMock,
    add_phone_number,
) -> None:
    """GET /calls/trial: calls used and left, one going, and only the phones
    a trial call can reach (a carried-over check is not one)."""
    org_id, _, plain = free_org_and_key
    pool_pn = await add_phone_number(
        async_session, organization_id=None, e164="+14155550100", is_pool=True
    )
    await _prove(async_session, org_id)
    now = datetime.now(timezone.utc)
    await _prove(
        async_session, org_id, "+14155550143", method="existing", created_at=now
    )
    await _past_trial_calls(async_session, org_id, pool_pn, 2)
    headers = {"Authorization": f"Bearer {plain}"}
    resp = await client.get("/calls/trial", headers=headers)
    assert resp.status_code == 200, resp.text
    assert resp.json() == {
        "available": True,
        "calls_used": 2,
        "calls_left": CALL_TRIAL_LIMIT - 2,
        "in_progress": False,
        "phones": [_TRIAL_PHONE],
        "retry_after_seconds": None,
    }
    placed = await client.post("/calls", json=_CALL, headers=headers)
    assert placed.status_code == 201, placed.text
    after = (await client.get("/calls/trial", headers=headers)).json()
    assert after["in_progress"] is True
    assert after["calls_left"] == CALL_TRIAL_LIMIT - 3
    # A number of its own: calls go out from it, never as trial calls.
    await add_phone_number(async_session, org_id, e164="+14155550199")
    owned = (await client.get("/calls/trial", headers=headers)).json()
    assert owned["available"] is False


async def test_a_failed_dial_mark_ends_the_call(
    client: httpx.AsyncClient,
    async_session: AsyncSession,
    free_org_and_key: tuple[str, ApiKey, str],
    livekit_mock: AsyncMock,
    add_phone_number,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A database error while the dial is marked: no dial, the call ends as
    failed, its pool number is free, and the trial call is not used."""
    from hailhq.api.routes import calls as calls_route
    from sqlalchemy import text

    org_id, _, plain = free_org_and_key
    pool_pn = await add_phone_number(
        async_session, organization_id=None, e164="+14155550100", is_pool=True
    )
    await _prove(async_session, org_id)
    monkeypatch.setattr(calls_route, "mark_dialed", lambda _id: text("SELECT 1/0"))
    headers = {"Authorization": f"Bearer {plain}"}
    resp = await client.post("/calls", json=_CALL, headers=headers)
    assert resp.status_code == 502, resp.text
    livekit_mock.create_sip_participant.assert_not_awaited()
    async_session.expire_all()
    call = (await async_session.execute(select(Call))).scalar_one()
    assert call.status == "failed"
    await async_session.refresh(pool_pn)
    assert pool_pn.reserved_call_id is None
    trial = (await client.get("/calls/trial", headers=headers)).json()
    assert (trial["calls_used"], trial["in_progress"]) == (0, False)


async def test_trial_call_is_counted_again_under_the_lock(
    client: httpx.AsyncClient,
    async_session: AsyncSession,
    org_and_key: tuple[str, ApiKey, str],
    livekit_mock: AsyncMock,
    add_phone_number,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The last trial call taken between the first read and the lock (a call
    at the same moment) refuses this one: no call row, the pool number free
    again."""
    from hailhq.api.routes import calls as calls_route
    from hailhq.core.call_trial import TrialRefusal

    org_id, _, plain = org_and_key
    pool_pn = await add_phone_number(
        async_session, organization_id=None, e164="+14155550100", is_pool=True
    )
    await _prove(async_session, org_id)
    real = calls_route.trial_call_refusal

    async def taken_meanwhile(db, organization_id, to, *, lock):
        if lock:
            return TrialRefusal.NONE_LEFT
        return await real(db, organization_id, to, lock=lock)

    monkeypatch.setattr(calls_route, "trial_call_refusal", taken_meanwhile)
    resp = await client.post(
        "/calls", json=_CALL, headers={"Authorization": f"Bearer {plain}"}
    )
    assert resp.status_code == 422, resp.text
    assert (await async_session.execute(select(func.count(Call.id)))).scalar() == 0
    await async_session.refresh(pool_pn)
    assert pool_pn.reserved_call_id is None
    livekit_mock.dispatch_agent.assert_not_awaited()


async def test_post_calls_happy_path_201(
    client: httpx.AsyncClient,
    async_session: AsyncSession,
    org_and_key: tuple[str, ApiKey, str],
    livekit_mock: AsyncMock,
    add_phone_number,
) -> None:
    org_id, api_key, plain = org_and_key
    pn = await add_phone_number(async_session, org_id, e164="+14155551234")

    resp = await client.post(
        "/calls",
        json={
            "to": "+14155559999",
            "system_prompt": "Be brief.",
            "recipient_consent": True,
        },
        headers={"Authorization": f"Bearer {plain}"},
    )

    assert resp.status_code == 201
    body = resp.json()
    assert body["status"] == "dialing"
    assert body["livekit_room"] == "hail-test-room"
    assert body["from_e164"] == pn.e164
    assert body["to_e164"] == "+14155559999"
    assert body["provider_call_sid"] == "PA_test_sid_1"
    assert resp.headers["location"] == f"/calls/{body['id']}"

    livekit_mock.create_room.assert_awaited_once()
    livekit_mock.dispatch_agent.assert_awaited_once()
    dispatch_kwargs = livekit_mock.dispatch_agent.await_args.kwargs
    assert dispatch_kwargs["agent_name"] == "hail-voicebot"
    assert dispatch_kwargs["metadata"]["call_id"] == body["id"]
    assert dispatch_kwargs["metadata"]["system_prompt"] == "Be brief."
    # Disclosure defaults on and always reaches the voicebot explicitly.
    assert dispatch_kwargs["metadata"]["ai_disclosure"] is True
    # A call without an agent stays in its language: the workspace has not
    # turned following on.
    assert dispatch_kwargs["metadata"]["follow_caller_language"] is False

    # Dispatch alone is not audio readiness. The worker arms AMD before the dial.
    assert dispatch_kwargs["metadata"]["await_agent_ready"] is True
    livekit_mock.wait_for_agent_ready.assert_awaited_once()
    assert livekit_mock.wait_for_agent_ready.await_args.args == ("hail-test-room",)
    calls = [call[0] for call in livekit_mock.mock_calls]
    assert calls.index("wait_for_agent_ready") < calls.index("create_sip_participant")

    livekit_mock.create_sip_participant.assert_awaited_once()
    sip_kwargs = livekit_mock.create_sip_participant.await_args.kwargs
    assert sip_kwargs["to_e164"] == "+14155559999"
    assert sip_kwargs["from_e164"] == pn.e164
    assert sip_kwargs["participant_identity"] == f"caller-{body['id']}"
    # 300 s limit + 80 s ringing + 30 s grace + 600 s extend_call can add.
    assert sip_kwargs["max_call_duration_seconds"] == 1010

    # Audit log row written.
    audit = (
        await async_session.execute(
            select(AuditLog).where(AuditLog.action == "call.create")
        )
    ).scalar_one()
    assert audit.api_key_id == api_key.id
    assert audit.payload["to"] == "+14155559999"
    assert audit.payload["recipient_consent"] is True
    assert audit.payload["consent_source"] is None
    assert audit.payload["consent_obtained_at"] is None
    assert audit.payload["message_type"] == "informational"
    assert audit.payload["recording_override"] is None
    assert "recording_enabled" in audit.payload

    # Exactly one call_events row (queued -> dialing).
    events = (await async_session.execute(select(CallEvent))).scalars().all()
    assert len(events) == 1
    assert events[0].kind == "state_change"
    assert events[0].payload == {"from": "queued", "to": "dialing"}


async def test_post_v1_calls_location_header_is_v1_prefixed(
    client: httpx.AsyncClient,
    async_session: AsyncSession,
    org_and_key: tuple[str, ApiKey, str],
    livekit_mock: AsyncMock,
    add_phone_number,
) -> None:
    """A client that POSTs to the canonical /v1/calls mount must get back a
    /v1/-prefixed Location, not the deprecated legacy path, the legacy
    mount (test_post_calls_happy_path_201 above) still gets an unprefixed
    one."""
    org_id, _, plain = org_and_key
    await add_phone_number(async_session, org_id, e164="+14155551234")

    resp = await client.post(
        "/v1/calls",
        json={
            "to": "+14155559999",
            "system_prompt": "Be brief.",
            "recipient_consent": True,
        },
        headers={"Authorization": f"Bearer {plain}"},
    )

    assert resp.status_code == 201
    body = resp.json()
    assert resp.headers["location"] == f"/v1/calls/{body['id']}"


async def test_post_calls_ai_disclosure_opt_out_reaches_dispatch_and_audit(
    client: httpx.AsyncClient,
    async_session: AsyncSession,
    org_and_key: tuple[str, ApiKey, str],
    livekit_mock: AsyncMock,
    add_phone_number,
) -> None:
    """``ai_disclosure: false`` flows to the voicebot dispatch metadata and
    is recorded in the audit log (the opt-out must be attributable)."""
    org_id, _api_key, plain = org_and_key
    await add_phone_number(async_session, org_id, e164="+14155551234")

    resp = await client.post(
        "/calls",
        json={
            "to": "+14155559999",
            "system_prompt": "Be brief.",
            "recipient_consent": True,
            "ai_disclosure": False,
        },
        headers={"Authorization": f"Bearer {plain}"},
    )

    assert resp.status_code == 201
    metadata = livekit_mock.dispatch_agent.await_args.kwargs["metadata"]
    assert metadata["ai_disclosure"] is False

    audit = (
        await async_session.execute(
            select(AuditLog).where(AuditLog.action == "call.create")
        )
    ).scalar_one()
    assert audit.payload["ai_disclosure"] is False


async def test_post_calls_carrier_route_error_creates_no_room(
    client: httpx.AsyncClient,
    async_session: AsyncSession,
    org_and_key: tuple[str, ApiKey, str],
    livekit_mock: AsyncMock,
    add_phone_number,
    monkeypatch,
) -> None:
    org_id, _, plain = org_and_key
    await add_phone_number(async_session, org_id)

    async def broken_route(_db, _number):
        raise ValueError("carrier not configured")

    monkeypatch.setattr("hailhq.api.routes.calls.voice_route", broken_route)

    resp = await client.post(
        "/calls",
        json={"to": "+14155559999", "system_prompt": "hi", "recipient_consent": True},
        headers={"Authorization": f"Bearer {plain}"},
    )

    assert resp.status_code == 502
    livekit_mock.create_room.assert_not_awaited()


async def test_post_calls_returns_worker_outcome_when_it_gives_up_before_dial(
    client: httpx.AsyncClient,
    async_session: AsyncSession,
    org_and_key: tuple[str, ApiKey, str],
    livekit_mock: AsyncMock,
    add_phone_number,
) -> None:
    """A worker that cannot build its session (bad BYO key) finalizes the row
    and leaves without signalling readiness. The API stops waiting as soon as
    the row is terminal, never dials, and returns the worker's outcome."""
    from hailhq.core.livekit import WorkerGaveUp

    org_id, _, plain = org_and_key
    await add_phone_number(async_session, org_id)

    async def worker_fails_first(room_name, *, gave_up):
        call = (await async_session.execute(select(Call))).scalar_one()
        call.status = "failed"
        call.end_reason = "provider_key_error"
        call.ended_at = datetime.now(timezone.utc)
        await async_session.commit()
        assert await gave_up() is True
        raise WorkerGaveUp(room_name)

    livekit_mock.wait_for_agent_ready.side_effect = worker_fails_first

    resp = await client.post(
        "/calls",
        json={
            "to": "+14155559999",
            "system_prompt": "hi",
            "recipient_consent": True,
        },
        headers={"Authorization": f"Bearer {plain}"},
    )

    assert resp.status_code == 201
    body = resp.json()
    assert body["status"] == "failed"
    assert body["end_reason"] == "provider_key_error"
    livekit_mock.create_sip_participant.assert_not_awaited()
    livekit_mock.delete_dispatch.assert_awaited_once_with(
        "AD_test_dispatch", "hail-test-room"
    )
    events = (await async_session.execute(select(CallEvent))).scalars().all()
    assert events == []


@pytest.mark.parametrize("failure_stage", ["sip_participant", "agent_ready"])
async def test_post_calls_livekit_failure_marks_call_failed(
    client: httpx.AsyncClient,
    async_session: AsyncSession,
    org_and_key: tuple[str, ApiKey, str],
    livekit_mock: AsyncMock,
    add_phone_number,
    failure_stage,
) -> None:
    org_id, _, plain = org_and_key
    await add_phone_number(async_session, org_id)

    if failure_stage == "agent_ready":
        livekit_mock.wait_for_agent_ready.side_effect = TimeoutError("worker not ready")
    else:
        livekit_mock.create_sip_participant.side_effect = RuntimeError("trunk down")
    expected_reason = (
        "agent_dispatch_failed"
        if failure_stage == "agent_ready"
        else "sip_participant_failed"
    )

    resp = await client.post(
        "/calls",
        json={
            "to": "+14155559999",
            "system_prompt": "hi",
            "recipient_consent": True,
        },
        headers={"Authorization": f"Bearer {plain}"},
    )

    assert resp.status_code == 502
    assert resp.json()["detail"] == "call setup failed"

    call = (await async_session.execute(select(Call))).scalar_one()
    assert call.status == "failed"
    assert call.end_reason == expected_reason
    assert call.ended_at is not None

    events = (await async_session.execute(select(CallEvent))).scalars().all()
    assert len(events) == 1
    assert events[0].payload == {
        "from": "queued",
        "to": "failed",
        "reason": expected_reason,
    }
    livekit_mock.delete_dispatch.assert_awaited_once_with(
        "AD_test_dispatch", "hail-test-room"
    )
    livekit_mock.delete_room.assert_awaited_once_with("hail-test-room")
    if failure_stage == "agent_ready":
        livekit_mock.create_sip_participant.assert_not_awaited()


async def test_post_calls_livekit_failure_emits_call_failed_webhook(
    client: httpx.AsyncClient,
    async_session: AsyncSession,
    org_and_key: tuple[str, ApiKey, str],
    livekit_mock: AsyncMock,
    add_phone_number,
) -> None:
    """A setup failure that transitions the call to failed fans out call.failed."""
    org_id, _, plain = org_and_key
    await add_phone_number(async_session, org_id)

    async_session.add(
        WebhookSubscription(
            organization_id=org_id,
            target_url="https://example.com/firehose",
            secret_encrypted="hash",
            event_types=["call.failed"],
        )
    )
    await async_session.commit()

    livekit_mock.create_sip_participant.side_effect = RuntimeError("trunk down")

    resp = await client.post(
        "/calls",
        json={
            "to": "+14155559999",
            "system_prompt": "hi",
            "recipient_consent": True,
        },
        headers={"Authorization": f"Bearer {plain}"},
    )
    assert resp.status_code == 502

    call = (await async_session.execute(select(Call))).scalar_one()
    assert call.status == "failed"

    rows = (
        (
            await async_session.execute(
                select(WebhookDelivery).where(
                    WebhookDelivery.event_type == "call.failed"
                )
            )
        )
        .scalars()
        .all()
    )
    assert len(rows) == 1
    assert rows[0].payload["data"]["id"] == str(call.id)
    assert rows[0].payload["data"]["status"] == "failed"


# --------------------------------------------------------------------------- #
# Pool fallback: the self-hosted operator key only
# --------------------------------------------------------------------------- #

_OPERATOR_KEY = "self-host-operator-key-for-tests"


@pytest.fixture()
def operator_key(monkeypatch: pytest.MonkeyPatch) -> str:
    """The self-hosted operator key (``HAIL_API_KEY``): the only caller whose
    calls fall back to the pool."""
    monkeypatch.setattr(settings, "hail_api_key", _OPERATOR_KEY)
    return _OPERATOR_KEY


async def test_post_calls_no_number_and_empty_pool_returns_503(
    client: httpx.AsyncClient,
    operator_key: str,
) -> None:
    """The operator key with no number and an empty pool gets 503."""
    resp = await client.post(
        "/calls",
        json={"to": "+14155559999", "system_prompt": "hi", "recipient_consent": True},
        headers={"Authorization": f"Bearer {operator_key}"},
    )
    assert resp.status_code == 503
    assert "pool exhausted" in resp.json()["detail"]


async def test_post_calls_never_claims_a_pool_number_that_cannot_call(
    client: httpx.AsyncClient,
    async_session: AsyncSession,
    operator_key: str,
    add_phone_number,
) -> None:
    """An SMS-only pool number (for example a trial texting number put back
    in the pool) is never handed out for a call."""
    plain = operator_key
    number = await add_phone_number(
        async_session, organization_id=None, e164="+14155550100", is_pool=True
    )
    number.capabilities = ["sms"]
    await async_session.commit()
    resp = await client.post(
        "/calls",
        json={"to": "+14155559999", "system_prompt": "hi", "recipient_consent": True},
        headers={"Authorization": f"Bearer {plain}"},
    )
    assert resp.status_code == 503
    assert "pool exhausted" in resp.json()["detail"]


async def test_post_calls_falls_back_to_pool_for_the_operator_key(
    client: httpx.AsyncClient,
    async_session: AsyncSession,
    operator_key: str,
    livekit_mock: AsyncMock,
    add_phone_number,
) -> None:
    """The operator key with no number gets a pool number; the reservation is
    bound to the call."""
    plain = operator_key
    pool_pn = await add_phone_number(
        async_session,
        organization_id=None,
        e164="+14155550100",
        is_pool=True,
    )

    resp = await client.post(
        "/calls",
        json={
            "to": "+14155559999",
            "system_prompt": "hi",
            "recipient_consent": True,
        },
        headers={"Authorization": f"Bearer {plain}"},
    )

    assert resp.status_code == 201
    body = resp.json()
    assert body["from_e164"] == pool_pn.e164

    # Call row metadata stamps the pool origin.
    call = (await async_session.execute(select(Call))).scalar_one()
    assert call.from_number_id == pool_pn.id
    assert call.metadata_[CALL_META_FROM_POOL] is True
    assert call.max_duration_seconds is not None  # snapshotted from settings

    # Pool row's reservation now points at this call.
    await async_session.refresh(pool_pn)
    assert pool_pn.reserved_call_id == call.id


async def test_post_calls_skips_pool_when_org_has_active_number(
    client: httpx.AsyncClient,
    async_session: AsyncSession,
    org_and_key: tuple[str, ApiKey, str],
    livekit_mock: AsyncMock,
    add_phone_number,
) -> None:
    """An org-owned active number wins over the pool; pool reservation untouched."""
    org_id, _, plain = org_and_key
    org_pn = await add_phone_number(async_session, org_id, e164="+14155551234")
    pool_pn = await add_phone_number(
        async_session,
        organization_id=None,
        e164="+14155550100",
        is_pool=True,
    )

    resp = await client.post(
        "/calls",
        json={
            "to": "+14155559999",
            "system_prompt": "hi",
            "recipient_consent": True,
        },
        headers={"Authorization": f"Bearer {plain}"},
    )

    assert resp.status_code == 201
    body = resp.json()
    assert body["from_e164"] == org_pn.e164
    assert CALL_META_FROM_POOL not in (
        (await async_session.execute(select(Call))).scalar_one().metadata_
    )

    await async_session.refresh(pool_pn)
    assert pool_pn.reserved_call_id is None


async def test_post_calls_pool_exhausted_returns_503(
    client: httpx.AsyncClient,
    async_session: AsyncSession,
    operator_key: str,
    livekit_mock: AsyncMock,
    add_phone_number,
) -> None:
    """When the only pool number is already reserved, the second caller gets 503."""
    plain = operator_key
    pool_pn = await add_phone_number(
        async_session,
        organization_id=None,
        e164="+14155550100",
        is_pool=True,
    )

    # Pre-reserve the only pool row by inserting a placeholder Call.
    first_resp = await client.post(
        "/calls",
        json={
            "to": "+14155559998",
            "system_prompt": "hi",
            "recipient_consent": True,
        },
        headers={"Authorization": f"Bearer {plain}"},
    )
    assert first_resp.status_code == 201
    await async_session.refresh(pool_pn)
    assert pool_pn.reserved_call_id is not None

    # Second call, no number, pool empty → 503.
    resp = await client.post(
        "/calls",
        json={
            "to": "+14155559997",
            "system_prompt": "hi",
            "recipient_consent": True,
        },
        headers={"Authorization": f"Bearer {plain}"},
    )
    assert resp.status_code == 503
    assert "pool exhausted" in resp.json()["detail"]


async def test_post_calls_explicit_from_cannot_address_pool(
    client: httpx.AsyncClient,
    async_session: AsyncSession,
    org_and_key: tuple[str, ApiKey, str],
    livekit_mock: AsyncMock,
    add_phone_number,
) -> None:
    """A caller cannot use `from` to grab a pool number, it's not theirs."""
    _, _, plain = org_and_key
    pool_pn = await add_phone_number(
        async_session,
        organization_id=None,
        e164="+14155550100",
        is_pool=True,
    )

    resp = await client.post(
        "/calls",
        json={
            "to": "+14155559999",
            "from": pool_pn.e164,
            "system_prompt": "hi",
            "recipient_consent": True,
        },
        headers={"Authorization": f"Bearer {plain}"},
    )
    assert resp.status_code == 422
    assert "not registered to this organization" in resp.json()["detail"][0]["msg"]


async def test_post_calls_pool_release_on_dispatch_failure(
    client: httpx.AsyncClient,
    async_session: AsyncSession,
    operator_key: str,
    livekit_mock: AsyncMock,
    add_phone_number,
) -> None:
    """A failed dispatch must release the pool reservation it claimed."""
    plain = operator_key
    pool_pn = await add_phone_number(
        async_session,
        organization_id=None,
        e164="+14155550100",
        is_pool=True,
    )
    livekit_mock.create_sip_participant.side_effect = RuntimeError("trunk down")

    resp = await client.post(
        "/calls",
        json={
            "to": "+14155559999",
            "system_prompt": "hi",
            "recipient_consent": True,
        },
        headers={"Authorization": f"Bearer {plain}"},
    )
    assert resp.status_code == 502

    # Call exists and is failed.
    call = (await async_session.execute(select(Call))).scalar_one()
    assert call.status == "failed"
    # And the pool row is back to available, release fired in the failure path.
    await async_session.refresh(pool_pn)
    assert pool_pn.reserved_call_id is None


async def test_post_calls_uses_explicit_from_e164(
    client: httpx.AsyncClient,
    async_session: AsyncSession,
    org_and_key: tuple[str, ApiKey, str],
    livekit_mock: AsyncMock,
    add_phone_number,
) -> None:
    org_id, _, plain = org_and_key
    # Two active numbers; "first by created_at" would pick #1, but we ask for #2.
    await add_phone_number(
        async_session,
        org_id,
        e164="+14155550001",
        provider_resource_id="PN_first",
    )
    chosen = await add_phone_number(
        async_session,
        org_id,
        e164="+14155550002",
        provider_resource_id="PN_second",
    )

    resp = await client.post(
        "/calls",
        json={
            "to": "+14155559999",
            "from": chosen.e164,
            "system_prompt": "hi",
            "recipient_consent": True,
        },
        headers={"Authorization": f"Bearer {plain}"},
    )

    assert resp.status_code == 201
    body = resp.json()
    assert body["from_e164"] == chosen.e164

    sip_kwargs = livekit_mock.create_sip_participant.await_args.kwargs
    assert sip_kwargs["from_e164"] == chosen.e164


# --------------------------------------------------------------------------- #
# GET /calls/{id}
# --------------------------------------------------------------------------- #


async def test_get_call_by_id_returns_200_for_owner(
    client: httpx.AsyncClient,
    async_session: AsyncSession,
    org_and_key: tuple[str, ApiKey, str],
    add_phone_number,
) -> None:
    org_id, _, plain = org_and_key
    await add_phone_number(async_session, org_id)

    create = await client.post(
        "/calls",
        json={
            "to": "+14155559999",
            "system_prompt": "hi",
            "recipient_consent": True,
        },
        headers={"Authorization": f"Bearer {plain}"},
    )
    assert create.status_code == 201
    call_id = create.json()["id"]

    resp = await client.get(
        f"/calls/{call_id}",
        headers={"Authorization": f"Bearer {plain}"},
    )
    assert resp.status_code == 200
    assert resp.json()["id"] == call_id
    assert resp.json()["transcript"] == []
    # Create responses carry no transcript.
    assert create.json()["transcript"] is None


async def test_get_call_returns_the_transcript(
    client: httpx.AsyncClient,
    async_session: AsyncSession,
    org_and_key: tuple[str, ApiKey, str],
    add_phone_number,
) -> None:
    org_id, _, plain = org_and_key
    await add_phone_number(async_session, org_id)
    headers = {"Authorization": f"Bearer {plain}"}
    create = await client.post(
        "/calls",
        json={"to": "+14155559999", "system_prompt": "hi", "recipient_consent": True},
        headers=headers,
    )
    call_id = uuid.UUID(create.json()["id"])
    t0 = datetime(2026, 11, 17, 12, 0, tzinfo=timezone.utc)
    async_session.add_all(
        [
            CallEvent(
                call_id=call_id,
                kind="agent_turn",
                payload={"role": "assistant", "text": "Hi, this is Acme."},
                occurred_at=t0,
            ),
            CallEvent(
                call_id=call_id,
                kind="voice_metrics",
                payload={"role": "assistant"},
                occurred_at=t0,
            ),
            CallEvent(
                call_id=call_id,
                kind="user_turn",
                payload={"role": "user", "text": "Hello!"},
                occurred_at=t0.replace(second=3),
            ),
        ]
    )
    await async_session.commit()

    resp = await client.get(f"/calls/{call_id}", headers=headers)
    assert resp.status_code == 200
    assert resp.json()["transcript"] == [
        {
            "role": "assistant",
            "text": "Hi, this is Acme.",
            "at": "2026-11-17T12:00:00Z",
        },
        {"role": "user", "text": "Hello!", "at": "2026-11-17T12:00:03Z"},
    ]
    # Lists leave it out.
    listed = await client.get("/calls", headers=headers)
    assert listed.json()["items"][0]["transcript"] is None


async def test_get_call_by_id_returns_404_for_other_org(
    client: httpx.AsyncClient,
    async_session: AsyncSession,
    org_and_key: tuple[str, ApiKey, str],
    add_phone_number,
) -> None:
    org_a_id, _, plain_a = org_and_key
    await add_phone_number(async_session, org_a_id)

    create = await client.post(
        "/calls",
        json={
            "to": "+14155559999",
            "system_prompt": "hi",
            "recipient_consent": True,
        },
        headers={"Authorization": f"Bearer {plain_a}"},
    )
    call_id = create.json()["id"]

    # Second org with its own api key.
    _, _, plain_b = await insert_org_and_key(
        async_session, org_name="Beta", org_slug="beta"
    )

    resp = await client.get(
        f"/calls/{call_id}",
        headers={"Authorization": f"Bearer {plain_b}"},
    )
    assert resp.status_code == 404

    # Random unknown UUID also 404 (not 5xx).
    resp = await client.get(
        f"/calls/{uuid4()}",
        headers={"Authorization": f"Bearer {plain_a}"},
    )
    assert resp.status_code == 404


# --------------------------------------------------------------------------- #
# GET /calls
# --------------------------------------------------------------------------- #


async def test_list_calls_returns_pagination_cursor(
    client: httpx.AsyncClient,
    async_session: AsyncSession,
    org_and_key: tuple[str, ApiKey, str],
    add_phone_number,
) -> None:
    org_id, _, plain = org_and_key
    await add_phone_number(async_session, org_id)

    created_ids = []
    for _ in range(3):
        resp = await client.post(
            "/calls",
            json={
                "to": "+14155559999",
                "system_prompt": "hi",
                "recipient_consent": True,
            },
            headers={"Authorization": f"Bearer {plain}"},
        )
        assert resp.status_code == 201
        created_ids.append(resp.json()["id"])

    page1 = await client.get(
        "/calls?limit=2",
        headers={"Authorization": f"Bearer {plain}"},
    )
    assert page1.status_code == 200
    body1 = page1.json()
    assert len(body1["items"]) == 2
    assert body1["next_cursor"] is not None

    page2 = await client.get(
        f"/calls?limit=2&cursor={body1['next_cursor']}",
        headers={"Authorization": f"Bearer {plain}"},
    )
    assert page2.status_code == 200
    body2 = page2.json()
    assert len(body2["items"]) == 1
    assert body2["next_cursor"] is None

    seen = [item["id"] for item in body1["items"]] + [
        item["id"] for item in body2["items"]
    ]
    assert sorted(seen) == sorted(created_ids)


async def test_list_calls_filters_by_status(
    client: httpx.AsyncClient,
    async_session: AsyncSession,
    org_and_key: tuple[str, ApiKey, str],
    livekit_mock: AsyncMock,
    add_phone_number,
) -> None:
    org_id, _, plain = org_and_key
    await add_phone_number(async_session, org_id)

    # First call: succeeds → status=dialing.
    r1 = await client.post(
        "/calls",
        json={
            "to": "+14155559999",
            "system_prompt": "hi",
            "recipient_consent": True,
        },
        headers={"Authorization": f"Bearer {plain}"},
    )
    assert r1.status_code == 201

    # Second call: flip the mock to fail → status=failed.
    livekit_mock.create_sip_participant.side_effect = RuntimeError("nope")
    r2 = await client.post(
        "/calls",
        json={
            "to": "+14155559999",
            "system_prompt": "hi",
            "recipient_consent": True,
        },
        headers={"Authorization": f"Bearer {plain}"},
    )
    assert r2.status_code == 502

    resp = await client.get(
        "/calls?status=dialing",
        headers={"Authorization": f"Bearer {plain}"},
    )
    assert resp.status_code == 200
    items = resp.json()["items"]
    assert len(items) == 1
    assert items[0]["status"] == "dialing"

    resp = await client.get(
        "/calls?status=failed",
        headers={"Authorization": f"Bearer {plain}"},
    )
    assert resp.status_code == 200
    items = resp.json()["items"]
    assert len(items) == 1
    assert items[0]["status"] == "failed"


# --------------------------------------------------------------------------- #
# Dispatch hardening: org id in metadata, encrypted per-call LLM key,
# per-call voice_id, base_url SSRF guard.
# --------------------------------------------------------------------------- #


async def test_dispatch_metadata_has_org_id_and_no_plaintext_key(
    client: httpx.AsyncClient,
    async_session: AsyncSession,
    org_and_key: tuple[str, ApiKey, str],
    livekit_mock: AsyncMock,
    add_phone_number,
    monkeypatch,
) -> None:
    from hailhq.core.config import settings
    from hailhq.core.provider_config import provider_cipher
    from hailhq.core.secret_cipher import generate_key

    monkeypatch.setattr(settings, "hail_provider_secret_key", generate_key())

    org_id, _, plain = org_and_key
    await add_phone_number(async_session, org_id)

    resp = await client.post(
        "/calls",
        json={
            "to": "+14155559999",
            "llm": {
                "base_url": "https://api.openai.com/v1",
                "api_key": "sk-SECRET-PLAINTEXT",
                "model": "gpt-5.4-mini",
            },
            "recipient_consent": True,
        },
        headers={"Authorization": f"Bearer {plain}"},
    )
    assert resp.status_code == 201, resp.text

    metadata = livekit_mock.dispatch_agent.await_args.kwargs["metadata"]
    assert metadata["organization_id"] == str(org_id)
    assert "sk-SECRET-PLAINTEXT" not in str(metadata)
    llm_meta = metadata["llm"]
    assert "api_key" not in llm_meta
    assert provider_cipher().decrypt(llm_meta["api_key_enc"]) == "sk-SECRET-PLAINTEXT"


async def test_dispatch_falls_back_to_plaintext_without_cipher_key(
    client: httpx.AsyncClient,
    async_session: AsyncSession,
    org_and_key: tuple[str, ApiKey, str],
    livekit_mock: AsyncMock,
    add_phone_number,
    monkeypatch,
) -> None:
    from hailhq.core.config import settings

    monkeypatch.setattr(settings, "hail_provider_secret_key", "")

    org_id, _, plain = org_and_key
    await add_phone_number(async_session, org_id)

    resp = await client.post(
        "/calls",
        json={
            "to": "+14155559999",
            "llm": {
                "base_url": "https://api.openai.com/v1",
                "api_key": "sk-legacy",
                "model": "gpt-5.4-mini",
            },
            "recipient_consent": True,
        },
        headers={"Authorization": f"Bearer {plain}"},
    )
    assert resp.status_code == 201, resp.text
    llm_meta = livekit_mock.dispatch_agent.await_args.kwargs["metadata"]["llm"]
    assert llm_meta["api_key"] == "sk-legacy"  # legacy self-host path


async def test_per_call_voice_id_rides_in_voice_config(
    client: httpx.AsyncClient,
    async_session: AsyncSession,
    org_and_key: tuple[str, ApiKey, str],
    livekit_mock: AsyncMock,
    add_phone_number,
) -> None:
    org_id, _, plain = org_and_key
    await add_phone_number(async_session, org_id)

    resp = await client.post(
        "/calls",
        json={
            "to": "+14155559999",
            "system_prompt": "hi",
            "voice_config": {"voice_id": "v-custom-1"},
            "recipient_consent": True,
        },
        headers={"Authorization": f"Bearer {plain}"},
    )
    assert resp.status_code == 201, resp.text
    metadata = livekit_mock.dispatch_agent.await_args.kwargs["metadata"]
    assert metadata["voice_config"]["voice_id"] == "v-custom-1"
    assert metadata["voice_id_explicit"] is True


async def test_post_calls_rejects_unsafe_llm_base_url(
    client: httpx.AsyncClient,
    org_and_key: tuple[str, ApiKey, str],
) -> None:
    """A non-https per-call llm.base_url is a 422 from the cheap schema check."""
    _, _, plain = org_and_key
    resp = await client.post(
        "/calls",
        json={
            "to": "+14155559999",
            "llm": {
                "base_url": "http://169.254.169.254/v1",
                "api_key": "sk-whatever",
                "model": "gpt-5.4-mini",
            },
            "recipient_consent": True,
        },
        headers={"Authorization": f"Bearer {plain}"},
    )
    assert resp.status_code == 422


async def test_post_calls_rejects_unsafe_llm_base_url_at_route(
    client: httpx.AsyncClient,
    org_and_key: tuple[str, ApiKey, str],
) -> None:
    """An https base_url on a literal metadata IP passes schema syntax checks
    (no DNS needed) but is a 422 from the route's resolving SSRF guard."""
    _, _, plain = org_and_key
    resp = await client.post(
        "/calls",
        json={
            "to": "+14155559999",
            "llm": {
                "base_url": "https://169.254.169.254/v1",
                "api_key": "sk-whatever",
                "model": "gpt-5.4-mini",
            },
            "recipient_consent": True,
        },
        headers={"Authorization": f"Bearer {plain}"},
    )
    assert resp.status_code == 422


# --------------------------------------------------------------------------- #
# Per-call agent tools opt-out + billed stamp
# --------------------------------------------------------------------------- #


async def test_post_calls_rejects_unknown_tool(
    client: httpx.AsyncClient,
    org_and_key: tuple[str, ApiKey, str],
) -> None:
    _, _, plain = org_and_key
    resp = await client.post(
        "/calls",
        json={
            "to": "+14155559999",
            "system_prompt": "hi",
            "recipient_consent": True,
            "tools": ["send_sms", "launch_rocket"],
        },
        headers={"Authorization": f"Bearer {plain}"},
    )
    assert resp.status_code == 422
    assert "launch_rocket" in resp.text


async def test_post_calls_accepts_tools_every_call_keeps(
    client: httpx.AsyncClient,
    async_session: AsyncSession,
    org_and_key: tuple[str, ApiKey, str],
    livekit_mock: AsyncMock,
    add_phone_number,
) -> None:
    org_id, _, plain = org_and_key
    await add_phone_number(async_session, org_id)
    resp = await client.post(
        "/calls",
        json={
            "to": "+14155559999",
            "system_prompt": "hi",
            "recipient_consent": True,
            "tools": ["end_call", "wait_for_other_party", "hail_settings_help"],
        },
        headers={"Authorization": f"Bearer {plain}"},
    )
    assert resp.status_code == 201, resp.text
    metadata = livekit_mock.dispatch_agent.await_args.kwargs["metadata"]
    assert metadata["tools"] == ["end_call"]


async def test_post_calls_forwards_tools_in_dispatch_metadata(
    client: httpx.AsyncClient,
    async_session: AsyncSession,
    org_and_key: tuple[str, ApiKey, str],
    livekit_mock: AsyncMock,
    add_phone_number,
) -> None:
    org_id, _, plain = org_and_key
    await add_phone_number(async_session, org_id)

    resp = await client.post(
        "/calls",
        json={
            "to": "+14155559999",
            "system_prompt": "hi",
            "recipient_consent": True,
            "tools": ["end_call"],
        },
        headers={"Authorization": f"Bearer {plain}"},
    )
    assert resp.status_code == 201, resp.text
    metadata = livekit_mock.dispatch_agent.await_args.kwargs["metadata"]
    assert metadata["tools"] == ["end_call"]


async def test_post_calls_tools_empty_and_omitted_passthrough(
    client: httpx.AsyncClient,
    async_session: AsyncSession,
    org_and_key: tuple[str, ApiKey, str],
    livekit_mock: AsyncMock,
    add_phone_number,
) -> None:
    """`tools: []` dispatches as [] (only every-call tools); omitted dispatches as None
    (all tools). Pins the []-vs-None distinction so a refactor to a
    truthiness check (`if body.tools:`) can't silently collapse [] into
    the None path."""
    org_id, _, plain = org_and_key
    await add_phone_number(async_session, org_id)

    resp = await client.post(
        "/calls",
        json={
            "to": "+14155559999",
            "system_prompt": "hi",
            "recipient_consent": True,
            "tools": [],
        },
        headers={"Authorization": f"Bearer {plain}"},
    )
    assert resp.status_code == 201, resp.text
    metadata = livekit_mock.dispatch_agent.await_args.kwargs["metadata"]
    assert metadata["tools"] == []

    resp = await client.post(
        "/calls",
        json={
            "to": "+14155559999",
            "system_prompt": "hi",
            "recipient_consent": True,
        },
        headers={"Authorization": f"Bearer {plain}"},
    )
    assert resp.status_code == 201, resp.text
    metadata = livekit_mock.dispatch_agent.await_args.kwargs["metadata"]
    assert metadata["tools"] is None


async def test_post_calls_stamps_billed_flag(
    client: httpx.AsyncClient,
    async_session: AsyncSession,
    org_and_key: tuple[str, ApiKey, str],
    livekit_mock: AsyncMock,
    add_phone_number,
) -> None:
    from hailhq.core.billing import CALL_META_BILLED

    org_id, _, plain = org_and_key
    await add_phone_number(async_session, org_id)

    resp = await client.post(
        "/calls",
        json={"to": "+14155559999", "system_prompt": "hi", "recipient_consent": True},
        headers={"Authorization": f"Bearer {plain}"},
    )
    assert resp.status_code == 201, resp.text
    call_id = resp.json()["id"]
    row = await async_session.get(Call, uuid.UUID(call_id))
    assert row.metadata_[CALL_META_BILLED] is True  # org API key => billed


async def test_post_calls_dispatch_metadata_carries_org_name(
    client: httpx.AsyncClient,
    async_session: AsyncSession,
    org_and_key: tuple[str, ApiKey, str],
    livekit_mock: AsyncMock,
    add_phone_number,
    monkeypatch,
) -> None:
    """The resolved org name rides the (server-built) dispatch metadata."""
    org_id, _, plain = org_and_key
    await add_phone_number(async_session, org_id)

    async def fake_lookup(organization_id: str) -> str | None:
        assert organization_id == str(org_id)
        return "Acme Corp"

    monkeypatch.setattr("hailhq.api.routes.calls.fetch_organization_name", fake_lookup)

    resp = await client.post(
        "/calls",
        json={"to": "+14155559999", "system_prompt": "hi", "recipient_consent": True},
        headers={"Authorization": f"Bearer {plain}"},
    )
    assert resp.status_code == 201
    dispatch_kwargs = livekit_mock.dispatch_agent.await_args.kwargs
    assert dispatch_kwargs["metadata"]["org_name"] == "Acme Corp"


async def test_post_calls_dispatch_metadata_org_name_none_on_lookup_failure(
    client: httpx.AsyncClient,
    async_session: AsyncSession,
    org_and_key: tuple[str, ApiKey, str],
    livekit_mock: AsyncMock,
    add_phone_number,
    monkeypatch,
) -> None:
    """Lookup failure degrades to org_name=None, the call still goes out."""
    org_id, _, plain = org_and_key
    await add_phone_number(async_session, org_id)

    async def fake_lookup(organization_id: str) -> str | None:
        return None

    monkeypatch.setattr("hailhq.api.routes.calls.fetch_organization_name", fake_lookup)

    resp = await client.post(
        "/calls",
        json={"to": "+14155559999", "system_prompt": "hi", "recipient_consent": True},
        headers={"Authorization": f"Bearer {plain}"},
    )
    assert resp.status_code == 201
    dispatch_kwargs = livekit_mock.dispatch_agent.await_args.kwargs
    assert dispatch_kwargs["metadata"]["org_name"] is None


# The native limit of a call that may hand over: its own 1010 s, the
# handover limit, and the pickup check and settle time after pickup.
_PICKUP = int(HANDOVER_PICKUP_CHECK_SECONDS + HANDOVER_SETTLE_SECONDS)


@pytest.mark.parametrize(
    "handover_seconds,expected_native",
    [(None, 1010 + 1800 + _PICKUP), (900, 1010 + 900 + _PICKUP)],
)
async def test_post_calls_dispatch_metadata_carries_handover_targets(
    client: httpx.AsyncClient,
    async_session: AsyncSession,
    org_and_key: tuple[str, ApiKey, str],
    livekit_mock: AsyncMock,
    add_phone_number,
    handover_seconds,
    expected_native,
) -> None:
    import json

    org_id, _, plain = org_and_key
    await add_phone_number(async_session, org_id)
    headers = {"Authorization": f"Bearer {plain}"}
    r = await client.post(
        "/contacts",
        json={"name": "Sam", "phone_e164": "+14155550111"},
        headers=headers,
    )
    assert r.status_code == 201, r.text
    cid = r.json()["id"]
    r = await client.post(
        "/agents",
        json={
            "name": "Helper",
            "system_prompt": "Help.",
            "handover_contacts": [{"contact_id": cid, "note": "Billing"}],
            "handover_max_duration_seconds": handover_seconds,
        },
        headers=headers,
    )
    assert r.status_code == 201, r.text
    resp = await client.post(
        "/calls",
        json={
            "to": "+14155559999",
            "recipient_consent": True,
            "agent_id": r.json()["id"],
        },
        headers=headers,
    )
    assert resp.status_code == 201, resp.text
    meta = livekit_mock.dispatch_agent.await_args.kwargs["metadata"]
    assert meta["handover_targets"] == [
        {"contact_id": cid, "label": "Sam", "note": "Billing"}
    ]
    assert "+14155550111" not in json.dumps(meta)
    assert (
        livekit_mock.create_sip_participant.await_args.kwargs[
            "max_call_duration_seconds"
        ]
        == expected_native
    )


@pytest.mark.parametrize(
    "tools,targets,agent_limit,expected",
    [
        (None, [], 300, 1010),
        (None, [{"contact_id": "test", "label": "Sam"}], 300, 1010 + 1800 + _PICKUP),
        (
            ["transfer_call"],
            [{"contact_id": "test", "label": "Sam"}],
            300,
            1010 + 1800 + _PICKUP,
        ),
        # extend_call is on every call: a `tools` list cannot drop it.
        ([], [{"contact_id": "test", "label": "Sam"}], 300, 1010),
        (["end_call"], [{"contact_id": "test", "label": "Sam"}], 300, 1010),
        (None, [{"contact_id": "test", "label": "Sam", "on_call": True}], 300, 1010),
        # Every call has a limit: a default of 0 means 300 seconds, not none.
        (None, [{"contact_id": "test", "label": "Sam"}], 0, 1010 + 1800 + _PICKUP),
    ],
)
async def test_outbound_native_limit_reserves_only_available_handover(
    client,
    async_session,
    org_and_key,
    livekit_mock,
    add_phone_number,
    monkeypatch,
    tools,
    targets,
    agent_limit,
    expected,
):
    from hailhq.api.routes import calls as calls_mod

    org_id, _, plain = org_and_key
    await add_phone_number(async_session, org_id)
    monkeypatch.setattr(settings, "hail_voice_max_duration_seconds", agent_limit)
    resolve_targets = AsyncMock(return_value=targets)
    monkeypatch.setattr(calls_mod, "handover_targets", resolve_targets)
    resp = await client.post(
        "/calls",
        json={
            "to": "+14155559999",
            "system_prompt": "Help.",
            "recipient_consent": True,
            "tools": tools,
        },
        headers={"Authorization": f"Bearer {plain}"},
    )
    assert resp.status_code == 201, resp.text
    assert (
        livekit_mock.create_sip_participant.await_args.kwargs[
            "max_call_duration_seconds"
        ]
        == expected
    )
    assert (
        livekit_mock.dispatch_agent.await_args.kwargs["metadata"]["handover_targets"]
        == targets
    )
    resolve_targets.assert_awaited_once()


async def test_voice_config_stt_rejected_422(
    client: httpx.AsyncClient,
    async_session: AsyncSession,
    org_and_key: tuple[str, ApiKey, str],
    livekit_mock: AsyncMock,
    add_phone_number,
) -> None:
    """Per-call STT selection is gone: sending ``voice_config.stt`` at all
    is rejected with a clean 422 (``VoiceConfig`` has ``extra="forbid"``
    and no longer declares the field), STT provider selection is
    console-BYO-only now."""
    org_id, _, plain = org_and_key
    await add_phone_number(async_session, org_id)

    resp = await client.post(
        "/calls",
        json={
            "to": "+14155559999",
            "system_prompt": "hi",
            "recipient_consent": True,
            "voice_config": {"stt": "speechmatics", "language": "da"},
        },
        headers={"Authorization": f"Bearer {plain}"},
    )
    assert resp.status_code == 422, resp.text
    livekit_mock.dispatch_agent.assert_not_awaited()


async def test_language_with_no_speechmatics_key_still_201s(
    client: httpx.AsyncClient,
    async_session: AsyncSession,
    org_and_key: tuple[str, ApiKey, str],
    livekit_mock: AsyncMock,
    add_phone_number,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """No per-call STT knob means the API never gates on Speechmatics key
    availability, routing degrades safely inside the voicebot (deepgram +
    VAD turn detection) instead of 422ing here."""
    from hailhq.core.config import settings

    monkeypatch.setattr(settings, "speechmatics_api_key", "")
    org_id, _, plain = org_and_key
    await add_phone_number(async_session, org_id)

    resp = await client.post(
        "/calls",
        json={
            "to": "+14155559999",
            "system_prompt": "hi",
            "recipient_consent": True,
            "voice_config": {"language": "da"},
        },
        headers={"Authorization": f"Bearer {plain}"},
    )
    assert resp.status_code == 201, resp.text


async def test_unsupported_language_code_422(
    client: httpx.AsyncClient,
    async_session: AsyncSession,
    org_and_key: tuple[str, ApiKey, str],
    add_phone_number,
) -> None:
    org_id, _, plain = org_and_key
    await add_phone_number(async_session, org_id)

    resp = await client.post(
        "/calls",
        json={
            "to": "+14155559999",
            "system_prompt": "hi",
            "recipient_consent": True,
            "voice_config": {"language": "ka"},  # excluded from the matrix
        },
        headers={"Authorization": f"Bearer {plain}"},
    )
    assert resp.status_code == 422, resp.text  # pydantic enum rejection


async def test_supported_language_with_auto_stt_accepted(
    client: httpx.AsyncClient,
    async_session: AsyncSession,
    org_and_key: tuple[str, ApiKey, str],
    livekit_mock: AsyncMock,
    add_phone_number,
) -> None:
    org_id, _, plain = org_and_key
    await add_phone_number(async_session, org_id)

    resp = await client.post(
        "/calls",
        json={
            "to": "+14155559999",
            "system_prompt": "hi",
            "recipient_consent": True,
            "voice_config": {"language": "da"},
        },
        headers={"Authorization": f"Bearer {plain}"},
    )
    assert resp.status_code == 201, resp.text
    metadata = livekit_mock.dispatch_agent.await_args.kwargs["metadata"]
    assert metadata["voice_config"]["language"] == "da"


@pytest.mark.parametrize("explicit,expected", [(None, "fr"), ("da", "da")])
async def test_workspace_language_defaults_and_per_call_override(
    client,
    async_session,
    org_and_key,
    livekit_mock,
    add_phone_number,
    explicit,
    expected,
) -> None:
    org_id, _, plain = org_and_key
    await add_phone_number(async_session, org_id)
    async_session.add(
        OrgProviderConfig(
            organization_id=org_id,
            layer="tts",
            provider="cartesia",
            is_active=True,
            params={"voice_id": "custom", "language": "fr"},
            fallback_enabled=True,
        )
    )
    await async_session.commit()
    response = await client.post(
        "/calls",
        json={
            "to": "+14155559999",
            "system_prompt": "hi",
            "recipient_consent": True,
            "voice_config": {"language": explicit} if explicit else {},
        },
        headers={"Authorization": f"Bearer {plain}"},
    )
    assert response.status_code == 201, response.text
    assert (
        livekit_mock.dispatch_agent.await_args.kwargs["metadata"]["voice_config"][
            "language"
        ]
        == expected
    )


async def test_byo_elevenlabs_tts_with_cartesia_only_language_422(
    client: httpx.AsyncClient,
    async_session: AsyncSession,
    org_and_key: tuple[str, ApiKey, str],
    livekit_mock: AsyncMock,
    add_phone_number,
) -> None:
    org_id, _, plain = org_and_key
    await add_phone_number(async_session, org_id)
    async_session.add(
        OrgProviderConfig(
            organization_id=org_id,
            layer="tts",
            provider="elevenlabs",
            params={},
            fallback_enabled=False,
            is_active=True,
        )
    )
    await async_session.commit()

    resp = await client.post(
        "/calls",
        json={
            "to": "+14155559999",
            "system_prompt": "hi",
            "recipient_consent": True,
            "voice_config": {"language": "th"},  # cartesia-only language
        },
        headers={"Authorization": f"Bearer {plain}"},
    )
    assert resp.status_code == 422, resp.text
    assert "elevenlabs" in resp.text
    livekit_mock.dispatch_agent.assert_not_awaited()


async def test_byo_stt_incapable_language_without_fallback_422(
    client: httpx.AsyncClient,
    async_session: AsyncSession,
    org_and_key: tuple[str, ApiKey, str],
    livekit_mock: AsyncMock,
    add_phone_number,
) -> None:
    org_id, _, plain = org_and_key
    await add_phone_number(async_session, org_id)
    async_session.add(
        OrgProviderConfig(
            organization_id=org_id,
            layer="stt",
            provider="speechmatics",
            params={},
            fallback_enabled=False,
            is_active=True,
        )
    )
    await async_session.commit()

    resp = await client.post(
        "/calls",
        json={
            "to": "+14155559999",
            "system_prompt": "hi",
            "recipient_consent": True,
            "voice_config": {"language": "gu"},  # no speechmatics coverage
        },
        headers={"Authorization": f"Bearer {plain}"},
    )
    assert resp.status_code == 422, resp.text
    assert "speechmatics" in resp.text
    assert "gu" in resp.text
    livekit_mock.dispatch_agent.assert_not_awaited()


async def test_byo_stt_incapable_language_with_fallback_201(
    client: httpx.AsyncClient,
    async_session: AsyncSession,
    org_and_key: tuple[str, ApiKey, str],
    livekit_mock: AsyncMock,
    add_phone_number,
) -> None:
    org_id, _, plain = org_and_key
    await add_phone_number(async_session, org_id)
    async_session.add(
        OrgProviderConfig(
            organization_id=org_id,
            layer="stt",
            provider="speechmatics",
            params={},
            fallback_enabled=True,
            is_active=True,
        )
    )
    await async_session.commit()

    resp = await client.post(
        "/calls",
        json={
            "to": "+14155559999",
            "system_prompt": "hi",
            "recipient_consent": True,
            "voice_config": {"language": "gu"},  # no speechmatics coverage
        },
        headers={"Authorization": f"Bearer {plain}"},
    )
    assert resp.status_code == 201, resp.text


async def test_byo_tts_incapable_language_with_fallback_201(
    client: httpx.AsyncClient,
    async_session: AsyncSession,
    org_and_key: tuple[str, ApiKey, str],
    livekit_mock: AsyncMock,
    add_phone_number,
) -> None:
    org_id, _, plain = org_and_key
    await add_phone_number(async_session, org_id)
    async_session.add(
        OrgProviderConfig(
            organization_id=org_id,
            layer="tts",
            provider="elevenlabs",
            params={},
            fallback_enabled=True,
            is_active=True,
        )
    )
    await async_session.commit()

    resp = await client.post(
        "/calls",
        json={
            "to": "+14155559999",
            "system_prompt": "hi",
            "recipient_consent": True,
            "voice_config": {"language": "th"},  # cartesia-only language
        },
        headers={"Authorization": f"Bearer {plain}"},
    )
    assert resp.status_code == 201, resp.text


async def test_workspace_call_duration_is_snapshotted_and_dispatched(
    client,
    async_session,
    org_and_key,
    livekit_mock,
    add_phone_number,
):
    org, _, key = org_and_key
    async_session.add(
        OrganizationCallSettings(organization_id=org, max_duration_seconds=720)
    )
    await async_session.commit()
    await add_phone_number(async_session, organization_id=org, e164="+14155550100")
    response = await client.post(
        "/calls",
        json={
            "to": "+14155559999",
            "system_prompt": "hi",
            "recipient_consent": True,
        },
        headers={"Authorization": f"Bearer {key}"},
    )
    assert response.status_code == 201, response.text
    call = (await async_session.execute(select(Call))).scalar_one()
    assert call.max_duration_seconds == 720
    assert (
        livekit_mock.dispatch_agent.await_args.kwargs["metadata"][
            "max_duration_seconds"
        ]
        == 720
    )


async def test_post_calls_didww_number_dials_through_didww_trunk(
    client: httpx.AsyncClient,
    async_session: AsyncSession,
    org_and_key: tuple[str, ApiKey, str],
    livekit_mock: AsyncMock,
    add_phone_number,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from hailhq.core.config import settings

    monkeypatch.setattr(settings, "livekit_twilio_sip_outbound_trunk_id", "ST_twilio")
    monkeypatch.setattr(settings, "livekit_didww_sip_outbound_trunk_id", "ST_didww")
    org_id, _, plain = org_and_key
    await add_phone_number(
        async_session, org_id, e164="+351300000000", provider="didww"
    )

    resp = await client.post(
        "/calls",
        json={"to": "+14155559999", "system_prompt": "hi", "recipient_consent": True},
        headers={"Authorization": f"Bearer {plain}"},
    )

    assert resp.status_code == 201
    sip_kwargs = livekit_mock.create_sip_participant.await_args.kwargs
    assert sip_kwargs["sip_trunk_id"] == "ST_didww"
    assert sip_kwargs["from_e164"] == "+351300000000"
    call = (await async_session.execute(select(Call))).scalar_one()
    assert call.provider == "didww"


async def test_post_calls_twilio_number_keeps_twilio_trunk(
    client: httpx.AsyncClient,
    async_session: AsyncSession,
    org_and_key: tuple[str, ApiKey, str],
    livekit_mock: AsyncMock,
    add_phone_number,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from hailhq.core.config import settings

    monkeypatch.setattr(settings, "livekit_twilio_sip_outbound_trunk_id", "ST_twilio")
    monkeypatch.setattr(settings, "livekit_didww_sip_outbound_trunk_id", "ST_didww")
    org_id, _, plain = org_and_key
    await add_phone_number(async_session, org_id)

    resp = await client.post(
        "/calls",
        json={"to": "+14155559999", "system_prompt": "hi", "recipient_consent": True},
        headers={"Authorization": f"Bearer {plain}"},
    )

    assert resp.status_code == 201
    assert livekit_mock.create_sip_participant.await_args.kwargs["sip_trunk_id"] == (
        "ST_twilio"
    )
    call = (await async_session.execute(select(Call))).scalar_one()
    assert call.provider == "twilio"


async def test_post_calls_didww_number_without_trunk_fails_before_room(
    client: httpx.AsyncClient,
    async_session: AsyncSession,
    org_and_key: tuple[str, ApiKey, str],
    livekit_mock: AsyncMock,
    add_phone_number,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from hailhq.core.config import settings

    monkeypatch.setattr(settings, "livekit_didww_sip_outbound_trunk_id", "")
    org_id, _, plain = org_and_key
    await add_phone_number(
        async_session, org_id, e164="+351300000000", provider="didww"
    )

    resp = await client.post(
        "/calls",
        json={"to": "+14155559999", "system_prompt": "hi", "recipient_consent": True},
        headers={"Authorization": f"Bearer {plain}"},
    )

    assert resp.status_code == 502
    livekit_mock.create_room.assert_not_awaited()
    livekit_mock.create_sip_participant.assert_not_awaited()
    call = (await async_session.execute(select(Call))).scalar_one()
    assert call.status == "failed"
    assert call.end_reason == "carrier_route_failed"
    events = (await async_session.execute(select(CallEvent))).scalars().all()
    assert [e.payload["reason"] for e in events] == ["carrier_route_failed"]


async def test_post_calls_twilio_number_without_trunk_fails_before_room(
    client: httpx.AsyncClient,
    async_session: AsyncSession,
    org_and_key: tuple[str, ApiKey, str],
    livekit_mock: AsyncMock,
    add_phone_number,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from hailhq.core.config import settings

    monkeypatch.setattr(settings, "livekit_twilio_sip_outbound_trunk_id", "")
    org_id, _, plain = org_and_key
    await add_phone_number(async_session, org_id)

    resp = await client.post(
        "/calls",
        json={"to": "+14155559999", "system_prompt": "hi", "recipient_consent": True},
        headers={"Authorization": f"Bearer {plain}"},
    )

    assert resp.status_code == 502
    livekit_mock.create_room.assert_not_awaited()
    call = (await async_session.execute(select(Call))).scalar_one()
    assert call.end_reason == "carrier_route_failed"


@pytest.mark.parametrize(
    ("call", "agent", "workspace", "follows"),
    [
        # Nothing set anywhere: off.
        (None, None, None, False),
        # No agent: the workspace decides.
        (None, None, False, False),
        (None, None, True, True),
        # An agent's setting wins over the workspace's.
        (None, False, True, False),
        (None, True, False, True),
        (None, True, None, True),
        # The call's own value wins over both.
        (False, True, True, False),
        (True, False, False, True),
        (True, None, None, True),
        # An explicit null is not a value: the agent's, then the workspace's.
        ("null", True, False, True),
        ("null", None, True, True),
    ],
)
async def test_post_calls_follow_caller_language_resolves_call_agent_workspace(
    client: httpx.AsyncClient,
    async_session: AsyncSession,
    org_and_key: tuple[str, ApiKey, str],
    livekit_mock: AsyncMock,
    add_phone_number,
    call: bool | str | None,
    agent: bool | None,
    workspace: bool | None,
    follows: bool,
) -> None:
    """The voicebot follows the caller's language only when told true: the
    call's own value, else its agent's setting, else the workspace's, else
    off."""
    org_id, _, plain = org_and_key
    await add_phone_number(async_session, org_id)
    if workspace is not None:
        async_session.add(
            OrganizationCallSettings(
                organization_id=org_id, follow_caller_language=workspace
            )
        )
    body: dict = {"to": "+14155559999", "recipient_consent": True}
    if agent is not None:
        row = Agent(
            organization_id=org_id,
            name="Front desk",
            system_prompt="Book appointments.",
            follow_caller_language=agent,
        )
        async_session.add(row)
        await async_session.flush()
        body["agent_id"] = str(row.id)
    else:
        body["system_prompt"] = "Book appointments."
    await async_session.commit()
    if call == "null":
        body["follow_caller_language"] = None
    elif call is not None:
        body["follow_caller_language"] = call

    resp = await client.post(
        "/calls", json=body, headers={"Authorization": f"Bearer {plain}"}
    )
    assert resp.status_code == 201, resp.text
    md = livekit_mock.dispatch_agent.await_args.kwargs["metadata"]
    assert md["follow_caller_language"] is follows


async def test_post_calls_with_agent_id_fills_defaults(
    client: httpx.AsyncClient,
    async_session: AsyncSession,
    org_and_key: tuple[str, ApiKey, str],
    livekit_mock: AsyncMock,
    add_phone_number,
) -> None:
    org_id, _, plain = org_and_key
    await add_phone_number(async_session, org_id)
    agent = Agent(
        organization_id=org_id,
        name="Recruiter",
        system_prompt="Screen the candidate.",
        first_message="Hi, is now a good time?",
        ai_disclosure=False,
        ai_disclosure_line="AI for {org}.",
        follow_caller_language=False,
        voice_config={"voice_id": "v9"},
        tools=["end_call"],
        max_duration_seconds=900,
    )
    async_session.add(agent)
    await async_session.commit()
    agent_id = str(agent.id)
    headers = {"Authorization": f"Bearer {plain}"}

    resp = await client.post(
        "/calls",
        json={"to": "+14155559999", "recipient_consent": True, "agent_id": agent_id},
        headers=headers,
    )
    assert resp.status_code == 201, resp.text
    body = resp.json()
    assert body["agent_id"] == agent_id
    assert body["initial_prompt"] == "Screen the candidate."
    md = livekit_mock.dispatch_agent.await_args.kwargs["metadata"]
    assert md["direction"] == "outbound"
    assert md["agent_id"] == agent_id
    assert md["system_prompt"] == "Screen the candidate."
    assert md["first_message"] == "Hi, is now a good time?"
    assert md["ai_disclosure"] is False
    assert md["ai_disclosure_line"] == "AI for {org}."
    assert md["follow_caller_language"] is False
    assert md["tools"] == ["end_call"]
    assert md["voice_config"]["voice_id"] == "v9"
    assert md["max_duration_seconds"] == 900
    assert md["handover_targets"] == []

    # Explicit fields win over the agent.
    resp = await client.post(
        "/calls",
        json={
            "to": "+14155559999",
            "recipient_consent": True,
            "agent_id": agent_id,
            "first_message": "Different opener.",
            "ai_disclosure": True,
            "follow_caller_language": True,
        },
        headers=headers,
    )
    assert resp.status_code == 201, resp.text
    md = livekit_mock.dispatch_agent.await_args.kwargs["metadata"]
    assert md["first_message"] == "Different opener."
    assert md["ai_disclosure"] is True
    assert md["follow_caller_language"] is True
    assert md["system_prompt"] == "Screen the candidate."

    # voice_config merges key by key: a request that keeps the agent's
    # language keeps its voice; a new language or a voice_id on the request
    # does not.
    for voice_config, voice_id, language in (
        ({"language": "en"}, "v9", "en"),
        ({"language": "de"}, None, "de"),
        ({"language": "de", "voice_id": "v-request"}, "v-request", "de"),
    ):
        resp = await client.post(
            "/calls",
            json={
                "to": "+14155559999",
                "recipient_consent": True,
                "agent_id": agent_id,
                "voice_config": voice_config,
            },
            headers=headers,
        )
        assert resp.status_code == 201, resp.text
        md = livekit_mock.dispatch_agent.await_args.kwargs["metadata"]
        assert md["voice_config"]["voice_id"] == voice_id
        assert md["voice_config"]["language"] == language

    # Another org's agent (or a random id) is not found.
    resp = await client.post(
        "/calls",
        json={
            "to": "+14155559999",
            "recipient_consent": True,
            "agent_id": str(uuid.uuid4()),
        },
        headers=headers,
    )
    assert resp.status_code == 404
    assert livekit_mock.create_room.await_count == 5


async def test_post_calls_context_goes_after_the_agents_instructions(
    client: httpx.AsyncClient,
    async_session: AsyncSession,
    org_and_key: tuple[str, ApiKey, str],
    livekit_mock: AsyncMock,
    add_phone_number,
) -> None:
    """``context`` adds this call's details after the saved agent's
    instructions, framed as facts, and never replaces them."""
    org_id, _, plain = org_and_key
    await add_phone_number(async_session, org_id)
    agent = Agent(
        organization_id=org_id,
        name="Lead calls",
        system_prompt="Call new leads for Northgate Dental.",
        voice_config={},
    )
    async_session.add(agent)
    await async_session.commit()
    headers = {"Authorization": f"Bearer {plain}"}
    details = "Sam Lee, asked about whitening on the web form."

    resp = await client.post(
        "/calls",
        json={
            "to": "+14155559999",
            "recipient_consent": True,
            "agent_id": str(agent.id),
            "context": details,
        },
        headers=headers,
    )
    assert resp.status_code == 201, resp.text
    md = livekit_mock.dispatch_agent.await_args.kwargs["metadata"]
    expected = (
        f"Call new leads for Northgate Dental.\n\n{call_details_section(details)}"
    )
    assert md["system_prompt"] == expected
    assert "<call_details>" in expected and details in expected
    # The stored row and the API keep the instructions alone: the details
    # are personal data and the framing is Hail's.
    assert resp.json()["initial_prompt"] == "Call new leads for Northgate Dental."
    call = await async_session.get(Call, uuid.UUID(resp.json()["id"]))
    assert (
        call is not None
        and call.initial_prompt == "Call new leads for Northgate Dental."
    )

    # A NUL character from form text is dropped, never a failed insert.
    resp = await client.post(
        "/calls",
        json={
            "to": "+14155559999",
            "recipient_consent": True,
            "agent_id": str(agent.id),
            "context": "Sam\u0000 Lee",
        },
        headers=headers,
    )
    assert resp.status_code == 201, resp.text
    md = livekit_mock.dispatch_agent.await_args.kwargs["metadata"]
    assert "Sam Lee" in md["system_prompt"]

    # A blank context changes nothing.
    resp = await client.post(
        "/calls",
        json={
            "to": "+14155559999",
            "recipient_consent": True,
            "agent_id": str(agent.id),
            "context": "   ",
        },
        headers=headers,
    )
    assert resp.status_code == 201, resp.text
    md = livekit_mock.dispatch_agent.await_args.kwargs["metadata"]
    assert md["system_prompt"] == "Call new leads for Northgate Dental."

    # Too long is refused before any call.
    resp = await client.post(
        "/calls",
        json={
            "to": "+14155559999",
            "recipient_consent": True,
            "agent_id": str(agent.id),
            "context": "x" * (CALL_CONTEXT_MAX_CHARS + 1),
        },
        headers=headers,
    )
    assert resp.status_code == 422


def test_agent_voice_config_merges_key_by_key() -> None:
    """A request voice_config sets only the keys it sends. The agent's voice
    stays only while the request names no voice and keeps the language."""

    def agent(voice_config):
        return SimpleNamespace(
            system_prompt="Hi.",
            first_message=None,
            ai_disclosure=True,
            recording_enabled=None,
            follow_caller_language=True,
            voice_config=voice_config,
            tools=None,
        )

    def call(**extra):
        return CallCreate(
            to="+14155559999", recipient_consent=True, agent_id=uuid.uuid4(), **extra
        )

    def merged(voice_config, saved):
        out = apply_agent_defaults(call(voice_config=voice_config), agent(saved))
        vc = out.voice_config
        return vc.voice_id, vc.voice_provider, vc.language

    saved = {"voice_id": "v9", "voice_provider": "cartesia", "language": "fr"}
    # Same language: the agent's voice stays, with its provider.
    assert merged({"language": "fr"}, saved) == ("v9", "cartesia", "fr")
    assert merged({}, saved) == ("v9", "cartesia", "fr")
    # A new language: the voice was chosen for the old one, so it goes.
    assert merged({"language": "de"}, saved) == (None, None, "de")
    # A new voice without a provider drops the agent's provider.
    assert merged({"voice_id": "other"}, saved) == ("other", None, "fr")
    assert merged({"voice_id": "other", "voice_provider": "elevenlabs"}, saved) == (
        "other",
        "elevenlabs",
        "fr",
    )
    # A provider alone never pairs with the agent's voice.
    assert merged({"voice_provider": "elevenlabs"}, saved) == (None, None, "fr")
    assert merged({"voice_id": None}, saved) == (None, None, "fr")
    # No saved language means English.
    english = {"voice_id": "v9", "voice_provider": "cartesia"}
    assert merged({"language": "en"}, english) == ("v9", "cartesia", "en")
    # No request voice_config: the agent's whole voice_config.
    out = apply_agent_defaults(call(), agent(saved))
    assert out.voice_config.voice_id == "v9"
    assert merged({"language": "de"}, None) == (None, None, "de")


async def test_post_calls_rejects_a_paused_agent(
    client: httpx.AsyncClient,
    async_session: AsyncSession,
    org_and_key: tuple[str, ApiKey, str],
    livekit_mock: AsyncMock,
    add_phone_number,
) -> None:
    org_id, _, plain = org_and_key
    await add_phone_number(async_session, org_id)
    agent = Agent(
        organization_id=org_id,
        name="Recruiter",
        system_prompt="Screen the candidate.",
        status="paused",
    )
    async_session.add(agent)
    await async_session.commit()

    resp = await client.post(
        "/calls",
        json={
            "to": "+14155559999",
            "recipient_consent": True,
            "agent_id": str(agent.id),
        },
        headers={"Authorization": f"Bearer {plain}"},
    )
    assert resp.status_code == 409
    assert resp.json()["detail"] == "agent is paused"
    livekit_mock.create_room.assert_not_awaited()


async def test_post_calls_rejects_an_agent_with_voice_off(
    client: httpx.AsyncClient,
    async_session: AsyncSession,
    org_and_key: tuple[str, ApiKey, str],
    livekit_mock: AsyncMock,
    add_phone_number,
) -> None:
    org_id, _, plain = org_and_key
    await add_phone_number(async_session, org_id)
    agent = Agent(
        organization_id=org_id,
        name="Texts only",
        system_prompt="Answer texts.",
        voice_enabled=False,
    )
    async_session.add(agent)
    await async_session.commit()

    resp = await client.post(
        "/calls",
        json={
            "to": "+14155559999",
            "recipient_consent": True,
            "agent_id": str(agent.id),
        },
        headers={"Authorization": f"Bearer {plain}"},
    )
    assert resp.status_code == 409
    assert resp.json()["detail"] == "agent does not answer calls"
    livekit_mock.create_room.assert_not_awaited()


@pytest.mark.parametrize("blank", ["", "   ", "\u00a0", "\u0085"])
async def test_blank_agent_line_falls_back_to_workspace_line(
    client, async_session, org_and_key, livekit_mock, add_phone_number, blank
):
    org_id, _, plain = org_and_key
    await add_phone_number(async_session, org_id)
    agent = Agent(
        organization_id=org_id,
        name="Recruiter",
        system_prompt="Screen the candidate.",
        ai_disclosure_line=blank,
        # A stale flag on a blank agent line never reaches the workspace line.
        ai_disclosure_line_tells_recording=True,
    )
    async_session.add(agent)
    async_session.add(
        OrganizationCallSettings(organization_id=org_id, ai_disclosure_line="WS.")
    )
    await async_session.commit()
    resp = await client.post(
        "/calls",
        json={
            "to": "+14155559999",
            "recipient_consent": True,
            "agent_id": str(agent.id),
        },
        headers={"Authorization": f"Bearer {plain}"},
    )
    assert resp.status_code == 201, resp.text
    md = livekit_mock.dispatch_agent.await_args.kwargs["metadata"]
    assert md["ai_disclosure_line"] == "WS."
    assert md["ai_disclosure_line_tells_recording"] is False


@pytest.mark.parametrize("blank", ["", "   ", "\u00a0", "\u0085"])
async def test_blank_workspace_line_counts_as_not_set(
    client, async_session, org_and_key, livekit_mock, add_phone_number, blank
):
    org_id, _, plain = org_and_key
    await add_phone_number(async_session, org_id)
    agent = Agent(
        organization_id=org_id,
        name="Recruiter",
        system_prompt="Screen the candidate.",
        ai_disclosure_line="  ",
    )
    async_session.add(agent)
    async_session.add(
        OrganizationCallSettings(organization_id=org_id, ai_disclosure_line=blank)
    )
    await async_session.commit()
    resp = await client.post(
        "/calls",
        json={
            "to": "+14155559999",
            "recipient_consent": True,
            "agent_id": str(agent.id),
        },
        headers={"Authorization": f"Bearer {plain}"},
    )
    assert resp.status_code == 201, resp.text
    md = livekit_mock.dispatch_agent.await_args.kwargs["metadata"]
    assert md["ai_disclosure_line"] is None


async def test_call_snapshots_workspace_recording_retention(
    client, async_session, org_and_key, livekit_mock, add_phone_number
):
    org_id, _, plain = org_and_key
    await add_phone_number(async_session, org_id)
    preference = OrganizationCallSettings(
        organization_id=org_id,
        recording_enabled=True,
        recording_retention_days=7,
    )
    async_session.add(preference)
    await async_session.commit()
    response = await client.post(
        "/calls",
        json={
            "to": "+14155559999",
            "system_prompt": "hi",
            "recipient_consent": True,
        },
        headers={"Authorization": f"Bearer {plain}"},
    )
    assert response.status_code == 201, response.text
    call = await async_session.get(Call, uuid.UUID(response.json()["id"]))
    assert call.metadata_["recording_retention_days"] == 7
    # No transcript choice: the call carries none and keeps its transcript.
    assert "transcript_retention_days" not in call.metadata_
    preference.recording_retention_days = 30
    await async_session.commit()
    await async_session.refresh(call)
    assert call.metadata_["recording_retention_days"] == 7


@pytest.mark.parametrize(
    ("enabled", "saved_days", "days"),
    [(False, None, 0), (False, 30, 0), (True, 30, 30), (True, 7, 7)],
)
async def test_call_snapshots_workspace_transcript_retention(
    client,
    async_session,
    org_and_key,
    livekit_mock,
    add_phone_number,
    enabled,
    saved_days,
    days,
):
    org_id, _, plain = org_and_key
    await add_phone_number(async_session, org_id)
    preference = OrganizationCallSettings(
        organization_id=org_id,
        transcript_enabled=enabled,
        transcript_retention_days=saved_days,
    )
    async_session.add(preference)
    await async_session.commit()
    response = await client.post(
        "/calls",
        json={
            "to": "+14155559999",
            "system_prompt": "hi",
            "recipient_consent": True,
        },
        headers={"Authorization": f"Bearer {plain}"},
    )
    assert response.status_code == 201, response.text
    call = await async_session.get(Call, uuid.UUID(response.json()["id"]))
    assert call.metadata_["transcript_retention_days"] == days
    preference.transcript_enabled = True
    preference.transcript_retention_days = 365
    await async_session.commit()
    await async_session.refresh(call)
    assert call.metadata_["transcript_retention_days"] == days


@pytest.mark.parametrize(
    "key", ["recording_object_key", "recording_egress_id", "recording_status"]
)
async def test_post_calls_rejects_reserved_recording_metadata(
    client, async_session, org_and_key, livekit_mock, add_phone_number, key
):
    """Recording state is Hail-owned: a caller must not plant an object key
    or Egress id that erasure and stop would then act on."""
    org_id, _, plain = org_and_key
    await add_phone_number(async_session, org_id)
    response = await client.post(
        "/calls",
        json={
            "to": "+14155559999",
            "system_prompt": "hi",
            "recipient_consent": True,
            "metadata": {key: "recordings/365d/other-org/other-call/audio.ogg"},
        },
        headers={"Authorization": f"Bearer {plain}"},
    )
    assert response.status_code == 422, response.text
    assert "reserved" in response.text
    livekit_mock.create_room.assert_not_awaited()


@pytest.mark.parametrize(
    "key",
    [
        "pbx_check_number_id",
        "pbx_check_code_sha256",
        "caller_hidden_reason",
        "help_desk_email",
        "call_trial",
    ],
)
async def test_post_calls_rejects_reserved_pbx_check_metadata(
    client, async_session, org_and_key, livekit_mock, add_phone_number, key
):
    """Ownership check state and the hidden caller reason are Hail-owned: a
    caller must not make its own call look like Hail's check call for a
    number it does not own, or plant why a caller was hidden."""
    org_id, _, plain = org_and_key
    await add_phone_number(async_session, org_id)
    response = await client.post(
        "/calls",
        json={
            "to": "+14155559999",
            "system_prompt": "hi",
            "recipient_consent": True,
            "metadata": {key: "00000000-0000-0000-0000-000000000000"},
        },
        headers={"Authorization": f"Bearer {plain}"},
    )
    assert response.status_code == 422, response.text
    assert "reserved" in response.text
    livekit_mock.create_room.assert_not_awaited()


async def test_outbound_call_from_pbx_number_dials_connection_trunk(
    client: httpx.AsyncClient,
    async_session: AsyncSession,
    org_and_key: tuple[str, ApiKey, str],
    livekit_mock: AsyncMock,
    monkeypatch,
) -> None:
    org_id, _, plain = org_and_key
    conn = SipConnection(
        organization_id=org_id,
        label="Main office",
        inbound_username="hail-aabbccddeeff",
        encrypted_inbound_password="token",
        default_region="US",
        livekit_outbound_trunk_id="ST_out_pbx",
    )
    async_session.add(conn)
    await async_session.flush()
    async_session.add(
        PhoneNumber(
            organization_id=org_id,
            e164="+14155550100",
            country_code="US",
            number_type="local",
            capabilities=["voice"],
            provider="pbx",
            provisioning_state="active",
            sip_connection_id=conn.id,
        )
    )
    await async_session.commit()
    legs_seen: list = []

    async def fake_quote(_org, legs, **_):
        legs_seen.append(legs)

    monkeypatch.setattr(settings, "hail_internal_secret", "test-internal-secret")
    monkeypatch.setattr("hailhq.api.routes.calls.quote_call_price", fake_quote)
    monkeypatch.setattr("hailhq.api.routes.calls.quotes_enabled", lambda: True)

    r = await client.post(
        "/calls",
        json={
            "from": "+14155550100",
            "to": "+14155550199",
            "system_prompt": "hi",
            "recipient_consent": True,
        },
        headers={"Authorization": f"Bearer {plain}"},
    )

    assert r.status_code == 201, r.text
    kwargs = livekit_mock.create_sip_participant.await_args.kwargs
    assert kwargs["sip_trunk_id"] == "ST_out_pbx"
    assert not kwargs.get("headers")
    assert legs_seen[0][0]["carrier"] == "pbx"


async def test_outbound_call_from_answer_only_pbx_number_is_refused(
    client: httpx.AsyncClient,
    async_session: AsyncSession,
    org_and_key: tuple[str, ApiKey, str],
    livekit_mock: AsyncMock,
    monkeypatch,
) -> None:
    """A phone system with no address for calls out cannot place a call: the
    API says so before it writes a Call or holds credit."""
    org_id, _, plain = org_and_key
    conn = SipConnection(
        organization_id=org_id,
        label="Main office",
        inbound_username="hail-aabbccddee01",
        encrypted_inbound_password="token",
        default_region="US",
        livekit_outbound_trunk_id=None,
    )
    async_session.add(conn)
    await async_session.flush()
    async_session.add(
        PhoneNumber(
            organization_id=org_id,
            e164="+14155550100",
            country_code="US",
            number_type="local",
            capabilities=["voice"],
            provider="pbx",
            provisioning_state="active",
            sip_connection_id=conn.id,
        )
    )
    await async_session.commit()
    quote = AsyncMock()
    monkeypatch.setattr(settings, "hail_internal_secret", "test-internal-secret")
    monkeypatch.setattr("hailhq.api.routes.calls.quote_call_price", quote)
    monkeypatch.setattr("hailhq.api.routes.calls.quotes_enabled", lambda: True)

    r = await client.post(
        "/calls",
        json={
            "from": "+14155550100",
            "to": "+14155550199",
            "system_prompt": "hi",
            "recipient_consent": True,
        },
        headers={"Authorization": f"Bearer {plain}"},
    )

    assert r.status_code == 422, r.text
    assert "only answers calls" in r.text
    assert r.json()["detail"][0]["loc"] == ["body", "from"]
    quote.assert_not_awaited()
    livekit_mock.create_room.assert_not_awaited()
    assert await async_session.scalar(select(func.count()).select_from(Call)) == 0


@pytest.mark.parametrize(
    ("saved_provider", "sent_provider", "status", "kept"),
    [
        # An older agent saved no provider: a provider the call names is dropped.
        (None, "elevenlabs", 201, None),
        # The agent's own provider is kept as saved.
        ("cartesia", "cartesia", 201, "cartesia"),
        # Another provider for the agent's voice is a new choice: it is checked.
        ("cartesia", "elevenlabs", 422, None),
    ],
)
async def test_a_call_resending_its_agents_voice(
    client: httpx.AsyncClient,
    async_session: AsyncSession,
    org_and_key: tuple[str, ApiKey, str],
    livekit_mock: AsyncMock,
    add_phone_number,
    monkeypatch: pytest.MonkeyPatch,
    saved_provider,
    sent_provider,
    status,
    kept,
) -> None:
    from hailhq.core import voice_catalog
    from hailhq.core.models import Agent

    monkeypatch.setattr(settings, "cartesia_api_key", "house-cartesia")
    monkeypatch.setattr(
        voice_catalog,
        "voice_catalogue",
        AsyncMock(return_value={"voices": [], "partial": False}),
    )
    org_id, _, plain = org_and_key
    await add_phone_number(async_session, org_id)
    voice = {"voice_id": "cloned-voice"}
    if saved_provider:
        voice["voice_provider"] = saved_provider
    agent = Agent(
        organization_id=org_id,
        name="Front desk",
        system_prompt="Answer questions.",
        voice_config=voice,
        tools=["end_call"],
    )
    async_session.add(agent)
    await async_session.commit()

    resp = await client.post(
        "/calls",
        json={
            "to": "+14155559999",
            "recipient_consent": True,
            "agent_id": str(agent.id),
            "voice_config": {
                "voice_id": "cloned-voice",
                "voice_provider": sent_provider,
            },
        },
        headers={"Authorization": f"Bearer {plain}"},
    )

    assert resp.status_code == status, resp.text
    if status == 201:
        md = livekit_mock.dispatch_agent.await_args.kwargs["metadata"]
        assert md["voice_config"].get("voice_provider") == kept


@pytest.mark.parametrize("state", ["active", "unverified"])
@pytest.mark.parametrize("outbound_trunk", ["ST_out_pbx", None])
async def test_no_from_names_the_connected_number_that_can_place_calls(
    client: httpx.AsyncClient,
    async_session: AsyncSession,
    org_and_key: tuple[str, ApiKey, str],
    outbound_trunk: str | None,
    state: str,
) -> None:
    """A connected number places calls only when ``from`` names it. With no
    ``from`` and no other number, the refusal names it when its phone system
    takes calls out (and, while its ownership check is open, says to finish
    it); otherwise it says where to get a number."""
    org_id, _, plain = org_and_key
    conn = SipConnection(
        organization_id=org_id,
        label="Main office",
        inbound_username="hail-aabbccddee02",
        encrypted_inbound_password="token",
        default_region="US",
        livekit_outbound_trunk_id=outbound_trunk,
    )
    async_session.add(conn)
    await async_session.flush()
    async_session.add(
        PhoneNumber(
            organization_id=org_id,
            e164="+14155550100",
            country_code="US",
            number_type="local",
            capabilities=["voice"],
            provider="pbx",
            provisioning_state=state,
            sip_connection_id=conn.id,
        )
    )
    await async_session.commit()
    r = await client.post(
        "/calls",
        json={"to": "+14155559999", "system_prompt": "hi", "recipient_consent": True},
        headers={"Authorization": f"Bearer {plain}"},
    )
    assert r.status_code == 422, r.text
    msg = r.json()["detail"][0]["msg"]
    assert numbers_page() in msg
    assert ("+14155550100" in msg) is (outbound_trunk is not None)
    assert ("ownership check" in msg) is (
        outbound_trunk is not None and state == "unverified"
    )


async def test_a_connected_number_is_named_not_a_trial_call(
    client: httpx.AsyncClient,
    async_session: AsyncSession,
    org_and_key: tuple[str, ApiKey, str],
    livekit_mock: AsyncMock,
    add_phone_number,
) -> None:
    """A workspace with a connected number that places calls has a number of
    its own: a call with no ``from`` to its proved phone is told to name that
    number, never sent from a Hail number as a free trial call."""
    org_id, _, plain = org_and_key
    conn = SipConnection(
        organization_id=org_id,
        label="Main office",
        inbound_username="hail-aabbccddee03",
        encrypted_inbound_password="token",
        default_region="US",
        livekit_outbound_trunk_id="ST_out",
    )
    async_session.add(conn)
    await async_session.flush()
    async_session.add(
        PhoneNumber(
            organization_id=org_id,
            e164="+14155550100",
            country_code="US",
            number_type="local",
            capabilities=["voice"],
            provider="pbx",
            provisioning_state="active",
            sip_connection_id=conn.id,
        )
    )
    await async_session.commit()
    await add_phone_number(
        async_session, organization_id=None, e164="+14155550101", is_pool=True
    )
    await _prove(async_session, org_id)
    headers = {"Authorization": f"Bearer {plain}"}
    trial = await client.get("/calls/trial", headers=headers)
    assert trial.status_code == 200, trial.text
    assert trial.json()["available"] is False
    r = await client.post("/calls", json=_CALL, headers=headers)
    assert r.status_code == 422, r.text
    detail = r.json()["detail"][0]
    assert "+14155550100" in detail["msg"]
    assert TRIAL_CALL_HINT not in detail["msg"]
    livekit_mock.dispatch_agent.assert_not_awaited()
    assert (await async_session.execute(select(func.count(Call.id)))).scalar() == 0


async def test_no_from_names_a_number_still_being_set_up(
    client: httpx.AsyncClient,
    async_session: AsyncSession,
    org_and_key: tuple[str, ApiKey, str],
    add_phone_number,
) -> None:
    """A number the workspace bought that is not active yet is named, so
    nobody buys a second one."""
    org_id, _, plain = org_and_key
    await add_phone_number(async_session, org_id, e164="+14155550122", state="pending")
    r = await client.post(
        "/calls",
        json={"to": "+14155559999", "system_prompt": "hi", "recipient_consent": True},
        headers={"Authorization": f"Bearer {plain}"},
    )
    assert r.status_code == 422, r.text
    msg = r.json()["detail"][0]["msg"]
    assert "+14155550122" in msg and "still being set up" in msg


async def test_no_number_refusal_is_not_replayed_under_its_idempotency_key(
    client: httpx.AsyncClient,
    async_session: AsyncSession,
    org_and_key: tuple[str, ApiKey, str],
    livekit_mock: AsyncMock,
    add_phone_number,
) -> None:
    """Refused for having no number, the caller gets one and retries with the
    same key: the retry places the call instead of replaying the 422."""
    org_id, _, plain = org_and_key
    headers = {"Authorization": f"Bearer {plain}", "Idempotency-Key": "retry-1"}
    body = {"to": "+14155559999", "system_prompt": "hi", "recipient_consent": True}
    first = await client.post("/calls", json=body, headers=headers)
    assert first.status_code == 422, first.text
    await add_phone_number(async_session, org_id, e164="+14155550133")
    second = await client.post("/calls", json=body, headers=headers)
    assert second.status_code == 201, second.text
    assert second.json()["from_e164"] == "+14155550133"


async def test_no_number_refusal_links_this_deployments_console(
    client, org_and_key, monkeypatch
) -> None:
    """The refusal links the Numbers page of the console that serves this
    API, built from its base URL."""
    from hailhq.core.config import settings

    monkeypatch.setattr(settings, "hail_base_url", "https://console.example.com/")
    _org_id, _, plaintext = org_and_key
    resp = await client.post(
        "/calls",
        json={"to": "+14155551234", "system_prompt": "hi", "recipient_consent": True},
        headers={"Authorization": f"Bearer {plaintext}"},
    )
    assert resp.status_code == 422, resp.text
    assert (
        "https://console.example.com/console/numbers" in resp.json()["detail"][0]["msg"]
    )


async def test_no_number_refusal_without_a_console_names_the_api(
    client, org_and_key, monkeypatch
) -> None:
    """A self-hosted deployment has no console: the refusal names the route
    and the CLI command that get a number."""
    from hailhq.core.config import settings

    monkeypatch.setattr(settings, "hail_base_url", "")
    _org_id, _, plaintext = org_and_key
    resp = await client.post(
        "/calls",
        json={"to": "+14155551234", "system_prompt": "hi", "recipient_consent": True},
        headers={"Authorization": f"Bearer {plaintext}"},
    )
    assert resp.status_code == 422, resp.text
    msg = resp.json()["detail"][0]["msg"]
    assert "POST /v1/numbers (hail numbers acquire)" in msg
    assert "console" not in msg


@pytest.mark.parametrize(
    "planted", [{"transcript_retention_days": 0}, {"transcript_erased_at": "x"}]
)
async def test_a_call_cannot_set_its_own_transcript_period(
    client, async_session, org_and_key, livekit_mock, add_phone_number, planted
):
    org_id, _, plain = org_and_key
    await add_phone_number(async_session, org_id)
    response = await client.post(
        "/calls",
        json={
            "to": "+14155559999",
            "system_prompt": "hi",
            "recipient_consent": True,
            "metadata": planted,
        },
        headers={"Authorization": f"Bearer {plain}"},
    )
    assert response.status_code == 422, response.text
    assert "reserved" in response.text


async def test_a_callers_own_transcript_key_is_stored(
    client, async_session, org_and_key, livekit_mock, add_phone_number
):
    org_id, _, plain = org_and_key
    await add_phone_number(async_session, org_id)
    response = await client.post(
        "/calls",
        json={
            "to": "+14155559999",
            "system_prompt": "hi",
            "recipient_consent": True,
            "metadata": {"transcript_id": "t-1"},
        },
        headers={"Authorization": f"Bearer {plain}"},
    )
    assert response.status_code == 201, response.text
    call = await async_session.get(Call, uuid.UUID(response.json()["id"]))
    assert call.metadata_["transcript_id"] == "t-1"
    assert "transcript_retention_days" not in call.metadata_
