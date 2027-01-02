"""Adapt the core agent-tool registry to LiveKit function tools.

Per-call filtering: the dispatch metadata's ``tools`` list (None ⇒ all,
[] ⇒ only the tools every call keeps; the saved agent's HTTP tools and
integration_tools stay on with any list) then each spec's
per-org ``is_available`` check. Send tools
require HAIL_INTERNAL_SECRET (they call the API's internal agent routes);
without it only local/read-only tools remain.

A tool failure never kills the call: the wrapper catches everything and
returns a speakable apology to the LLM.
"""

from __future__ import annotations

import asyncio
import contextlib
import dataclasses
import logging
import math
import time
import weakref
from collections.abc import Awaitable, Callable
from typing import Any, TypeVar
from uuid import UUID

from hailhq.core.agent_tools import connected, reached_voicemail, transfer_call
from hailhq.core.agent_tools.client import AgentApiClient
from hailhq.core.agent_tools.http_tool import Conversation, load_http_tool_specs
from hailhq.core.agent_tools.registry import call_tools, integration_tool_names
from hailhq.core.agent_tools.spec import (
    SPOKEN_FALLBACK,
    Refusal,
    ToolContext,
    ToolSpec,
    fit_descriptions,
)
from hailhq.core.config import settings
from hailhq.core.db import session_scope
from hailhq.core.schemas import RESERVED_TOOL_NAMES
from hailhq.voicebot.attachment_reader import inspect_tool_file
from hailhq.voicebot.recovery import NOT_TO_A_RECORDING, finish_goodbye
from hailhq.voicebot.voicemail import Voicemail
from livekit.agents import StopResponse
from livekit.agents.llm import function_tool
from livekit.agents.voice import RunContext

logger = logging.getLogger("hailhq.voicebot")

SPOKEN_TOOL_FAILURE = SPOKEN_FALLBACK
# end_call's answer when the other party talked over the goodbye.
STILL_TALKING = (
    "They started talking during your goodbye, so the call is still open. "
    "Do not hang up: listen and answer them."
)
# The model called end_call without a word in the same step (right after
# another tool, for example): said before the call ends.
END_CALL_GOODBYE = (
    "The call ends by itself right after this line. If a person is on the "
    "line, say goodbye in the conversation's language, in one short, friendly "
    "sentence. Do not ask anything." + NOT_TO_A_RECORDING
)


# A tool still running after this many seconds of quiet (nobody speaking)
# gets one short line from the agent, so the caller does not wait in
# silence and ask whether anyone is there. Most tools answer well within it
# (a knowledge search in about 0.3 s); a send that checks the message and
# reaches a carrier or a help desk can take 2 to 5 s.
SLOW_TOOL_QUIET_SECONDS = 2.0
# The model's instruction for that line: it speaks in the call's language,
# in the agent's own voice and style. LiveKit's own filler (``with_filler``)
# plays a fixed text, and waits for an idle session, which a tool the reply
# waits on never leaves.
STILL_WORKING = (
    "A step you started for the person on the call is still running. In one"
    " short sentence, in the language of the call, tell them you are on it."
    " Do not say whether it worked, and do not ask anything."
)

# The answer to a caller who speaks while that step still runs ("Hello?
# Are you there?"): the step's own answer comes when it ends.
STILL_WORKING_ANSWER = (
    "The person spoke while a step you started for them is still running."
    " In one short sentence, in the language of the call, tell them you are"
    " still on it. Do not say whether it worked, do not ask anything, and do"
    " not answer anything else yet: the step's answer comes next. If they"
    " only said okay or thanks, say nothing."
)

_T = TypeVar("_T")


# Speech this long keeps the call open after a goodbye. A quick "bye" or "ok"
# over the goodbye is shorter; "What is that?" is longer.
KEEP_CALL_SPEECH_SECONDS = 1.0


class SpeechTracker:
    """When the other party talks (time.monotonic()), fed by the session's
    ``user_state_changed`` events."""

    def __init__(self) -> None:
        self._started: float | None = None
        self._long_ended = -math.inf

    def on_state(self, state: str | None, now: float) -> None:
        if state == "speaking":
            if self._started is None:
                self._started = now
        elif self._started is not None:
            if now - self._started >= KEEP_CALL_SPEECH_SECONDS:
                self._long_ended = now
            self._started = None

    def talked_since(self, since: float, now: float) -> bool:
        """True when they talk now for long enough, or did so after
        ``since``. Short words count for neither."""
        if (
            self._started is not None
            and now - self._started >= KEEP_CALL_SPEECH_SECONDS
        ):
            return True
        return self._long_ended >= since


