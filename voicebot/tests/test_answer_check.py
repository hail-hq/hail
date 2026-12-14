"""The call flow answer check: press 1 and detect, and holding legs apart."""

from __future__ import annotations

import asyncio
import uuid
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from hailhq.voicebot import answer_check, recording
from hailhq.voicebot.spoken_lines import spoken_lines
from livekit.agents.voice.amd import AMDCategory

from ._fakes import FakeJobContext

CALL_ID = uuid.uuid4()
LEG = f"fwd-{CALL_ID}-1"
OTHER = f"fwd-{CALL_ID}-2"
CALLER = "sip_caller"


class SayingAudio:
    """``LegAudio.say_to_leg`` that records what each leg heard."""

    def __init__(self, *, on_say=None) -> None:
        self.said: list[tuple[str, str]] = []
        self.on_say = on_say

    async def say_to_leg(self, leg, text, language, seconds) -> None:
        self.said.append((leg, text))
        if self.on_say is not None:
            self.on_say(leg, text)
        await asyncio.sleep(0)


def _dtmf(identity: str, digit: str = "1"):
    return SimpleNamespace(
        digit=digit, code=1, participant=SimpleNamespace(identity=identity)
    )


async def test_press_1_connects_on_1_from_that_leg():
    ctx = FakeJobContext()
    audio = SayingAudio(
        on_say=lambda leg, _t: ctx.room.emit("sip_dtmf_received", _dtmf(leg))
    )
    ok = await answer_check.press_1(
        ctx.room,
        audio,
        LEG,
        caller_e164="+15555550100",
        language="en",
        recording=False,
        seconds=2,
    )
    assert ok is True
    assert ctx.room.handlers.get("sip_dtmf_received") == []


async def test_press_1_ignores_1_from_another_leg():
    ctx = FakeJobContext()
    audio = SayingAudio(
        on_say=lambda _l, _t: ctx.room.emit("sip_dtmf_received", _dtmf(OTHER))
    )
    ok = await answer_check.press_1(
        ctx.room,
        audio,
        LEG,
        caller_e164="+15555550100",
        language="en",
        recording=False,
        seconds=0.2,
    )
    assert ok is False


async def test_press_1_ignores_other_keys():
    ctx = FakeJobContext()
    audio = SayingAudio(
        on_say=lambda leg, _t: ctx.room.emit("sip_dtmf_received", _dtmf(leg, "2"))
    )
    assert not await answer_check.press_1(
        ctx.room,
        audio,
        LEG,
        caller_e164=None,
        language="en",
        recording=False,
        seconds=0.2,
    )


async def test_press_1_no_key_in_time_is_false():
    ctx = FakeJobContext()
    started = asyncio.get_running_loop().time()
    ok = await answer_check.press_1(
        ctx.room,
        SayingAudio(),
        LEG,
        caller_e164="+15555550100",
        language="en",
        recording=False,
        seconds=0.3,
    )
    assert ok is False
    assert asyncio.get_running_loop().time() - started >= 0.25


async def test_press_1_time_starts_after_the_first_prompt():
    # A long notice and prompt (a slow language, a long caller number) used
    # to eat the time to press: the key now counts for ``seconds`` after
    # the first prompt ends.
    ctx = FakeJobContext()

    class SlowPrompt(SayingAudio):
        async def say_to_leg(self, leg, text, language, seconds) -> None:
            self.said.append((leg, text))
            if len(self.said) == 1:
                await asyncio.sleep(0.3)
                asyncio.get_running_loop().call_later(
                    0.15, ctx.room.emit, "sip_dtmf_received", _dtmf(leg)
                )

    ok = await answer_check.press_1(
        ctx.room,
        SlowPrompt(),
        LEG,
        caller_e164="+15555550100",
        language="en",
        recording=False,
        seconds=0.2,
        prompt_seconds=1,
    )
    assert ok is True


async def test_press_1_first_prompt_is_cut_at_prompt_seconds():
    ctx = FakeJobContext()
    limits: list[float] = []

    class Stuck(SayingAudio):
        async def say_to_leg(self, leg, text, language, seconds) -> None:
            limits.append(seconds)
            self.said.append((leg, text))
            if len(self.said) == 1:
                await asyncio.sleep(seconds)

    started = asyncio.get_running_loop().time()
    ok = await answer_check.press_1(
        ctx.room,
        Stuck(),
        LEG,
        caller_e164="+15555550100",
        language="en",
        recording=False,
        seconds=0.1,
        prompt_seconds=0.2,
    )
    assert ok is False
    assert limits[0] <= 0.2
    assert asyncio.get_running_loop().time() - started < 0.6


