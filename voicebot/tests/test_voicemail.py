"""Voicemail on calls Hail places: the quiet after the tone, the key a menu
names, the AI notice, and the prompts that send the agent here."""

from __future__ import annotations

from uuid import UUID

from hailhq.core.call_end_reasons import CallEndReason
from hailhq.voicebot import voicemail as voicemail_mod
from hailhq.voicebot.agent import make_agent_hangup
from hailhq.voicebot.amd import (
    IVR_NAVIGATION_INSTRUCTIONS,
    ivr_navigation_instructions,
    voicemail_reached_instructions,
)
from hailhq.voicebot.voicemail import Voicemail, wait_for_quiet

from ._fakes import FakeJobContext

CALL_ID = UUID("11111111-2222-3333-4444-555555555501")


class _Clock:
    """A fake monotonic clock that ``sleep`` moves forward."""

    def __init__(self) -> None:
        self.now = 0.0

    def __call__(self) -> float:
        return self.now

    async def sleep(self, seconds: float) -> None:
        self.now += seconds


async def test_quiet_wait_returns_after_the_threshold_of_silence() -> None:
    clock = _Clock()
    await wait_for_quiet(lambda: False, 1.5, clock=clock, sleep=clock.sleep)
    assert 1.5 <= clock.now < 1.7


async def test_speech_after_the_key_starts_the_quiet_count_over() -> None:
    # A second recorded prompt ("record your message after the tone") plays
    # for two seconds after the key; the count starts when it stops.
    clock = _Clock()
    await wait_for_quiet(
        lambda: 0.4 <= clock.now < 2.4, 1.5, clock=clock, sleep=clock.sleep
    )
    # Polled every 0.1 s: the last speech is seen at 2.3 s at the latest.
    assert 3.7 <= clock.now < 4.1


class _Line:
    """Records what the handle does, in order."""

    def __init__(self, notice: str | None = "Hi, this is an AI assistant.") -> None:
        self.events: list[str] = []
        self._notice = notice

    async def send_dtmf(self, digit: str) -> None:
        self.events.append(f"key {digit}")

    async def leave_menu(self) -> None:
        self.events.append("menu closed")

    async def say(self, text: str) -> None:
        self.events.append(f"say {text}")

    def notice(self) -> str | None:
        return self._notice

    async def hang_up(self) -> None:
        self.events.append("hang up")

    def mark_left(self) -> None:
        self.events.append("marked")


def _handle(line: _Line) -> Voicemail:
    return Voicemail(
        call_id=CALL_ID,
        speaking=lambda: False,
        send_dtmf=line.send_dtmf,
        leave_menu=line.leave_menu,
        say=line.say,
        notice=line.notice,
        hang_up=line.hang_up,
        mark_left=line.mark_left,
    )


async def _no_wait(_speaking, *_args, **_kwargs) -> None:
    return None


async def test_no_message_hangs_up_and_stays_silent(monkeypatch) -> None:
    monkeypatch.setattr(voicemail_mod, "wait_for_quiet", _no_wait)
    line = _Line()
    handle = _handle(line)
    assert await handle(False, "3") is None
    assert line.events == ["hang up"]
    assert handle.decided and handle.waiting


async def test_message_presses_the_key_waits_then_says_the_notice(
    monkeypatch,
) -> None:
    waited: list[str] = []

    async def wait(_speaking, *_args, **_kwargs) -> None:
        waited.append("quiet")
        line.events.append("quiet")

    monkeypatch.setattr(voicemail_mod, "wait_for_quiet", wait)
    line = _Line()
    handle = _handle(line)
    note = await handle(True, "62")
    assert line.events == [
        "menu closed",
        "key 6",
        "key 2",
        "quiet",
        "marked",
        "say Hi, this is an AI assistant.",
    ]
    assert note is not None and note.startswith("The voicemail box is recording")
    assert "do not say it again" in note
    assert not handle.waiting
    # The first choice stands: a second one does nothing.
    assert await handle(False, None) is None
    assert "hang up" not in line.events


async def test_after_the_greeting_the_notice_is_not_said_again(monkeypatch) -> None:
    monkeypatch.setattr(voicemail_mod, "wait_for_quiet", _no_wait)
    line = _Line()
    handle = _handle(line)
    handle.introduced = True
    note = await handle(True, None)
    assert line.events == ["menu closed", "marked"]
    assert note is not None and "AI notice" not in note


async def test_without_a_notice_nothing_is_said(monkeypatch) -> None:
    monkeypatch.setattr(voicemail_mod, "wait_for_quiet", _no_wait)
    line = _Line(notice=None)
    note = await _handle(line)(True, None)
    assert [e for e in line.events if e.startswith("say")] == []
    assert note is not None and "AI notice" not in note


async def test_a_left_message_ends_as_voicemail_reached() -> None:
    captured: dict[str, str | None] = {
        "status": None,
        "end_reason": CallEndReason.VOICEMAIL_REACHED.value,
    }
    ctx = FakeJobContext()
    await make_agent_hangup(ctx, captured)()  # type: ignore[arg-type]
    assert captured["end_reason"] == CallEndReason.VOICEMAIL_REACHED.value
    assert captured["status"] is None


def test_menu_prompt_sends_message_options_to_the_tool() -> None:
    # A carrier menu in another language: the rule is about the option, not
    # its words.
    menu = "Para dejar un mensaje, pulse 3 y espere el tono."
    text = ivr_navigation_instructions(
        menu, ["send_dtmf", "end_call", "reached_voicemail"]
    )
    assert menu in text
    assert "never press it with send_dtmf" in text
    assert "leave_message true only when the Caller instructions say" in text
    # A call without the tool keeps the plain menu prompt.
    plain = ivr_navigation_instructions(menu, ["send_dtmf", "end_call"])
    assert "reached_voicemail" not in plain
    assert "  " not in plain
    assert "reached_voicemail" in IVR_NAVIGATION_INSTRUCTIONS


def test_voicemail_turn_prompt_quotes_the_greeting() -> None:
    greeting = "Northgate Dental. Leave your name and number after the beep."
    text = voicemail_reached_instructions(greeting)
    assert greeting in text
    assert "Use reached_voicemail now." in text
    assert "not captured" in voicemail_reached_instructions(None)
