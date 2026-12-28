"""send_dtmf: RFC 4733 codes, validation, ordering, and missing handle."""

from __future__ import annotations

import uuid

import pytest
from hailhq.core.agent_tools import reached_voicemail
from hailhq.core.agent_tools.send_dtmf import (
    DTMF_CODES,
    KEYPAD_TOOLS,
    MAX_DIGITS,
    PRESS_CUT_SHORT,
    PRESS_FAILED,
    SPEC,
    key_count,
    normalize_digits,
)
from hailhq.core.agent_tools.spec import Refusal, ToolContext


@pytest.fixture(autouse=True)
def _no_pacing(monkeypatch):
    """Collapse the 0.3s inter-digit delay so the suite stays fast."""
    import hailhq.core.agent_tools.send_dtmf as mod

    monkeypatch.setattr(mod, "DIGIT_DELAY_SECONDS", 0)


def _ctx(send_dtmf):
    return ToolContext(
        call_id=uuid.uuid4(),
        organization_id=uuid.uuid4(),
        api=None,
        hangup=None,
        send_dtmf=send_dtmf,
    )


def test_rfc4733_code_mapping() -> None:
    expected = {
        "0": 0,
        "1": 1,
        "2": 2,
        "3": 3,
        "4": 4,
        "5": 5,
        "6": 6,
        "7": 7,
        "8": 8,
        "9": 9,
        "*": 10,
        "#": 11,
        "A": 12,
        "B": 13,
        "C": 14,
        "D": 15,
    }
    assert DTMF_CODES == expected


@pytest.mark.parametrize(
    "raw,expected",
    [
        ("123#", "123#"),
        ("*0", "*0"),
        ("  42  ", "42"),
        ("abcd", "ABCD"),
    ],
)
def test_normalize_accepts_legal_digits(raw: str, expected: str) -> None:
    assert normalize_digits(raw) == expected


@pytest.mark.parametrize(
    "raw",
    [
        "",
        "   ",
        "12 34",
        "1,2",
        "hello",
        "1" * (MAX_DIGITS + 1),
        None,
        123,
    ],
)
def test_normalize_rejects_illegal_input(raw: object) -> None:
    assert normalize_digits(raw) is None


async def test_publishes_digits_in_order() -> None:
    pressed: list[str] = []

    async def _send(digit: str) -> None:
        pressed.append(digit)

    spoken = await SPEC.execute(_ctx(_send), {"digits": "4321#"})

    assert pressed == ["4", "3", "2", "1", "#"]
    assert isinstance(spoken, str) and spoken
    # A press that went out is not a refusal: the call event says ok.
    assert not isinstance(spoken, Refusal)


async def test_lowercase_letters_are_upcased_before_publishing() -> None:
    pressed: list[str] = []

    async def _send(digit: str) -> None:
        pressed.append(digit)

    await SPEC.execute(_ctx(_send), {"digits": "a*d"})

    assert pressed == ["A", "*", "D"]


@pytest.mark.parametrize("digits", ["", "12 34", "1" * (MAX_DIGITS + 1), None])
async def test_rejects_return_speakable_text_without_publishing(digits: object) -> None:
    pressed: list[str] = []

    async def _send(digit: str) -> None:  # pragma: no cover — must not run
        pressed.append(digit)

    spoken = await SPEC.execute(_ctx(_send), {"digits": digits})

    assert pressed == []
    assert isinstance(spoken, str) and spoken
    # Nothing was pressed: the call event records ok false.
    assert isinstance(spoken, Refusal)
    # A speakable sentence, not a stack trace or a schema error.
    assert "Error" not in spoken and "Traceback" not in spoken


async def test_missing_handle_returns_speakable_line() -> None:
    spoken = await SPEC.execute(_ctx(None), {"digits": "1"})
    assert isinstance(spoken, str) and spoken
    assert isinstance(spoken, Refusal)


async def test_is_available_is_unconditional() -> None:
    assert await SPEC.is_available(uuid.uuid4(), None) is True  # type: ignore[arg-type]


@pytest.mark.parametrize("digits", ["448812#", "44A8812", 448812, "448812-x"])
async def test_logs_never_hold_the_digits(
    digits: object, caplog: pytest.LogCaptureFixture
) -> None:
    """A key press can be an account number: logs keep only its length, on a
    press that went out and on a rejected argument (a number, or a string
    with a key the tool refuses)."""

    async def _send(digit: str) -> None:
        pass

    with caplog.at_level("DEBUG", logger="hailhq.core.agent_tools"):
        ctx = _ctx(_send)
        await SPEC.execute(ctx, {"digits": digits})

    assert caplog.records
    # The call id is random and can hold the same four characters.
    assert "8812" not in caplog.text.replace(str(ctx.call_id), "")


@pytest.mark.parametrize(
    "args,count",
    [
        ({"digits": "448812#"}, 7),
        ({"digits": "1"}, 1),
        ({"events": ["4", "4", "8"]}, 3),
        # Refused or malformed: nothing was pressed.
        ({"digits": "hello"}, 0),
        ({"key": "2"}, 1),
        ({"key": "hello"}, 0),
        ({"digits": 2}, 0),
        ({"events": ["4", "x"]}, 0),
        ("448812", 0),
        (448812, 0),
        ({}, 0),
    ],
)
def test_key_count_never_returns_the_keys(args: object, count: int) -> None:
    assert key_count(args) == count


def test_keypad_tools_cover_hail_and_livekit() -> None:
    assert KEYPAD_TOOLS == {"send_dtmf", "send_dtmf_events", reached_voicemail.NAME}


async def test_a_failed_press_is_a_refusal_without_the_keys(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A press that does not go out answers as a refusal, so the call event
    says ok false, and neither the answer nor the log holds a key."""

    async def _broken(digit: str) -> None:
        raise RuntimeError(f"publish failed for {digit}")

    with caplog.at_level("DEBUG", logger="hailhq.core.agent_tools"):
        ctx = _ctx(_broken)
        answer = await SPEC.execute(ctx, {"digits": "448812"})

    assert isinstance(answer, Refusal)
    assert "8812" not in answer
    assert "8812" not in caplog.text.replace(str(ctx.call_id), "")


@pytest.mark.parametrize("sent,answer", [(0, PRESS_FAILED), (2, PRESS_CUT_SHORT)])
async def test_a_press_cut_short_says_some_keys_went_out(
    sent: int, answer: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """After a press that stops part way, the menu holds the first keys: the
    answer must not read as if none went out, or the model keys in all of
    them again."""
    monkeypatch.setattr("hailhq.core.agent_tools.send_dtmf.DIGIT_DELAY_SECONDS", 0)
    pressed: list[str] = []

    async def _send(digit: str) -> None:
        if len(pressed) == sent:
            raise RuntimeError("line lost")
        pressed.append(digit)

    result = await SPEC.execute(_ctx(_send), {"digits": "4488"})
    assert isinstance(result, Refusal)
    assert result == answer
