"""Registry → LiveKit adaptation: opt-out, degradation, error isolation."""

from __future__ import annotations

import asyncio
import dataclasses
import itertools
import json
import uuid
from types import SimpleNamespace
from unittest.mock import AsyncMock

import hailhq.voicebot.tools as tools_mod
import pytest
from hailhq.core.agent_tools import http_tool
from hailhq.core.agent_tools.registry import call_tools
from hailhq.core.agent_tools.spec import Refusal
from hailhq.core.config import settings
from hailhq.core.models import Agent, AgentHttpTool
from hailhq.core.secret_cipher import SecretCipher, generate_key
from hailhq.voicebot.tools import (
    SPOKEN_TOOL_FAILURE,
    _make_handler,
    build_agent_tools,
    drop_stale_tool_outcomes,
    every_call_tools,
    pop_tool_outcome,
)

# The tools every call keeps, in build order.
EVERY_CALL = [
    "end_call",
    "send_dtmf",
    "hail_settings_help",
    "wait_for_other_party",
]


class FakeRunContext:
    def __init__(self):
        self.waited = False
        self.interruptions_allowed = True

    def disallow_interruptions(self):
        self.interruptions_allowed = False

    async def wait_for_playout(self):
        self.waited = True


def _spec(name="boom", tier="read_only", execute=None, is_available=None):
    from hailhq.core.agent_tools.spec import ToolSpec

    async def _avail(_org, _session):
        return True

    async def _default_execute(_ctx, _args):
        return "ok"

    return ToolSpec(
        name=name,
        description="d",
        parameters={"type": "object", "properties": {}, "required": []},
        risk_tier=tier,
        is_available=is_available or _avail,
        execute=execute or _default_execute,
    )


def _tctx():
    from hailhq.core.agent_tools.spec import ToolContext

    return ToolContext(
        call_id=uuid.uuid4(),
        organization_id=uuid.uuid4(),
        api=None,
        hangup=None,
        send_dtmf=None,
    )


async def test_empty_opt_out_keeps_only_every_call_tools():
    """`tools: []` turns off every tool but the ones every call keeps
    (ToolSpec.on_every_call): a call can always hang up."""
    tools, api = await build_agent_tools(
        {"organization_id": str(uuid.uuid4()), "tools": []},
        call_id=uuid.uuid4(),
        hangup=None,
        send_dtmf=None,
    )
    try:
        assert [t.info.name for t in tools] == EVERY_CALL
    finally:
        if api is not None:
            await api.aclose()


async def test_search_knowledge_only_with_the_calls_search():
    """The document search is on every call whose agent uses the knowledge
    base (the voicebot passes its search), whatever the tools list says."""

    async def search(queries: list[str]) -> str:
        return "found: " + "; ".join(queries)

    meta = {"organization_id": str(uuid.uuid4()), "tools": []}
    tools, _ = await build_agent_tools(
        meta, call_id=uuid.uuid4(), hangup=None, send_dtmf=None
    )
    assert "search_knowledge" not in [t.info.name for t in tools]
    tools, _ = await build_agent_tools(
        meta,
        call_id=uuid.uuid4(),
        hangup=None,
        send_dtmf=None,
        search_knowledge=search,
    )
    assert "search_knowledge" in [t.info.name for t in tools]


async def test_a_tools_list_keeps_every_call_tools(db):
    tools, api = await build_agent_tools(
        {
            "organization_id": str(uuid.uuid4()),
            "tools": ["send_email", "send_sms", "list_contacts"],
        },
        call_id=uuid.uuid4(),
        hangup=None,
        send_dtmf=None,
    )
    try:
        assert set(EVERY_CALL) <= {t.info.name for t in tools}
    finally:
        if api is not None:
            await api.aclose()


class _Limit:
    """Stands in for the voicebot's CallLimit."""

    limit_seconds = 300


async def test_extend_call_ignores_the_tools_list(monkeypatch):
    """extend_call is on every call with a time limit and the API, even
    with `tools: []` (ToolSpec.on_every_call plus ToolSpec.needs)."""
    monkeypatch.setattr(settings, "hail_internal_secret", "test-secret")
    tools, api = await build_agent_tools(
        {"organization_id": str(uuid.uuid4()), "tools": []},
        call_id=uuid.uuid4(),
        hangup=None,
        send_dtmf=None,
        time_limit=_Limit(),
    )
    try:
        assert "extend_call" in {t.info.name for t in tools}
        assert api is not None
    finally:
        if api is not None:
            await api.aclose()


@pytest.mark.parametrize("secret,limit", [("", _Limit()), ("test-secret", None)])
async def test_extend_call_hidden_without_api_or_limit(monkeypatch, secret, limit):
    monkeypatch.setattr(settings, "hail_internal_secret", secret)
    # Inbound: no opt_out_of_calls, the other every-call tool that uses the API.
    tools, api = await build_agent_tools(
        {"organization_id": str(uuid.uuid4()), "tools": [], "direction": "inbound"},
        call_id=uuid.uuid4(),
        hangup=None,
        send_dtmf=None,
        time_limit=limit,
    )
    try:
        assert [t.info.name for t in tools] == EVERY_CALL
        # No tool left that would use it: no client either.
        assert api is None
    finally:
        if api is not None:
            await api.aclose()


async def test_missing_organization_id_keeps_only_every_call_tools():
    """No org tools without an org, but the call can still hang up."""
    tools, api = await build_agent_tools(
        {}, call_id=uuid.uuid4(), hangup=None, send_dtmf=None
    )
    assert [t.info.name for t in tools] == EVERY_CALL
    assert api is None


async def test_malformed_organization_id_keeps_only_every_call_tools():
    tools, api = await build_agent_tools(
        {"organization_id": "not-a-uuid"},
        call_id=uuid.uuid4(),
        hangup=None,
        send_dtmf=None,
    )
    assert [t.info.name for t in tools] == EVERY_CALL
    assert api is None


async def test_malformed_tools_field_keeps_only_every_call_tools():
    tools, api = await build_agent_tools(
        {"organization_id": str(uuid.uuid4()), "tools": "send_sms"},
        call_id=uuid.uuid4(),
        hangup=None,
        send_dtmf=None,
    )
    assert [t.info.name for t in tools] == EVERY_CALL
    assert api is None


async def test_every_call_tools_open_no_database(monkeypatch):
    """`tools: []` needs no availability check, so a slow database does not
    delay the call."""

    def no_db():
        raise AssertionError("session_scope opened")

    monkeypatch.setattr(tools_mod, "session_scope", no_db)
    tools, api = await build_agent_tools(
        {"organization_id": str(uuid.uuid4()), "tools": []},
        call_id=uuid.uuid4(),
        hangup=None,
        send_dtmf=None,
    )
    assert [t.info.name for t in tools] == EVERY_CALL
    assert api is None


async def test_wrapper_isolates_tool_exceptions():
    async def explode(_ctx, _args):
        raise RuntimeError("kaboom")

    handler = _make_handler(_spec(execute=explode), _tctx())
    result = await handler({}, FakeRunContext())
    assert result == SPOKEN_TOOL_FAILURE


class _Session:
    """A session object the outcome store can key on."""

    llm = None


def _call(call_id="call_1", name="boom", arguments="{}", item_id="item_1"):
    """A LiveKit FunctionCall as the handler and the event see it."""
    return SimpleNamespace(id=item_id, call_id=call_id, name=name, arguments=arguments)


class OutcomeRunContext(FakeRunContext):
    def __init__(
        self, session, call_id="call_1", name="boom", arguments="{}", item_id="item_1"
    ):
        super().__init__()
        self.session = session
        self.function_call = _call(call_id, name, arguments, item_id)


def _outcome(session, call_id="call_1", name="boom", arguments="{}"):
    """What the session's next tool_call event reads for one call."""
    return pop_tool_outcome(session, _call(call_id, name, arguments))