# How each wrapped tool run went, per session, until the session's
# ``tool_call`` event reads it (``pop_tool_outcome``). A run is keyed by
# the FunctionCall's item id (LiveKit's own, kept on the copy the event
# gets: livekit-agents 1.8.10 ``voice/generation.py`` hands the tool and
# the event the same call, the event's by ``model_copy()``), its call id,
# tool name and raw arguments. The item id tells apart calls a custom LLM
# sends under one call id ("call_1"), even when they finish out of order.
# Only calls equal in all four share a queue, read in finish order: pairing
# those is best effort. An event takes only the runs its calls name: tool
# batches run in the background, so another batch's runs may still wait
# for their own event. Runs no event read within ``_MAX_AGE_SECONDS`` are
# dropped (``drop_stale_tool_outcomes``). Weak keys: a session's runs go
# away with it. The cap guards a session that never gets an event.
_MAX_OUTCOMES = 64
_MAX_AGE_SECONDS = 300.0
OutcomeKey = tuple[str, str, str, str]
_OUTCOMES: weakref.WeakKeyDictionary[Any, dict[OutcomeKey, list[dict[str, Any]]]] = (
    weakref.WeakKeyDictionary()
)


def _outcome_key(call: Any) -> OutcomeKey | None:
    """``(item id, call id, tool name, raw arguments)`` of a LiveKit
    FunctionCall."""
    call_id = getattr(call, "call_id", None)
    if not call_id:
        return None
    return (
        str(getattr(call, "id", "") or ""),
        str(call_id),
        str(getattr(call, "name", "") or ""),
        str(getattr(call, "arguments", "") or ""),
    )


def _runs(session: Any) -> dict[OutcomeKey, list[dict[str, Any]]] | None:
    try:
        return _OUTCOMES.get(session)
    except TypeError:
        return None


def _record_outcome(context: Any, outcome: dict[str, Any]) -> None:
    session = getattr(context, "session", None)
    key = _outcome_key(getattr(context, "function_call", None))
    if session is None or key is None:
        return
    try:
        runs = _OUTCOMES.setdefault(session, {})
    except TypeError:
        # A session that cannot be weakly referenced: no outcome, no harm.
        return
    # Popped first so the key moves to the end: the cap drops the oldest
    # runs, never the one just stored.
    queue = runs.pop(key, [])
    queue.append(outcome)
    runs[key] = queue
    while len(runs) > _MAX_OUTCOMES:
        runs.pop(next(iter(runs)))


def pop_tool_outcome(session: Any, call: Any) -> dict[str, Any] | None:
    """How a wrapped tool run went, for one FunctionCall of the session's
    ``tool_call`` event, removed from the store: ``ok`` (False when the
    tool refused, left out when it raised: a send may have gone out before
    the error), and ``started_at`` / ``ended_at``, the wall times
    (time.time()) when the tool began acting and when the agent got its
    answer (after any file reading). A run stopped before the tool acted
    (end_call while the caller still talks) starts at handler entry. A tool
    that goes on after it returns (a transfer rings on) has ``ok`` for what
    it did before returning (it started the dial). None when Hail did not
    wrap that tool (a framework tool) or the run left no record."""
    key = _outcome_key(call)
    runs = _runs(session)
    if key is None or not runs or not runs.get(key):
        return None
    queue = runs[key]
    outcome = queue.pop(0)
    if not queue:
        del runs[key]
    return outcome


def drop_stale_tool_outcomes(session: Any) -> None:
    """Drop runs no event read within ``_MAX_AGE_SECONDS`` (an event that
    never came), so a later call never reads them."""
    runs = _runs(session)
    if not runs:
        return
    oldest = time.time() - _MAX_AGE_SECONDS
    for key in list(runs):
        runs[key] = [o for o in runs[key] if o.get("ended_at", 0) >= oldest]
        if not runs[key]:
            del runs[key]


async def _quiet_while(session: Any, work: asyncio.Future, seconds: float) -> bool:
    """Wait until ``work`` ends or nobody (agent or caller) has spoken for
    ``seconds`` while it runs. True when the quiet came first."""
    spoke = asyncio.Event()

    def _on_state(ev: Any) -> None:
        if getattr(ev, "new_state", None) == "speaking":
            spoke.set()

    session.on("agent_state_changed", _on_state)
    session.on("user_state_changed", _on_state)
    try:
        while not work.done():
            # The quiet starts when the speech playing now (the agent's
            # "let me check", or the caller) ends.
            await _until_quiet(session, work)
            if work.done():
                return False
            spoke.clear()
            heard = asyncio.ensure_future(spoke.wait())
            try:
                done, _ = await asyncio.wait(
                    [work, heard], timeout=seconds, return_when=asyncio.FIRST_COMPLETED
                )
            finally:
                heard.cancel()
            if not done:
                return True
        return False
    finally:
        session.off("agent_state_changed", _on_state)
        session.off("user_state_changed", _on_state)


