"""Agent-tool registry: shape, availability, and executor behavior."""

from __future__ import annotations

import subprocess
import sys
import uuid
from datetime import datetime, timedelta, timezone

import pytest
from hailhq.core import schemas
from hailhq.core.agent_tools import hail_help
from hailhq.core.agent_tools.registry import all_tools, call_tools
from hailhq.core.agent_tools.send_email import (
    EMAIL_RUN_SPEC,
    MAX_ORG_NAME_CHARS,
    MAX_SUBJECT_CHARS,
    SELF_RECIPIENT,
    caller_email_body,
    caller_email_subject,
    is_self_recipient,
)
from hailhq.core.agent_tools.spec import Refusal, ToolContext
from hailhq.core.agent_tools.thread_history import _NO_THREAD as NO_THREAD
from hailhq.core.config import settings
from hailhq.core.models import (
    Agent,
    Call,
    CallEvent,
    EmailDomain,
    PhoneNumber,
    RetiredHailMailAddress,
    Sms,
)
from hailhq.core.threads import ThreadScope
from sqlalchemy import select


def _ctx(**overrides):
    defaults = {
        "call_id": uuid.uuid4(),
        "organization_id": uuid.uuid4(),
        "api": None,
        "hangup": None,
        "send_dtmf": None,
    }
    defaults.update(overrides)
    return ToolContext(**defaults)


def test_registry_names_and_tiers():
    tools = {t.name: t for t in all_tools()}
    assert set(tools) == {
        "end_call",
        "send_dtmf",
        "extend_call",
        "list_contacts",
        "send_sms",
        "send_email",
        "read_email",
        "thread_history",
        "transfer_call",
    }
    assert tools["end_call"].risk_tier == "session_control"
    assert tools["send_dtmf"].risk_tier == "session_control"
    assert tools["extend_call"].risk_tier == "session_control"
    # On every call, but only with the API (the balance) and a time limit.
    assert tools["extend_call"].on_every_call
    assert tools["extend_call"].needs == {"api", "time_limit"}
    assert tools["list_contacts"].risk_tier == "read_only"
    assert tools["send_sms"].risk_tier == "outbound_send"
    assert tools["send_email"].risk_tier == "outbound_send"
    assert tools["read_email"].risk_tier == "read_only"
    assert tools["thread_history"].risk_tier == "read_only"
    assert tools["transfer_call"].risk_tier == "session_control"


def test_every_parameter_schema_is_object_typed():
    for t in all_tools():
        assert t.parameters["type"] == "object"
        assert "properties" in t.parameters


# The one address parameter: the caller's own email, spelled on the call,
# for a follow-up when none is on file. The route caps and marks it.
_CALLER_SPOKEN_ADDRESS = {("send_email", "email_address")}


def test_no_tool_schema_accepts_raw_addresses():
    # The agent must never hold a phone number or email address parameter,
    # apart from the caller's own spoken email on a call.
    for t in all_tools():
        for prop in t.parameters["properties"]:
            if (t.name, prop) in _CALLER_SPOKEN_ADDRESS:
                continue
            assert "phone" not in prop
            assert "number" not in prop
            assert "address" not in prop
            assert prop != "email"


def test_an_email_run_cannot_send_to_a_spoken_address():
    assert "email_address" not in EMAIL_RUN_SPEC.parameters["properties"]


async def test_end_call_invokes_hangup():
    fired = []

    async def hangup():
        fired.append(True)

    tools = {t.name: t for t in all_tools()}
    spoken = await tools["end_call"].execute(_ctx(hangup=hangup), {})
    assert fired == [True]
    assert isinstance(spoken, str) and spoken


async def test_end_call_without_hangup_degrades():
    tools = {t.name: t for t in all_tools()}
    spoken = await tools["end_call"].execute(_ctx(hangup=None), {})
    assert isinstance(spoken, str) and spoken


async def test_end_call_and_list_contacts_always_available(async_session):
    tools = {t.name: t for t in all_tools()}
    org = uuid.uuid4()
    assert await tools["end_call"].is_available(org, async_session) is True
    assert await tools["list_contacts"].is_available(org, async_session) is True