async def test_press_1_says_prompt_twice_at_most():
    ctx = FakeJobContext()
    audio = SayingAudio()
    await answer_check.press_1(
        ctx.room,
        audio,
        LEG,
        caller_e164="+15555550100",
        language="en",
        recording=False,
        seconds=0.2,
    )
    prompt = "Call from 1 5 5 5 5 5 5 0 1 0 0. Press 1 to take it."
    assert audio.said == [(LEG, prompt), (LEG, prompt)]


async def test_press_1_says_recording_notice_first_when_recording():
    ctx = FakeJobContext()
    audio = SayingAudio()
    await answer_check.press_1(
        ctx.room,
        audio,
        LEG,
        caller_e164="+15555550100",
        language="en",
        recording=True,
        seconds=0.2,
    )
    texts = [text for _, text in audio.said]
    assert texts[0] == "This call is recorded."
    assert texts.count("This call is recorded.") == 1
    assert len(texts) == 3


async def test_hidden_caller_said_as_hidden_number():
    ctx = FakeJobContext()
    audio = SayingAudio()
    await answer_check.press_1(
        ctx.room,
        audio,
        LEG,
        caller_e164="anonymous",
        language="de",
        recording=False,
        seconds=0.1,
    )
    lines = spoken_lines("de")
    assert audio.said[0][1] == lines.answer_check_prompt.format(
        caller=lines.hidden_caller
    )


async def test_press_1_after_hangup_is_false():
    ctx = FakeJobContext()

    def _press_then_leave(leg, _text):
        ctx.room.emit("participant_disconnected", SimpleNamespace(identity=leg))

    ok = await answer_check.press_1(
        ctx.room,
        SayingAudio(on_say=_press_then_leave),
        LEG,
        caller_e164=None,
        language="en",
        recording=False,
        seconds=5,
    )
    assert ok is False


async def test_press_1_hold_error_is_raised():
    class Refused(SayingAudio):
        async def say_to_leg(self, *args) -> None:
            raise answer_check.HoldError(LEG)

    ctx = FakeJobContext()
    with pytest.raises(answer_check.HoldError):
        await answer_check.press_1(
            ctx.room,
            Refused(),
            LEG,
            caller_e164=None,
            language="en",
            recording=False,
            seconds=5,
        )


# --- holding legs apart -------------------------------------------------------


def _participant(identity: str, *sids: str):
    return SimpleNamespace(
        identity=identity, track_publications={sid: object() for sid in sids}
    )


def _subs(ctx) -> list[tuple[str, tuple[str, ...], bool]]:
    return [
        (c.args[0].identity, tuple(c.args[0].track_sids), c.args[0].subscribe)
        for c in ctx.api.room.update_subscriptions.call_args_list
    ]


def _has(subs, identity, sid, on) -> bool:
    return any(i == identity and sid in sids and o == on for i, sids, o in subs)


def _audio(ctx) -> answer_check.LegAudio:
    ctx.room.remote_participants[CALLER] = _participant(CALLER, "TR_caller")
    return answer_check.LegAudio(
        ctx, CALL_ID, CALLER, lambda identity: identity.startswith("fwd-")
    )


async def test_caller_not_joined_before_key():
    ctx = FakeJobContext()
    audio = _audio(ctx)
    ctx.room.remote_participants[LEG] = _participant(LEG, "TR_leg")
    await audio.hold_apart(LEG)
    subs = _subs(ctx)
    # The leg stops hearing the caller; the caller stops hearing the leg.
    assert _has(subs, LEG, "TR_caller", False)
    assert _has(subs, CALLER, "TR_leg", False)
    assert not any(on for _, _, on in subs)
    await audio.join(LEG)
    subs = _subs(ctx)
    assert _has(subs, LEG, "TR_caller", True)
    assert _has(subs, CALLER, "TR_leg", True)


async def test_two_legs_never_hear_each_other():
    ctx = FakeJobContext()
    audio = _audio(ctx)
    ctx.room.remote_participants[LEG] = _participant(LEG, "TR_leg")
    ctx.room.remote_participants[OTHER] = _participant(OTHER, "TR_other")
    await audio.hold_apart(LEG)
    await audio.hold_apart(OTHER)
    subs = _subs(ctx)
    assert _has(subs, OTHER, "TR_leg", False)
    assert _has(subs, LEG, "TR_other", False)


