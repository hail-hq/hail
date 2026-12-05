"""Tools mark a run that did nothing with a Refusal, so the voicebot records
the tool call as ok false. The agent still gets the same sentence."""

from __future__ import annotations

import uuid

from hailhq.core.agent_tools import end_call, http_tool, send_email, send_sms
from hailhq.core.agent_tools.spec import (
    NO_CALL,
    SPOKEN_FALLBACK,
    Refusal,
    ToolContext,
    api_answer,
)


def _ctx(**overrides) -> ToolContext:
    values = {
        "call_id": uuid.uuid4(),
        "organization_id": uuid.uuid4(),
        "api": None,
        "hangup": None,
        "send_dtmf": None,
    }
    values.update(overrides)
    return ToolContext(**values)


def test_api_answer_follows_the_route_ok_flag() -> None:
    sent = api_answer({"ok": True, "spoken": "Sent."})
    assert sent == "Sent." and not isinstance(sent, Refusal)
    denied = api_answer({"ok": False, "spoken": "I can't text that number."})
    assert denied == "I can't text that number." and isinstance(denied, Refusal)
    # An answer without the flag is taken as done, the fallback as the text.
    assert not isinstance(api_answer({"spoken": "Sent."}), Refusal)
    assert api_answer({"ok": False}) == SPOKEN_FALLBACK


def test_shared_failure_lines_are_refusals() -> None:
    for line in (NO_CALL, http_tool.BLOCKED, http_tool.UNREACHABLE):
        assert isinstance(line, Refusal)
        # Still a plain sentence for the agent.
        assert str(line) == line


async def test_send_tools_refuse_when_they_cannot_send() -> None:
    assert isinstance(await send_sms.SPEC.execute(_ctx(call_id=None), {}), Refusal)
    assert isinstance(await send_sms.SPEC.execute(_ctx(), {"body": "Hi"}), Refusal)
    assert isinstance(await send_email.SPEC.execute(_ctx(), {}), Refusal)


async def test_end_call_refuses_without_a_hangup_handle() -> None:
    assert isinstance(await end_call.SPEC.execute(_ctx(), {}), Refusal)

    async def hangup() -> None:
        return None

    done = await end_call.SPEC.execute(_ctx(hangup=hangup), {})
    assert not isinstance(done, Refusal)