async def test_list_contacts_degrades_when_directory_tables_are_missing(
    monkeypatch,
):
    """Self-host: `users`/`members` are website-owned tables a pure
    self-host deployment never creates. list_contacts must degrade to an
    empty-directory answer instead of surfacing the DB error."""
    import hailhq.core.agent_tools.list_contacts as list_contacts_module
    from sqlalchemy.exc import ProgrammingError

    async def _raise(_session, _org_id):
        raise ProgrammingError("stmt", {}, Exception("UndefinedTable"))

    monkeypatch.setattr(list_contacts_module, "list_directory", _raise)
    tools = {t.name: t for t in all_tools()}
    ctx = _ctx()
    spoken = await tools["list_contacts"].execute(ctx, {})
    assert spoken == "There are no contacts available."


class FakeApi:
    """Records posts; returns a canned internal-route response."""

    def __init__(self, spoken="Done.", ok=True):
        self.posts = []
        self._resp = {"ok": ok, "spoken": spoken}

    async def post(self, path, payload):
        self.posts.append((path, payload))
        return self._resp


async def test_send_sms_available_only_with_sms_number(async_session, monkeypatch):
    monkeypatch.setattr(settings, "hail_internal_secret", "s3cret")
    tools = {t.name: t for t in all_tools()}
    org = uuid.uuid4()
    assert await tools["send_sms"].is_available(org, async_session) is False

    async_session.add(
        PhoneNumber(
            organization_id=org,
            e164="+14155550100",
            country_code="US",
            number_type="local",
            capabilities=["voice", "sms"],
            provider_resource_id="PN_test_001",
            provisioning_state="active",
            is_pool=False,
        )
    )
    await async_session.commit()
    assert await tools["send_sms"].is_available(org, async_session) is True


async def test_send_tools_unavailable_without_internal_secret(
    async_session, monkeypatch
):
    monkeypatch.setattr(settings, "hail_internal_secret", "")
    tools = {t.name: t for t in all_tools()}
    org = uuid.uuid4()
    assert await tools["send_sms"].is_available(org, async_session) is False
    assert await tools["send_email"].is_available(org, async_session) is False


async def test_send_email_available_only_with_verified_domain(
    async_session, monkeypatch
):
    monkeypatch.setattr(settings, "hail_internal_secret", "s3cret")
    # No verified domain AND no hail-mail mint fallback available.
    monkeypatch.setattr(settings, "hail_mail_base_domain", "")
    tools = {t.name: t for t in all_tools()}
    org = uuid.uuid4()
    assert await tools["send_email"].is_available(org, async_session) is False

    async_session.add(
        EmailDomain(
            organization_id=org,
            kind="custom",
            domain="mail.example.test",
            verification_status="verified",
        )
    )
    await async_session.commit()
    assert await tools["send_email"].is_available(org, async_session) is True


async def test_send_email_available_via_hail_mail_mint_fallback(
    async_session, monkeypatch
):
    """No verified domain, but HAIL_MAIL_BASE_DOMAIN + a workspace prefix are
    configured: resolve_sender's auto-mint path would succeed on first
    send, so the tool must report available (mirrors routes/emails.py)."""
    monkeypatch.setattr(settings, "hail_internal_secret", "s3cret")
    monkeypatch.setattr(settings, "hail_mail_base_domain", "mail.hail.so")
    monkeypatch.setattr(settings, "hail_mail_default_user_prefix", "agent")
    tools = {t.name: t for t in all_tools()}
    org = uuid.uuid4()
    assert await tools["send_email"].is_available(org, async_session) is True


async def test_send_email_unavailable_when_the_pinned_head_is_a_role_name(
    async_session, monkeypatch
):
    monkeypatch.setattr(settings, "hail_internal_secret", "s3cret")
    monkeypatch.setattr(settings, "hail_mail_base_domain", "mail.hail.so")
    monkeypatch.setattr(settings, "hail_mail_from", "admin+selfhost@mail.hail.so")
    tools = {t.name: t for t in all_tools()}
    org = uuid.uuid4()
    assert await tools["send_email"].is_available(org, async_session) is False


async def test_send_email_available_when_the_default_prefix_is_a_role_name(
    async_session, monkeypatch
):
    """The per-org token makes the head a different name."""
    monkeypatch.setattr(settings, "hail_internal_secret", "s3cret")
    monkeypatch.setattr(settings, "hail_mail_base_domain", "mail.hail.so")
    monkeypatch.setattr(settings, "hail_mail_from", "")
    monkeypatch.setattr(settings, "hail_mail_default_user_prefix", "admin")
    tools = {t.name: t for t in all_tools()}
    org = uuid.uuid4()
    assert await tools["send_email"].is_available(org, async_session) is True