async def _until_quiet(session: Any, work: asyncio.Future) -> None:
    """Until neither side is speaking, or ``work`` ends."""
    while not work.done() and "speaking" in (
        getattr(session, "agent_state", None),
        getattr(session, "user_state", None),
    ):
        await asyncio.wait([work], timeout=0.1)


# The tool step of each agent reply that already got a still-working line.
# The model can call several tools in one step, and LiveKit runs them
# together under that reply's speech handle: the caller hears one line, not
# one per tool. A later step of the same reply (LiveKit reuses the handle,
# counting ``num_steps``) gets its own.
_SAID_STILL_WORKING: weakref.WeakKeyDictionary[Any, int] = weakref.WeakKeyDictionary()


# Tools that send or change something: past the quiet, the caller cannot
# cancel them part way (the model could do it again). A read-only one
# (``read_only`` tier or ``reads_only``) gets the line, and the caller can
# still change their mind.
_HOLDING_TIERS = frozenset({"outbound_send", "customer_api"})


@dataclasses.dataclass
class _Held:
    """A reply whose tools ran past their quiet: how many still run, whether
    any of them holds interruptions (and whether the caller could interrupt
    before), and the line asked for them (dropped if they all end before it
    plays)."""

    count: int
    restore: bool
    holds: bool = False
    # How many of those tools hold interruptions (send or change something).
    holding: int = 0
    line: Any = None


# Per reply handle: its held tools (``_Held``).
_HELD: weakref.WeakKeyDictionary[Any, _Held] = weakref.WeakKeyDictionary()
# Per session: how many held tools still run, and the call's speak gate
# (``still_working``, ``may_answer_while_working``).
_HELD_IN: weakref.WeakKeyDictionary[Any, int] = weakref.WeakKeyDictionary()
_GATES: weakref.WeakKeyDictionary[Any, Callable[[], bool]] = weakref.WeakKeyDictionary()
# Reply handles an uninterruptible tool (a transfer) holds for good: a send
# ending beside it never lets the caller interrupt it again.
_KEEP_HELD: weakref.WeakSet[Any] = weakref.WeakSet()
# Reply handles held only while such a tool runs (``held_only_while_running``):
# how many still run, and whether the caller could interrupt before.
_RUN_HELD: weakref.WeakKeyDictionary[Any, list] = weakref.WeakKeyDictionary()
# Per session: the "still on it" answers to a caller who spoke during a held
# tool, dropped when the last held tool ends before they play.
_ANSWERS: weakref.WeakKeyDictionary[Any, list] = weakref.WeakKeyDictionary()


def still_working(session: Any) -> bool:
    """Whether a tool the caller heard the still-working line about is
    still running. The agent does not answer a caller's turn meanwhile
    (``on_user_turn_completed``): that reply would run beside the tool,
    without its result, and could send the same email again."""
    return _HELD_IN.get(session, 0) > 0


def may_answer_while_working(session: Any) -> bool:
    """Whether the agent may say a short line to a caller who speaks during
    a held tool: the call's speak gate (``ToolContext.can_speak``), as for
    the still-working line. False on an error (logged)."""
    gate = _GATES.get(session)
    try:
        return gate is None or bool(gate())
    except Exception as exc:
        logger.warning("speak gate failed (%s)", type(exc).__name__)
        return False


def answer_while_working(agent: Any, message: Any) -> None:
    """For an agent's ``on_user_turn_completed`` while ``still_working``: a
    full reply now would run beside the held tool without its result, and
    could send the same text or email again. The words are kept (the tool's
    answer comes next, and answers them too), and one short line with no
    tool call answers them, unless the agent must stay quiet. Always raises
    ``StopResponse``."""
    # The agent's own keep_turn when it has one (the phone agent).
    keeper = getattr(agent, "keep_turn", None)
    if keeper is not None:
        keeper(message)
    else:
        keep_turn(agent, message)
    # LiveKit's early (preemptive) reply to these words would run beside the
    # tool unused: drop it. Private in livekit-agents (see the phone agent's
    # ``_drop_early_reply``).
    cancel = getattr(agent._activity, "_cancel_preemptive_generation", None)
    if cancel is not None:
        try:
            cancel()
        except Exception as exc:
            logger.warning("early reply not dropped (%s)", type(exc).__name__)
    session = agent._activity.session
    # Once while the tools are held: a caller who only says "okay" again
    # hears nothing more until the answer.
    if session not in _ANSWERS and may_answer_while_working(session):
        _ANSWERS[session] = []
        try:
            answer = session.generate_reply(
                instructions=STILL_WORKING_ANSWER, tool_choice="none"
            )
            if answer is not None:
                _ANSWERS[session].append(answer)
        except Exception as exc:
            logger.warning("still-working answer not said (%s)", type(exc).__name__)
    raise StopResponse()


