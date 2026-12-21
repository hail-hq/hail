"""reached_voicemail: the agent's choice on a voicemail box, and the prompt
lines that name it."""

from __future__ import annotations

import uuid

from hailhq.core import prompts
from hailhq.core.agent_tools import reached_voicemail
from hailhq.core.agent_tools.registry import (
    all_tools,
    call_tools,
    unlisted_tool_names,
)
from hailhq.core.agent_tools.spec import Refusal, ToolContext


def _ctx(voicemail=None) -> ToolContext:
    return ToolContext(
        call_id=uuid.uuid4(),
        organization_id=uuid.uuid4(),
        api=None,
        hangup=None,
        send_dtmf=None,
        voicemail=voicemail,
    )


class _Handle:
    def __init__(self, answer: str | None = "recording") -> None:
        self.calls: list[tuple[bool, str | None]] = []
        self.answer = answer

    async def __call__(self, leave: bool, key: str | None) -> str | None:
        self.calls.append((leave, key))
        return self.answer


def test_every_call_tool_that_no_list_names() -> None:
    spec = reached_voicemail.SPEC
    assert spec in call_tools()
    assert spec not in all_tools()
    assert spec.on_every_call
    # Only a call with the voicebot's handle gets it: calls Hail places.
    assert spec.needs == frozenset({"voicemail"})
    assert spec.name in unlisted_tool_names()


async def test_refuses_without_the_handle() -> None:
    out = await reached_voicemail.SPEC.execute(_ctx(), {"leave_message": True})
    assert isinstance(out, Refusal)


async def test_needs_a_true_or_false_choice() -> None:
    handle = _Handle()
    for bad in ({}, {"leave_message": "yes"}, {"leave_message": 1}):
        out = await reached_voicemail.SPEC.execute(_ctx(handle), bad)
        assert isinstance(out, Refusal)
    assert handle.calls == []


async def test_passes_the_choice_and_a_checked_key() -> None:
    handle = _Handle()
    out = await reached_voicemail.SPEC.execute(
        _ctx(handle), {"leave_message": True, "key": " 4 "}
    )
    assert out == "recording"
    out = await reached_voicemail.SPEC.execute(
        _ctx(handle), {"leave_message": False, "key": ""}
    )
    assert handle.calls == [(True, "4"), (False, None)]


async def test_hang_up_ends_with_no_reply_turn() -> None:
    handle = _Handle(answer=None)
    out = await reached_voicemail.SPEC.execute(_ctx(handle), {"leave_message": False})
    assert out is None


async def test_rejects_a_key_that_cannot_be_pressed() -> None:
    handle = _Handle()
    for key in ("one", "9x", 9):
        out = await reached_voicemail.SPEC.execute(
            _ctx(handle), {"leave_message": True, "key": key}
        )
        assert isinstance(out, Refusal)
    assert handle.calls == []


def test_mailbox_rule_uses_the_tool_only_when_the_call_has_it() -> None:
    with_tool = prompts.build_voice_instructions(
        None, "outbound", tool_names=["end_call", "reached_voicemail"]
    )
    assert "Use reached_voicemail with leave_message true" in with_tool
    without = prompts.build_voice_instructions(
        None, "outbound", tool_names=["end_call"]
    )
    assert "reached_voicemail" not in without
    assert "voicemail box: no person will answer. Do not wait. Leave one" in without
    # Inbound calls have no mailbox rule at all.
    inbound = prompts.build_voice_instructions(None, "inbound")
    assert "reached_voicemail" not in inbound


def test_recording_note_says_what_the_message_holds() -> None:
    plain = prompts.voicemail_recording_note(introduced=False)
    assert plain.startswith("The voicemail box is recording now.")
    assert "never the number you called" in plain
    # A turn without tools: the call ends after it, no end_call to name.
    assert "end_call" not in plain
    assert "AI notice" not in plain
    told = prompts.voicemail_recording_note(introduced=True)
    assert "not a second notice" in told
