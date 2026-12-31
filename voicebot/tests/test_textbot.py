"""Text worker: builds the chat from the thread, posts the reply, records the state."""

from __future__ import annotations

import asyncio
import logging
import threading
import uuid
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from hailhq.core import db as core_db
from hailhq.core import text_agent
from hailhq.core.agent_tools import calendar as cal_tools
from hailhq.core.agent_tools import http_tool
from hailhq.core.config import settings
from hailhq.core.integrations import nango
from hailhq.core.integrations.store import Where, note_booking
from hailhq.core.models import (
    AccountCredit,
    Agent,
    AgentHttpTool,
    IntegrationConnection,
    PhoneNumber,
    Sms,
)
from hailhq.core.secret_cipher import SecretCipher, generate_key
from hailhq.core.sms_ingest import ingest_inbound_sms
from hailhq.voicebot import textbot
from hailhq.voicebot.pipeline import ProviderKeyError
from sqlalchemy import select

from ._fakes import FakeLLM, ScriptedLLM

ORG_NUMBER = "+14155550100"
PERSON = "+33612345678"


async def _seed(session, *, credits=10_000):
    org = uuid.uuid4()
    if credits:
        session.add(
            AccountCredit(
                organization_id=org,
                kind="credit",
                channel="credit",
                amount_cents=credits,
                source="test",
                ref="test",
            )
        )
    agent = Agent(
        organization_id=org, name="Front desk", system_prompt="Book appointments."
    )
    session.add(agent)
    await session.flush()
    session.add(
        PhoneNumber(
            organization_id=org,
            e164=ORG_NUMBER,
            country_code="US",
            number_type="local",
            provisioning_state="active",
            provider_resource_id="PN",
            sms_agent_id=agent.id,
        )
    )
    await session.commit()
    result = await ingest_inbound_sms(
        session,
        from_e164=PERSON,
        to_e164=ORG_NUMBER,
        body="Can I book for Tuesday?",
        provider_message_sid="SM1",
        opt_out_type=None,
        carrier="twilio",
    )
    await session.commit()
    return result.sms_id


@pytest.fixture()
def fake_llm(monkeypatch: pytest.MonkeyPatch) -> dict:
    seen: dict = {}

    async def fake_resolve(_org, *, skip_llm=False):
        return {}

    def fake_build(llm_cfg, org=None):
        return FakeLLM(reply="Yes, Tuesday at 10:00 works. Shall I book it?")

    monkeypatch.setattr(textbot, "resolve_org_configs", fake_resolve)
    monkeypatch.setattr(textbot, "build_llm", fake_build)
    return seen


async def test_reply_once_posts_the_model_text(async_session, fake_llm) -> None:
    sms_id = await _seed(async_session)
    api = SimpleNamespace(post=AsyncMock(return_value={"ok": True, "state": "done"}))

    assert await textbot.reply_once(api) is True

    api.post.assert_awaited_once_with(
        "/internal/agent/reply-sms",
        {
            "sms_id": str(sms_id),
            "body": "Yes, Tuesday at 10:00 works. Shall I book it?",
        },
    )
    async_session.expire_all()
    row = await async_session.get(Sms, sms_id)
    assert row.agent_reply_state == "done"
    # Nothing left to do.
    assert await textbot.reply_once(api) is False


async def test_skipped_and_failed_states_are_recorded(async_session, fake_llm) -> None:
    sms_id = await _seed(async_session)
    api = SimpleNamespace(
        post=AsyncMock(
            return_value={"ok": False, "state": "skipped", "reason": "thread_cap"}
        )
    )
    await textbot.reply_once(api)
    async_session.expire_all()
    row = await async_session.get(Sms, sms_id)
    assert row.agent_reply_state == "skipped"
    # The reason is saved for the console.
    assert row.metadata_["skipped_reason"] == "thread_cap"