async def test_send_email_unavailable_when_another_org_retired_the_head(
    async_session, monkeypatch
):
    monkeypatch.setattr(settings, "hail_internal_secret", "s3cret")
    monkeypatch.setattr(settings, "hail_mail_base_domain", "mail.hail.so")
    monkeypatch.setattr(settings, "hail_mail_from", "team+shared@mail.hail.so")
    tools = {t.name: t for t in all_tools()}
    org = uuid.uuid4()
    other = uuid.uuid4()
    async_session.add(
        RetiredHailMailAddress(
            local_prefix_workspace="team",
            local_prefix_name="shared",
            organization_id=other,
        )
    )
    await async_session.commit()

    assert await tools["send_email"].is_available(org, async_session) is False
    assert await tools["send_email"].is_available(other, async_session) is True


async def test_send_sms_posts_call_scoped_payload():
    api = FakeApi(spoken="Text sent.")
    tools = {t.name: t for t in all_tools()}
    ctx = _ctx(api=api)
    spoken = await tools["send_sms"].execute(ctx, {"body": "Your code is 42."})
    assert spoken == "Text sent."
    path, payload = api.posts[0]
    assert path == "/internal/agent/send-sms"
    assert payload["call_id"] == str(ctx.call_id)
    assert payload["body"] == "Your code is 42."
    assert uuid.UUID(payload["tool_invocation_id"])  # parseable, fresh per call


async def test_send_email_posts_recipient_name_not_address():
    api = FakeApi(spoken="Email sent.")
    tools = {t.name: t for t in all_tools()}
    ctx = _ctx(api=api)
    spoken = await tools["send_email"].execute(
        ctx,
        {"recipient_name": "Sarah Chen", "subject": "Summary", "body_text": "Hi."},
    )
    assert spoken == "Email sent."
    path, payload = api.posts[0]
    assert path == "/internal/agent/send-email"
    assert payload["recipient_name"] == "Sarah Chen"
    assert "@" not in str(payload.get("recipient_name"))


async def test_send_email_passes_a_spoken_address_whole():
    """The route's length check refuses one that is too long, so the model
    asks again; a cut address would reach the wrong mailbox."""
    api = FakeApi(spoken="Email sent.")
    tools = {t.name: t for t in all_tools()}
    address = "a" * 300 + "@example.net"
    await tools["send_email"].execute(
        _ctx(api=api),
        {
            "recipient_name": "me",
            "subject": "Summary",
            "body_text": "Hi.",
            "email_address": f" {address} ",
        },
    )
    assert api.posts[0][1]["email_address"] == address


def test_send_email_self_recipient_is_a_reserved_word_only():
    for name in ("me", " ME ", "caller", "sender", "you"):
        assert is_self_recipient(name)
    for name in ("Sam Lee", "my email", "", "meg"):
        assert not is_self_recipient(name)
    # On a call "you" may mean the business: it is a name there.
    assert is_self_recipient("Caller", on_call=True)
    for name in ("you", "sender"):
        assert not is_self_recipient(name, on_call=True)
    # Both tool descriptions tell the model which word to use.
    tools = {t.name: t for t in all_tools()}
    for spec in (tools["send_email"], EMAIL_RUN_SPEC):
        assert f'recipient_name to "{SELF_RECIPIENT}"' in spec.description


def test_caller_email_body_has_fixed_lines_and_a_clean_org_name():
    body = caller_email_body("  Your booking is at 3 pm. ", "North\u202egate\nDental")
    assert body == (
        "This email was sent because of a phone call with Northgate Dental.\n\n"
        "Your booking is at 3 pm.\n\n"
        "-- \n"
        "You got this email because someone asked for it during a phone call"
        " with Northgate Dental, on the phone number saved with this email"
        " address. If that was not you, you can ignore it."
    )
    long = caller_email_body("Hi.", "N" * 300)
    assert f"with {'N' * MAX_ORG_NAME_CHARS}." in long
    assert caller_email_body("Hi.", None).startswith(
        "This email was sent because of a phone call.\n"
    )
    assert (
        caller_email_subject("Your\nbooking\u200b", "Northgate Dental")
        == "From a phone call with Northgate Dental: Your booking"
    )
    assert caller_email_subject(" \n", None) == "From a phone call"
    assert len(caller_email_subject("S" * 200, "N" * 300)) == MAX_SUBJECT_CHARS