async def test_wrapper_records_a_run_that_worked(monkeypatch):
    clock = itertools.count(100.0, 1.5)
    monkeypatch.setattr(tools_mod.time, "time", lambda: next(clock))
    session = _Session()
    handler = _make_handler(_spec(), _tctx())

    assert await handler({}, OutcomeRunContext(session)) == "ok"

    # The clock restarts when the tool is reached (the second reading).
    assert _outcome(session) == {
        "ok": True,
        "started_at": 101.5,
        "ended_at": 103.0,
    }
    # Read once: the event owns it now.
    assert _outcome(session) is None


async def test_wrapper_records_a_refusal_as_not_ok():
    async def refuse(_ctx, _args):
        return Refusal("I can't do that right now.")

    session = _Session()
    result = await _make_handler(_spec(execute=refuse), _tctx())(
        {}, OutcomeRunContext(session)
    )

    # The agent still gets the plain sentence.
    assert result == "I can't do that right now."
    assert type(result) is str
    assert _outcome(session)["ok"] is False


async def test_wrapper_records_an_exception_as_unknown():
    async def explode(_ctx, _args):
        raise RuntimeError("kaboom")

    session = _Session()
    result = await _make_handler(_spec(execute=explode), _tctx())(
        {}, OutcomeRunContext(session)
    )

    assert result == SPOKEN_TOOL_FAILURE
    outcome = _outcome(session)
    # A send may have gone out before the error: unknown, so no ok.
    assert "ok" not in outcome
    assert outcome["ended_at"] >= outcome["started_at"]


async def test_wrapper_records_an_unread_file_as_not_ok(monkeypatch):
    async def fetched(_ctx, _args):
        return '{"attachment_data": {}}'

    async def unread(_output, _model):
        return Refusal('{"spoken": "I could not read this file."}')

    monkeypatch.setattr(tools_mod, "inspect_tool_file", unread)
    session = _Session()
    result = await _make_handler(_spec(name="read_email", execute=fetched), _tctx())(
        {}, OutcomeRunContext(session, name="read_email")
    )

    assert type(result) is str and "could not read" in result
    assert _outcome(session, name="read_email")["ok"] is False


async def test_outcomes_stay_per_session_and_call():
    first, second = _Session(), _Session()
    handler = _make_handler(_spec(), _tctx())
    await handler({}, OutcomeRunContext(first, "call_a"))

    assert _outcome(second, "call_a") is None
    assert pop_tool_outcome(first, _call("call_b")) is None
    assert pop_tool_outcome(first, _call(None)) is None
    assert pop_tool_outcome(first, _call("call_a"))["ok"] is True


async def test_a_reused_call_id_keeps_each_tool_run_apart():
    """A custom model may send the same id for every call. Two tools, or one
    tool with other arguments, under one id each keep their own result."""

    async def refuse(_ctx, _args):
        return Refusal("No.")

    session = _Session()
    await _make_handler(_spec(name="send_sms", execute=refuse), _tctx())(
        {}, OutcomeRunContext(session, name="send_sms", arguments='{"body": "Hi"}')
    )
    await _make_handler(_spec(name="send_email"), _tctx())(
        {}, OutcomeRunContext(session, name="send_email", arguments='{"body": "Hi"}')
    )
    await _make_handler(_spec(name="send_sms"), _tctx())(
        {}, OutcomeRunContext(session, name="send_sms", arguments='{"body": "Yo"}')
    )

    sms_hi = _call(name="send_sms", arguments='{"body": "Hi"}')
    email = _call(name="send_email", arguments='{"body": "Hi"}')
    sms_yo = _call(name="send_sms", arguments='{"body": "Yo"}')
    assert pop_tool_outcome(session, sms_hi)["ok"] is False
    assert pop_tool_outcome(session, email)["ok"] is True
    assert pop_tool_outcome(session, sms_yo)["ok"] is True


async def test_calls_sharing_an_id_pair_by_item_even_out_of_order():
    """Two calls of one tool with the same id and arguments (a custom
    model's "call_1") finish in the other order: each event entry still
    gets its own run, by LiveKit's item id."""
    results = {"item_a": Refusal("No."), "item_b": "Done."}
    session = _Session()
    for item in ("item_b", "item_a"):  # finish order

        async def run(_ctx, _args, item=item):
            return results[item]

        await _make_handler(_spec(execute=run), _tctx())(
            {}, OutcomeRunContext(session, item_id=item)
        )

    assert pop_tool_outcome(session, _call(item_id="item_a"))["ok"] is False
    assert pop_tool_outcome(session, _call(item_id="item_b"))["ok"] is True


async def test_identical_calls_in_one_turn_are_read_in_run_order():
    """Calls equal in every key part (item id too) queue in finish order:
    best effort, the only order left."""
    results = iter([Refusal("No."), "Done."])

    async def execute(_ctx, _args):
        return next(results)

    session = _Session()
    handler = _make_handler(_spec(execute=execute), _tctx())
    await handler({}, OutcomeRunContext(session))
    await handler({}, OutcomeRunContext(session))

    assert pop_tool_outcome(session, _call())["ok"] is False
    assert pop_tool_outcome(session, _call())["ok"] is True
    assert pop_tool_outcome(session, _call()) is None


async def test_a_run_whose_event_never_came_is_dropped_by_age(monkeypatch):
    """A run no event read (its event never came) is dropped once older
    than the limit, so a later call with the same key never reads it."""
    now = [1000.0]
    monkeypatch.setattr(tools_mod.time, "time", lambda: now[0])

    async def refuse(_ctx, _args):
        return Refusal("No.")

    session = _Session()
    await _make_handler(_spec(execute=refuse), _tctx())({}, OutcomeRunContext(session))
    now[0] += tools_mod._MAX_AGE_SECONDS + 1
    drop_stale_tool_outcomes(session)
    await _make_handler(_spec(), _tctx())({}, OutcomeRunContext(session))
    assert _outcome(session)["ok"] is True
    assert _outcome(session) is None


async def test_an_event_reads_only_its_own_batch():
    """Tool batches run in the background: one event must not take the
    runs of another batch still waiting for its event."""
    session = _Session()
    handler = _make_handler(_spec(), _tctx())
    await handler({}, OutcomeRunContext(session, "call_a", item_id="item_a"))
    await handler({}, OutcomeRunContext(session, "call_b", item_id="item_b"))

    # The event of batch A comes first.
    assert pop_tool_outcome(session, _call("call_a", item_id="item_a"))["ok"]
    drop_stale_tool_outcomes(session)
    # Batch B's run is still there for its own event.
    assert pop_tool_outcome(session, _call("call_b", item_id="item_b"))["ok"]


async def test_outcomes_drop_the_oldest_runs_past_the_cap(monkeypatch):
    monkeypatch.setattr(tools_mod, "_MAX_OUTCOMES", 2)
    session = _Session()
    handler = _make_handler(_spec(), _tctx())
    for call_id in ("a", "b", "c"):
        await handler({}, OutcomeRunContext(session, call_id))

    assert pop_tool_outcome(session, _call("a")) is None
    assert pop_tool_outcome(session, _call("c"))["ok"] is True


async def test_a_stored_again_run_is_the_newest_for_the_cap(monkeypatch):
    """A key stored again moves to the end, so the cap drops the oldest run,
    not the one just stored."""
    monkeypatch.setattr(tools_mod, "_MAX_OUTCOMES", 2)
    session = _Session()
    handler = _make_handler(_spec(), _tctx())
    for call_id in ("a", "b", "a", "c"):
        await handler({}, OutcomeRunContext(session, call_id))

    assert pop_tool_outcome(session, _call("b")) is None
    # Both runs of "a" are kept, the newest last.
    assert pop_tool_outcome(session, _call("a"))["ok"] is True
    assert pop_tool_outcome(session, _call("a"))["ok"] is True
    assert pop_tool_outcome(session, _call("c"))["ok"] is True


async def test_session_control_waits_for_playout():
    seen = []

    async def record(_ctx, _args):
        seen.append("executed")
        return "bye"

    rc = FakeRunContext()
    handler = _make_handler(_spec(tier="session_control", execute=record), _tctx())
    result = await handler({}, rc)
    assert rc.waited is True
    assert result == "bye"


