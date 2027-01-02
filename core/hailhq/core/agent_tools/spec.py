"""ToolSpec / ToolContext: the contract between core tools and the voicebot.

``execute`` returns a short plain sentence the agent speaks, or None when
the agent must stay silent: LiveKit then generates no reply turn
(livekit-agents 1.8.8 ``voice/generation.py``, ``reply_required``). Expected
failures (unavailable channel, denied send) come back as speakable
sentences, not exceptions; the voicebot wrapper catches anything else.
"""

from __future__ import annotations

import json
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, replace
from typing import Any, Literal, Protocol

from hailhq.core.agent_tools.client import AgentApiClient
from hailhq.core.prompts import fit_to_tools
from hailhq.core.threads import ThreadScope
from sqlalchemy.ext.asyncio import AsyncSession

# How a call answered a request for another language (switch_language):
# ``switched`` (or it spoke that language already), ``unsupported`` (no
# recognizer or no voice of this call handles it), ``failed`` (it does, but
# not now). Only ``switched`` changes the call.
LanguageAnswer = Literal["switched", "unsupported", "failed"]
RiskTier = Literal["read_only", "session_control", "outbound_send", "customer_api"]


class Refusal(str):
    """A tool's spoken answer when it did not do what was asked (nothing was
    pressed, sent or changed). It is still a plain sentence for the agent;
    the voicebot records the run as ``ok: false`` in its ``tool_call`` event.
    Any tool may return one."""


# Shared spoken fallback when the internal route's response carries no
# ``spoken`` text (defensive: the route always sets one today). Both send
# tools and the voicebot's own tool-failure path use this exact string so
# the callee hears one consistent apology regardless of where it originates.
SPOKEN_FALLBACK = "Sorry, that didn't work."
# A call-scoped tool run with no call (the text agent).
NO_CALL = Refusal("I can do that only during a call.")


def api_answer(resp: dict[str, Any]) -> str:
    """The sentence an internal agent route answered (``{ok, spoken}``): a
    Refusal unless the route says it did it (``ok`` true), the same rule as
    transfer_call's handover answer."""
    spoken = str(resp.get("spoken") or SPOKEN_FALLBACK)
    return spoken if resp.get("ok") is True else Refusal(spoken)


def json_answer(resp: dict[str, Any]) -> str:
    """A route's JSON answer passed to the agent as is: a Refusal when the
    route said no (``ok`` false) or answered only a sentence without saying
    it worked (nothing was read)."""
    text = json.dumps(resp)
    if resp.get("ok") is False or (
        resp.get("ok") is not True and set(resp) <= {"ok", "spoken"}
    ):
        return Refusal(text)
    return text


@dataclass(frozen=True)
class BridgeRoute:
    to_e164: str
    from_e164: str
    trunk_id: str
    headers: dict[str, str] | None
    name: str
    # The most seconds the balance pays for once the contact answers (the
    # API's cap); None when no cap applies.
    max_seconds: int | None = None
    # Called with ring_ms the moment the contact picks up. Returns the post
    # that records the answer; the bridge runs it in the background so a slow
    # API never delays the connect.
    on_answered: Callable[[int], Awaitable[None]] | None = None
    # A call flow's handover ring: how long the phone rings, and the check
    # the person passes before the caller is connected
    # (hailhq.voicebot.answer_check). None: the agent's own handover
    # contacts (the default ring and the silence check).
    ring_seconds: int | None = None
    answer_check: Literal["press_1", "detect"] | None = None


class TimeLimit(Protocol):
    """The call's time limit, as the voicebot keeps it (extend_call)."""

    # The limit now, in seconds from when the call's timer started.
    limit_seconds: int

    def seconds_left(self) -> float: ...

    # Why time cannot be added now ("ending", "handover", "transferred"),
    # or None.
    def blocked(self) -> str | None: ...

    # Move the deadline to ``seconds``; never earlier.
    def set_limit(self, seconds: int) -> None: ...


@dataclass(frozen=True)
class BridgeOutcome:
    # cancelled: the caller asked to stop while it rang (cancel_transfer).
    outcome: Literal["answered", "no_answer", "busy", "failed", "cancelled"]
    sip_status: int | None
    ring_ms: int