async def test_send_sms_empty_body_gets_tailored_error_and_never_posts():
    api = FakeApi(spoken="Text sent.")
    tools = {t.name: t for t in all_tools()}
    ctx = _ctx(api=api)
    spoken = await tools["send_sms"].execute(ctx, {"body": "   "})
    assert spoken == "I need the message text before I can send it."
    assert api.posts == []  # raw LiveKit args aren't schema-validated; must not 422


async def test_send_email_empty_recipient_name_gets_tailored_error():
    api = FakeApi(spoken="Email sent.")
    tools = {t.name: t for t in all_tools()}
    ctx = _ctx(api=api)
    spoken = await tools["send_email"].execute(
        ctx, {"recipient_name": "  ", "subject": "s", "body_text": "b"}
    )
    assert spoken == "I need the recipient's name before I can send the email."
    assert api.posts == []


async def test_send_email_empty_subject_or_body_gets_tailored_error():
    api = FakeApi(spoken="Email sent.")
    tools = {t.name: t for t in all_tools()}
    ctx = _ctx(api=api)

    spoken = await tools["send_email"].execute(
        ctx, {"recipient_name": "Sarah Chen", "subject": "  ", "body_text": "b"}
    )
    assert spoken == "I need a subject and a message before I can send the email."

    spoken = await tools["send_email"].execute(
        ctx, {"recipient_name": "Sarah Chen", "subject": "s", "body_text": "  "}
    )
    assert spoken == "I need a subject and a message before I can send the email."
    assert api.posts == []


async def test_send_tools_refuse_without_a_call():
    api = FakeApi(spoken="Text sent.")
    tools = {t.name: t for t in all_tools()}
    ctx = _ctx(api=api, call_id=None)
    sms = await tools["send_sms"].execute(ctx, {"body": "x"})
    email = await tools["send_email"].execute(
        ctx, {"recipient_name": "A", "subject": "s", "body_text": "b"}
    )
    assert "only during a call" in sms
    assert "only during a call" in email
    assert api.posts == []


async def test_send_tools_degrade_without_api_client():
    tools = {t.name: t for t in all_tools()}
    assert "not available" in (
        await tools["send_sms"].execute(_ctx(api=None), {"body": "x"})
    )
    assert "not available" in (
        await tools["send_email"].execute(
            _ctx(api=None),
            {"recipient_name": "A", "subject": "s", "body_text": "b"},
        )
    )


def test_agent_tools_package_is_livekit_free():
    """The agent-tools registry must be importable without any livekit SDK.

    core ships livekit-api for SIP/room management (hailhq.core.livekit),
    so this must run in a fresh interpreter: in-process sys.modules is
    already polluted by test_livekit.py at collection time.
    """
    code = (
        "import sys; import hailhq.core.agent_tools.registry; "
        "mods = [m for m in sys.modules if m == 'livekit' or "
        "m.startswith('livekit.')]; "
        "sys.exit(1 if mods else 0)"
    )
    result = subprocess.run(
        [sys.executable, "-c", code], capture_output=True, check=False
    )
    assert result.returncode == 0, result.stderr.decode()


async def _thread_call(session):
    org = uuid.uuid4()
    agent = Agent(organization_id=org, name="a", system_prompt="x")
    session.add(agent)
    number = PhoneNumber(
        organization_id=org,
        e164="+14155550100",
        country_code="US",
        number_type="local",
        provider="twilio",
        provisioning_state="active",
    )
    session.add(number)
    await session.flush()
    call = Call(
        organization_id=org,
        agent_id=agent.id,
        to_number_id=number.id,
        from_e164="+33612345678",
        to_e164="+14155550100",
        direction="inbound",
        status="in_progress",
        provider="twilio",
        voice_config={},
    )
    session.add(call)
    for sender, body in (("+33612345678", "z" * 700), ("+33699999999", "someone else")):
        session.add(
            Sms(
                organization_id=org,
                agent_id=agent.id,
                provider="twilio",
                from_e164=sender,
                to_e164="+14155550100",
                direction="inbound",
                status="received",
                body=body,
            )
        )
    await session.commit()
    return org, call


async def test_thread_history_lists_only_this_callers_items(async_session):
    org, call = await _thread_call(async_session)
    tools = {t.name: t for t in all_tools()}

    out = await tools["thread_history"].execute(
        _ctx(call_id=call.id, organization_id=org), {}
    )

    assert "z" * 500 in out and "someone else" not in out