async def test_read_only_does_not_wait():
    rc = FakeRunContext()
    handler = _make_handler(_spec(tier="read_only"), _tctx())
    await handler({}, rc)
    assert rc.waited is False


async def test_availability_failure_does_not_poison_session(db, monkeypatch):
    """A DB error in one is_available check must not disable later tools.

    Without a rollback the shared session's transaction stays DEACTIVE
    after the first failure, so the second check's execute() raises
    PendingRollbackError and a genuinely-available tool is silently lost.
    """
    from livekit.agents.llm.tool_context import get_raw_function_info
    from sqlalchemy import text

    async def broken_avail(_org, session):
        await session.execute(text("SELECT * FROM nonexistent_table_xyz"))
        return True

    async def healthy_avail(_org, session):
        await session.execute(text("SELECT 1"))
        return True

    specs = (
        _spec(name="broken_tool", is_available=broken_avail),
        _spec(name="healthy_tool", is_available=healthy_avail),
    )
    monkeypatch.setattr(tools_mod, "call_tools", lambda: specs)

    tools, api = await build_agent_tools(
        {"organization_id": str(uuid.uuid4())},
        call_id=uuid.uuid4(),
        hangup=None,
        send_dtmf=None,
    )
    try:
        assert [get_raw_function_info(t).name for t in tools] == ["healthy_tool"]
    finally:
        if api is not None:
            await api.aclose()


async def test_bind_shapes_transfer_call(db) -> None:
    meta = {
        "organization_id": str(uuid.uuid4()),
        "tools": None,
        "handover_targets": [
            {"contact_id": str(uuid.uuid4()), "label": "Sam", "note": "Billing"}
        ],
    }
    tools, api = await build_agent_tools(
        meta, call_id=uuid.uuid4(), hangup=None, send_dtmf=None, bridge=AsyncMock()
    )
    try:
        names = [t.info.name for t in tools]
        assert "transfer_call" in names and "cancel_transfer" in names
        (tool,) = [t for t in tools if t.info.name == "transfer_call"]
        assert "Sam (Billing)" in tool.info.raw_schema["description"]
    finally:
        if api is not None:
            await api.aclose()


async def test_transfer_call_hidden_without_targets(db) -> None:
    meta = {
        "organization_id": str(uuid.uuid4()),
        "tools": None,
        "handover_targets": [],
    }
    tools, api = await build_agent_tools(
        meta, call_id=uuid.uuid4(), hangup=None, send_dtmf=None, bridge=AsyncMock()
    )
    try:
        names = [t.info.name for t in tools]
        assert "transfer_call" not in names and "cancel_transfer" not in names
    finally:
        if api is not None:
            await api.aclose()


async def test_cancel_comes_with_transfer_call_in_a_tools_list(db) -> None:
    """A `tools` list names transfer_call only; cancel_transfer comes with it."""
    meta = {
        "organization_id": str(uuid.uuid4()),
        "tools": ["transfer_call"],
        "handover_targets": [
            {"contact_id": str(uuid.uuid4()), "label": "Sam", "note": "Billing"}
        ],
    }
    tools, api = await build_agent_tools(
        meta, call_id=uuid.uuid4(), hangup=None, send_dtmf=None, bridge=AsyncMock()
    )
    try:
        assert sorted(t.info.name for t in tools) == sorted(
            [*EVERY_CALL, "transfer_call", "cancel_transfer"]
        )
    finally:
        if api is not None:
            await api.aclose()


@pytest.mark.parametrize("flow", [True, False])
async def test_a_flow_handover_turns_on_transfer_call_left_off_the_tools_list(
    db, flow: bool
) -> None:
    """An agent with no handover contacts of its own has a `tools` list
    without transfer_call. A call flow's handover arrow still turns it on;
    without the arrow, the list decides."""
    contact = str(uuid.uuid4())
    meta = {
        "organization_id": str(uuid.uuid4()),
        "tools": [],
        "handover_targets": [{"contact_id": contact, "label": "Sam", "note": ""}],
    }
    if flow:
        meta["handover_ring"] = {"targets": [contact]}
    tools, api = await build_agent_tools(
        meta, call_id=uuid.uuid4(), hangup=None, send_dtmf=None, bridge=AsyncMock()
    )
    try:
        handover = ["transfer_call", "cancel_transfer"] if flow else []
        assert sorted(t.info.name for t in tools) == sorted([*EVERY_CALL, *handover])
    finally:
        if api is not None:
            await api.aclose()


async def test_session_tool_that_must_not_wait_runs_at_once():
    """cancel_transfer stops the ring at once, not after the agent's
    sentence, which may take seconds while the contact can pick up."""
    from hailhq.core.agent_tools import transfer_call

    assert transfer_call.CANCEL_SPEC.waits_for_speech is False
    rc = FakeRunContext()
    await _make_handler(transfer_call.CANCEL_SPEC, _tctx())({}, rc)
    assert rc.waited is False
    rc = FakeRunContext()
    await _make_handler(_spec(tier="session_control"), _tctx())({}, rc)
    assert rc.waited is True


async def test_end_call_keeps_the_call_when_they_talk_over_the_goodbye():
    from hailhq.voicebot.tools import STILL_TALKING

    hung_up = []

    async def record(_ctx, _args):
        hung_up.append(True)
        return "Call ended."

    end_call = _spec(name="end_call", tier="session_control", execute=record)
    talked = dataclasses.replace(_tctx(), spoke_since=lambda _t: True)
    session = _Session()
    rc = OutcomeRunContext(session, name="end_call")
    assert await _make_handler(end_call, talked)({}, rc) == STILL_TALKING
    assert hung_up == []
    # The call stays open: the event says end_call did not work, and when.
    outcome = _outcome(session, name="end_call")
    assert outcome["ok"] is False and "started_at" in outcome

    quiet = dataclasses.replace(_tctx(), spoke_since=lambda _t: False)
    assert await _make_handler(end_call, quiet)({}, FakeRunContext()) == "Call ended."
    assert hung_up == [True]


async def test_other_session_tools_run_while_they_talk():
    import dataclasses

    dtmf = _spec(name="send_dtmf", tier="session_control")
    talked = dataclasses.replace(_tctx(), spoke_since=lambda _t: True)
    assert await _make_handler(dtmf, talked)({}, FakeRunContext()) == "ok"


def test_speech_tracker_ignores_short_words():
    from hailhq.voicebot.tools import SpeechTracker

    speech = SpeechTracker()
    speech.on_state("speaking", 10.0)
    speech.on_state("listening", 10.4)  # "bye"
    assert not speech.talked_since(9.0, 11.0)

    speech.on_state("speaking", 12.0)
    assert not speech.talked_since(9.0, 12.5)  # still talking, not yet long
    assert speech.talked_since(9.0, 13.2)  # still talking, long enough
    speech.on_state("listening", 13.8)  # "What is that?"
    assert speech.talked_since(9.0, 14.0)
    assert not speech.talked_since(14.0, 14.5)  # it ended before `since`

    speech.on_state("speaking", 15.0)
    speech.on_state("listening", 15.3)  # a short "ok" after the long one
    assert speech.talked_since(9.0, 16.0)


async def test_connected_handover_asks_for_no_reply():
    """Once the two people talk, the muted agent must not write another
    reply: the tool returns None and the wrapper passes it to LiveKit,
    which then generates none."""

    async def connected(_ctx, _args):
        return None

    spec = _spec(name="transfer_call", tier="session_control", execute=connected)
    assert await _make_handler(spec, _tctx())({}, FakeRunContext()) is None


