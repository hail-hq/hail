"""The free sample of a new user's own setup, before they pay: a ``sample``
run of the welcome call job (POST /internal/welcome-calls with ``sample``,
and the worker in hailhq.api.welcome_calls)."""

from __future__ import annotations

import json
import uuid

import pytest
from hailhq.api.routes.internal import welcome_calls as welcome_route
from hailhq.core.models import Agent, WelcomeCall
from sqlalchemy import select

from .test_welcome_calls import (  # noqa: F401
    PHONE,
    _body,
    _post,
    _prove,
    _signed,
    internal_secret_set,
)


async def _agent(session, org_id: uuid.UUID, **values) -> Agent:
    agent = Agent(
        organization_id=org_id,
        name=values.pop("name", "Northgate front desk"),
        system_prompt=values.pop(
            "system_prompt",
            "You answer calls for Northgate Dental, a family dental clinic. "
            "Book cleanings and check-ups, and answer questions about hours.",
        ),
        first_message=values.pop(
            "first_message", "Thanks for calling Northgate Dental, how can I help?"
        ),
        voice_config=values.pop("voice_config", {"language": "en"}),
        **values,
    )
    session.add(agent)
    await session.commit()
    return agent


def _sample(agent_id=None, **overrides) -> dict:
    return {
        "agent_id": str(agent_id) if agent_id else None,
        "answer": "ai",
        "handover": False,
        "texts": False,
        "email": False,
        **overrides,
    }


async def _get(client, row_id, org_id):
    return await client.get(
        f"/internal/welcome-calls/{row_id}",
        params={"organization_id": str(org_id)},
        headers=_signed(b""),
    )


# --------------------------------------------------------------------------- #
# POST /internal/welcome-calls with ``sample``
# --------------------------------------------------------------------------- #


async def test_sample_request_makes_a_sample_run(client, async_session) -> None:
    body = _body()
    org = uuid.UUID(body["organization_id"])
    agent = await _agent(async_session, org)
    body["sample"] = _sample(agent.id, handover=True, texts=True, email=True)
    resp = await _post(client, body)
    assert resp.status_code == 201, resp.text
    out = resp.json()
    assert out["kind"] == "sample"
    assert out["steps"] == ["agent", "passed"] and out["step"] == 0
    assert out["text_status"] == "scheduled" and out["email_status"] == "scheduled"
    assert out["call_status"] is None and out["restarts"] == 0
    assert out["status"] == "scheduled"
    row = await async_session.get(WelcomeCall, uuid.UUID(out["id"]))
    assert row.agent_id == agent.id and row.kind == "sample"
    # Due within seconds: the person waits on the sample screen.
    delay = (row.due_at - row.created_at).total_seconds()
    assert 0 <= delay <= 10


@pytest.mark.parametrize(
    ("answer", "handover", "steps"),
    [
        ("ai", False, ["agent"]),
        ("ai", True, ["agent", "passed"]),
        ("phone_first", False, ["caller", "agent"]),
        ("phone", False, ["caller"]),
        (None, False, []),
    ],
)
async def test_sample_steps_per_setup(
    client, async_session, answer, handover, steps
) -> None:
    body = _body()
    agent = await _agent(async_session, uuid.UUID(body["organization_id"]))
    body["sample"] = _sample(agent.id, answer=answer, handover=handover, email=True)
    resp = await _post(client, body)
    assert resp.status_code == 201, resp.text
    assert resp.json()["steps"] == steps


async def test_a_number_with_no_ai_needs_no_agent(client) -> None:
    body = _body(sample=_sample(None, answer="phone"))
    resp = await _post(client, body)
    assert resp.status_code == 201, resp.text
    assert resp.json()["steps"] == ["caller"]
    assert resp.json()["text_status"] is None and resp.json()["email_status"] is None


@pytest.mark.parametrize(
    "sample",
    [
        # Their agent answers, but no agent is named.
        {"answer": "ai"},
        {"answer": "phone_first"},
        # The agent writes the text and the email.
        {"answer": None, "texts": True},
        {"answer": None, "email": True},
        # Handover only where the AI answers.
        {"answer": "phone", "handover": True},
        # Nothing to send.
        {"answer": None},
    ],
)
async def test_sample_refuses_a_shape_it_cannot_send(client, sample) -> None:
    resp = await _post(client, _body(sample=_sample(None, **sample)))
    assert resp.status_code == 422, resp.text


