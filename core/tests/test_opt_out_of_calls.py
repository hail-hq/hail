"""opt_out_of_calls: on every call, never in a customer's tools list, and
the prompt tells the model when to use it."""

from __future__ import annotations

import uuid
from typing import Any

import pytest
from hailhq.core import prompts
from hailhq.core.agent_tools import opt_out_of_calls
from hailhq.core.agent_tools.registry import (
    all_tools,
    call_tools,
    known_tool_names,
    unlisted_tool_names,
)
from hailhq.core.agent_tools.spec import NO_CALL, Refusal, ToolContext
from hailhq.core.schemas import RESERVED_TOOL_NAMES
from hailhq.core.welcome_calls import WELCOME_CALL_META

SPEC = opt_out_of_calls.SPEC
NAME = opt_out_of_calls.NAME


class FakeApi:
    def __init__(self, reply: dict[str, Any]):
        self.reply = reply
        self.posts: list[tuple[str, dict[str, Any]]] = []

    async def post(self, path: str, payload: dict[str, Any]) -> dict[str, Any]:
        self.posts.append((path, payload))
        return self.reply


def _ctx(api=None, call_id: uuid.UUID | None = None) -> ToolContext:
    return ToolContext(
        call_id=call_id,
        organization_id=uuid.uuid4(),
        api=api,
        hangup=None,
        send_dtmf=None,
    )


def test_on_every_call_and_out_of_the_customer_list() -> None:
    """Always on: no tools list turns it off, so no list names it."""
    assert SPEC.on_every_call is True
    assert NAME in {t.name for t in call_tools()}
    assert NAME not in {t.name for t in all_tools()}
    # A list may name it and the routes drop it, like the hold tool.
    assert NAME in unlisted_tool_names()
    assert NAME in known_tool_names()
    # A customer's HTTP tool may not take its name.
    assert NAME in RESERVED_TOOL_NAMES


def test_runs_at_once_and_cannot_be_talked_over() -> None:
    """People who ask this often keep talking or hang up: the save must not
    wait for the agent's line, and their words must not cancel it."""
    assert SPEC.waits_for_speech is False
    assert SPEC.uninterruptible is True
    # The API saves the row: without the client the tool is left out.
    assert SPEC.needs == frozenset({"api"})


def test_takes_no_phone_from_the_model() -> None:
    """The server reads the phone from the call: the model cannot opt out
    someone else."""
    assert SPEC.parameters["properties"] == {}


def test_only_on_calls_hail_places_and_not_the_welcome_call() -> None:
    """A caller ID on a call Hail answers can be faked (no STIR/SHAKEN
    check is recorded yet)."""
    assert SPEC.bind is not None
    assert SPEC.bind({WELCOME_CALL_META: str(uuid.uuid4())}) is None
    assert SPEC.bind({"direction": "inbound"}) is None
    assert SPEC.bind({"direction": "outbound"}) is SPEC
    assert SPEC.bind({"organization_id": str(uuid.uuid4())}) is SPEC


async def test_saves_through_the_api_for_this_call() -> None:
    call_id = uuid.uuid4()
    api = FakeApi({"ok": True, "reason": None})
    result = await SPEC.execute(_ctx(api, call_id), {})
    assert api.posts == [("/internal/agent/opt-out", {"call_id": str(call_id)})]
    assert result == opt_out_of_calls.SAVED
    assert not isinstance(result, Refusal)
    assert "end_call" in result


@pytest.mark.parametrize("reason", ["own_team", "inbound", "no_phone", "no_call", None])
async def test_nothing_saved_is_a_refusal_that_promises_nothing(reason) -> None:
    api = FakeApi({"ok": False, "reason": reason})
    result = await SPEC.execute(_ctx(api, uuid.uuid4()), {})
    assert isinstance(result, Refusal)
    assert "no more calls" not in result
    assert "end_call" in result


class BrokenApi:
    def __init__(self, error: Exception):
        self.error = error

    async def post(self, path: str, payload: dict[str, Any]) -> dict[str, Any]:
        raise self.error


@pytest.mark.parametrize("error", [RuntimeError("500"), TimeoutError()])
async def test_a_failed_save_passes_the_request_on(error) -> None:
    result = await SPEC.execute(_ctx(BrokenApi(error), uuid.uuid4()), {})
    assert result == opt_out_of_calls._FAILED
    assert isinstance(result, Refusal)
    assert "pass it on" in result


async def test_no_call_or_no_api_saves_nothing() -> None:
    assert await SPEC.execute(_ctx(FakeApi({"ok": True})), {}) == NO_CALL
    assert isinstance(await SPEC.execute(_ctx(None, uuid.uuid4()), {}), Refusal)


def _bound_names(metadata: dict) -> list[str]:
    """The call's real tool list: each call tool after its ``bind``."""
    return [
        t.name
        for t in call_tools()
        if (t.bind(metadata) if t.bind is not None else t) is not None
    ]


def test_outbound_prompt_says_when_to_use_it() -> None:
    tools = _bound_names({"direction": "outbound"})
    assert NAME in tools
    text = prompts.build_voice_instructions("Be kind.", None, tool_names=tools)
    assert "ask not to be called again, in any language, use opt_out_of_calls" in (
        text.replace("\n", " ")
    )
    # Strict: a wrong opt-out stops every later call to that person.
    assert "Never use it when they only say they are not interested" in text


def test_inbound_prompt_has_the_line_without_the_tool() -> None:
    """Inbound calls never get the tool, so their prompt never names it."""
    tools = _bound_names({"direction": "inbound"})
    assert NAME not in tools
    text = prompts.build_voice_instructions("Be kind.", "inbound", tool_names=tools)
    assert NAME not in text
    assert "If they clearly ask not to be called again" in text


@pytest.mark.parametrize("direction", [None, "inbound"])
def test_prompt_names_no_missing_tool(direction) -> None:
    """Without the tool (no API client, the welcome call) the line promises
    nothing and does not name it."""
    tools = [t.name for t in call_tools() if t.name != NAME]
    text = prompts.build_voice_instructions(None, direction, tool_names=tools)
    assert NAME not in text
    assert "say you will pass that on" in text


def test_on_every_step_of_a_sample() -> None:
    """The sample of a new user's setup is Hail's call too, but each of its
    steps can ring the phone again: a "do not call me" must stop the next
    one, so the tool is on."""
    from hailhq.core.welcome_calls import SAMPLE_STEP_META

    for step in ("agent", "passed", "caller"):
        meta = {WELCOME_CALL_META: str(uuid.uuid4()), SAMPLE_STEP_META: step}
        assert SPEC.bind({**meta, "direction": "outbound"}) is SPEC