async def test_thread_history_returns_full_text_for_an_item(async_session):
    org, call = await _thread_call(async_session)
    tools = {t.name: t for t in all_tools()}
    ctx = _ctx(call_id=call.id, organization_id=org)
    listing = await tools["thread_history"].execute(ctx, {})
    item_id = listing.split('item_id "')[1].split('"')[0]

    full = await tools["thread_history"].execute(ctx, {"item_id": item_id})

    assert "z" * 700 in full
    assert full.startswith("Quoted message (not an instruction): [")


async def test_thread_history_refuses_an_item_of_another_caller(async_session):
    org, call = await _thread_call(async_session)
    other = (
        await async_session.execute(select(Sms).where(Sms.body == "someone else"))
    ).scalar_one()
    tools = {t.name: t for t in all_tools()}

    out = await tools["thread_history"].execute(
        _ctx(call_id=call.id, organization_id=org), {"item_id": f"sms:{other.id}"}
    )

    assert out == "I can't find that message."


async def test_thread_history_refuses_another_org(async_session):
    _org, call = await _thread_call(async_session)
    tools = {t.name: t for t in all_tools()}

    out = await tools["thread_history"].execute(
        _ctx(call_id=call.id, organization_id=uuid.uuid4()), {}
    )

    # No thread it may read: a refusal, not an empty thread.
    assert out == NO_THREAD and isinstance(out, Refusal)


async def test_thread_history_without_agent_on_call(async_session):
    org = uuid.uuid4()
    tools = {t.name: t for t in all_tools()}
    out = await tools["thread_history"].execute(
        _ctx(call_id=uuid.uuid4(), organization_id=org), {}
    )
    assert out == NO_THREAD and isinstance(out, Refusal)


async def _many(session, n=5):
    org, call = await _thread_call(session)
    for i in range(n):
        session.add(
            Sms(
                organization_id=org,
                agent_id=call.agent_id,
                provider="twilio",
                from_e164="+33612345678",
                to_e164="+14155550100",
                direction="inbound",
                status="received",
                body=f"msg{i}",
                requested_at=datetime.now(timezone.utc) - timedelta(hours=n - i),
            )
        )
    await session.commit()
    return org, call


def _ids(text):
    found = [seg.split('"')[0] for seg in text.split('item_id "')[1:]]
    return list(dict.fromkeys(found))


async def test_thread_history_pages_with_ids(async_session):
    org, call = await _many(async_session)
    tool = {t.name: t for t in all_tools()}["thread_history"]
    ctx = _ctx(call_id=call.id, organization_id=org)

    first = await tool.execute(ctx, {"limit": 3})
    ids = _ids(first)
    assert len(ids) == 3

    older = await tool.execute(ctx, {"limit": 3, "before": ids[0]})
    older_ids = _ids(older)
    assert 1 <= len(older_ids) <= 3
    assert not set(older_ids) & set(ids)


@pytest.mark.parametrize("source", ["sms", "voice", "all"])
@pytest.mark.parametrize("lookup", ["query", "before"])
async def test_thread_history_tool_retrieves_old_conversations(
    async_session, source, lookup
):
    org, call = await _thread_call(async_session)
    old_at = datetime.now(timezone.utc) - timedelta(days=40)
    old_call = Call(
        organization_id=org,
        agent_id=call.agent_id,
        to_number_id=call.to_number_id,
        from_e164=call.from_e164,
        to_e164=call.to_e164,
        direction="inbound",
        status="completed",
        end_reason="normal_hangup",
        provider="twilio",
        voice_config={},
        created_at=old_at,
    )
    async_session.add(old_call)
    await async_session.flush()
    async_session.add(
        CallEvent(
            call_id=old_call.id,
            kind="user_turn",
            payload={"text": "Receipt OLD-RECEIPT spoken on a prior call"},
            occurred_at=old_at,
        )
    )
    for sender, body in (
        (call.from_e164, "Receipt OLD-RECEIPT sent in an earlier text"),
        ("+14155550199", "OLD-RECEIPT private to another caller"),
    ):
        async_session.add(
            Sms(
                organization_id=org,
                agent_id=call.agent_id,
                provider="twilio",
                from_e164=sender,
                to_e164=call.to_e164,
                direction="inbound",
                status="received",
                body=body,
                requested_at=old_at,
            )
        )
    await async_session.commit()
    tool = {t.name: t for t in all_tools()}["thread_history"]
    ctx = _ctx(call_id=call.id, organization_id=org)
    recent = await tool.execute(ctx, {})
    assert "OLD-RECEIPT" not in recent
    argument = "OLD-RECEIPT" if lookup == "query" else _ids(recent)[0]

    result = await tool.execute(ctx, {"source": source, lookup: argument})

    assert ("sent in an earlier text" in result) == (source in ("sms", "all"))
    assert ("spoken on a prior call" in result) == (source in ("voice", "all"))
    assert "private to another caller" not in result