async def test_sample_needs_an_agent_of_the_workspace(client, async_session) -> None:
    other = await _agent(async_session, uuid.uuid4())
    resp = await _post(client, _body(sample=_sample(other.id)))
    assert resp.status_code == 422, resp.text
    missing = await _post(client, _body(sample=_sample(uuid.uuid4())))
    assert missing.status_code == 422, missing.text


async def test_one_sample_per_user_phone_and_workspace(client, async_session) -> None:
    body = _body()
    org = uuid.UUID(body["organization_id"])
    agent = await _agent(async_session, org)
    body["sample"] = _sample(agent.id)
    first = await _post(client, body)
    assert first.status_code == 201, first.text
    # The same user again, even with another shape: the first run, unchanged.
    again = await _post(client, {**body, "sample": _sample(agent.id, email=True)})
    assert again.status_code == 200, again.text
    assert again.json()["id"] == first.json()["id"]
    assert again.json()["email_status"] is None
    # Another user, same phone.
    other = _body(sample=_sample(None, answer="phone"))
    assert (await _post(client, other)).status_code == 409
    # Another user of the same workspace, another phone.
    teammate = _body(
        organization_id=str(org),
        phone_e164="+14155550177",
        sample=_sample(agent.id),
    )
    assert (await _post(client, teammate)).status_code == 409
    rows = (await async_session.execute(select(WelcomeCall))).scalars().all()
    assert len(rows) == 1


async def test_a_welcome_call_and_a_sample_share_a_phone(
    client, async_session
) -> None:
    """A person who had today's welcome call still gets their sample."""
    body = _body()
    agent = await _agent(async_session, uuid.UUID(body["organization_id"]))
    welcome = await _post(client, body)
    assert welcome.status_code == 201 and welcome.json()["kind"] == "welcome"
    sample = await _post(client, {**body, "sample": _sample(agent.id)})
    assert sample.status_code == 201, sample.text
    assert sample.json()["id"] != welcome.json()["id"]
    # And the old body still returns the welcome call.
    again = await _post(client, body)
    assert again.status_code == 200 and again.json()["id"] == welcome.json()["id"]


async def test_the_hourly_cap_counts_samples_too(client, monkeypatch) -> None:
    monkeypatch.setattr(welcome_route, "HOURLY_CAP", 1)
    assert (await _post(client, _body())).status_code == 201
    resp = await _post(
        client, _body(phone_e164="+14155550178", sample=_sample(None, answer="phone"))
    )
    assert resp.status_code == 429, resp.text


async def test_get_sample_run(client, async_session) -> None:
    body = _body(sample=_sample(None, answer="phone"))
    created = (await _post(client, body)).json()
    resp = await _get(client, created["id"], body["organization_id"])
    assert resp.status_code == 200, resp.text
    assert resp.json()["id"] == created["id"] and resp.json()["steps"] == ["caller"]
    assert resp.json()["phone_proved"] is False
    await _prove(async_session, uuid.UUID(body["organization_id"]))
    assert (await _get(client, created["id"], body["organization_id"])).json()[
        "phone_proved"
    ] is True
    # Another workspace's id reads as missing.
    assert (await _get(client, created["id"], uuid.uuid4())).status_code == 404
    unsigned = await client.get(
        f"/internal/welcome-calls/{created['id']}",
        params={"organization_id": body["organization_id"]},
    )
    assert unsigned.status_code == 401


async def test_old_body_answer_has_the_new_fields(client) -> None:
    out = (await _post(client, _body())).json()
    assert out["kind"] == "welcome" and out["steps"] == []
    assert out["text_status"] is None and out["email_status"] is None


def test_sample_body_rejects_unknown_fields() -> None:
    raw = json.dumps(_body(sample={**_sample(None, answer="phone"), "x": 1}))
    with pytest.raises(ValueError):
        welcome_route.WelcomeCallIn.model_validate_json(raw)