def keep_turn(agent: Any, message: Any) -> None:
    """Keep a turn that StopResponse drops, as LiveKit keeps a turn it
    does not answer (``skip_reply`` in agent_activity.py): in the agent's
    history, placed by time, and in the session's history and transcript.
    Later replies answer it. Private in livekit-agents 1.8.10; test_ivr.py
    fails if it moves."""
    if message is None or agent._chat_ctx.get_by_id(message.id) is not None:
        return
    agent._chat_ctx.insert(message)
    # No activity once the session closed (a hang-up): nothing to report.
    if agent._activity is not None:
        agent._activity.session._conversation_item_added(message)


def _speaks(can_speak: Callable[[], bool] | None) -> bool:
    return can_speak is None or bool(can_speak())


def _hold_interruptions(
    context: RunContext,
    session: Any,
    reply: Any,
    can_speak: Callable[[], bool] | None,
    holds: bool,
) -> _Held:
    """Count a tool past its quiet on its reply. One that ``holds``: until
    ``_release_interruptions`` the caller's "okay" to the line does not
    cancel it. LiveKit cancels a running tool when the caller finishes a
    turn, so an answer would drop a send part way through (it may have gone
    out, and the model may send it again)."""
    held = _HELD.get(reply)
    if held is None:
        held = _Held(count=0, restore=reply.allow_interruptions)
    if holds and not held.holds:
        # Raises when the reply was interrupted meanwhile: nothing is held.
        context.disallow_interruptions()
        held.holds = True
    if holds:
        held.holding += 1
    held.count += 1
    _HELD[reply] = held
    if holds:
        _HELD_IN[session] = _HELD_IN.get(session, 0) + 1
    if can_speak is not None:
        _GATES[session] = can_speak
    return held


def _release_interruptions(session: Any, reply: Any, holds: bool) -> None:
    """The last tool counted on the reply drops a line that has not started
    (the work is done: "I'm on it" would only come before the answer) and
    lets the caller interrupt again (the reply after it plays on the same
    handle) as before the first hold."""
    if holds:
        count = _HELD_IN.get(session, 0) - 1
        if count > 0:
            _HELD_IN[session] = count
        else:
            _HELD_IN.pop(session, None)
            # The work is done: a "still on it" not yet playing would come
            # after it.
            for answer in _ANSWERS.pop(session, []):
                _drop_unplayed(session, answer)
    held = _HELD.get(reply)
    if held is None:
        return
    if holds:
        held.holding -= 1
        if held.holding == 0 and held.holds:
            # The last send ended: a lookup still running beside it can be
            # interrupted again, as ``still_working`` no longer guards the
            # caller's turn.
            held.holds = False
            # A tool still held for its own run lets go when it ends.
            if reply not in _KEEP_HELD and reply not in _RUN_HELD:
                # A handle interrupted meanwhile takes no change.
                with contextlib.suppress(RuntimeError):
                    reply.allow_interruptions = held.restore
    held.count -= 1
    if held.count > 0:
        return
    del _HELD[reply]
    if held.line is not None and _drop_unplayed(session, held.line):
        # Never heard: a tool of this step that passes its quiet later
        # gets the line.
        _SAID_STILL_WORKING.pop(reply, None)


def _hold_for_run(context: RunContext, reply: Any) -> None:
    """Hold interruptions until ``_end_run_hold``."""
    sends = _HELD.get(reply)
    before = (
        sends.restore
        if sends is not None and sends.holds
        else reply.allow_interruptions
    )
    # Raises when the reply was interrupted meanwhile: nothing is held.
    context.disallow_interruptions()
    _RUN_HELD.setdefault(reply, [0, before])[0] += 1


def _end_run_hold(reply: Any) -> None:
    """The last tool held for its run ended: LiveKit skips a turn that ends
    while a reply that cannot be interrupted is being written, so the reply
    after the tool must not stay held."""
    run = _RUN_HELD[reply]
    run[0] -= 1
    if run[0] > 0:
        return
    del _RUN_HELD[reply]
    if reply in _KEEP_HELD:
        return
    sends = _HELD.get(reply)
    if sends is not None:
        # Its record can be from during this hold, also for a lookup that a
        # send joins later.
        sends.restore = run[1]
        if sends.holds:
            # A send beside it still runs: it lets go when it ends.
            return
    # A handle interrupted meanwhile takes no change.
    with contextlib.suppress(RuntimeError):
        reply.allow_interruptions = run[1]


def _drop_unplayed(session: Any, speech: Any) -> bool:
    """Drop a line that has not started playing; whether it was dropped.
    Another speech playing (a wait message, a "still on it" answer) does
    not mean this one has."""
    playing = (
        getattr(session, "current_speech", None) is speech
        and getattr(session, "agent_state", None) == "speaking"
    )
    if speech.done() or playing:
        return False
    with contextlib.suppress(Exception):
        speech.interrupt()
    return True