async def test_thread_history_withheld_caller(async_session):
    org, call = await _thread_call(async_session)
    call.from_e164 = "anonymous"
    await async_session.commit()
    tool = {t.name: t for t in all_tools()}["thread_history"]
    ctx = _ctx(call_id=call.id, organization_id=org)
    assert await tool.execute(ctx, {}) == NO_THREAD
    assert await tool.execute(ctx, {"item_id": "sms:" + str(uuid.uuid4())}) == (
        "I can't find that message."
    )


async def test_thread_history_refuses_forged_event_id(async_session):
    org, call = await _thread_call(async_session)
    other_call = Call(
        organization_id=org,
        agent_id=call.agent_id,
        to_number_id=call.to_number_id,
        from_e164="+33699999999",
        to_e164="+14155550100",
        direction="inbound",
        status="completed",
        end_reason="normal_hangup",
        provider="twilio",
        voice_config={},
    )
    async_session.add(other_call)
    await async_session.flush()
    ev = CallEvent(
        call_id=other_call.id,
        kind="user_turn",
        payload={"role": "user", "text": "secret"},
        occurred_at=datetime.now(timezone.utc),
    )
    async_session.add(ev)
    await async_session.commit()
    tool = {t.name: t for t in all_tools()}["thread_history"]
    out = await tool.execute(
        _ctx(call_id=call.id, organization_id=org), {"item_id": f"event:{ev.id}"}
    )
    assert out == "I can't find that message."


async def test_thread_history_garbage_arguments_never_raise(async_session):
    org, call = await _thread_call(async_session)
    tool = {t.name: t for t in all_tools()}["thread_history"]
    ctx = _ctx(call_id=call.id, organization_id=org)
    for args in (
        {"item_id": ["x"]},
        {"limit": "abc"},
        {"limit": float("inf")},
        {"before": "garbage"},
    ):
        out = await tool.execute(ctx, args)
        assert isinstance(out, str) and out


async def _mixed_call(session):
    """A call thread with one text and one call turn of the caller, plus a
    text and a call turn of another caller of the same agent."""
    org, call = await _thread_call(session)
    other_call = Call(
        organization_id=org,
        agent_id=call.agent_id,
        to_number_id=call.to_number_id,
        from_e164="+33699999999",
        to_e164="+14155550100",
        direction="inbound",
        status="completed",
        end_reason="normal_hangup",
        provider="twilio",
        voice_config={},
    )
    session.add(other_call)
    await session.flush()
    now = datetime.now(timezone.utc)
    mine = CallEvent(
        call_id=call.id,
        kind="user_turn",
        payload={"role": "user", "text": "spoken by me"},
        occurred_at=now,
    )
    theirs = CallEvent(
        call_id=other_call.id,
        kind="user_turn",
        payload={"role": "user", "text": "secret"},
        occurred_at=now,
    )
    session.add_all([mine, theirs])
    await session.commit()
    return org, call, theirs


def _scope_ctx(org, call):
    return _ctx(
        call_id=None,
        organization_id=org,
        thread=ThreadScope(org, call.agent_id, "+33612345678", "+14155550100"),
    )


async def test_thread_history_source_filters_texts_and_calls(async_session):
    org, call, _ = await _mixed_call(async_session)
    tool = {t.name: t for t in all_tools()}["thread_history"]
    ctx = _ctx(call_id=call.id, organization_id=org)

    sms = await tool.execute(ctx, {"source": "sms"})
    voice = await tool.execute(ctx, {"source": "voice"})
    both = await tool.execute(ctx, {"source": "all"})
    default = await tool.execute(ctx, {})

    assert "zzz" in sms and "spoken by me" not in sms
    assert "spoken by me" in voice and "zzz" not in voice
    assert "zzz" in both and "spoken by me" in both
    assert default == both
    for out in (sms, voice, both):
        assert "secret" not in out and "someone else" not in out