@dataclass
class ToolContext:
    """Capability handles the voicebot supplies per call.

    ``api`` is None when HAIL_INTERNAL_SECRET is unset (send tools are
    unavailable then); ``hangup`` and ``send_dtmf`` are None outside a live
    session.

    ``send_dtmf`` takes the already-validated digit string and publishes it to
    the SIP leg. Keeping it a handle (rather than importing ``livekit`` here)
    is what keeps ``core`` free of transport dependencies.

    ``call_id`` is None outside a call (the text agent); tools that act on
    a call refuse then. ``thread`` is the one thread ``thread_history`` may
    read, set by the server when the run starts. ``inbound_email_id`` is the
    email an agent is answering (an email run); send tools then post to the
    email-run routes.
    """

    call_id: uuid.UUID | None
    # None only for the every-call tools of a call whose dispatch has no
    # valid organization: those tools never read it.
    organization_id: uuid.UUID | None
    api: AgentApiClient | None
    hangup: Callable[[], Awaitable[None]] | None
    send_dtmf: Callable[[str], Awaitable[None]] | None
    thread: ThreadScope | None = None
    bridge: Callable[[BridgeRoute], Awaitable[BridgeOutcome]] | None = None
    # True when the other party started speaking at or after the given
    # time.monotonic(). None outside a live session.
    spoke_since: Callable[[float], bool] | None = None
    # Stop a handover dial that is still ringing; True when one was stopped.
    cancel_bridge: Callable[[], Awaitable[bool]] | None = None
    # Make the agent speak about something that happened after its tool
    # returned (a handover dial that ended). The text is an instruction.
    prompt: Callable[[str], Awaitable[None]] | None = None
    inbound_email_id: uuid.UUID | None = None
    # Hold: stay quiet until the other party speaks again. Returns whether
    # the hold started (not during a phone menu). None outside a live
    # session.
    hold: Callable[[], Awaitable[bool]] | None = None
    # The call's time limit; None outside a call or on a call without one.
    time_limit: TimeLimit | None = None
    # Whether the agent may speak up on its own now (the call is not ending,
    # no handover contact is on the line). None outside a live session.
    can_speak: Callable[[], bool] | None = None
    # Search the business's documents with the given queries; the answer is
    # text for the model. None when the agent or workspace does not use the
    # knowledge base (search_knowledge).
    search_knowledge: Callable[[list[str]], Awaitable[str]] | None = None
    # A voicemail box answered a call Hail placed (reached_voicemail), with
    # the key a menu named for leaving a message, if any. The call's
    # leave_voicemail setting decides: one message after the key and the
    # tone, or a hang-up. Returns the note for the message turn, or None when
    # the call ends. None on calls that did not place the call.
    voicemail: Callable[[str | None], Awaitable[str | None]] | None = None
    # Move the call's speech recognition and voice to a language (a key of
    # ``hailhq.core.languages.SUPPORTED_LANGUAGES``). None outside a live
    # session.
    switch_language: Callable[[str], Awaitable[LanguageAnswer]] | None = None


@dataclass(frozen=True)
class ToolSpec:
    name: str
    description: str
    parameters: dict[str, Any]  # JSON schema, type: object
    risk_tier: RiskTier
    is_available: Callable[[uuid.UUID, AsyncSession], Awaitable[bool]]
    # A Refusal (a str) marks a run that did nothing.
    execute: Callable[[ToolContext, dict[str, Any]], Awaitable[str | None]]
    # Per-call shaping from dispatch metadata (names in the description,
    # enum of choices). None result hides the tool for this call.
    bind: Callable[[dict[str, Any]], ToolSpec | None] | None = None
    # session_control tools first let the agent's own sentence finish
    # playing (end_call must not cut off the goodbye). False runs at once.
    waits_for_speech: bool = True
    # True when the caller talking over the agent's sentence must not cancel
    # the tool: transfer_call would never start the dial.
    uninterruptible: bool = False
    # With ``uninterruptible``: only until the tool ends. The reply after it
    # can be interrupted again, or words said during it get no answer.
    held_only_while_running: bool = False
    # Said on a call while the tool runs (customer HTTP tools). The voicebot
    # speaks it without waiting for it to finish.
    wait_message: str | None = None
    # True for a ``customer_api`` tool that only reads (a ticket search). On
    # a call, the caller can still interrupt it once it runs long; a tool
    # that sends or changes something holds them off until it ends.
    reads_only: bool = False
    # True for a tool every call keeps, whatever its `tools` list says (a
    # call must always be able to hang up). The voicebot skips its
    # availability check and still adds it when building the other tools
    # fails, unless it names something in ``needs`` that the call lacks.
    on_every_call: bool = False
    # ToolContext fields the tool cannot run without ("api", "time_limit").
    # A call whose context leaves one of them None does not get the tool.
    needs: frozenset[str] = frozenset()
    # True for a tool only a workspace member on the line gets (the person's
    # number matches a member's). Everyone else is the business's customer:
    # the voicebot leaves the tool out, and the prompt's sentence about it
    # falls back to its ToolLine ``without`` text.
    members_only: bool = False


def fit_descriptions(specs: list[ToolSpec]) -> list[ToolSpec]:
    """``specs`` with each Hail-written description fitted to the tools in
    ``specs`` (see :func:`hailhq.core.prompts.fit_to_tools`): a description
    that names a tool the run lacks makes the model write that name as text.
    A customer's HTTP tool (``customer_api``) keeps its description as
    written."""
    names = [s.name for s in specs]
    return [
        (
            s
            if s.risk_tier == "customer_api"
            else replace(s, description=fit_to_tools(s.description, names))
        )
        for s in specs
    ]


__all__ = [
    "NO_CALL",
    "SPOKEN_FALLBACK",
    "BridgeOutcome",
    "BridgeRoute",
    "LanguageAnswer",
    "Refusal",
    "RiskTier",
    "TimeLimit",
    "ToolContext",
    "ToolSpec",
    "api_answer",
    "fit_descriptions",
    "json_answer",
]