async def _run_with_still_working(
    context: RunContext,
    work: Awaitable[_T],
    can_speak: Callable[[], bool] | None,
    holds: bool,
    line: bool = True,
) -> _T:
    """``work``, with one ``STILL_WORKING`` line from the agent when it runs
    past ``SLOW_TOOL_QUIET_SECONDS`` of quiet; from then on, when it
    ``holds``, the caller cannot cancel it. The line is extra: any error
    making it is logged and the tool goes on."""
    task = asyncio.ensure_future(work)
    session = getattr(context, "session", None)
    reply = getattr(context, "speech_handle", None)
    held = False
    try:
        try:
            if (
                session is not None
                and reply is not None
                and await _quiet_while(session, task, SLOW_TOOL_QUIET_SECONDS)
            ):
                state = _hold_interruptions(context, session, reply, can_speak, holds)
                held = True
                step = reply.num_steps
                # Not while the call ends, a handover contact is on the
                # line, a phone menu or a hold runs: the agent is quiet then.
                if (
                    line
                    and _speaks(can_speak)
                    and _SAID_STILL_WORKING.get(reply) != step
                ):
                    _SAID_STILL_WORKING[reply] = step
                    # Not awaited: it plays while the tool runs. No tool
                    # call: the tool's own answer comes next.
                    state.line = session.generate_reply(
                        instructions=STILL_WORKING, tool_choice="none"
                    )
        except Exception as exc:
            logger.warning("still-working line not said (%s)", type(exc).__name__)
        return await task
    finally:
        if not task.done():
            # The handler was cancelled (the call ended): the tool stops
            # before its outcome is recorded, as an inline await would.
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task
        if held:
            _release_interruptions(session, reply, holds)


def _lines_said(context: RunContext) -> int | None:
    """How many lines of this reply were spoken, over all its steps. None
    when the reply is unknown. Text the voice never says ("...", leaked tool
    syntax) is in the reply too, and is no line. LiveKit adds a step's line
    to the reply once it has played, before ``RunContext.wait_for_playout``
    returns (1.8.10; test_end_call_goodbye.py fails if it moves)."""
    # Here, not at the top: the agent module imports this one.
    from hailhq.voicebot.agent import speech_text

    reply = getattr(context, "speech_handle", None)
    items = getattr(reply, "chat_items", None)
    if items is None:
        return None
    return sum(
        getattr(item, "role", None) == "assistant"
        and bool(speech_text(item.text_content or ""))
        for item in items
    )


async def _say_goodbye(context: RunContext, tctx: ToolContext) -> bool:
    """The goodbye the model left out. The other party can talk over it: a
    turn of theirs stops it and cancels end_call, so the call stays open.
    True when their words stopped it: that comes before the turn ends, so
    end_call still runs and must not hang up. Any error is logged and the
    call still ends."""
    logger.info("call_id=%s end_call without a goodbye; saying one", tctx.call_id)
    try:
        goodbye = context.session.generate_reply(
            instructions=END_CALL_GOODBYE, tool_choice="none"
        )
        return await finish_goodbye(goodbye, tctx.call_id)
    except Exception:
        logger.exception("call_id=%s goodbye failed", tctx.call_id)
        return False


def _voicemail_took_over(spec: ToolSpec, tctx: ToolContext, context: Any) -> bool:
    """True once the model reported a voicemail box on this call, or when
    this tool's own reply holds the report: Hail then leaves the message (or
    hangs up) and ends the call itself, so any other tool is ignored. An
    end_call in the same reply as reached_voicemail would hang up before the
    message."""
    handle = tctx.voicemail
    if spec.name == reached_voicemail.NAME or not isinstance(handle, Voicemail):
        return False
    reply = getattr(context, "speech_handle", None)
    return handle.decided or (reply is not None and reply in handle.reported_in)


def _unmark_report(spec: ToolSpec, tctx: ToolContext, context: Any) -> None:
    """A reached_voicemail that was refused (a key that cannot be pressed)
    or failed reported nothing: its reply no longer holds a report, so the
    model's next step on that reply can still use end_call."""
    handle = tctx.voicemail
    reply = getattr(context, "speech_handle", None)
    if (
        spec.name == reached_voicemail.NAME
        and isinstance(handle, Voicemail)
        and reply is not None
    ):
        handle.reported_in.discard(reply)