async def _seed_http_tool(session_factory, monkeypatch, **over):
    """An agent with one HTTP tool; returns (org_id, agent_id)."""
    key = generate_key()
    monkeypatch.setattr(settings, "hail_provider_secret_key", key)
    cipher = SecretCipher(key)
    org_id, agent_id = uuid.uuid4(), uuid.uuid4()
    async with session_factory() as s:
        s.add(
            Agent(
                id=agent_id,
                organization_id=org_id,
                name="Desk",
                system_prompt="Help.",
                http_tool_secret_encrypted=cipher.encrypt("hts_x"),
            )
        )
        await s.flush()
        s.add(
            AgentHttpTool(
                agent_id=agent_id,
                position=0,
                name="lookup_order",
                description="Find an order.",
                url="https://api.example.com/orders",
                parameters={"type": "object", "properties": {}},
                headers_encrypted=cipher.encrypt(json.dumps({"Authorization": "t"})),
                header_names=["Authorization"],
                timeout_seconds=5,
                wait_message="One moment.",
                **over,
            )
        )
        await s.commit()
    return org_id, agent_id


async def test_http_tools_load_for_the_calls_agent(db, session_factory, monkeypatch):
    org_id, agent_id = await _seed_http_tool(session_factory, monkeypatch)
    meta = {
        "organization_id": str(org_id),
        "agent_id": str(agent_id),
        # `tools: []` turns off built-ins only; the agent's own tools stay.
        "tools": [],
    }
    tools, api = await build_agent_tools(
        meta, call_id=uuid.uuid4(), hangup=None, send_dtmf=None
    )
    try:
        assert [t.info.name for t in tools] == [*EVERY_CALL, "lookup_order"]
        assert tools[-1].info.raw_schema["description"] == "Find an order."
    finally:
        if api is not None:
            await api.aclose()


async def test_http_tools_of_another_org_are_not_loaded(
    db, session_factory, monkeypatch
):
    _org, agent_id = await _seed_http_tool(session_factory, monkeypatch)
    meta = {
        "organization_id": str(uuid.uuid4()),
        "agent_id": str(agent_id),
        "tools": [],
    }
    tools, api = await build_agent_tools(
        meta, call_id=uuid.uuid4(), hangup=None, send_dtmf=None
    )
    try:
        assert [t.info.name for t in tools] == EVERY_CALL
    finally:
        if api is not None:
            await api.aclose()


async def test_http_tool_load_failure_keeps_built_in_tools(db, monkeypatch):
    async def broken(_session, _conv):
        raise RuntimeError("db down")

    # The loader catches the failure itself.
    monkeypatch.setattr(http_tool, "http_tool_specs", broken)
    tools, api = await build_agent_tools(
        {"organization_id": str(uuid.uuid4()), "agent_id": str(uuid.uuid4())},
        call_id=uuid.uuid4(),
        hangup=None,
        send_dtmf=None,
    )
    try:
        assert "hail_settings_help" in [t.info.name for t in tools]
    finally:
        if api is not None:
            await api.aclose()


async def test_wait_message_is_said_without_waiting():
    """The sentence plays while the request runs: say() is not awaited."""
    import dataclasses

    order: list[str] = []

    class Session:
        def say(self, text):
            order.append(f"say:{text}")

    rc = FakeRunContext()
    rc.session = Session()

    async def execute(_ctx, _args):
        order.append("request")
        return "shipped"

    spec = dataclasses.replace(
        _spec(name="lookup_order", tier="customer_api", execute=execute),
        wait_message="One moment.",
    )
    assert await _make_handler(spec, _tctx())({}, rc) == "shipped"
    assert order == ["say:One moment.", "request"]
    assert rc.waited is False


async def test_failed_availability_check_closes_the_api_client(monkeypatch):
    """The caller gets no client when the build fails, so the build closes it."""
    closed = []

    class FakeClient:
        def __init__(self, *_args):
            pass

        async def aclose(self):
            closed.append(True)

    def db_down():
        raise RuntimeError("database down")

    monkeypatch.setattr(tools_mod, "AgentApiClient", FakeClient)
    monkeypatch.setattr(tools_mod, "session_scope", db_down)
    monkeypatch.setattr(settings, "hail_internal_secret", "secret", raising=False)
    with pytest.raises(RuntimeError):
        await build_agent_tools(
            {"organization_id": str(uuid.uuid4()), "tools": ["send_sms"]},
            call_id=uuid.uuid4(),
            hangup=None,
            send_dtmf=None,
        )
    assert closed == [True]


async def test_an_http_tool_with_a_built_in_name_is_skipped(monkeypatch):
    """A tool saved before Hail took its name must not put two tools with
    one name on the call: Hail's own tool wins."""
    clash = dataclasses.replace(
        call_tools()[0], name="wait_for_other_party", description="Old."
    )
    monkeypatch.setattr(tools_mod, "_http_tools", AsyncMock(return_value=[clash]))
    meta = {"organization_id": str(uuid.uuid4()), "tools": []}
    tools, api = await build_agent_tools(
        meta, call_id=uuid.uuid4(), hangup=None, send_dtmf=None
    )
    assert [t.info.name for t in tools] == EVERY_CALL
    assert tools[-1].info.raw_schema["description"] != "Old."
    assert api is None


async def test_an_http_tool_named_like_an_integration_tool_loses_only_to_it(
    monkeypatch,
):
    """Like texts and email: an HTTP tool saved under a calendar tool's name
    stays while that tool is off, and the calendar tool wins once it is on."""
    mine = dataclasses.replace(
        call_tools()[0], name="google_calendar_book", description="Mine."
    )
    calendar_tool = dataclasses.replace(mine, description="Calendar.")
    monkeypatch.setattr(tools_mod, "_http_tools", AsyncMock(return_value=[mine]))
    integration = AsyncMock(return_value=[])
    monkeypatch.setattr(tools_mod, "_integration_tools", integration)
    meta = {"organization_id": str(uuid.uuid4()), "tools": []}
    tools, _api = await build_agent_tools(
        meta, call_id=uuid.uuid4(), hangup=None, send_dtmf=None
    )
    assert tools[-1].info.raw_schema["description"] == "Mine."
    integration.return_value = [calendar_tool]
    tools, _api = await build_agent_tools(
        meta, call_id=uuid.uuid4(), hangup=None, send_dtmf=None
    )
    named = [t for t in tools if t.info.name == "google_calendar_book"]
    assert [t.info.raw_schema["description"] for t in named] == ["Calendar."]


async def test_two_http_tools_with_one_name_keep_only_the_first(monkeypatch):
    first = dataclasses.replace(
        call_tools()[0], name="lookup_order", description="First."
    )
    second = dataclasses.replace(first, description="Second.")
    monkeypatch.setattr(
        tools_mod, "_http_tools", AsyncMock(return_value=[first, second])
    )
    meta = {"organization_id": str(uuid.uuid4()), "tools": []}
    tools, api = await build_agent_tools(
        meta, call_id=uuid.uuid4(), hangup=None, send_dtmf=None
    )
    assert [t.info.name for t in tools] == [*EVERY_CALL, "lookup_order"]
    assert tools[-1].info.raw_schema["description"] == "First."
    assert api is None


async def test_members_only_tools_reach_workspace_members_only():
    """Settings help is for the workspace's own members: a business's
    customers on the line never get it (ToolSpec.members_only)."""
    members_only = {s.name for s in tools_mod.call_tools() if s.members_only}
    assert "hail_settings_help" in members_only
    tools = every_call_tools(
        {"organization_id": str(uuid.uuid4())}, call_id=uuid.uuid4(), hangup=None
    )
    names = [t.info.name for t in tools]
    assert names == EVERY_CALL
    member = tools_mod.for_other_party(tools, member=True)
    assert [t.info.name for t in member] == EVERY_CALL
    outsider = tools_mod.for_other_party(tools, member=False)
    assert [t.info.name for t in outsider] == [
        n for n in EVERY_CALL if n not in members_only
    ]


