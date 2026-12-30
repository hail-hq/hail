"""Trial texts from POST /v1/sms: a workspace with no approved US
registration sends to its verified trial phone from Hail's trial number."""

from __future__ import annotations

import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
from hailhq.core.compliance_gate import GateResult
from hailhq.core.config import settings
from hailhq.core.models import (
    AgentSendLog,
    Organization,
    PhoneNumber,
    Sms,
    UsageEvent,
)
from hailhq.core.sms_registration_gate import BLOCK_MESSAGE
from hailhq.core.sms_trial import (
    SMS_TRIAL_LIMIT,
    SMS_TRIAL_META_KEY,
    TRIAL_FOOTER,
    TRIAL_HINT,
    TRIAL_NONE_LEFT,
    TRIAL_PREFIX,
    TrialBodyTooLong,
    trial_texts_used,
)
from sqlalchemy import event, func, select, text

from .conftest import (
    approve_us_sms,
    insert_org_and_key,
    seed_sms_trial,
    seed_trial_texts,
    set_sms_trial,
    verify_trial_phone,
)
from .test_sms_api import STATUS_AUTH_TOKEN, _signed_status_form

TRIAL_E164 = "+18005550199"
PHONE = "+14155550142"
OTHER_PHONE = "+14155550143"
OWN_NUMBER = "+14155550144"
CA_NUMBER = "+14165550145"
OWN_TOLLFREE = "+18005550111"
WRAPPED_HI = "[Hail trial] hi\nHail does not read replies."