def _make_handler(spec: ToolSpec, tctx: ToolContext):
    async def handler(raw_arguments: dict[str, Any], context: RunContext) -> str | None:
        # Every record carries the run's times; a run that reached the tool
        # restarts the clock there (see below).
        started_at = time.time()
        reply = getattr(context, "speech_handle", None)
        run_held = False

        def ignored() -> None:
            # No reply turn: the voicemail owns the rest of the call.
            logger.info(
                "call_id=%s %s ignored: the call reached voicemail",
                tctx.call_id,
                spec.name,
            )
            _record_outcome(
                context,
                {"ok": False, "started_at": started_at, "ended_at": time.time()},
            )

        try:
            if _voicemail_took_over(spec, tctx, context):
                ignored()
                return None
            if (
                spec.uninterruptible
                and spec.held_only_while_running
                and reply is not None
            ):
                _hold_for_run(context, reply)
                run_held = True
            elif spec.uninterruptible:
                # "Okay, thanks" over "I'm connecting you" must not cancel
                # the transfer before it dials.
                context.disallow_interruptions()
                if reply is not None:
                    _KEEP_HELD.add(reply)
            # session_control tools (end_call) must not cut off the agent's
            # own goodbye: wait for the pre-tool speech to finish playing.
            # Someone who starts talking during the goodbye is not done: keep
            # the call. Only end_call: DTMF and transfers run over IVR menus
            # and "okay"s, so speech must not cancel them.
            if spec.risk_tier == "session_control" and spec.waits_for_speech:
                started = time.monotonic()
                said = _lines_said(context)
                await context.wait_for_playout()
                # The reply has streamed in full by now, so a reached_voicemail
                # later in it is marked (``Voicemail.reported_in``).
                if _voicemail_took_over(spec, tctx, context):
                    ignored()
                    return None

                def still_talking() -> bool:
                    return tctx.spoke_since is not None and tctx.spoke_since(started)

                stopped = False
                if (
                    spec.name == "end_call"
                    and said is not None
                    and _lines_said(context) == said
                    and _speaks(tctx.can_speak)
                    and not still_talking()
                ):
                    stopped = await _say_goodbye(context, tctx)
                if spec.name == "end_call" and (stopped or still_talking()):
                    logger.info(
                        "call_id=%s end_call skipped: still talking", tctx.call_id
                    )
                    _record_outcome(
                        context,
                        {
                            "ok": False,
                            "started_at": started_at,
                            "ended_at": time.time(),
                        },
                    )
                    return STILL_TALKING
            if _voicemail_took_over(spec, tctx, context):
                # Reported while this tool waited for the goodbye.
                ignored()
                return None
            if spec.wait_message:
                # Not awaited: the request runs while the sentence plays. A
                # session that cannot speak still runs the tool.
                try:
                    context.session.say(spec.wait_message)
                except Exception:
                    logger.warning(
                        "call_id=%s wait message for %s not said",
                        tctx.call_id,
                        spec.name,
                    )
            # None means no reply turn (a transfer that started ringing).
            # Timed after the speech wait: the time the tool acts (the first
            # key a send_dtmf presses).
            started_at = time.time()

            async def run() -> tuple[Any, bool]:
                result = await spec.execute(tctx, raw_arguments)
                ok = not isinstance(result, Refusal)
                if spec.name == "read_email":
                    # A file that could not be read at all is a failed read
                    # too.
                    result = await inspect_tool_file(result, context.session.llm)
                    ok = ok and not isinstance(result, Refusal)
                return result, ok

            if spec.risk_tier == "session_control":
                # Hanging up, keys and transfers say their own words.
                result, ok = await run()
            else:
                # A tool with a wait message already spoke: no line, but a
                # send still holds the caller off past its quiet.
                result, ok = await _run_with_still_working(
                    context,
                    run(),
                    tctx.can_speak,
                    spec.risk_tier in _HOLDING_TIERS and not spec.reads_only,
                    line=not spec.wait_message,
                )
            if not ok:
                _unmark_report(spec, tctx, context)
            _record_outcome(
                context, {"ok": ok, "started_at": started_at, "ended_at": time.time()}
            )
            return None if result is None else str(result)
        except Exception:
            logger.exception(
                "agent tool %s failed for call_id=%s", spec.name, tctx.call_id
            )
            _unmark_report(spec, tctx, context)
            # No ``ok``: the run's result is unknown (a send that raised
            # after its retry may still have gone out).
            _record_outcome(
                context, {"started_at": started_at, "ended_at": time.time()}
            )
            return SPOKEN_TOOL_FAILURE
        finally:
            if run_held:
                _end_run_hold(reply)

    return handler


def wrap_tool(spec: ToolSpec, tctx: ToolContext):
    """One core tool as a LiveKit function tool bound to ``tctx``."""
    return function_tool(
        _make_handler(spec, tctx),
        raw_schema={
            "name": spec.name,
            "description": spec.description,
            "parameters": spec.parameters,
        },
    )