class QuietSession:
    """A session's speaking states and events, and the replies asked of it."""

    def __init__(self, agent_state="listening", user_state="listening"):
        self.agent_state = agent_state
        self.user_state = user_state
        self.replies: list[dict] = []
        self._handlers: dict[str, list] = {}

    def on(self, event, handler):
        self._handlers.setdefault(event, []).append(handler)

    def off(self, event, handler):
        self._handlers[event].remove(handler)

    def emit(self, event, new_state):
        if event == "agent_state_changed":
            self.agent_state = new_state
        else:
            self.user_state = new_state
        for handler in list(self._handlers.get(event, [])):
            handler(SimpleNamespace(new_state=new_state))

    def generate_reply(self, **kwargs):
        self.replies.append(kwargs)


class Reply:
    """An agent reply's speech handle: one per reply, every tool step."""

    def __init__(self):
        self.allow_interruptions = True
        self.num_steps = 1


class ReplyRunContext(FakeRunContext):
    def __init__(self, session, reply=None):
        super().__init__()
        self.session = session
        self.speech_handle = reply or Reply()

    def disallow_interruptions(self):
        self.speech_handle.allow_interruptions = False


def _slow(seconds, answer="sent", watch=None, seen=None):
    """A tool that takes ``seconds``; at its end it notes in ``seen``
    whether the caller could interrupt ``watch`` (a reply)."""

    async def execute(_ctx, _args):
        await asyncio.sleep(seconds)
        if watch is not None:
            seen.append(watch.allow_interruptions)
        return answer

    return execute


async def test_a_slow_tool_gets_one_line_from_the_model(monkeypatch):
    monkeypatch.setattr(tools_mod, "SLOW_TOOL_QUIET_SECONDS", 0.05)
    rc = ReplyRunContext(QuietSession())
    seen: list[bool] = []
    spec = _spec(
        name="send_email",
        tier="outbound_send",
        execute=_slow(0.2, watch=rc.speech_handle, seen=seen),
    )
    assert await _make_handler(spec, _tctx())({}, rc) == "sent"
    # Once, in the call's language (the model writes it), with no tool call.
    assert rc.session.replies == [
        {"instructions": tools_mod.STILL_WORKING, "tool_choice": "none"}
    ]
    # The caller's "okay" to the line must not cancel the send; the answer
    # after it can be interrupted again.
    assert seen == [False]
    assert rc.speech_handle.allow_interruptions is True
    assert rc.session._handlers == {
        "agent_state_changed": [],
        "user_state_changed": [],
    }


async def test_a_fast_tool_gets_no_line(monkeypatch):
    monkeypatch.setattr(tools_mod, "SLOW_TOOL_QUIET_SECONDS", 0.2)
    rc = ReplyRunContext(QuietSession())
    spec = _spec(name="send_email", tier="outbound_send", execute=_slow(0.01))
    assert await _make_handler(spec, _tctx())({}, rc) == "sent"
    assert rc.session.replies == []


async def test_the_quiet_starts_when_the_speech_playing_ends(monkeypatch):
    monkeypatch.setattr(tools_mod, "SLOW_TOOL_QUIET_SECONDS", 0.1)
    # The agent's "let me check" still plays when the tool starts.
    rc = ReplyRunContext(QuietSession(agent_state="speaking"))
    spec = _spec(name="send_email", tier="outbound_send", execute=_slow(0.5))
    run = asyncio.ensure_future(_make_handler(spec, _tctx())({}, rc))
    await asyncio.sleep(0.15)
    assert rc.session.replies == []
    # It ends (the agent waits on the tool), then 0.1 s of quiet.
    rc.session.emit("agent_state_changed", "thinking")
    assert await run == "sent"
    assert len(rc.session.replies) == 1


async def test_the_caller_talking_restarts_the_quiet(monkeypatch):
    monkeypatch.setattr(tools_mod, "SLOW_TOOL_QUIET_SECONDS", 0.1)
    rc = ReplyRunContext(QuietSession())
    spec = _spec(name="send_email", tier="outbound_send", execute=_slow(0.18))
    run = asyncio.ensure_future(_make_handler(spec, _tctx())({}, rc))
    await asyncio.sleep(0.05)
    rc.session.emit("user_state_changed", "speaking")
    await asyncio.sleep(0.05)
    rc.session.emit("user_state_changed", "listening")
    assert await run == "sent"
    # Quiet for less than 0.1 s before the tool answered: no line.
    assert rc.session.replies == []


async def test_tools_of_one_step_share_one_line_later_steps_get_theirs(
    monkeypatch,
):
    """The model sends a text and an email in one step: one line, and
    neither send can be cancelled until both end. A slow tool in the next
    step of the same reply gets its own line."""
    monkeypatch.setattr(tools_mod, "SLOW_TOOL_QUIET_SECONDS", 0.05)
    session = QuietSession()
    reply = Reply()
    seen: list[bool] = []
    sms = _spec(
        name="send_sms",
        tier="outbound_send",
        execute=_slow(0.2, watch=reply, seen=seen),
    )
    email = _spec(
        name="send_email",
        tier="outbound_send",
        execute=_slow(0.3, watch=reply, seen=seen),
    )
    assert await asyncio.gather(
        _make_handler(sms, _tctx())({}, ReplyRunContext(session, reply)),
        _make_handler(email, _tctx())({}, ReplyRunContext(session, reply)),
    ) == ["sent", "sent"]
    assert len(session.replies) == 1
    assert seen == [False, False]
    assert reply.allow_interruptions is True
    reply.num_steps = 2
    lookup = _spec(name="lookup", tier="read_only", execute=_slow(0.2))
    assert await _make_handler(lookup, _tctx())({}, ReplyRunContext(session, reply))
    assert len(session.replies) == 2


@pytest.mark.parametrize("tier", ["session_control"])
async def test_session_control_tools_get_no_line(monkeypatch, tier):
    monkeypatch.setattr(tools_mod, "SLOW_TOOL_QUIET_SECONDS", 0.01)
    rc = ReplyRunContext(QuietSession())
    spec = _spec(name="send_dtmf", tier=tier, execute=_slow(0.1))
    assert await _make_handler(spec, _tctx())({}, rc) == "sent"
    assert rc.session.replies == []


async def test_a_failing_line_never_stops_the_tool(monkeypatch):
    monkeypatch.setattr(tools_mod, "SLOW_TOOL_QUIET_SECONDS", 0.01)

    class Broken(QuietSession):
        def generate_reply(self, **kwargs):
            raise RuntimeError("closing")

    rc = ReplyRunContext(Broken())
    spec = _spec(name="send_email", tier="outbound_send", execute=_slow(0.1))
    assert await _make_handler(spec, _tctx())({}, rc) == "sent"
    assert rc.speech_handle.allow_interruptions is True


async def test_the_agent_does_not_answer_beside_a_held_tool(monkeypatch):
    """The caller says "okay" to the line: no reply runs beside the send
    (it could send again); their words wait for the tool's answer."""
    from hailhq.voicebot.agent import SpeechSanitizingAgent
    from livekit.agents import StopResponse
    from livekit.agents.llm import ChatContext, ChatMessage

    monkeypatch.setattr(tools_mod, "SLOW_TOOL_QUIET_SECONDS", 0.02)
    session = QuietSession()
    agent = SpeechSanitizingAgent(instructions="test")
    agent._activity = SimpleNamespace(session=session)
    kept = []
    agent.keep_turn = kept.append
    words = ChatMessage(role="user", content=["Okay, thanks."])
    answered = []

    async def execute(_ctx, _args):
        await asyncio.sleep(0.08)
        with pytest.raises(StopResponse):
            await agent.on_user_turn_completed(ChatContext(), words)
        answered.append(True)
        return "sent"

    spec = _spec(name="send_email", tier="outbound_send", execute=execute)
    rc = ReplyRunContext(session)
    assert await _make_handler(spec, _tctx())({}, rc) == "sent"
    assert answered == [True] and kept == [words]
    # One short line answers them ("still on it"), with no tool call.
    assert session.replies[-1] == {
        "instructions": tools_mod.STILL_WORKING_ANSWER,
        "tool_choice": "none",
    }
    assert tools_mod.still_working(session) is False

    # On hold, the hold reads the words itself: no line, no early stop.
    from unittest.mock import AsyncMock, Mock

    agent.hold = Mock(active=True, auto=False)
    agent.hold.keep_holding = AsyncMock(return_value=True)

    def answers():
        return [
            r
            for r in session.replies
            if r["instructions"] == tools_mod.STILL_WORKING_ANSWER
        ]

    before = len(answers())

    async def on_hold(_ctx, _args):
        await asyncio.sleep(0.08)
        with pytest.raises(StopResponse):
            await agent.on_user_turn_completed(ChatContext(), words)
        return "sent"

    spec = _spec(name="send_email", tier="outbound_send", execute=on_hold)
    assert await _make_handler(spec, _tctx())({}, ReplyRunContext(session)) == "sent"
    agent.hold.keep_holding.assert_awaited_once()
    assert len(answers()) == before


