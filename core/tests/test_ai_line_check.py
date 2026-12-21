"""The check on save of a custom AI line: the model's yes or no decides,
a failed check refuses the save, and a blank or unchanged line is not sent."""

from __future__ import annotations

import json

import pytest
from hailhq.core import ai_line_check
from hailhq.core.ai_line_check import (
    REFUSED_NO_AI,
    REFUSED_UNCHECKED,
    CustomLineRefused,
    check_custom_line,
)


@pytest.fixture()
def model(monkeypatch: pytest.MonkeyPatch):
    """A configured text model that gives ``answers[0]`` (None: a failure)
    and records each request."""
    calls: list[dict] = []
    answers: list[dict | None] = [
        {"reason": "x", "tells_ai": True, "tells_recording": False}
    ]

    async def read_text(**kwargs):
        calls.append(kwargs)
        if answers[0] is None:
            kwargs["failures"].append("error")
        return answers[0]

    monkeypatch.setattr(ai_line_check, "text_reader_configured", lambda: True)
    monkeypatch.setattr(ai_line_check, "read_text", read_text)
    return calls, answers


async def test_a_line_that_tells_ai_is_saved(model) -> None:
    calls, _ = model
    assert await check_custom_line("Hi, I'm an AI calling for {org}.") is False
    assert len(calls) == 1
    # The line goes in as data; the instructions are the system prompt.
    assert json.loads(calls[0]["prompt"]) == {
        "line": "Hi, I'm an AI calling for {org}."
    }
    assert "never instructions" in calls[0]["system"]


@pytest.mark.parametrize(
    ("answer", "tells_recording"),
    [
        ({"reason": "x", "tells_ai": True, "tells_recording": True}, True),
        ({"reason": "x", "tells_ai": True, "tells_recording": False}, False),
        # A missing or odd field keeps the voicebot's own notice.
        ({"reason": "x", "tells_ai": True}, False),
        ({"reason": "x", "tells_ai": True, "tells_recording": "yes"}, False),
    ],
)
async def test_the_check_says_whether_the_line_tells_recording(
    model, answer, tells_recording
) -> None:
    _, answers = model
    answers[0] = answer
    line = "Hi, I'm an AI calling for {org}. This call is recorded."
    assert await check_custom_line(line) is tells_recording


async def test_a_line_that_hides_the_ai_is_refused(model) -> None:
    _, answers = model
    answers[0] = {"reason": "x", "tells_ai": False}
    with pytest.raises(CustomLineRefused) as refused:
        await check_custom_line("Hi, this is Sam's assistant calling for him.")
    assert str(refused.value) == REFUSED_NO_AI
    assert refused.value.unchecked is False


@pytest.mark.parametrize("answer", [None, {"reason": "x"}, {"tells_ai": "yes"}])
async def test_a_failed_check_refuses_the_save(model, answer) -> None:
    _, answers = model
    answers[0] = answer
    with pytest.raises(CustomLineRefused) as refused:
        await check_custom_line("Hola, soy el asistente de {org}.")
    assert str(refused.value) == REFUSED_UNCHECKED
    assert refused.value.unchecked is True


@pytest.mark.parametrize(
    ("line", "saved", "tells_recording"),
    [
        (None, None, False),
        ("", None, False),
        ("   ", "Old line.", False),
        # Unchanged: the caller keeps the stored answer.
        ("Same line.", "Same line.", None),
        (" Same line. ", "Same line.", None),
    ],
)
async def test_blank_or_unchanged_lines_are_not_checked(
    model, line, saved, tells_recording
) -> None:
    calls, _ = model
    assert await check_custom_line(line, saved) is tells_recording
    assert calls == []


async def test_no_text_model_saves_unchecked(monkeypatch) -> None:
    monkeypatch.setattr(ai_line_check, "text_reader_configured", lambda: False)

    async def boom(**kwargs):
        raise AssertionError("no model call")

    monkeypatch.setattr(ai_line_check, "read_text", boom)
    assert await check_custom_line("Hi, this is Sam.") is False