async def test_track_published_later_stays_apart():
    ctx = FakeJobContext()
    audio = _audio(ctx)
    audio.watch()
    ctx.room.remote_participants[LEG] = _participant(LEG)
    # The leg joins (INVITE accepted): held apart at once.
    ctx.room.emit("participant_connected", ctx.room.remote_participants[LEG])
    await asyncio.sleep(0)
    assert LEG in audio.held
    # Its audio arrives at pickup: the caller is taken off it.
    ctx.room.emit(
        "track_published",
        SimpleNamespace(sid="TR_leg_late"),
        ctx.room.remote_participants[LEG],
    )
    await asyncio.sleep(0)
    assert (CALLER, ("TR_leg_late",), False) in _subs(ctx)
    # A new caller track is kept from the held leg too.
    ctx.room.emit(
        "track_published",
        SimpleNamespace(sid="TR_caller_2"),
        ctx.room.remote_participants[CALLER],
    )
    await asyncio.sleep(0)
    assert (LEG, ("TR_caller_2",), False) in _subs(ctx)
    await audio.aclose()


async def test_refused_subscription_raises_hold_error():
    ctx = FakeJobContext()
    audio = _audio(ctx)
    ctx.room.remote_participants[LEG] = _participant(LEG, "TR_leg")
    ctx.api.room.update_subscriptions.side_effect = RuntimeError("down")
    with pytest.raises(answer_check.HoldError):
        await audio.hold_apart(LEG)


async def test_held_leg_does_not_hear_shared_local_track():
    ctx = FakeJobContext()
    audio = _audio(ctx)
    ctx.room.remote_participants[LEG] = _participant(LEG, "TR_leg")
    await audio.hold_apart(LEG)
    # FakeLocalParticipant publishes TR_audio (the agent's voice).
    [leg_off] = [s for i, s, on in _subs(ctx) if i == LEG and not on]
    assert "TR_audio" in leg_off


async def test_recording_leaves_a_leg_out_until_it_is_joined():
    """The ring tells the call's recording which legs to leave out: each leg
    it dialed or saw, from its first frame until it is joined (after the
    notice). Nobody else, also while the ring is still open."""
    ctx = FakeJobContext()
    audio = _audio(ctx)
    audio.expect(LEG)
    assert recording._left_out(ctx.room, LEG)  # dialed, not in the room yet
    ctx.room.remote_participants[LEG] = _participant(LEG, "TR_leg")
    await audio.hold_apart(LEG)
    assert recording._left_out(ctx.room, LEG)
    assert not recording._left_out(ctx.room, CALLER)
    # A leg this ring never dialed nor saw: not its to leave out.
    assert not recording._left_out(ctx.room, OTHER)
    await audio.join(LEG)
    assert not recording._left_out(ctx.room, LEG)
    await audio.aclose()


async def test_a_prompt_to_a_leg_is_left_out_of_the_recording():
    ctx = FakeJobContext()
    audio = _audio(ctx)
    ctx.room.remote_participants[LEG] = _participant(LEG, "TR_leg")
    published = iter(["TR_prompt", "TR_ringback"])

    async def publish_track(_track, _options):
        return SimpleNamespace(sid=next(published))

    ctx.room.local_participant.publish_track = publish_track
    ctx.room.local_participant.unpublish_track = AsyncMock()
    prompt = await audio._publish_private(LEG, "prompt", 24_000)
    ringback = await audio._publish_private(CALLER, "ringback", 24_000)
    assert recording._leg_track(ctx.room, prompt)
    assert not recording._leg_track(ctx.room, ringback)
    await audio.aclose()


def test_ringback_has_tone_and_silence():
    on = answer_check.ringback_samples(0, 960)
    off = answer_check.ringback_samples(int(3 * answer_check.SAMPLE_RATE), 960)
    assert max(abs(v) for v in on) > 1000
    assert max(abs(v) for v in off) == 0


# --- detect -------------------------------------------------------------------


class _Model:
    async def aclose(self) -> None:
        pass


@pytest.fixture
def leg_models(monkeypatch):
    monkeypatch.setattr(
        answer_check, "build_leg_classifier", lambda *_a: (_Model(), _Model())
    )

    class _Audio:
        def __init__(self, *a, **k) -> None:
            pass

        def start(self) -> None:
            pass

        async def stop(self) -> None:
            pass

        def frame(self):
            return object()

        async def aclose(self) -> None:
            pass

    monkeypatch.setattr(answer_check, "PickupAudio", _Audio)