async def _http_tools(
    metadata: dict[str, Any], call_id: UUID, organization_id: UUID
) -> list[ToolSpec]:
    """The saved agent's HTTP tools. A failure here loses only these, never
    the built-in tools."""
    raw_agent = metadata.get("agent_id")
    if not raw_agent:
        return []  # a call placed with an inline prompt has no saved agent
    try:
        agent_id = UUID(str(raw_agent))
    except ValueError:
        logger.warning("call_id=%s malformed agent_id; no http tools", call_id)
        return []
    return await load_http_tool_specs(
        Conversation(
            channel="call",
            id=call_id,
            agent_id=agent_id,
            organization_id=organization_id,
        )
    )


async def _integration_tools(
    metadata: dict[str, Any], call_id: UUID, organization_id: UUID
) -> list[ToolSpec]:
    """The saved agent's integration tools. None for a call without a saved
    agent; a failure loses only these."""
    try:
        agent_id = UUID(str(metadata.get("agent_id")))
    except ValueError:
        return []
    return await connected.load_agent_integration_tool_specs(
        connected.Where(organization_id, "call", call_id), agent_id
    )


def for_other_party(tools: list, *, member: bool) -> list:
    """``tools`` without the members-only ones (``ToolSpec.members_only``)
    when the person on the line is not a workspace member."""
    if member:
        return tools
    hidden = {s.name for s in call_tools() if s.members_only}
    return [t for t in tools if t.info.name not in hidden]


def every_call_tools(
    metadata: dict[str, Any],
    *,
    call_id: UUID,
    hangup,
    send_dtmf=None,
    spoke_since=None,
    hold=None,
    search_knowledge=None,
    can_speak=None,
    voicemail=None,
    switch_language=None,
) -> list:
    """The tools every call keeps (``ToolSpec.on_every_call``), for a call
    whose other tools could not be built. Those that need no API or
    database (``ToolSpec.needs``) stay, so a call can still hang up when
    those fail."""
    try:
        organization_id: UUID | None = UUID(str(metadata.get("organization_id")))
    except ValueError:
        organization_id = None
    tctx = ToolContext(
        call_id=call_id,
        organization_id=organization_id,
        api=None,
        hangup=hangup,
        send_dtmf=send_dtmf,
        spoke_since=spoke_since,
        hold=hold,
        search_knowledge=search_knowledge,
        can_speak=can_speak,
        voicemail=voicemail,
        switch_language=switch_language,
    )
    return _wrap_fitted([s for s in call_tools() if s.on_every_call], tctx)


def _wrap_fitted(specs: list[ToolSpec], tctx: ToolContext) -> list:
    """Wrap the ``specs`` this call's context can run (``ToolSpec.needs``),
    with each Hail-written description fitted to those tools (see
    :func:`fit_descriptions`)."""
    ready = [s for s in specs if _ready(s, tctx)]
    return [wrap_tool(s, tctx) for s in fit_descriptions(ready)]


def _ready(
    spec: ToolSpec, tctx: ToolContext, ignore: frozenset[str] | set[str] = frozenset()
) -> bool:
    """Whether ``tctx`` has everything ``spec`` needs (``ToolSpec.needs``)."""
    return all(getattr(tctx, need) is not None for need in spec.needs - ignore)