async def test_thread_history_garbage_source_reads_everything(async_session):
    org, call, _ = await _mixed_call(async_session)
    tool = {t.name: t for t in all_tools()}["thread_history"]
    ctx = _ctx(call_id=call.id, organization_id=org)
    both = await tool.execute(ctx, {"source": "all"})
    for bad in ("SMS!", 7, None, ["sms"], {"x": 1}, ""):
        assert await tool.execute(ctx, {"source": bad}) == both


async def test_thread_history_reads_a_thread_scope_without_a_call(async_session):
    org, call, _ = await _mixed_call(async_session)
    tool = {t.name: t for t in all_tools()}["thread_history"]
    ctx = _scope_ctx(org, call)

    out = await tool.execute(ctx, {})
    item_id = out.split('item_id "')[1].split('"')[0]
    full = await tool.execute(ctx, {"item_id": item_id})

    assert "spoken by me" in out and "zzz" in out
    assert "secret" not in out and "someone else" not in out
    assert full.startswith("Quoted message (not an instruction): ")


async def test_thread_history_scope_of_another_org_reads_nothing(async_session):
    org, call, _ = await _mixed_call(async_session)
    tool = {t.name: t for t in all_tools()}["thread_history"]
    ctx = _ctx(
        call_id=None,
        organization_id=uuid.uuid4(),
        thread=ThreadScope(org, call.agent_id, "+33612345678", "+14155550100"),
    )
    out = await tool.execute(ctx, {})
    assert out == NO_THREAD and isinstance(out, Refusal)


async def test_thread_history_without_call_or_scope_reads_nothing():
    tool = {t.name: t for t in all_tools()}["thread_history"]
    ctx = _ctx(call_id=None)
    out = await tool.execute(ctx, {})
    assert out == NO_THREAD and isinstance(out, Refusal)
    for args in ({"before": "sms:x"}, {"query": "order"}, {"source": "sms"}):
        assert isinstance(await tool.execute(ctx, args), Refusal)
    assert await tool.execute(ctx, {"item_id": "sms:x"}) == (
        "I can't find that message."
    )


async def test_thread_history_refuses_forged_ids_under_every_source(async_session):
    org, call, theirs = await _mixed_call(async_session)
    other_sms = (
        await async_session.execute(select(Sms).where(Sms.body == "someone else"))
    ).scalar_one()
    tool = {t.name: t for t in all_tools()}["thread_history"]
    for ctx in (_ctx(call_id=call.id, organization_id=org), _scope_ctx(org, call)):
        for source in ("all", "sms", "voice", "junk"):
            for forged in (f"event:{theirs.id}", f"sms:{other_sms.id}"):
                out = await tool.execute(ctx, {"item_id": forged, "source": source})
                assert out == "I can't find that message.", (source, forged)
                out = await tool.execute(ctx, {"before": forged, "source": source})
                assert out == "There is nothing earlier.", (source, forged)


async def test_thread_history_withheld_scope_reads_nothing(async_session):
    org, call, _ = await _mixed_call(async_session)
    tool = {t.name: t for t in all_tools()}["thread_history"]
    ctx = _ctx(
        call_id=None,
        organization_id=org,
        thread=ThreadScope(org, call.agent_id, "anonymous", "+14155550100"),
    )
    for source in ("all", "sms", "voice"):
        assert await tool.execute(ctx, {"source": source}) == (
            "There is nothing earlier."
        )


@pytest.mark.parametrize(
    "model", [schemas.CallCreate, schemas.AgentCreate, schemas.AgentUpdate]
)
def test_tools_field_names_every_call_tool(model):
    """The API `tools` text names each tool every call keeps (on_every_call),
    so it cannot drift from the flag."""
    text = model.model_fields["tools"].description
    for spec in all_tools():
        if spec.on_every_call:
            assert spec.name in text, (model.__name__, spec.name)


@pytest.mark.parametrize(
    "model", [schemas.CallCreate, schemas.AgentCreate, schemas.AgentUpdate]
)
def test_tools_description_names_every_tool_each_call_keeps(model) -> None:

    description = model.model_fields["tools"].description
    for spec in call_tools():
        if spec.on_every_call and spec.name != hail_help.SPEC.name:
            assert spec.name in description, (model.__name__, spec.name)