async def test_a_send_ending_beside_a_transfer_keeps_the_transfer_held(
    monkeypatch,
):
    monkeypatch.setattr(tools_mod, "SLOW_TOOL_QUIET_SECONDS", 0.02)
    session = QuietSession()
    reply = Reply()
    send = _spec(name="send_email", tier="outbound_send", execute=_slow(0.08))
    transfer = dataclasses.replace(
        _spec(name="transfer_call", tier="outbound_send", execute=_slow(0.2)),
        uninterruptible=True,
    )
    await asyncio.gather(
        _make_handler(send, _tctx())({}, ReplyRunContext(session, reply)),
        _make_handler(transfer, _tctx())({}, ReplyRunContext(session, reply)),
    )
    assert reply.allow_interruptions is False


def _run_only(execute):
    return dataclasses.replace(
        _spec(name="extend_call", tier="session_control", execute=execute),
        waits_for_speech=False,
        uninterruptible=True,
        held_only_while_running=True,
    )


@pytest.mark.parametrize("fails", [False, True])
async def test_the_reply_after_a_run_only_hold_can_be_interrupted(fails):
    """LiveKit skips a person's turn while a held reply is written: extend_call
    holds only its own run."""
    reply = Reply()
    seen = []

    async def execute(_ctx, _args):
        seen.append(reply.allow_interruptions)
        await asyncio.sleep(0.01)
        if fails:
            raise RuntimeError("api")
        return "Added 5 minutes."

    handler = _make_handler(_run_only(execute), _tctx())
    contexts = [ReplyRunContext(QuietSession(), reply) for _ in range(2)]
    await asyncio.gather(*(handler({}, rc) for rc in contexts))
    assert seen == [False, False]
    assert reply.allow_interruptions is True


async def test_a_run_only_hold_beside_a_transfer_keeps_the_transfer_held():
    reply = Reply()
    transfer = dataclasses.replace(
        _spec(name="transfer_call", tier="outbound_send", execute=_slow(0.05)),
        uninterruptible=True,
    )
    await asyncio.gather(
        _make_handler(_run_only(_slow(0.01)), _tctx())(
            {}, ReplyRunContext(QuietSession(), reply)
        ),
        _make_handler(transfer, _tctx())({}, ReplyRunContext(QuietSession(), reply)),
    )
    assert reply.allow_interruptions is False


@pytest.mark.parametrize("send_first", [False, True])
async def test_a_run_only_hold_beside_a_send_lasts_until_both_end(
    monkeypatch, send_first
):
    monkeypatch.setattr(tools_mod, "SLOW_TOOL_QUIET_SECONDS", 0.02)
    session, reply = QuietSession(), Reply()
    send_ends, run_ends = asyncio.Event(), asyncio.Event()

    def until(event):
        async def execute(_ctx, _args):
            await event.wait()
            return "done"

        return execute

    def start(spec):
        handler = _make_handler(spec, _tctx())
        return asyncio.ensure_future(handler({}, ReplyRunContext(session, reply)))

    send = start(
        _spec(name="send_email", tier="outbound_send", execute=until(send_ends))
    )
    while not tools_mod.still_working(session):
        await asyncio.sleep(0.01)
    run = start(_run_only(until(run_ends)))
    await asyncio.sleep(0.01)
    order = [(send_ends, send), (run_ends, run)]
    for last, (event, task) in enumerate(order if send_first else order[::-1]):
        assert reply.allow_interruptions is False
        event.set()
        await task
        assert reply.allow_interruptions is bool(last)


def test_a_record_made_during_a_run_only_hold_does_not_keep_the_reply_held():
    """A lookup is counted while extend_call runs, and a send joins after it."""
    session, reply = QuietSession(), Reply()
    rc = ReplyRunContext(session, reply)
    tools_mod._hold_for_run(rc, reply)
    tools_mod._hold_interruptions(rc, session, reply, None, False)
    tools_mod._end_run_hold(reply)
    tools_mod._hold_interruptions(rc, session, reply, None, True)
    assert reply.allow_interruptions is False
    tools_mod._release_interruptions(session, reply, True)
    tools_mod._release_interruptions(session, reply, False)
    assert reply.allow_interruptions is True


async def test_a_slow_file_read_counts_toward_the_quiet(monkeypatch):
    monkeypatch.setattr(tools_mod, "SLOW_TOOL_QUIET_SECONDS", 0.05)

    async def slow_read(result, _llm):
        await asyncio.sleep(0.2)
        return result

    monkeypatch.setattr(tools_mod, "inspect_tool_file", slow_read)
    session = QuietSession()
    session.llm = None
    rc = ReplyRunContext(session)
    spec = _spec(name="read_email", tier="read_only", execute=_slow(0.0))
    assert await _make_handler(spec, _tctx())({}, rc) == "sent"
    assert len(session.replies) == 1


async def test_a_cancelled_handler_stops_the_tool_first(monkeypatch):
    monkeypatch.setattr(tools_mod, "SLOW_TOOL_QUIET_SECONDS", 0.02)
    stopped = []

    async def execute(_ctx, _args):
        try:
            await asyncio.sleep(5)
        except asyncio.CancelledError:
            stopped.append(True)
            raise
        return "sent"

    rc = ReplyRunContext(QuietSession())
    spec = _spec(name="send_email", tier="outbound_send", execute=execute)
    run = asyncio.ensure_future(_make_handler(spec, _tctx())({}, rc))
    await asyncio.sleep(0.1)
    run.cancel()
    with pytest.raises(asyncio.CancelledError):
        await run
    assert stopped == [True]
    assert tools_mod.still_working(rc.session) is False


async def test_an_interrupted_reply_holds_nothing(monkeypatch):
    """LiveKit refuses to hold a reply the caller already interrupted: the
    agent keeps answering the caller afterwards."""
    monkeypatch.setattr(tools_mod, "SLOW_TOOL_QUIET_SECONDS", 0.02)

    class Interrupted(ReplyRunContext):
        def disallow_interruptions(self):
            raise RuntimeError("already interrupted")

    rc = Interrupted(QuietSession())
    spec = _spec(name="send_email", tier="outbound_send", execute=_slow(0.1))
    assert await _make_handler(spec, _tctx())({}, rc) == "sent"
    assert tools_mod.still_working(rc.session) is False


async def test_no_line_while_the_agent_must_stay_quiet(monkeypatch):
    """The call is ending, or a handover contact is on the line: the send
    is still held, but the agent says nothing."""
    monkeypatch.setattr(tools_mod, "SLOW_TOOL_QUIET_SECONDS", 0.02)
    rc = ReplyRunContext(QuietSession())
    seen: list[bool] = []
    spec = _spec(
        name="send_email",
        tier="outbound_send",
        execute=_slow(0.1, watch=rc.speech_handle, seen=seen),
    )
    tctx = dataclasses.replace(_tctx(), can_speak=lambda: False)
    assert await _make_handler(spec, tctx)({}, rc) == "sent"
    assert rc.session.replies == []
    assert seen == [False]