async def build_agent_tools(
    metadata: dict[str, Any],
    *,
    call_id: UUID,
    hangup,
    send_dtmf,
    bridge=None,
    spoke_since=None,
    cancel_bridge=None,
    prompt=None,
    hold=None,
    time_limit=None,
    search_knowledge=None,
    can_speak=None,
    voicemail=None,
    switch_language=None,
) -> tuple[list, AgentApiClient | None]:
    """Build this call's LiveKit tools. Returns (tools, api_client).
    ``search_knowledge`` is the call's knowledge search
    (``CallKnowledge.searcher``), None when the agent does not use the
    knowledge base.

    The caller must ``aclose()`` the client at shutdown. Returns only the
    every-call tools when the dispatch has no valid ``organization_id``
    (rolling deploy): no org tools beats wrong-org tools.
    """

    def fallback() -> tuple[list, None]:
        tools = every_call_tools(
            metadata,
            call_id=call_id,
            hangup=hangup,
            send_dtmf=send_dtmf,
            spoke_since=spoke_since,
            hold=hold,
            search_knowledge=search_knowledge,
            can_speak=can_speak,
            voicemail=voicemail,
            switch_language=switch_language,
        )
        return tools, None

    raw_org = metadata.get("organization_id")
    if raw_org is None:
        logger.warning(
            "dispatch metadata has no organization_id; only every-call tools"
        )
        return fallback()
    try:
        organization_id = UUID(str(raw_org))
    except ValueError:
        logger.warning(
            "dispatch metadata has malformed organization_id; only every-call tools"
        )
        return fallback()

    allowed = metadata.get("tools")  # None ⇒ all available
    if allowed is not None and not isinstance(allowed, list):
        # Malformed dispatch metadata (e.g. a bare string instead of a
        # list): `s.name in allowed` would silently do substring
        # matching on a string instead of list membership. Fail closed,
        # matching the malformed-organization_id posture above.
        logger.warning(
            "dispatch metadata 'tools' is not a list (%r); only every-call tools",
            type(allowed).__name__,
        )
        return fallback()
    # A call flow's handover arrow turns the handover on. An explicit `tools`
    # list holds transfer_call only while the agent has its own handover
    # contacts, so the list must not turn the flow's handover off.
    flow_handover = isinstance(metadata.get("handover_ring"), dict)
    specs: list[ToolSpec] = []
    for s in call_tools():
        # A tool every call keeps ignores the `tools` list.
        if (
            allowed is not None
            and s.name not in allowed
            and not s.on_every_call
            and not (flow_handover and s.name == transfer_call.SPEC.name)
        ):
            continue
        if s.bind is not None:
            # Per-call tools (transfer_call) shape themselves from the
            # dispatch metadata, or drop out when it has nothing for them.
            bound = s.bind(metadata)
            if bound is None:
                continue
            s = bound
        specs.append(s)
        if s.name == transfer_call.SPEC.name:
            # Its dial runs in the background: cancel_transfer stops the ring.
            # It comes with transfer_call, so a `tools` list never names it.
            specs.append(transfer_call.CANCEL_SPEC)
    # Tools of the workspace's connected tools: the saved agent's
    # `integration_tools`, read from the database.
    specs.extend(await _integration_tools(metadata, call_id, organization_id))
    # The agent's own HTTP tools are not built-ins: a `tools` list does not
    # name them, and they stay on with `tools: []`. One named like an
    # integration tool loses only when that tool is on this call, as on texts
    # and email.
    taken = {s.name for s in specs} | (RESERVED_TOOL_NAMES - integration_tool_names())
    for http in await _http_tools(metadata, call_id, organization_id):
        if http.name in taken:
            # Saved before Hail took the name (or twice): two tools with one
            # name would break the call, so the first one wins.
            logger.warning(
                "call_id=%s http tool %s skipped: the call has a tool with that name",
                call_id,
                http.name,
            )
            continue
        taken.add(http.name)
        specs.append(http)
    # Every-call tools skip the availability check; only those that need
    # the API (`ToolSpec.needs`) open the client.
    checked = [s for s in specs if not s.on_every_call]
    api: AgentApiClient | None = None
    # The call's context; the API client is added below when a tool will
    # use it. One source for both checks (`_ready`).
    tctx = ToolContext(
        call_id=call_id,
        organization_id=organization_id,
        api=None,
        hangup=hangup,
        send_dtmf=send_dtmf,
        bridge=bridge,
        spoke_since=spoke_since,
        cancel_bridge=cancel_bridge,
        prompt=prompt,
        hold=hold,
        time_limit=time_limit,
        search_knowledge=search_knowledge,
        can_speak=can_speak,
        voicemail=voicemail,
        switch_language=switch_language,
    )
    wants_api = bool(checked) or any(
        "api" in s.needs and _ready(s, tctx, ignore={"api"}) for s in specs
    )
    if wants_api and settings.hail_internal_secret:
        api = AgentApiClient(settings.hail_api_url, settings.hail_internal_secret)
        tctx = dataclasses.replace(tctx, api=api)

    passed: set[str] = set()
    try:
        await _check_availability(checked, organization_id, passed)
        available = [s for s in specs if s.on_every_call or s.name in passed]
        return _wrap_fitted(available, tctx), api
    except BaseException:
        # The caller gets no client on a failure, so close it here.
        if api is not None:
            await api.aclose()
        raise


async def _check_availability(
    checked: list[ToolSpec], organization_id: UUID, passed: set[str]
) -> None:
    """Add to ``passed`` the name of each spec available to the org."""
    if checked:
        async with session_scope() as session:
            for spec in checked:
                try:
                    if await spec.is_available(organization_id, session):
                        passed.add(spec.name)
                except Exception:
                    logger.exception("availability check failed for tool %s", spec.name)
                    # Load-bearing: a failed statement leaves the shared
                    # session's transaction aborted; without this rollback
                    # every later is_available check raises
                    # PendingRollbackError and gets swallowed too, silently
                    # disabling available tools.
                    await session.rollback()


__all__ = [
    "SPOKEN_TOOL_FAILURE",
    "build_agent_tools",
    "drop_stale_tool_outcomes",
    "every_call_tools",
    "pop_tool_outcome",
    "wrap_tool",
]
