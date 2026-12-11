"""Tools mark a run that did nothing with a Refusal, so the voicebot records
the tool call as ok false. The agent still gets the same sentence."""

from __future__ import annotations

import json
import uuid

import pytest
from hailhq.core.agent_tools import (
    end_call,
    extend_call,
    http_tool,
    send_email,
    send_sms,
    thread_history,
    wait_for_other_party,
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


class _Limit:
    """A call time limit as the voicebot keeps it."""

    def __init__(self, seconds: int = 300, blocked: str | None = None) -> None:
        self.limit_seconds = seconds
        self.state = blocked
        # Set by the fake API: the goodbye starts while the request runs.
        self.ending_after_post = False

    def seconds_left(self) -> float:
        return 120.0

    def blocked(self) -> str | None:
        return self.state

    def set_limit(self, seconds: int) -> None:
        self.limit_seconds = max(self.limit_seconds, seconds)


class _ExtendApi:
    def __init__(self, answer: dict, limit: _Limit | None = None) -> None:
        self.answer = answer
        self.limit = limit

    async def post(self, _path: str, _payload: dict) -> dict:
        if self.limit is not None and self.limit.ending_after_post:
            self.limit.state = "ending"
        return dict(self.answer)


async def _extend(limit, api, minutes=5) -> str:
    ctx = _ctx(api=api, time_limit=limit)
    return await extend_call.SPEC.execute(ctx, {"minutes": minutes})


@pytest.mark.parametrize("blocked", ["ending", "handover", "transferred", "other"])
async def test_extend_call_refuses_when_time_cannot_be_added(blocked) -> None:
    out = await _extend(_Limit(blocked=blocked), _ExtendApi({"ok": True}))
    assert isinstance(out, Refusal)


async def test_extend_call_refuses_without_a_limit_or_bad_minutes() -> None:
    assert isinstance(await _extend(None, _ExtendApi({"ok": True})), Refusal)
    assert isinstance(await _extend(_Limit(), None), Refusal)
    bad = await _extend(_Limit(), _ExtendApi({"ok": True}), minutes=0)
    assert isinstance(bad, Refusal)


@pytest.mark.parametrize(
    "answer",
    [
        {"ok": False, "reason": "max_total", "max_duration_seconds": 300},
        {"ok": False, "reason": "balance", "max_duration_seconds": 300},
        {"ok": False, "reason": "unknown"},
        # The API said yes but the limit did not grow.
        {"ok": True, "max_duration_seconds": 300},
    ],
)
async def test_extend_call_refuses_when_the_api_adds_no_time(answer) -> None:
    limit = _Limit()
    out = await _extend(limit, _ExtendApi(answer))
    assert isinstance(out, Refusal)
    assert limit.limit_seconds == 300


async def test_extend_call_that_added_time_is_not_a_refusal() -> None:
    limit = _Limit()
    out = await _extend(limit, _ExtendApi({"ok": True, "max_duration_seconds": 600}))
    assert out.startswith("Added") and not isinstance(out, Refusal)


async def test_extend_call_ending_meanwhile_is_a_refusal_only_if_nothing_was_added():
    nothing = _Limit()
    nothing.ending_after_post = True
    out = await _extend(nothing, _ExtendApi({"ok": False}, nothing))
    assert out == "The call is already ending." and isinstance(out, Refusal)

    # The API added billed minutes before the goodbye started: it worked.
    added = _Limit()
    added.ending_after_post = True
    out = await _extend(
        added, _ExtendApi({"ok": True, "max_duration_seconds": 600}, added)
    )
    assert out == "The call is already ending." and type(out) is str


def test_extend_call_refusal_lines_are_refusals() -> None:
    for line in (
        extend_call._UNAVAILABLE,
        extend_call._ENDING,
        extend_call._REFUSED,
        *extend_call._REFUSALS.values(),
    ):
        assert isinstance(line, Refusal)


async def test_a_hold_a_phone_menu_blocks_is_a_refusal():
    async def no_hold() -> bool:
        return False

    result = await wait_for_other_party.SPEC.execute(_ctx(hold=no_hold), {})
    assert isinstance(result, Refusal)