async def test_a_line_not_yet_started_is_dropped_when_the_tool_ends(monkeypatch):
    """The tool answered before the line started playing: the caller does
    not hear "I'm on it" after the work is done."""
    monkeypatch.setattr(tools_mod, "SLOW_TOOL_QUIET_SECONDS", 0.02)

    class Line:
        def __init__(self):
            self.dropped = False

        def done(self):
            return self.dropped

        def interrupt(self):
            self.dropped = True

    class Lines(QuietSession):
        def generate_reply(self, **kwargs):
            super().generate_reply(**kwargs)
            self.line = Line()
            return self.line

    rc = ReplyRunContext(Lines())
    spec = _spec(name="send_email", tier="outbound_send", execute=_slow(0.1))
    assert await _make_handler(spec, _tctx())({}, rc) == "sent"
    assert rc.session.line.dropped is True

    # Two tools of one step: the line stays while the other still runs,
    # and goes when the last one ends.
    session, reply = Lines(), Reply()
    sms = _spec(name="send_sms", tier="outbound_send", execute=_slow(0.08))
    email = _spec(name="send_email", tier="outbound_send", execute=_slow(0.3))
    run = asyncio.ensure_future(
        _make_handler(email, _tctx())({}, ReplyRunContext(session, reply))
    )
    await _make_handler(sms, _tctx())({}, ReplyRunContext(session, reply))
    assert session.line.dropped is False
    assert await run == "sent"
    assert session.line.dropped is True


async def test_no_answer_line_while_the_agent_must_stay_quiet(monkeypatch):
    """A handover contact is on the line during a held send, and the other
    party speaks: their words are kept, the agent says nothing."""
    from hailhq.voicebot.agent import SpeechSanitizingAgent
    from livekit.agents import StopResponse
    from livekit.agents.llm import ChatContext, ChatMessage

    monkeypatch.setattr(tools_mod, "SLOW_TOOL_QUIET_SECONDS", 0.02)
    session = QuietSession()
    agent = SpeechSanitizingAgent(instructions="test")
    agent._activity = SimpleNamespace(session=session)
    agent.keep_turn = lambda _message: None
    words = ChatMessage(role="user", content=["Who is this?"])

    async def execute(_ctx, _args):
        await asyncio.sleep(0.08)
        with pytest.raises(StopResponse):
            await agent.on_user_turn_completed(ChatContext(), words)
        return "sent"

    spec = _spec(name="send_email", tier="outbound_send", execute=execute)
    tctx = dataclasses.replace(_tctx(), can_speak=lambda: False)
    assert await _make_handler(spec, tctx)({}, ReplyRunContext(session)) == "sent"
    assert session.replies == []


async def test_a_turn_the_hold_lets_through_waits_for_a_held_tool(monkeypatch):
    """The hold ends while a held send runs: the caller's words get the
    short line, not a full reply beside the send (it could send again)."""
    from unittest.mock import AsyncMock, Mock

    from hailhq.voicebot.agent import SpeechSanitizingAgent
    from livekit.agents import StopResponse
    from livekit.agents.llm import ChatContext, ChatMessage

    monkeypatch.setattr(tools_mod, "SLOW_TOOL_QUIET_SECONDS", 0.02)
    session = QuietSession()
    agent = SpeechSanitizingAgent(instructions="test")
    agent._activity = SimpleNamespace(session=session)
    kept = []
    agent.keep_turn = kept.append
    agent.hold = Mock(active=True, auto=True)
    agent.hold.keep_holding = AsyncMock(return_value=False)
    words = ChatMessage(role="user", content=["I'm back."])

    async def execute(_ctx, _args):
        await asyncio.sleep(0.08)
        with pytest.raises(StopResponse):
            await agent.on_user_turn_completed(ChatContext(), words)
        return "sent"

    spec = _spec(name="send_email", tier="outbound_send", execute=execute)
    assert await _make_handler(spec, _tctx())({}, ReplyRunContext(session)) == "sent"
    assert kept == [words]
    assert session.replies[-1]["instructions"] == tools_mod.STILL_WORKING_ANSWER


async def test_a_slow_lookup_gets_the_line_and_stays_interruptible(monkeypatch):
    """Only a tool that sends or changes something holds the caller off: a
    caller can still change their mind during a slow lookup."""
    monkeypatch.setattr(tools_mod, "SLOW_TOOL_QUIET_SECONDS", 0.02)
    session, reply = QuietSession(), Reply()
    seen: list[bool] = []

    async def execute(_ctx, _args):
        await asyncio.sleep(0.1)
        seen.append(tools_mod.still_working(session))
        return "found"

    lookup = _spec(
        name="lookup", tier="read_only", execute=_slow(0.1, "found", reply, seen)
    )
    rc = ReplyRunContext(session, reply)
    assert await _make_handler(lookup, _tctx())({}, rc) == "found"
    assert len(session.replies) == 1 and seen == [True]
    probe = _spec(name="lookup", tier="read_only", execute=execute)
    reply.num_steps = 2
    assert await _make_handler(probe, _tctx())({}, ReplyRunContext(session, reply))
    assert seen == [True, False]


async def test_a_send_beside_a_slow_lookup_still_holds(monkeypatch):
    """The lookup passed its quiet first; the send of the same step still
    holds the caller off, and the reply is interruptible again after."""
    monkeypatch.setattr(tools_mod, "SLOW_TOOL_QUIET_SECONDS", 0.02)
    session, reply = QuietSession(), Reply()
    seen: list[bool] = []
    lookup = _spec(name="lookup", tier="read_only", execute=_slow(0.05))
    email = _spec(
        name="send_email", tier="outbound_send", execute=_slow(0.2, "sent", reply, seen)
    )
    run = asyncio.ensure_future(
        _make_handler(lookup, _tctx())({}, ReplyRunContext(session, reply))
    )
    await asyncio.sleep(0.03)
    assert await _make_handler(email, _tctx())({}, ReplyRunContext(session, reply))
    await run
    assert seen == [False]
    assert reply.allow_interruptions is True
    assert not tools_mod.still_working(session)


async def test_a_lookup_that_outlasts_the_send_is_interruptible_again(monkeypatch):
    """The send of a step ends first: the lookup still running beside it no
    longer holds the caller off (``still_working`` is False by then)."""
    monkeypatch.setattr(tools_mod, "SLOW_TOOL_QUIET_SECONDS", 0.02)
    session, reply = QuietSession(), Reply()
    seen: list[bool] = []
    lookup = _spec(
        name="lookup", tier="read_only", execute=_slow(0.2, "found", reply, seen)
    )
    email = _spec(name="send_email", tier="outbound_send", execute=_slow(0.05))
    run = asyncio.ensure_future(
        _make_handler(lookup, _tctx())({}, ReplyRunContext(session, reply))
    )
    assert await _make_handler(email, _tctx())({}, ReplyRunContext(session, reply))
    assert reply.allow_interruptions is True
    assert not tools_mod.still_working(session)
    assert await run == "found"
    assert seen == [True]


async def test_a_customer_tool_that_reads_only_stays_interruptible(monkeypatch):
    monkeypatch.setattr(tools_mod, "SLOW_TOOL_QUIET_SECONDS", 0.02)
    session, reply = QuietSession(), Reply()
    seen: list[bool] = []
    spec = dataclasses.replace(
        _spec(
            name="find_tickets",
            tier="customer_api",
            execute=_slow(0.1, "found", reply, seen),
        ),
        reads_only=True,
    )
    rc = ReplyRunContext(session, reply)
    assert await _make_handler(spec, _tctx())({}, rc) == "found"
    assert seen == [True] and len(session.replies) == 1


async def test_a_hold_note_for_an_answer_not_made_goes_to_the_next_turn():
    """The held tool's answer was never made (no answer step, or the caller
    spoke first): the next turn's reply, the first after the hold, gets the
    owed note once, and no later prompt gets it."""
    from hailhq.voicebot.agent import SpeechSanitizingAgent
    from hailhq.voicebot.hold import HOLD_ENDED_NOTE
    from livekit.agents.llm import ChatContext, ChatMessage

    agent = SpeechSanitizingAgent(instructions="test")
    agent._activity = SimpleNamespace(session=QuietSession())
    agent._hold_note_owed = True
    words = ChatMessage(role="user", content=["Can you book me for Friday?"])
    turn_ctx = ChatContext()
    await agent.on_user_turn_completed(turn_ctx, words)
    assert agent._hold_note_owed is False
    assert [m.text_content for m in turn_ctx.items] == [HOLD_ENDED_NOTE]