async def test_unfunded_org_reply_skipped_before_llm(
    async_session, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A $0 org's text is skipped before the model runs: no LLM spend for a
    reply that POST /internal/agent/reply-sms would refuse anyway."""
    sms_id = await _seed(async_session, credits=0)

    def no_llm(*_a, **_kw):
        raise AssertionError("the LLM must not be built for an unfunded org")

    monkeypatch.setattr(textbot, "build_llm", no_llm)
    api = SimpleNamespace(post=AsyncMock())

    assert await textbot.reply_once(api) is False  # nothing left to answer

    api.post.assert_not_awaited()
    async_session.expire_all()
    row = await async_session.get(Sms, sms_id)
    assert row.agent_reply_state == "skipped"
    assert row.agent_reply_attempts == 0
    assert row.metadata_["skipped_reason"] == "insufficient_funds"


async def test_provider_error_marks_failed_without_posting(
    async_session, monkeypatch: pytest.MonkeyPatch
) -> None:
    sms_id = await _seed(async_session)

    async def boom(_org, *, skip_llm=False):
        raise ProviderKeyError("no key")

    monkeypatch.setattr(textbot, "resolve_org_configs", boom)
    api = SimpleNamespace(post=AsyncMock())
    await textbot.reply_once(api)
    api.post.assert_not_awaited()
    async_session.expire_all()
    row = await async_session.get(Sms, sms_id)
    assert row.agent_reply_state == "failed"
    assert row.metadata_["skipped_reason"] == text_agent.REPLY_FAILED_SKIP


async def test_generate_reply_builds_chat_from_thread(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    captured: dict = {}

    class _RecordingLLM(FakeLLM):
        def chat(self, *, chat_ctx, **kwargs):
            captured["roles"] = [m.role for m in chat_ctx.items]
            return super().chat(chat_ctx=chat_ctx, **kwargs)

    async def fake_resolve(_org, *, skip_llm=False):
        return {}

    monkeypatch.setattr(textbot, "resolve_org_configs", fake_resolve)
    monkeypatch.setattr(
        textbot, "build_llm", lambda cfg, org=None: _RecordingLLM(reply="ok " * 400)
    )
    text = await textbot.generate_reply(
        _claimed(),  # type: ignore[arg-type]
        [
            {"role": "system", "content": "sys"},
            {"role": "assistant", "content": "earlier"},
            {"role": "user", "content": "hi"},
        ],
    )
    assert captured["roles"] == ["system", "assistant", "user"]
    assert len(text) <= textbot.MAX_REPLY_CHARS


def _claimed(org=None, agent_id=None):
    return SimpleNamespace(
        agent=SimpleNamespace(
            organization_id=org or uuid.uuid4(),
            id=agent_id,
            tools=None,
            integration_tools=[],
        ),
        sms=SimpleNamespace(id=uuid.uuid4(), from_e164=PERSON, to_e164=ORG_NUMBER),
    )


_MESSAGES = [
    {"role": "system", "content": "sys"},
    {"role": "user", "content": "what was my order number?"},
]


def _use(monkeypatch, llm) -> None:
    async def fake_resolve(_org, *, skip_llm=False):
        return {}

    monkeypatch.setattr(textbot, "resolve_org_configs", fake_resolve)
    monkeypatch.setattr(textbot, "build_llm", lambda cfg, org=None: llm)


async def test_chat_from_the_db_has_only_texts_and_the_current_text_last(
    async_session,
) -> None:
    from hailhq.core.models import Call, CallEvent

    sms_id = await _seed(async_session)
    sms = await async_session.get(Sms, sms_id)
    call = Call(
        organization_id=sms.organization_id,
        agent_id=sms.agent_id,
        to_number_id=sms.to_number_id,
        from_e164=PERSON,
        to_e164=ORG_NUMBER,
        direction="inbound",
        status="completed",
        end_reason="normal_hangup",
        provider="twilio",
        voice_config={},
    )
    async_session.add(call)
    await async_session.flush()
    async_session.add(
        CallEvent(
            call_id=call.id,
            kind="agent_turn",
            payload={"role": "assistant", "text": "I don't have that number."},
            occurred_at=datetime.now(timezone.utc),
        )
    )
    await async_session.commit()
    claimed = await text_agent.claim_pending_reply(async_session)

    messages, search = await textbot._prepare(claimed)

    assert search is None  # the agent does not use the knowledge base
    assert [m["role"] for m in messages] == ["system", "user"]
    assert messages[-1]["content"] == "Can I book for Tuesday?"
    assert "I don't have that number." not in str(messages)


async def test_prepare_gives_no_search_tool_to_a_filler_text(
    async_session, monkeypatch
) -> None:
    """A filler text ("thanks") gets the rules but no search tool: a search
    would only add a model round."""
    await _seed(async_session)
    claimed = await text_agent.claim_pending_reply(async_session)

    async def section(*_args, **_kwargs):
        return "# Business documents"

    monkeypatch.setattr(textbot, "reply_knowledge", section)

    _, search = await textbot._prepare(claimed)
    assert search is not None  # "Can I book for Tuesday?"

    claimed.sms.body = "thanks"
    _, search = await textbot._prepare(claimed)
    assert search is None


async def test_prepare_adds_the_default_steps_of_the_connected_tools(
    async_session,
) -> None:
    from hailhq.core.agent_tools import zendesk
    from hailhq.core.prompts import TOOL_GUIDES_HEADING

    await _seed(async_session)
    claimed = await text_agent.claim_pending_reply(async_session)

    with_tools, _ = await textbot._prepare(claimed, list(zendesk.SPECS))
    without, _ = await textbot._prepare(claimed)

    assert TOOL_GUIDES_HEADING in with_tools[0]["content"]
    assert "zendesk_create_ticket" in with_tools[0]["content"]
    assert TOOL_GUIDES_HEADING not in without[0]["content"]


async def test_tool_loop_reads_the_thread_then_answers(
    async_session, monkeypatch: pytest.MonkeyPatch
) -> None:
    sms_id = await _seed(async_session)
    sms = await async_session.get(Sms, sms_id)
    async_session.add(
        Sms(
            organization_id=sms.organization_id,
            agent_id=sms.agent_id,
            provider="twilio",
            from_e164=PERSON,
            to_e164=ORG_NUMBER,
            direction="inbound",
            status="received",
            body="order 4411",
            requested_at=datetime.now(timezone.utc) - timedelta(days=3),
        )
    )
    await async_session.commit()
    llm = ScriptedLLM(
        [
            ("tool", "thread_history", '{"source": "sms"}'),
            ("text", "Your order is 4411."),
        ]
    )
    _use(monkeypatch, llm)

    text = await textbot.generate_reply(
        _claimed(sms.organization_id, sms.agent_id),
        _MESSAGES,  # type: ignore[arg-type]
    )

    assert text == "Your order is 4411."
    assert len(llm.calls) == 2
    assert [t.info.name for t in llm.calls[0]["tools"]] == ["thread_history"]
    second = llm.calls[1]["items"]
    assert [i.type for i in second[-2:]] == ["function_call", "function_call_output"]
    assert "order 4411" in second[-1].output
    assert second[-1].call_id == second[-2].call_id
    assert llm.aclosed


async def test_text_agent_calls_an_http_tool(
    async_session, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The agent's HTTP tools reach the text model, bound to this text."""
    key = generate_key()
    monkeypatch.setattr(settings, "hail_provider_secret_key", key)
    sms_id = await _seed(async_session)
    sms = await async_session.get(Sms, sms_id)
    agent = await async_session.get(Agent, sms.agent_id)
    agent.http_tool_secret_encrypted = SecretCipher(key).encrypt("hts_x")
    async_session.add(
        AgentHttpTool(
            agent_id=agent.id,
            position=0,
            name="lookup_order",
            description="Find an order.",
            url="https://api.example.com/orders",
            parameters={"type": "object", "properties": {}},
            timeout_seconds=5,
        )
    )
    await async_session.commit()
    seen: dict = {}

    async def fake_call(tool, conv, args):
        seen.update(tool=tool.name, conv=conv, args=args)
        return '{"status":"shipped"}'

    monkeypatch.setattr(http_tool, "call_http_tool", fake_call)
    llm = ScriptedLLM(
        [
            ("tool", "lookup_order", '{"order_number": "4411"}'),
            ("text", "It has shipped."),
        ]
    )
    _use(monkeypatch, llm)

    text = await textbot.generate_reply(
        _claimed(sms.organization_id, sms.agent_id),
        _MESSAGES,  # type: ignore[arg-type]
    )

    assert text == "It has shipped."
    assert [t.info.name for t in llm.calls[0]["tools"]] == [
        "thread_history",
        "lookup_order",
    ]
    assert seen["args"] == {"order_number": "4411"}
    assert seen["conv"].channel == "sms"
    assert seen["conv"].agent_id == sms.agent_id
    assert '"shipped"' in llm.calls[1]["items"][-1].output


async def test_tool_scope_comes_from_the_text_not_the_model(
    async_session, monkeypatch: pytest.MonkeyPatch
) -> None:
    sms_id = await _seed(async_session)
    sms = await async_session.get(Sms, sms_id)
    async_session.add(
        Sms(
            organization_id=sms.organization_id,
            agent_id=sms.agent_id,
            provider="twilio",
            from_e164="+33699999999",
            to_e164=ORG_NUMBER,
            direction="inbound",
            status="received",
            body="someone else's secret",
        )
    )
    await async_session.commit()
    llm = ScriptedLLM(
        [
            ("tool", "thread_history", '{"caller": "+33699999999"}'),
            ("text", "ok"),
        ]
    )
    _use(monkeypatch, llm)

    await textbot.generate_reply(
        _claimed(sms.organization_id, sms.agent_id),
        _MESSAGES,  # type: ignore[arg-type]
    )

    output = llm.calls[1]["items"][-1].output
    assert "Can I book for Tuesday?" in output
    assert "secret" not in output


async def test_tool_loop_stops_after_three_rounds(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def fake_execute(ctx, args):
        return "nothing"

    monkeypatch.setattr(textbot, "THREAD_HISTORY", _spec_with(fake_execute))
    llm = ScriptedLLM(
        [
            ("tool", "thread_history", "{}"),
            ("tool", "thread_history", "{}"),
            ("tool", "thread_history", "{}"),
            ("text", "never asked"),
        ],
        text_with_tool="Let me check.",
    )
    _use(monkeypatch, llm)

    text = await textbot.generate_reply(_claimed(), _MESSAGES)  # type: ignore[arg-type]

    assert len(llm.calls) == textbot.MAX_TOOL_ROUNDS == 3
    assert llm.calls[-1]["tool_choice"] == "none"
    assert text == "Let me check."


async def test_tool_call_without_text_on_the_last_round_raises(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def fake_execute(ctx, args):
        return "nothing"

    monkeypatch.setattr(textbot, "THREAD_HISTORY", _spec_with(fake_execute))
    llm = ScriptedLLM([("tool", "thread_history", "{}")] * 3)
    _use(monkeypatch, llm)

    with pytest.raises(RuntimeError):
        await textbot.generate_reply(_claimed(), _MESSAGES)  # type: ignore[arg-type]


async def test_tool_error_becomes_an_apology_not_an_exception(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def boom(ctx, args):
        raise RuntimeError("db down")

    monkeypatch.setattr(textbot, "THREAD_HISTORY", _spec_with(boom))
    llm = ScriptedLLM(
        [("tool", "thread_history", "not json"), ("text", "Sorry, try again later.")]
    )
    _use(monkeypatch, llm)

    text = await textbot.generate_reply(_claimed(), _MESSAGES)  # type: ignore[arg-type]

    assert text == "Sorry, try again later."
    out = llm.calls[1]["items"][-1]
    assert out.output == textbot.TOOL_APOLOGY
    assert out.is_error is True


async def test_unknown_tool_gets_a_plain_refusal(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    llm = ScriptedLLM([("tool", "send_sms", "{}"), ("text", "ok")])
    _use(monkeypatch, llm)

    await textbot.generate_reply(_claimed(), _MESSAGES)  # type: ignore[arg-type]

    assert llm.calls[1]["items"][-1].output == textbot.TOOL_APOLOGY


async def test_reply_after_a_tool_is_trimmed(monkeypatch: pytest.MonkeyPatch) -> None:
    async def fake_execute(ctx, args):
        return "nothing"

    monkeypatch.setattr(textbot, "THREAD_HISTORY", _spec_with(fake_execute))
    llm = ScriptedLLM([("tool", "thread_history", "{}"), ("text", "x" * 2000)])
    _use(monkeypatch, llm)

    text = await textbot.generate_reply(_claimed(), _MESSAGES)  # type: ignore[arg-type]

    assert text == "x" * textbot.MAX_REPLY_CHARS


def _spec_with(execute):
    import dataclasses

    return dataclasses.replace(textbot.THREAD_HISTORY, execute=execute)


async def test_transient_post_error_leaves_the_text_retryable(
    async_session, fake_llm
) -> None:
    sms_id = await _seed(async_session)
    api = SimpleNamespace(post=AsyncMock(side_effect=RuntimeError("api down")))
    assert await textbot.reply_once(api) is True
    async_session.expire_all()
    row = await async_session.get(Sms, sms_id)
    assert row.agent_reply_state == "pending"
    assert row.agent_reply_attempts == 1
    assert row.agent_reply_available_at > datetime.now(timezone.utc)
    # Backoff: not claimed again yet.
    assert await textbot.reply_once(api) is False

    # Backoff over: the retry succeeds.
    row.agent_reply_available_at = datetime.now(timezone.utc) - timedelta(seconds=1)
    await async_session.commit()
    api.post = AsyncMock(return_value={"ok": True, "state": "done"})
    assert await textbot.reply_once(api) is True
    async_session.expire_all()
    row = await async_session.get(Sms, sms_id)
    assert row.agent_reply_state == "done"
    assert row.agent_reply_attempts == 2


async def test_transient_errors_fail_after_the_attempt_limit(
    async_session, fake_llm
) -> None:
    sms_id = await _seed(async_session)
    api = SimpleNamespace(post=AsyncMock(side_effect=RuntimeError("api down")))
    for _ in range(text_agent.MAX_ATTEMPTS):
        async_session.expire_all()
        row = await async_session.get(Sms, sms_id)
        row.agent_reply_available_at = None
        await async_session.commit()
        assert await textbot.reply_once(api) is True
    async_session.expire_all()
    row = await async_session.get(Sms, sms_id)
    assert row.agent_reply_state == "failed"
    assert row.metadata_["skipped_reason"] == text_agent.REPLY_FAILED_SKIP
    assert api.post.await_count == text_agent.MAX_ATTEMPTS


async def test_model_error_is_retried_not_failed(
    async_session, monkeypatch: pytest.MonkeyPatch
) -> None:
    sms_id = await _seed(async_session)

    async def boom(_org, *, skip_llm=False):
        raise RuntimeError("model down")

    monkeypatch.setattr(textbot, "resolve_org_configs", boom)
    api = SimpleNamespace(post=AsyncMock())
    await textbot.reply_once(api)
    api.post.assert_not_awaited()
    async_session.expire_all()
    assert (await async_session.get(Sms, sms_id)).agent_reply_state == "pending"


async def test_no_row_lock_is_held_while_the_model_runs(
    async_session, session_factory, monkeypatch: pytest.MonkeyPatch
) -> None:
    sms_id = await _seed(async_session)
    seen: dict = {}

    async def fake_generate(claimed, messages, integration=None, search=None):
        async with session_factory() as other:
            await other.execute(
                select(Sms).where(Sms.id == sms_id).with_for_update(nowait=True)
            )
            seen["state"] = (await other.get(Sms, sms_id)).agent_reply_state
        return "ok"

    monkeypatch.setattr(textbot, "generate_reply", fake_generate)
    api = SimpleNamespace(post=AsyncMock(return_value={"ok": True, "state": "done"}))
    await textbot.reply_once(api)
    assert seen["state"] == "processing"


async def test_run_forever_answers_several_texts_at_once(
    async_session, fake_llm, database_url, tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Six pollers share the production pool limit and still answer texts
    side by side."""
    from hailhq.core.config import settings
    from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

    capped = create_async_engine(
        core_db.to_async_url(database_url),
        pool_size=settings.database_pool_size,
        max_overflow=settings.database_max_overflow,
    )
    monkeypatch.setattr(
        core_db, "_sessionmaker", async_sessionmaker(capped, expire_on_commit=False)
    )
    monkeypatch.setattr(textbot, "DRAIN_FLAG", tmp_path / "hail-draining")
    monkeypatch.setattr(settings, "hail_text_reply_concurrency", 3)
    monkeypatch.setattr(settings, "hail_api_url", "http://api")
    monkeypatch.setattr(settings, "hail_internal_secret", "s")
    await _seed(async_session)  # one text
    for i in (1, 2):
        await ingest_inbound_sms(
            async_session,
            from_e164=f"+3361234567{i}",
            to_e164=ORG_NUMBER,
            body="hi",
            provider_message_sid=f"SMX{i}",
            opt_out_type=None,
            carrier="twilio",
        )
    await async_session.commit()
    inflight = 0
    peak = 0

    async def slow_post(path, payload):
        nonlocal inflight, peak
        inflight += 1
        peak = max(peak, inflight)
        await asyncio.sleep(0.3)
        inflight -= 1
        return {"ok": True, "state": "done"}

    stop = threading.Event()
    monkeypatch.setattr(
        textbot,
        "AgentApiClient",
        lambda *a, **k: SimpleNamespace(post=slow_post, aclose=AsyncMock()),
    )
    try:
        task = asyncio.create_task(textbot.run_forever(stop))
        await asyncio.sleep(1.5)
        stop.set()
        await asyncio.wait_for(task, 10)
    finally:
        await capped.dispose()
    assert peak >= 2


async def test_poll_loop_stops_when_the_voicebot_drains(monkeypatch, tmp_path) -> None:
    flag = tmp_path / "hail-draining"
    monkeypatch.setattr(textbot, "DRAIN_FLAG", flag)
    calls = []

    async def reply_once(_api):
        calls.append(1)
        flag.touch()  # the deploy marks this voicebot as draining
        return True

    monkeypatch.setattr(textbot, "reply_once", reply_once)
    await asyncio.wait_for(textbot._poll_loop(object(), None), timeout=1)
    assert calls == [1]


async def test_a_slow_email_does_not_delay_texts(monkeypatch, tmp_path) -> None:
    """The two polls are separate tasks."""
    monkeypatch.setattr(textbot, "DRAIN_FLAG", tmp_path / "drain")
    stop = threading.Event()
    texts = asyncio.Event()
    release = asyncio.Event()

    async def slow_email(_api):
        await release.wait()
        return False

    async def text(_api):
        texts.set()
        return False

    monkeypatch.setattr(textbot.emailbot, "reply_once", slow_email)
    monkeypatch.setattr(textbot, "reply_once", text)
    monkeypatch.setattr(textbot, "POLL_SECONDS", 0)
    email_task = asyncio.create_task(textbot._email_poll_loop(object(), stop))
    text_task = asyncio.create_task(textbot._poll_loop(object(), stop))
    await asyncio.wait_for(texts.wait(), timeout=1)
    stop.set()
    release.set()
    await asyncio.wait_for(asyncio.gather(email_task, text_task), timeout=1)


def _no_api(monkeypatch, aclose=None) -> None:
    monkeypatch.setattr(
        textbot,
        "AgentApiClient",
        lambda *a, **k: SimpleNamespace(aclose=aclose or AsyncMock()),
    )


async def test_worker_drain_logs_once_at_debug(monkeypatch, tmp_path, caplog) -> None:
    flag = tmp_path / "hail-draining"
    flag.touch()
    monkeypatch.setattr(textbot, "DRAIN_FLAG", flag)
    monkeypatch.setattr(settings, "hail_text_reply_concurrency", 3)
    monkeypatch.setattr(textbot, "dispose_engine", AsyncMock())
    _no_api(monkeypatch)
    with caplog.at_level(logging.DEBUG, logger=textbot.logger.name):
        await asyncio.wait_for(textbot.run_forever(), timeout=2)
    records = [r for r in caplog.records if r.name == textbot.logger.name]
    # One start and one drain per process, regardless of the number of pollers.
    assert [r.levelno for r in records] == [logging.DEBUG, logging.DEBUG]
    assert "drain" in records[-1].getMessage()


async def test_worker_failure_keeps_the_exception(
    monkeypatch, tmp_path, caplog
) -> None:
    monkeypatch.setattr(textbot, "DRAIN_FLAG", tmp_path / "hail-draining")
    monkeypatch.setattr(textbot, "POLL_SECONDS", 0)
    stop = threading.Event()

    async def fail(_api):
        stop.set()
        raise OSError("worker failure")

    await asyncio.wait_for(textbot._poll("text", fail, object(), stop), timeout=1)
    assert any(
        r.name == textbot.logger.name and r.levelno == logging.ERROR and r.exc_info
        for r in caplog.records
    )


async def test_run_forever_frees_the_pool_when_draining(
    fresh_db_pools, monkeypatch, tmp_path
) -> None:
    """The old voicebot keeps running for its live calls after a deploy, so
    its text worker must give its database connections back when it drains."""
    flag = tmp_path / "hail-draining"
    flag.touch()
    monkeypatch.setattr(textbot, "DRAIN_FLAG", flag)
    core_db._ensure_initialized()
    _no_api(monkeypatch)
    await asyncio.wait_for(textbot.run_forever(), timeout=2)
    assert core_db._engine is None
    assert core_db._sessionmaker is None


async def test_run_forever_keeps_the_pool_when_stopped_without_draining(
    monkeypatch, tmp_path
) -> None:
    monkeypatch.setattr(textbot, "DRAIN_FLAG", tmp_path / "hail-draining")
    disposed = AsyncMock()
    monkeypatch.setattr(textbot, "dispose_engine", disposed)
    _no_api(monkeypatch)
    stop = threading.Event()
    stop.set()
    await asyncio.wait_for(textbot.run_forever(stop), timeout=2)
    disposed.assert_not_awaited()


async def test_run_forever_frees_the_pool_even_if_the_api_client_fails_to_close(
    monkeypatch, tmp_path
) -> None:
    flag = tmp_path / "hail-draining"
    flag.touch()
    monkeypatch.setattr(textbot, "DRAIN_FLAG", flag)
    disposed = AsyncMock()
    monkeypatch.setattr(textbot, "dispose_engine", disposed)
    _no_api(monkeypatch, AsyncMock(side_effect=OSError))
    with pytest.raises(OSError):
        await asyncio.wait_for(textbot.run_forever(), timeout=2)
    disposed.assert_awaited_once()


async def test_skip_detail_is_saved(async_session, fake_llm) -> None:
    sms_id = await _seed(async_session)
    detail = "US texting from this number needs SMS registration."
    api = SimpleNamespace(
        post=AsyncMock(
            return_value={
                "ok": False,
                "state": "skipped",
                "reason": "sms_registration",
                "detail": detail,
            }
        )
    )
    await textbot.reply_once(api)
    async_session.expire_all()
    row = await async_session.get(Sms, sms_id)
    assert row.metadata_["skipped_reason"] == "sms_registration"
    assert row.metadata_["skipped_detail"] == detail


async def test_sentence_reason_from_an_older_api_is_not_stored(
    async_session, fake_llm
) -> None:
    sms_id = await _seed(async_session)
    api = SimpleNamespace(
        post=AsyncMock(
            return_value={
                "ok": False,
                "state": "skipped",
                "reason": "recipient '+15550100123' is suppressed (STOP)",
            }
        )
    )
    await textbot.reply_once(api)
    async_session.expire_all()
    row = await async_session.get(Sms, sms_id)
    assert row.agent_reply_state == "skipped"
    assert "skipped_reason" not in (row.metadata_ or {})


async def test_failed_reply_without_a_code_records_reply_failed(
    async_session, fake_llm
) -> None:
    """An older API sends the carrier's own code ("30007"): not stored, but the
    failed text still says why."""
    sms_id = await _seed(async_session)
    api = SimpleNamespace(
        post=AsyncMock(return_value={"ok": False, "state": "failed", "reason": "30007"})
    )
    await textbot.reply_once(api)
    async_session.expire_all()
    row = await async_session.get(Sms, sms_id)
    assert row.agent_reply_state == "failed"
    assert row.metadata_["skipped_reason"] == text_agent.REPLY_FAILED_SKIP


@pytest.mark.parametrize(
    ("status", "days", "told"),
    [("confirmed", 1, True), ("cancelled", 1, False), ("confirmed", -1, False)],
)
async def test_a_later_text_knows_what_an_earlier_one_booked(
    async_session, monkeypatch, status, days, told
) -> None:
    """The chat holds the texts, not the tool results: with no word of its
    booking, the model reads the time as taken and takes the booking back."""
    earlier = await async_session.get(Sms, await _seed(async_session))
    org = earlier.organization_id
    earlier.agent_reply_state = "done"
    earlier.requested_at = datetime.now(timezone.utc) - timedelta(minutes=5)
    await async_session.commit()
    start = (datetime.now(timezone.utc) + timedelta(days=days)).replace(microsecond=0)
    where = Where(org, "sms", earlier.id)
    await note_booking(async_session, where, "google_calendar", start, 30)
    await ingest_inbound_sms(
        async_session,
        from_e164=PERSON,
        to_e164=ORG_NUMBER,
        body="Can you also send me the price?",
        provider_message_sid="SM2",
        opt_out_type=None,
        carrier="twilio",
    )
    await async_session.commit()

    async def usable(_db, _org, provider):
        return IntegrationConnection(
            organization_id=org,
            provider=provider,
            nango_integration="google-calendar",
            nango_connection_id="conn-1",
        )

    monkeypatch.setattr(cal_tools, "usable_connection", usable)
    monkeypatch.setattr(nango, "proxy", AsyncMock(return_value={"status": status}))
    claimed = await text_agent.claim_pending_reply(async_session)
    messages, _ = await textbot._prepare(claimed)

    assert claimed.sms.id != earlier.id
    said = "Earlier in this conversation you booked" in messages[0]["content"]
    assert said is told
