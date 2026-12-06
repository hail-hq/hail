"""Tools mark a run that did nothing with a Refusal, so the voicebot records
the tool call as ok false. The agent still gets the same sentence."""

from __future__ import annotations

import json
import uuid

from hailhq.core.agent_tools import (
    end_call,
    http_tool,
    send_email,
    send_sms,
    thread_history,
    zendesk,
)
from hailhq.core.agent_tools.read_email import read_inbox
from hailhq.core.agent_tools.spec import (
    NO_CALL,
    SPOKEN_FALLBACK,
    Refusal,
    ToolContext,
    api_answer,
    json_answer,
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
    # An answer without the flag is not taken as done, the fallback as the text.
    assert isinstance(api_answer({"spoken": "Sorry."}), Refusal)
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


def test_zendesk_lines_for_runs_that_did_nothing_are_refusals() -> None:
    for line in (
        zendesk.FAILED,
        zendesk.SIGN_IN_REFUSED,
        zendesk.SIGN_IN_REFUSED_READ,
        zendesk.UNSURE_USER,
        zendesk.UNSURE_USER_FIND,
        zendesk.UNSURE_USER_NOTE,
        zendesk.NOT_THEIRS,
        zendesk.CLOSED,
        zendesk.UNVERIFIED_SENDER,
        zendesk.UNKNOWN_PERSON,
        zendesk.REFUSED_NOTE,
        zendesk.REFUSED_TICKET,
    ):
        assert isinstance(line, Refusal)
    # Runs that may have worked, or found nothing, are not refusals.
    for line in (
        zendesk.MAYBE_OPENED,
        zendesk.MAYBE_NOTED,
        zendesk.NO_TICKETS,
        zendesk.NO_USER,
    ):
        assert not isinstance(line, Refusal)


class _Inbox:
    def __init__(self, answer: dict) -> None:
        self.answer = answer

    async def post(self, _path: str, _payload: dict) -> dict:
        return dict(self.answer)


async def test_a_denied_inbox_read_is_a_refusal() -> None:
    denied = await read_inbox(
        _Inbox({"spoken": "This email conversation is not available."}), "/x", {}, {}
    )
    assert isinstance(denied, Refusal)
    found = await read_inbox(
        _Inbox({"emails": [], "spoken": "No emails match."}), "/x", {}, {}
    )
    assert not isinstance(found, Refusal)


def test_json_answer_marks_a_bare_sentence_or_a_no_as_a_refusal() -> None:
    assert isinstance(json_answer({"spoken": "Text access is closed."}), Refusal)
    assert isinstance(json_answer({"ok": False, "spoken": "No."}), Refusal)
    assert isinstance(json_answer({}), Refusal)
    for done in (
        {"ok": True, "spoken": "No new texts."},
        {"texts": [], "spoken": "None."},
    ):
        answer = json_answer(done)
        assert not isinstance(answer, Refusal)
        assert answer == json.dumps(done)


def test_a_message_not_in_the_thread_is_a_refusal() -> None:
    assert isinstance(thread_history._NOT_FOUND, Refusal)