async def test_a_send_with_a_wait_message_holds_without_a_line(monkeypatch):
    """The wait message already spoke: no second line, but the caller's
    "okay" still cannot cancel the send part way."""
    monkeypatch.setattr(tools_mod, "SLOW_TOOL_QUIET_SECONDS", 0.02)
    session, reply = QuietSession(), Reply()
    seen: list[bool] = []
    spec = dataclasses.replace(
        _spec(
            name="book", tier="customer_api", execute=_slow(0.1, "sent", reply, seen)
        ),
        wait_message="One moment.",
    )
    rc = ReplyRunContext(session, reply)
    assert await _make_handler(spec, _tctx())({}, rc) == "sent"
    assert seen == [False] and session.replies == []
    assert reply.allow_interruptions is True


async def test_a_still_on_it_answer_not_yet_played_is_dropped(monkeypatch):
    """The caller spoke just before the send ended: the answer to them,
    still being written, does not come after the send's own answer."""
    from hailhq.voicebot.agent import SpeechSanitizingAgent
    from livekit.agents import StopResponse
    from livekit.agents.llm import ChatContext, ChatMessage

    monkeypatch.setattr(tools_mod, "SLOW_TOOL_QUIET_SECONDS", 0.02)

    class Line:
        def __init__(self):
            self.dropped = False

        def done(self):
            return self.dropped

        def interrupt(self):
            self.dropped = True

    class Lines(QuietSession):
        def generate_reply(self, **kwargs):
            super().generate_reply(**kwargs)
            self.line = Line()
            return self.line

    session = Lines()
    agent = SpeechSanitizingAgent(instructions="test")
    agent._activity = SimpleNamespace(session=session)
    agent.keep_turn = lambda _message: None
    words = ChatMessage(role="user", content=["Hello?"])

    async def execute(_ctx, _args):
        await asyncio.sleep(0.08)
        with pytest.raises(StopResponse):
            await agent.on_user_turn_completed(ChatContext(), words)
        return "sent"

    spec = _spec(name="send_email", tier="outbound_send", execute=execute)
    assert await _make_handler(spec, _tctx())({}, ReplyRunContext(session)) == "sent"
    assert session.replies[-1]["instructions"] == tools_mod.STILL_WORKING_ANSWER
    assert session.line.dropped is True


async def test_back_from_a_hold_during_a_send_the_answer_gets_the_note(monkeypatch):
    """The caller asked for a hold and comes back while a send still runs:
    no "still on it" (the words may not be for the agent), and the send's
    answer, the next reply, gets the hold-ended note once."""
    from hailhq.voicebot import agent as agent_mod
    from hailhq.voicebot.agent import SpeechSanitizingAgent
    from hailhq.voicebot.hold import HOLD_ENDED_NOTE
    from livekit.agents import Agent, StopResponse
    from livekit.agents.llm import ChatContext, ChatMessage

    monkeypatch.setattr(tools_mod, "SLOW_TOOL_QUIET_SECONDS", 0.02)
    session = QuietSession()
    agent = SpeechSanitizingAgent(instructions="test")
    agent._activity = SimpleNamespace(session=session)
    agent.keep_turn = lambda _message: None

    async def back(_text):
        return False

    agent.hold = SimpleNamespace(active=True, auto=False, keep_holding=back)
    words = ChatMessage(role="user", content=["Okay, I'm back."])

    async def execute(_ctx, _args):
        await asyncio.sleep(0.08)
        with pytest.raises(StopResponse):
            await agent.on_user_turn_completed(ChatContext(), words)
        # Not spent while the send still runs (a line for another step).
        await agent_mod.SpeechSanitizingAgent.llm_node(agent, ChatContext(), [], None)
        return "sent"

    prompts: list = []
    monkeypatch.setattr(
        Agent.default, "llm_node", lambda _a, ctx, *_r: prompts.append(ctx) or None
    )
    spec = _spec(name="send_email", tier="outbound_send", execute=execute)
    assert await _make_handler(spec, _tctx())({}, ReplyRunContext(session)) == "sent"
    assert all(
        r["instructions"] != tools_mod.STILL_WORKING_ANSWER for r in session.replies
    )

    agent.hold = None
    await agent_mod.SpeechSanitizingAgent.llm_node(agent, ChatContext(), [], None)
    await agent_mod.SpeechSanitizingAgent.llm_node(agent, ChatContext(), [], None)
    notes = [
        [m.text_content for m in ctx.items if getattr(m, "role", "") == "system"]
        for ctx in prompts
    ]
    assert notes == [[], [HOLD_ENDED_NOTE], []]


async def test_a_second_turn_during_a_held_send_gets_no_second_answer(monkeypatch):
    from hailhq.voicebot.agent import SpeechSanitizingAgent
    from livekit.agents import StopResponse
    from livekit.agents.llm import ChatContext, ChatMessage

    monkeypatch.setattr(tools_mod, "SLOW_TOOL_QUIET_SECONDS", 0.02)
    session = QuietSession()
    agent = SpeechSanitizingAgent(instructions="test")
    agent._activity = SimpleNamespace(session=session)
    agent.keep_turn = lambda _message: None

    async def execute(_ctx, _args):
        await asyncio.sleep(0.08)
        for said in ("Okay.", "Okay, thanks."):
            with pytest.raises(StopResponse):
                await agent.on_user_turn_completed(
                    ChatContext(), ChatMessage(role="user", content=[said])
                )
        return "sent"

    spec = _spec(name="send_email", tier="outbound_send", execute=execute)
    assert await _make_handler(spec, _tctx())({}, ReplyRunContext(session)) == "sent"
    answers = [
        r
        for r in session.replies
        if r["instructions"] == tools_mod.STILL_WORKING_ANSWER
    ]
    assert len(answers) == 1


async def test_a_dropped_line_leaves_the_step_its_line(monkeypatch):
    """The first tool ended before its line played: a tool of the same step
    that passes its quiet later still gets one."""
    monkeypatch.setattr(tools_mod, "SLOW_TOOL_QUIET_SECONDS", 0.02)

    class Line:
        def __init__(self):
            self.dropped = False

        def done(self):
            return self.dropped

        def interrupt(self):
            self.dropped = True

    class Lines(QuietSession):
        def generate_reply(self, **kwargs):
            super().generate_reply(**kwargs)
            return Line()

    session, reply = Lines(), Reply()
    sms = _spec(name="send_sms", tier="outbound_send", execute=_slow(0.05))
    email = _spec(name="send_email", tier="outbound_send", execute=_slow(0.05))
    assert await _make_handler(sms, _tctx())({}, ReplyRunContext(session, reply))
    assert await _make_handler(email, _tctx())({}, ReplyRunContext(session, reply))
    assert len(session.replies) == 2


@pytest.mark.parametrize("step", ["agent", "passed", "caller"])
async def test_every_sample_step_can_save_a_do_not_call_request(monkeypatch, step):
    """A sample of a new user's setup rings their phone more than once: the
    opt-out tool is on every step, with the API client it needs."""
    from hailhq.core.welcome_calls import dispatch_metadata

    monkeypatch.setattr(settings, "hail_internal_secret", "test-secret")
    meta = dispatch_metadata(
        call_id=uuid.uuid4(),
        welcome_call_id=uuid.uuid4(),
        organization_id=uuid.uuid4(),
        from_e164="+14155550100",
        to_e164="+14155550123",
        prompt="instructions",
        step=step,
    )
    tools, api = await build_agent_tools(
        meta, call_id=uuid.uuid4(), hangup=None, send_dtmf=None
    )
    try:
        assert "opt_out_of_calls" in {t.info.name for t in tools}
        assert api is not None
    finally:
        if api is not None:
            await api.aclose()