def _classify(monkeypatch, result=None, error=None):
    async def _fake(*_a, **_k):
        if error is not None:
            raise error
        return result

    monkeypatch.setattr(answer_check, "transcribe_and_classify", _fake)


async def _detect(ctx):
    return await answer_check.detect(
        ctx.room, CALL_ID, LEG, org_cfgs=None, language="en", seconds=0
    )


async def test_detect_machine(monkeypatch, leg_models):
    for category in (AMDCategory.MACHINE_VM, AMDCategory.MACHINE_IVR):
        _classify(monkeypatch, ("leave a message after the tone", category))
        assert await _detect(FakeJobContext()) == "machine"


async def test_detect_person(monkeypatch, leg_models):
    _classify(monkeypatch, ("hello?", AMDCategory.HUMAN))
    assert await _detect(FakeJobContext()) == "person"


async def test_detect_no_verdict_on_error(monkeypatch, leg_models):
    _classify(monkeypatch, error=RuntimeError("provider down"))
    assert await _detect(FakeJobContext()) == "no_verdict"
    _classify(monkeypatch, ("", None))
    assert await _detect(FakeJobContext()) == "no_verdict"


async def test_detect_no_models_is_no_verdict(monkeypatch):
    monkeypatch.setattr(answer_check, "build_leg_classifier", lambda *_a: None)
    assert await _detect(FakeJobContext()) == "no_verdict"


# --- track permissions --------------------------------------------------------


def _publishing(ctx, *sids: str):
    published = iter(sids)
    order: list[str] = []
    local = ctx.room.local_participant

    async def publish_track(_track, _options):
        sid = next(published)
        order.append(f"publish {sid}")
        local.track_publications[sid] = object()
        return SimpleNamespace(sid=sid)

    async def unpublish_track(sid):
        local.track_publications.pop(sid, None)

    record = local.set_track_subscription_permissions

    def set_permissions(**kw):
        order.append("permissions")
        record(**kw)

    local.publish_track = publish_track
    local.unpublish_track = unpublish_track
    local.set_track_subscription_permissions = set_permissions
    return order


async def test_a_prompt_is_denied_to_the_caller_before_it_is_published():
    # The phone bridge subscribes the caller to every new track, so the
    # server must refuse it the prompt from the first frame.
    ctx = FakeJobContext()
    audio = _audio(ctx)
    ctx.room.remote_participants[LEG] = _participant(LEG, "TR_leg")
    order = _publishing(ctx, "TR_prompt")
    await audio.hold_apart(LEG)
    sid = await audio._publish_private(LEG, "prompt", 24_000)
    assert order.index("permissions") < order.index("publish TR_prompt")
    allow_all, allowed = ctx.room.local_participant.permissions[-1]
    assert allow_all is False
    assert allowed[LEG] == [sid]
    assert sid not in allowed[CALLER]
    assert "TR_audio" in allowed[CALLER]


async def test_a_held_leg_is_denied_the_agent_voice():
    ctx = FakeJobContext()
    audio = _audio(ctx)
    ctx.room.remote_participants[LEG] = _participant(LEG, "TR_leg")
    await audio.hold_apart(LEG)
    allow_all, allowed = ctx.room.local_participant.permissions[-1]
    assert allow_all is False
    assert allowed[LEG] == []
    assert "TR_audio" in allowed[CALLER]
    await audio.join(LEG)
    # Nobody held and nothing private: everyone may hear the agent again.
    assert ctx.room.local_participant.permissions[-1] == (True, {})


async def test_a_leg_that_joins_the_room_is_denied_at_once():
    ctx = FakeJobContext()
    audio = _audio(ctx)
    audio.watch()
    ctx.room.remote_participants[LEG] = _participant(LEG)
    ctx.room.emit("participant_connected", ctx.room.remote_participants[LEG])
    _, allowed = ctx.room.local_participant.permissions[-1]
    assert allowed[LEG] == []
    await audio.aclose()


async def test_the_end_of_the_ring_lets_everyone_hear_the_agent():
    ctx = FakeJobContext()
    audio = _audio(ctx)
    ctx.room.remote_participants[LEG] = _participant(LEG, "TR_leg")
    _publishing(ctx, "TR_prompt", "TR_ringback")
    await audio.hold_apart(LEG)
    audio._prompt_tracks[LEG] = await audio._publish_private(LEG, "prompt", 24_000)
    await audio.aclose()
    assert ctx.room.local_participant.permissions[-1] == (True, {})