def _auth(plaintext: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {plaintext}"}


def _payload(to: str = PHONE, **extra) -> dict:
    return {"to": to, "body": "hi", "recipient_consent": True, **extra}


def _msg(resp) -> str:
    return resp.json()["detail"][0]["msg"]


async def _sms_count(session, org_id) -> int:
    return (
        await session.execute(
            select(func.count()).select_from(Sms).where(Sms.organization_id == org_id)
        )
    ).scalar_one()


async def _own_number(session, org_id, e164: str = OWN_NUMBER) -> None:
    session.add(
        PhoneNumber(
            organization_id=org_id,
            e164=e164,
            country_code="US",
            number_type="local",
            capabilities=["sms"],
            provider="twilio",
            provider_resource_id=f"PN_{e164}",
            provisioning_state="active",
        )
    )
    await session.commit()


async def _holds_advisory_lock(session) -> bool:
    """True when this session's connection holds an advisory lock, such as
    the workspace lock a trial claim takes."""
    return (
        await session.execute(
            text(
                "SELECT count(*) FROM pg_locks WHERE locktype = 'advisory' "
                "AND pid = pg_backend_pid()"
            )
        )
    ).scalar_one() > 0


def _trial_sends(sms_mock) -> list:
    return [
        c
        for c in sms_mock.send_sms.call_args_list
        if c.kwargs["from_e164"] == TRIAL_E164
    ]


@pytest.mark.parametrize(
    "case,hint",
    [
        ("not_verified_phone", True),
        ("pending_phone", True),
        ("other_workspace_phone", True),
        ("cap_used_25", False),
        ("explicit_own_unregistered_from", True),
        ("feature_off", False),
    ],
)
async def test_trial_send_refused(
    case, hint, client, async_session, org_and_key, sms_mock, monkeypatch
) -> None:
    """Each case is the passing setup with one condition changed."""
    org_id, _, plaintext = org_and_key
    await seed_sms_trial(async_session)
    payload = _payload()
    if case == "not_verified_phone":
        await verify_trial_phone(async_session, org_id)
        payload = _payload(to=OTHER_PHONE)
    elif case == "pending_phone":
        await verify_trial_phone(async_session, org_id, status="pending")
    elif case == "other_workspace_phone":
        other_id, _, _ = await insert_org_and_key(
            async_session, org_name="Other", org_slug="other"
        )
        await verify_trial_phone(async_session, other_id, PHONE)
        await verify_trial_phone(async_session, org_id, OTHER_PHONE)
    elif case == "cap_used_25":
        await verify_trial_phone(async_session, org_id)
        await seed_trial_texts(async_session, org_id, SMS_TRIAL_LIMIT)
    elif case == "explicit_own_unregistered_from":
        await verify_trial_phone(async_session, org_id)
        await _own_number(async_session, org_id)
        payload = _payload(**{"from": OWN_NUMBER})
    elif case == "feature_off":
        await verify_trial_phone(async_session, org_id)
        await set_sms_trial(async_session, ready=False)
    before = await _sms_count(async_session, org_id)

    resp = await client.post("/sms", json=payload, headers=_auth(plaintext))

    assert resp.status_code == 422
    assert resp.json()["detail"][0]["loc"] == ["body", "from"]
    assert _msg(resp).endswith(" " + TRIAL_HINT) is hint
    assert _trial_sends(sms_mock) == []
    assert await _sms_count(async_session, org_id) == before


async def test_explicit_own_from_422_names_the_trial(
    client, async_session, org_and_key, sms_mock, monkeypatch
) -> None:
    org_id, _, plaintext = org_and_key
    await seed_sms_trial(async_session)
    await verify_trial_phone(async_session, org_id)
    await _own_number(async_session, org_id)

    resp = await client.post(
        "/sms", json=_payload(**{"from": OWN_NUMBER}), headers=_auth(plaintext)
    )

    assert resp.status_code == 422
    assert _msg(resp) == BLOCK_MESSAGE + " " + TRIAL_HINT
    sms_mock.send_sms.assert_not_awaited()


async def test_trial_send_with_no_number(
    client, async_session, org_and_key, sms_mock, monkeypatch
) -> None:
    org_id, _, plaintext = org_and_key
    await seed_sms_trial(async_session)
    await verify_trial_phone(async_session, org_id)

    resp = await client.post(
        "/sms",
        json=_payload(metadata={"run": "a"}),
        headers=_auth(plaintext),
    )

    assert resp.status_code == 201, resp.text
    out = resp.json()
    assert out["from_e164"] == TRIAL_E164
    assert out["body"] == WRAPPED_HI
    sent = sms_mock.send_sms.call_args.kwargs
    assert sent["body"] == WRAPPED_HI
    assert sent["from_e164"] == TRIAL_E164
    assert sent["to_e164"] == PHONE
    row = await async_session.get(Sms, uuid.UUID(out["id"]))
    assert row.body == WRAPPED_HI
    assert row.from_e164 == TRIAL_E164
    assert row.metadata_ == {"run": "a", SMS_TRIAL_META_KEY: True}
    assert row.segment_count == 1
    assert await _sms_usage(async_session) == []


async def _sms_usage(session) -> list[str]:
    return list(
        await session.scalars(select(UsageEvent.ref).where(UsageEvent.channel == "sms"))
    )


@pytest.fixture
async def unfunded(async_session):
    """A workspace with no credits and no plan, its verified trial phone and
    a ready trial number."""
    org_id, _, plaintext = await insert_org_and_key(
        async_session, org_name="New", org_slug="new", initial_credit_cents=0
    )
    await seed_sms_trial(async_session)
    await verify_trial_phone(async_session, org_id)
    return org_id, plaintext


@pytest.mark.parametrize("extra", [{}, {"from": TRIAL_E164}])
async def test_trial_text_needs_no_credits(
    client, async_session, unfunded, sms_mock, extra
) -> None:
    org_id, plaintext = unfunded

    resp = await client.post("/sms", json=_payload(**extra), headers=_auth(plaintext))

    assert resp.status_code == 201, resp.text
    assert resp.json()["from_e164"] == TRIAL_E164
    assert await trial_texts_used(async_session, org_id) == 1
    assert await _sms_usage(async_session) == []


async def test_own_number_still_needs_credits(
    client, async_session, unfunded, sms_mock
) -> None:
    """The workspace's own number can text the phone: not a trial text."""
    org_id, plaintext = unfunded
    await _own_number(async_session, org_id)
    await approve_us_sms(async_session, org_id)

    resp = await client.post("/sms", json=_payload(), headers=_auth(plaintext))

    assert resp.status_code == 402, resp.text
    sms_mock.send_sms.assert_not_awaited()
    assert await _sms_count(async_session, org_id) == 0


async def test_other_phone_still_needs_credits(
    client, async_session, unfunded, sms_mock
) -> None:
    _, plaintext = unfunded

    resp = await client.post(
        "/sms", json={**_payload(), "to": OTHER_PHONE}, headers=_auth(plaintext)
    )

    assert resp.status_code == 402, resp.text
    sms_mock.send_sms.assert_not_awaited()


async def test_no_credits_and_no_trial_texts_left(
    client, async_session, unfunded, sms_mock
) -> None:
    org_id, plaintext = unfunded
    await seed_trial_texts(async_session, org_id, SMS_TRIAL_LIMIT)

    resp = await client.post("/sms", json=_payload(), headers=_auth(plaintext))
    assert resp.status_code == 402, resp.text
    assert not await _holds_advisory_lock(async_session)

    resp = await client.post(
        "/sms", json=_payload(**{"from": TRIAL_E164}), headers=_auth(plaintext)
    )
    assert resp.status_code == 422, resp.text
    assert _msg(resp) == TRIAL_NONE_LEFT
    sms_mock.send_sms.assert_not_awaited()


async def test_a_text_from_an_own_number_not_approved_names_the_trial(
    client, async_session, free_org_and_key, sms_mock, monkeypatch
) -> None:
    org_id, _, plaintext = free_org_and_key
    await seed_sms_trial(async_session)
    await verify_trial_phone(async_session, org_id)
    await _own_number(async_session, org_id)

    resp = await client.post(
        "/sms", json=_payload(**{"from": OWN_NUMBER}), headers=_auth(plaintext)
    )

    assert resp.status_code == 402
    assert resp.json()["detail"].endswith(" " + TRIAL_HINT)
    sms_mock.send_sms.assert_not_awaited()


async def test_more_used_than_the_limit_reads_as_none_left(
    client, async_session, unfunded, sms_mock
) -> None:
    """A workspace that used more under an earlier, higher limit."""
    org_id, plaintext = unfunded
    await seed_trial_texts(async_session, org_id, SMS_TRIAL_LIMIT + 8)
    status = (await client.get("/v1/sms/trial", headers=_auth(plaintext))).json()
    assert (status["texts_used"], status["texts_left"]) == (SMS_TRIAL_LIMIT + 8, 0)
    resp = await client.post(
        "/sms", json=_payload(**{"from": TRIAL_E164}), headers=_auth(plaintext)
    )
    assert resp.status_code == 422, resp.text
    assert _msg(resp) == TRIAL_NONE_LEFT
    sms_mock.send_sms.assert_not_awaited()


async def test_from_equal_to_trial_number_uses_trial(
    client, async_session, org_and_key, sms_mock, monkeypatch
) -> None:
    org_id, _, plaintext = org_and_key
    await seed_sms_trial(async_session)
    await verify_trial_phone(async_session, org_id)

    resp = await client.post(
        "/sms", json=_payload(**{"from": TRIAL_E164}), headers=_auth(plaintext)
    )

    assert resp.status_code == 201, resp.text
    assert resp.json()["from_e164"] == TRIAL_E164
    assert sms_mock.send_sms.call_args.kwargs["body"] == WRAPPED_HI
    assert await trial_texts_used(async_session, org_id) == 1


async def test_sends_pick_a_ready_trial_number(
    client, async_session, org_and_key, sms_mock
) -> None:
    """With no ``from`` the oldest ready trial number sends; a ``from`` that
    names another ready trial number sends from it; a call pool number is
    never a trial sender."""
    org_id, _, plaintext = org_and_key
    await seed_sms_trial(async_session, e164="+18005550197", ready=False)
    await seed_sms_trial(async_session)
    second = await seed_sms_trial(async_session, e164="+18005550198")
    second.created_at = datetime(2099, 1, 1, tzinfo=timezone.utc)
    pool = PhoneNumber(
        organization_id=None,
        is_pool=True,
        e164="+18005550196",
        country_code="US",
        number_type="toll_free",
        capabilities=["voice", "sms"],
        provider="twilio",
        provider_resource_id="PN_pool",
        provisioning_state="active",
    )
    async_session.add(pool)
    await async_session.commit()
    await verify_trial_phone(async_session, org_id)

    senders = []
    for from_ in (None, "+18005550198", "+18005550197", "+18005550196"):
        payload = _payload(**({"from": from_} if from_ else {}))
        resp = await client.post("/sms", json=payload, headers=_auth(plaintext))
        senders.append(
            resp.json()["from_e164"] if resp.status_code == 201 else resp.status_code
        )
    assert senders == [TRIAL_E164, "+18005550198", 422, 422]


@pytest.mark.parametrize(
    "case,msg",
    [
        ("cap_used_25", "No trial texts left."),
        ("not_verified_phone", "Trial texts go only to your verified trial phone."),
        ("no_trial_phone", "Trial texts go only to your verified trial phone."),
        ("feature_off", "Trial texting is not available."),
    ],
)
async def test_from_trial_number_refusal_names_the_reason(
    case, msg, client, async_session, org_and_key, sms_mock, monkeypatch
) -> None:
    """``from`` is the trial number and the claim is refused: the 422 says
    why, not that the number belongs to another workspace."""
    org_id, _, plaintext = org_and_key
    await seed_sms_trial(async_session)
    payload = _payload(**{"from": TRIAL_E164})
    if case != "no_trial_phone":
        await verify_trial_phone(async_session, org_id)
    if case == "cap_used_25":
        await seed_trial_texts(async_session, org_id, SMS_TRIAL_LIMIT)
    elif case == "not_verified_phone":
        payload = _payload(to=OTHER_PHONE, **{"from": TRIAL_E164})
    elif case == "feature_off":
        await set_sms_trial(async_session, ready=False)
    before = await _sms_count(async_session, org_id)

    resp = await client.post("/sms", json=payload, headers=_auth(plaintext))

    assert resp.status_code == 422, resp.text
    assert resp.json()["detail"][0]["loc"] == ["body", "from"]
    assert _msg(resp) == msg
    sms_mock.send_sms.assert_not_awaited()
    assert await _sms_count(async_session, org_id) == before


async def test_own_unregistered_number_omits_from_for_trial(
    client, async_session, org_and_key, sms_mock, monkeypatch
) -> None:
    """The path the hint names: a workspace whose own number is not
    registered omits ``from`` and the text goes out as a trial text."""
    org_id, _, plaintext = org_and_key
    await seed_sms_trial(async_session)
    await verify_trial_phone(async_session, org_id)
    await _own_number(async_session, org_id)

    resp = await client.post("/sms", json=_payload(), headers=_auth(plaintext))

    assert resp.status_code == 201, resp.text
    assert resp.json()["from_e164"] == TRIAL_E164
    assert sms_mock.send_sms.call_args.kwargs["body"] == WRAPPED_HI


async def test_registered_number_preferred(
    client, async_session, org_and_key, sms_mock, monkeypatch
) -> None:
    org_id, _, plaintext = org_and_key
    await seed_sms_trial(async_session)
    await verify_trial_phone(async_session, org_id)
    await _own_number(async_session, org_id)
    await approve_us_sms(async_session, org_id)

    resp = await client.post("/sms", json=_payload(), headers=_auth(plaintext))

    assert resp.status_code == 201, resp.text
    assert resp.json()["from_e164"] == OWN_NUMBER
    sent = sms_mock.send_sms.call_args.kwargs
    assert sent["from_e164"] == OWN_NUMBER
    assert sent["body"] == "hi"
    assert await trial_texts_used(async_session, org_id) == 0


async def test_own_ca_number_sends_without_trial(
    client, async_session, org_and_key, sms_mock, monkeypatch
) -> None:
    """A Canadian own number passes the US registration gate, so a from-less
    text to the verified trial phone goes out from it, not as a trial."""
    org_id, _, plaintext = org_and_key
    await seed_sms_trial(async_session)
    await verify_trial_phone(async_session, org_id)
    async_session.add(
        PhoneNumber(
            organization_id=org_id,
            e164=CA_NUMBER,
            country_code="CA",
            number_type="local",
            capabilities=["sms"],
            provider="twilio",
            provider_resource_id="PN_ca",
            provisioning_state="active",
        )
    )
    await async_session.commit()

    resp = await client.post("/sms", json=_payload(), headers=_auth(plaintext))

    assert resp.status_code == 201, resp.text
    assert resp.json()["from_e164"] == CA_NUMBER
    sent = sms_mock.send_sms.call_args.kwargs
    assert sent["from_e164"] == CA_NUMBER
    assert sent["body"] == "hi"
    assert _trial_sends(sms_mock) == []
    assert await trial_texts_used(async_session, org_id) == 0


async def test_live_approved_tollfree_sends_without_trial(
    client, async_session, org_and_key, sms_mock, monkeypatch
) -> None:
    """An own toll-free number the carrier reports approved, with no
    registration row, passes the gate: the text goes out from it, and the
    carrier is asked once."""
    from hailhq.core import carrier_routing

    org_id, _, plaintext = org_and_key
    await seed_sms_trial(async_session)
    await verify_trial_phone(async_session, org_id)
    async_session.add(
        PhoneNumber(
            organization_id=org_id,
            e164=OWN_TOLLFREE,
            country_code="US",
            number_type="toll_free",
            capabilities=["sms"],
            provider="twilio",
            provider_resource_id="PN_own_tf",
            provisioning_state="active",
        )
    )
    await async_session.commit()
    lookup = AsyncMock(return_value=True)
    monkeypatch.setattr(
        carrier_routing,
        "sms_route",
        lambda provider: SimpleNamespace(tollfree_approved=lookup),
    )

    resp = await client.post("/sms", json=_payload(), headers=_auth(plaintext))

    assert resp.status_code == 201, resp.text
    assert resp.json()["from_e164"] == OWN_TOLLFREE
    assert sms_mock.send_sms.call_args.kwargs["body"] == "hi"
    assert _trial_sends(sms_mock) == []
    assert await trial_texts_used(async_session, org_id) == 0
    lookup.assert_awaited_once()


async def test_trial_body_too_long_is_422(
    client, async_session, org_and_key, sms_mock, monkeypatch
) -> None:
    org_id, _, plaintext = org_and_key
    await seed_sms_trial(async_session)
    await verify_trial_phone(async_session, org_id)

    resp = await client.post(
        "/sms",
        json={**_payload(), "body": "x" * 1600},
        headers=_auth(plaintext),
    )

    assert resp.status_code == 422
    assert resp.json()["detail"][0]["loc"] == ["body", "body"]
    # 153 characters a segment; "[" and "]" in the prefix take two units each.
    room = 153 * SMS_TRIAL_LIMIT - 2 - len(TRIAL_PREFIX) - len(TRIAL_FOOTER)
    assert _msg(resp) == str(TrialBodyTooLong(room))
    # The refusal ended the claim's transaction, so it released the
    # workspace lock. (The route shares this session, which could re-take
    # its own lock, so a follow-up send alone would not show it.)
    assert not async_session.in_transaction()
    sms_mock.send_sms.assert_not_awaited()
    assert await _sms_count(async_session, org_id) == 0

    resp = await client.post("/sms", json=_payload(), headers=_auth(plaintext))
    assert resp.status_code == 201, resp.text


async def test_metadata_cannot_plant_marker(
    client, async_session, org_and_key, sms_mock, monkeypatch
) -> None:
    org_id, _, plaintext = org_and_key
    await seed_sms_trial(async_session)
    await verify_trial_phone(async_session, org_id)
    await _own_number(async_session, org_id)
    await approve_us_sms(async_session, org_id)

    resp = await client.post(
        "/sms",
        json=_payload(metadata={SMS_TRIAL_META_KEY: True}),
        headers=_auth(plaintext),
    )

    assert resp.status_code == 422
    assert "metadata keys are reserved: sms_trial" in _msg(resp)
    sms_mock.send_sms.assert_not_awaited()
    assert await _sms_count(async_session, org_id) == 0


async def test_a_text_past_the_limit_is_refused(
    client, async_session, org_and_key, sms_mock, monkeypatch
) -> None:
    """The route's own text carries the marker and counts toward the cap."""
    org_id, _, plaintext = org_and_key
    await seed_sms_trial(async_session)
    await verify_trial_phone(async_session, org_id)
    await seed_trial_texts(async_session, org_id, SMS_TRIAL_LIMIT - 1)

    first = await client.post("/sms", json=_payload(), headers=_auth(plaintext))
    assert first.status_code == 201, first.text
    assert await trial_texts_used(async_session, org_id) == SMS_TRIAL_LIMIT

    second = await client.post("/sms", json=_payload(), headers=_auth(plaintext))
    assert second.status_code == 422
    # All used: the refusal does not point to the trial.
    assert TRIAL_HINT not in _msg(second)
    # The refused claim took the workspace lock; the route released it
    # before going on.
    assert not await _holds_advisory_lock(async_session)
    assert len(_trial_sends(sms_mock)) == 1
    assert await _sms_count(async_session, org_id) == SMS_TRIAL_LIMIT


async def test_cap_counts_only_this_workspace(
    client, async_session, org_and_key, sms_mock, monkeypatch
) -> None:
    org_id, _, plaintext = org_and_key
    await seed_sms_trial(async_session)
    other_id, _, _ = await insert_org_and_key(
        async_session, org_name="Other", org_slug="other"
    )
    await seed_trial_texts(async_session, other_id, SMS_TRIAL_LIMIT, to=OTHER_PHONE)
    await verify_trial_phone(async_session, org_id)

    resp = await client.post("/sms", json=_payload(), headers=_auth(plaintext))

    assert resp.status_code == 201, resp.text
    assert resp.json()["from_e164"] == TRIAL_E164


async def test_trial_text_refused_at_create_is_recorded_and_not_counted(
    client, async_session, org_and_key, sms_mock, monkeypatch
) -> None:
    from hailhq.core.providers.sms import ProviderSmsResult

    org_id, _, plaintext = org_and_key
    await seed_sms_trial(async_session)
    await verify_trial_phone(async_session, org_id)
    sms_mock.send_sms.side_effect = None
    sms_mock.send_sms.return_value = ProviderSmsResult(
        provider_message_sid="SM_stopped",
        status="failed",
        segment_count=1,
        error_code="21610",
    )

    resp = await client.post("/sms", json=_payload(), headers=_auth(plaintext))

    assert resp.status_code == 201, resp.text
    assert resp.json()["status"] == "failed"
    assert resp.json()["error_code"] == "21610"
    assert await trial_texts_used(async_session, org_id) == 0


async def test_long_trial_text_keeps_its_segments(
    client, async_session, org_and_key, sms_mock
) -> None:
    """The carrier answers before it counted the segments."""
    from hailhq.core.providers.sms import ProviderSmsResult

    org_id, _, plaintext = org_and_key
    await seed_sms_trial(async_session)
    await verify_trial_phone(async_session, org_id)
    sms_mock.send_sms.side_effect = None
    sms_mock.send_sms.return_value = ProviderSmsResult(
        provider_message_sid="SM_long", status="queued", segment_count=0
    )

    resp = await client.post(
        "/sms", json={**_payload(), "body": "x" * 400}, headers=_auth(plaintext)
    )

    assert resp.status_code == 201, resp.text
    assert resp.json()["segment_count"] == 3
    assert await trial_texts_used(async_session, org_id) == 3


async def test_trial_text_refused_by_callback_frees_the_cap(
    client, async_session, org_and_key, sms_mock, monkeypatch
) -> None:
    org_id, _, plaintext = org_and_key
    await seed_sms_trial(async_session)
    await verify_trial_phone(async_session, org_id)
    monkeypatch.setattr(settings, "twilio_auth_token", STATUS_AUTH_TOKEN)
    monkeypatch.setattr(settings, "hail_api_url", "http://t")

    sent = await client.post("/sms", json=_payload(), headers=_auth(plaintext))
    assert sent.status_code == 201, sent.text
    assert await trial_texts_used(async_session, org_id) == 1
    sid = (
        await async_session.get(Sms, uuid.UUID(sent.json()["id"]))
    ).provider_message_sid

    form, headers = _signed_status_form(
        {"MessageSid": sid, "MessageStatus": "failed", "ErrorCode": "21610"}
    )
    cb = await client.post("/sms/status", data=form, headers=headers)
    assert cb.status_code == 200
    assert cb.json() == {"status": "applied"}

    async_session.expire_all()
    assert await trial_texts_used(async_session, org_id) == 0
    row = await async_session.get(Sms, uuid.UUID(sent.json()["id"]))
    assert row.error_code == "21610"


async def _agent_org_with_ca_number(session, org_id, monkeypatch) -> None:
    """An agent-origin workspace whose only text number is Canadian, with an
    SMS cap of 2 an hour. Its sends to the US pass the US registration gate,
    so they go out from it with no trial claim."""
    session.add(Organization(id=org_id, origin="agent"))
    session.add(
        PhoneNumber(
            organization_id=org_id,
            e164=CA_NUMBER,
            country_code="CA",
            number_type="local",
            capabilities=["sms"],
            provider="twilio",
            provider_resource_id="PN_ca",
            provisioning_state="active",
        )
    )
    await session.commit()
    monkeypatch.setattr(settings, "agent_sms_per_hour", 2)


async def _agent_send_logs(session, org_id) -> int:
    return (
        await session.execute(
            select(func.count())
            .select_from(AgentSendLog)
            .where(AgentSendLog.organization_id == org_id)
        )
    ).scalar_one()


@contextmanager
def _rolled_back_statements(session) -> Iterator[list[list[str]]]:
    """The SQL of each transaction that ended in a rollback while the block
    runs, one list per transaction."""
    engine = session.bind.sync_engine
    open_: dict[int, list[str]] = {}
    rolled_back: list[list[str]] = []

    def on_execute(conn, cursor, statement, parameters, context, executemany):
        open_.setdefault(id(conn), []).append(statement)

    def on_commit(conn):
        open_.pop(id(conn), None)

    def on_rollback(conn):
        rolled_back.append(open_.pop(id(conn), []))

    listeners = [
        ("before_cursor_execute", on_execute),
        ("commit", on_commit),
        ("rollback", on_rollback),
    ]
    for name, fn in listeners:
        event.listen(engine, name, fn)
    try:
        yield rolled_back
    finally:
        for name, fn in listeners:
            event.remove(engine, name, fn)


@pytest.mark.parametrize("trial", ["off", "all_used"])
async def test_refused_trial_claim_keeps_agent_caps(
    trial, client, async_session, org_and_key, sms_mock, monkeypatch
) -> None:
    """The send goes out from the workspace's Canadian number, which passes
    the US gate, so no trial claim runs; with the trial on and used up, the
    sends must still count toward the agent caps."""
    org_id, _, plaintext = org_and_key
    await _agent_org_with_ca_number(async_session, org_id, monkeypatch)
    if trial == "all_used":
        await seed_sms_trial(async_session)
        await verify_trial_phone(async_session, org_id)
        await seed_trial_texts(async_session, org_id, SMS_TRIAL_LIMIT)

    codes = []
    for _ in range(4):
        resp = await client.post("/sms", json=_payload(), headers=_auth(plaintext))
        codes.append(resp.status_code)

    assert codes == [201, 201, 429, 429]
    assert await _agent_send_logs(async_session, org_id) == 2
    assert [c.kwargs["from_e164"] for c in sms_mock.send_sms.call_args_list] == [
        CA_NUMBER,
        CA_NUMBER,
    ]
    assert not await _holds_advisory_lock(async_session)


async def test_refused_trial_claim_rolls_back_only_reads(
    client, async_session, org_and_key, sms_mock, monkeypatch
) -> None:
    """Everything the route ran before it rolls back a refused claim is a
    read, so the rollback drops no row. The own number is blocked, so the
    claim runs, is refused (all texts used) and the gate answers 422 after
    the agent caps."""
    org_id, _, plaintext = org_and_key
    async_session.add(Organization(id=org_id, origin="agent"))
    await async_session.commit()
    await _own_number(async_session, org_id)
    await seed_sms_trial(async_session)
    await verify_trial_phone(async_session, org_id)
    await seed_trial_texts(async_session, org_id, SMS_TRIAL_LIMIT)

    with _rolled_back_statements(async_session) as rolled_back:
        resp = await client.post("/sms", json=_payload(), headers=_auth(plaintext))

    assert resp.status_code == 422, resp.text
    assert _msg(resp) == BLOCK_MESSAGE
    # The claim's lock marks the refused claim's transaction.
    claim_txns = [
        txn for txn in rolled_back if any("pg_advisory_xact_lock" in s for s in txn)
    ]
    assert len(claim_txns) == 1
    statements = claim_txns[0]
    writes = [
        s
        for s in statements
        if s.lstrip().split(None, 1)[0].upper()
        not in {"SELECT", "SAVEPOINT", "RELEASE"}
    ]
    assert writes == []


async def test_trial_send_counts_toward_agent_caps(
    client, async_session, org_and_key, sms_mock, monkeypatch
) -> None:
    """A trial send logs one agent send. Over the cap it is refused: no
    text, no trial text used, and the workspace lock is released."""
    org_id, _, plaintext = org_and_key
    async_session.add(Organization(id=org_id, origin="agent"))
    await async_session.commit()
    monkeypatch.setattr(settings, "agent_sms_per_hour", 1)
    await seed_sms_trial(async_session)
    await verify_trial_phone(async_session, org_id)

    first = await client.post("/sms", json=_payload(), headers=_auth(plaintext))
    assert first.status_code == 201, first.text
    assert first.json()["from_e164"] == TRIAL_E164
    assert await _agent_send_logs(async_session, org_id) == 1

    second = await client.post("/sms", json=_payload(), headers=_auth(plaintext))
    assert second.status_code == 429
    assert second.json()["detail"] == "sms cap reached: 1/hour per workspace"
    assert second.headers["Retry-After"] == "3600"
    assert not await _holds_advisory_lock(async_session)
    assert len(_trial_sends(sms_mock)) == 1
    assert await trial_texts_used(async_session, org_id) == 1
    assert await _sms_count(async_session, org_id) == 1
    assert await _agent_send_logs(async_session, org_id) == 1


async def test_intent_check_never_waits_under_the_claim_locks(
    client, async_session, org_and_key, sms_mock, monkeypatch
) -> None:
    """The trial becomes possible only at the claim: the claim's locks, which
    stop every workspace's trial texts, are let go while the model answers."""
    org_id, _, plaintext = org_and_key
    await seed_sms_trial(async_session)
    await verify_trial_phone(async_session, org_id)

    async def not_yet(*args, **kwargs):
        return False

    held: list[bool] = []

    async def check(db, content, to):
        held.append(await _holds_advisory_lock(async_session))
        return GateResult(allowed=True, checks={})

    monkeypatch.setattr("hailhq.api.routes.sms.trial_send_possible", not_yet)
    monkeypatch.setattr("hailhq.api.routes.sms.check_send_intent_released", check)
    resp = await client.post("/sms", json=_payload(), headers=_auth(plaintext))
    assert resp.status_code == 201, resp.text
    assert held == [False]
    assert await trial_texts_used(async_session, org_id) == 1


async def test_status_names_the_own_sender_that_texts_the_phone(
    client, async_session, org_and_key
) -> None:
    """A US number with no registration still texts many phones abroad, so the
    trial is not needed there. It cannot text a US phone yet."""
    org_id, _, plaintext = org_and_key
    await seed_sms_trial(async_session)

    async def own(phone=None):
        resp = await client.get(
            "/sms/trial",
            params={"phone": phone} if phone else {},
            headers=_auth(plaintext),
        )
        assert resp.status_code == 200, resp.text
        return resp.json()["own_sender"]

    assert await own("+31612345678") is None
    await _own_number(async_session, org_id)
    number = await own("+31612345678")
    assert number is not None and number.startswith("+1")
    assert await own("+12025550142") is None
    # Thailand takes no text from a US number.
    assert await own("+66812345678") is None
    assert await own() is None
    # The trial phone decides once there is one.
    await verify_trial_phone(async_session, org_id)
    assert await own("+31612345678") is None
    bad = await client.get(
        "/sms/trial", params={"phone": "12"}, headers=_auth(plaintext)
    )
    assert bad.status_code == 422


@pytest.mark.parametrize(
    ("error", "used"),
    [(httpx.ReadTimeout("no answer"), 1), (httpx.ConnectError("refused"), 0)],
)
async def test_a_send_with_no_clear_answer_still_counts(
    client, async_session, org_and_key, sms_mock, error, used
) -> None:
    """The carrier may have sent a text it never answered for, so it spends
    from the trial. One that never left does not."""
    org_id, _, plaintext = org_and_key
    await seed_sms_trial(async_session)
    await verify_trial_phone(async_session, org_id)
    sms_mock.send_sms.side_effect = error
    resp = await client.post("/sms", json=_payload(), headers=_auth(plaintext))
    assert resp.status_code == 502, resp.text
    assert await trial_texts_used(async_session, org_id) == used


async def test_a_text_that_never_reached_the_carrier_uses_no_trial(
    client, async_session, org_and_key, sms_mock, monkeypatch
) -> None:
    """The setup before the send fails: nothing went out, so nothing counts."""
    org_id, _, plaintext = org_and_key
    await seed_sms_trial(async_session)
    await verify_trial_phone(async_session, org_id)

    def broken(_provider):
        raise RuntimeError("setup failed")

    monkeypatch.setattr("hailhq.api.routes.sms.sms_route", broken)
    resp = await client.post("/sms", json=_payload(), headers=_auth(plaintext))
    assert resp.status_code == 502, resp.text
    assert await trial_texts_used(async_session, org_id) == 0
    sms_mock.send_sms.assert_not_called()