async def test_a_track_that_fails_to_unpublish_stays_private():
    ctx = FakeJobContext()
    audio = _audio(ctx)
    ctx.room.remote_participants[LEG] = _participant(LEG, "TR_leg")
    _publishing(ctx, "TR_prompt")
    sid = await audio._publish_private(LEG, "prompt", 24_000)
    ctx.room.local_participant.unpublish_track = AsyncMock(side_effect=RuntimeError)
    await audio._unpublish(sid)
    allow_all, allowed = ctx.room.local_participant.permissions[-1]
    assert allow_all is False
    assert sid not in allowed[CALLER]


async def test_the_end_of_the_ring_opens_the_room_after_a_failed_unpublish():
    # The stuck track is silent once its source closed; a closed room with
    # nothing left to refresh it would deny a later agent track to everyone.
    ctx = FakeJobContext()
    audio = _audio(ctx)
    ctx.room.remote_participants[LEG] = _participant(LEG, "TR_leg")
    _publishing(ctx, "TR_prompt")
    audio._prompt_tracks[LEG] = await audio._publish_private(LEG, "prompt", 24_000)
    ctx.room.local_participant.unpublish_track = AsyncMock(side_effect=RuntimeError)
    await audio.aclose()
    assert ctx.room.local_participant.permissions[-1] == (True, {})


async def test_refused_permissions_publish_no_private_track():
    ctx = FakeJobContext()
    audio = _audio(ctx)
    order = _publishing(ctx, "TR_prompt")

    def refuse(**_kw):
        raise RuntimeError("refused")

    ctx.room.local_participant.set_track_subscription_permissions = refuse
    with pytest.raises(answer_check.HoldError):
        await audio._publish_private(LEG, "prompt", 24_000)
    assert "publish TR_prompt" not in order


async def test_a_late_leg_hold_that_ends_keeps_a_ring_prompt_private():
    # A leg that picked up after its ring ended is held by its own
    # LegAudio while another ring runs: its end must not open that ring.
    ctx = FakeJobContext()
    ring = _audio(ctx)
    ctx.room.remote_participants[LEG] = _participant(LEG, "TR_leg")
    ctx.room.remote_participants[OTHER] = _participant(OTHER, "TR_other")
    _publishing(ctx, "TR_prompt")
    await ring.hold_apart(LEG)
    prompt = await ring._publish_private(LEG, "prompt", 24_000)
    async with answer_check.held_apart(ctx, CALL_ID, OTHER):
        _, allowed = ctx.room.local_participant.permissions[-1]
        assert allowed[OTHER] == []
        assert prompt not in allowed[CALLER]
    allow_all, allowed = ctx.room.local_participant.permissions[-1]
    assert allow_all is False
    assert prompt not in allowed[CALLER]
    assert allowed[LEG] == [prompt]
    ring._prompt_tracks[LEG] = prompt
    await ring.aclose()
    assert ctx.room.local_participant.permissions[-1] == (True, {})


async def test_a_prompt_is_not_shared_while_its_publish_is_in_flight():
    # LiveKit can emit ``local_track_published`` before ``publish_track``
    # returns: that refresh must not hand the new prompt to the caller.
    ctx = FakeJobContext()
    audio = _audio(ctx)
    audio.watch()
    ctx.room.remote_participants[LEG] = _participant(LEG, "TR_leg")
    local = ctx.room.local_participant
    _publishing(ctx, "TR_prompt")
    publish = local.publish_track

    async def publish_and_announce(track, options):
        publication = await publish(track, options)
        ctx.room.emit("local_track_published", publication, track)
        return publication

    local.publish_track = publish_and_announce
    await audio.hold_apart(LEG)
    sid = await audio._publish_private(LEG, "prompt", 24_000)
    for _allow_all, allowed in local.permissions:
        assert sid not in allowed.get(CALLER, [])
    await audio.aclose()


async def test_a_hold_that_ends_after_the_ring_does_not_close_the_room():
    ctx = FakeJobContext()
    audio = _audio(ctx)
    release = asyncio.Event()

    async def slow_hold() -> None:
        await release.wait()
        await audio.hold_apart(LEG)

    ctx.room.remote_participants[LEG] = _participant(LEG, "TR_leg")
    audio._spawn(LEG, slow_hold())
    closing = asyncio.ensure_future(audio.aclose())
    await asyncio.sleep(0)
    release.set()
    await closing
    assert ctx.room.local_participant.permissions[-1] == (True, {})
