"""Hail's signup welcome call: the rules shared by the API and the voicebot.

A new user who gives a phone number on the signup contact card gets one call
from Hail's AI voice agent, about 45 seconds later, from the shared pool
line. Hail pays for it: the voicebot writes no ``usage_events`` row for it,
so the website's rater never charges the workspace. The API places and
follows the call (``hailhq.api.welcome_calls``); hail-website asks for it
with ``POST /internal/welcome-calls``.

One welcome call per user and one per phone, ever (``welcome_calls`` unique
keys). At most :data:`MAX_ATTEMPTS` dials: a call that reaches no person is
tried once more after :data:`NO_ANSWER_RETRY`.

The pool line rings only a phone the workspace proved with a code. Until
then the row stays ``scheduled``, never used up: the person types back a
code at signup (codes are free), or later.
"""

from __future__ import annotations

from collections.abc import Mapping
from datetime import timedelta
from typing import Any
from uuid import UUID

from hailhq.core.disclosure import LINE_TELLS_RECORDING
from hailhq.core.handover import handover_limit
from hailhq.core.pool import CALL_META_FROM_POOL
from hailhq.core.prompts import SAMPLE_AGENT_HEADING
from hailhq.core.schemas import WELCOME_CALL_METADATA_PREFIX, VoiceConfig

__all__ = [
    "CALLER_NAME",
    "CALL_SOURCE",
    "CARRIER_RETRY",
    "DIAL_DELAY",
    "HOURLY_CAP",
    "KINDS",
    "MAX_ATTEMPTS",
    "MAX_DURATION_SECONDS",
    "MAX_RESTARTS",
    "MESSAGE_STATUSES",
    "NO_ANSWER_RETRY",
    "POOL_BUSY_RETRY",
    "POOL_WAIT_LIMIT",
    "PROOF_WAIT",
    "SAMPLE_AGENT_HEADING",
    "SAMPLE_ANSWERS",
    "SAMPLE_CALL_MAX_MINUTE_MICROS",
    "SAMPLE_DIAL_DELAY",
    "SAMPLE_STEP_META",
    "STATUSES",
    "STEPS",
    "STEP_GAP",
    "WELCOME_CALL_META",
    "dispatch_metadata",
    "hail_pays",
    "prompt_direction",
    "sample_step",
    "sample_steps",
    "voice_config",
]

# calls.metadata key holding the welcome_calls row id. Starts with the
# reserved prefix, so POST /calls refuses it and no customer call can be
# made free by setting it.
WELCOME_CALL_META = f"{WELCOME_CALL_METADATA_PREFIX}id"
# calls.metadata and dispatch key of a sample run's call: its step (STEPS).
# Reserved prefix too, so no customer call can set it.
SAMPLE_STEP_META = f"{WELCOME_CALL_METADATA_PREFIX}step"
# calls.metadata ``source``, as on the website's own welcome call, so the
# console's activity views show it the same way.
CALL_SOURCE = "welcome"

# The AI line names Hail: Hail places this call, not the user's workspace.
CALLER_NAME = "Hail"

# From the request to the first dial: the person is still on the signup
# screens when the phone rings.
DIAL_DELAY = timedelta(seconds=45)
# Dials per welcome call, first try included.
MAX_ATTEMPTS = 2
# Most new welcome calls scheduled in one hour, across every account. Each new
# account gets one call, so one person with many free accounts could make Hail
# call many numbers; this caps that. Above the cap the call is refused and the card still saves.
HOURLY_CAP = 20
# After a call that rang out or reached voicemail. A declined or busy call
# gets no second dial.
NO_ANSWER_RETRY = timedelta(minutes=10)
# After a dial that failed before or while ringing (carrier, LiveKit).
CARRIER_RETRY = timedelta(minutes=1)
# No free pool line: no dial happened, so no attempt counts. Try again
# after this, until POOL_WAIT_LIMIT after the row could first dial (made,
# or its phone proved, whichever is later).
POOL_BUSY_RETRY = timedelta(minutes=1)
POOL_WAIT_LIMIT = timedelta(minutes=30)
# The summary model failed on an answered call: the email waits and the
# model is tried again each claim lease, until this long after the call
# ended. Then the email goes out without a summary, asking the team to read
# the transcript for an opt-out. Well under call_analysis.ANALYSIS_WINDOW,
# after which the row is no longer picked.
SUMMARY_RETRY_LIMIT = timedelta(hours=1)
# A welcome call never placed this long after the request ends ``refused``:
# its phone was not proved in time (or the proof came too late to welcome
# anyone).
PROOF_WAIT = timedelta(hours=24)
# The prompt asks for under 90 seconds. The rest covers ringing and a
# person who keeps talking; the voicebot ends the call at the limit.
MAX_DURATION_SECONDS = 240

# welcome_calls.status values (the table's CHECK holds the same list):
# scheduled  waits for due_at
# calling    a call is placed (last_call_id) and has not ended
# answered   a person picked up: the summary email follows
# unanswered no person after MAX_ATTEMPTS dials, or no pool line in time
# refused    the phone is not a destination Hail calls
# A row whose phone is not proved with a code stays scheduled, then ends
# refused once PROOF_WAIT (and the pool wait) passes without a dial.
STATUSES = ("scheduled", "calling", "answered", "unanswered", "refused")

# welcome_calls.kind (the table's CHECK holds the same list):
# welcome  today's call from Hail's own voice agent, at the contact card
# sample   the free sample of the person's own setup, before they pay: their
#          agent calls them, a passed call, a sample caller, a sample text
#          and a sample email (``steps``, ``text_status``, ``email_status``)
KINDS = ("welcome", "sample")
# A sample run's call steps, in the order they ring:
# agent   their own agent answers them, as a caller will hear it; they play
#         the caller
# passed  the call their agent passes to them: a sample caller, the same
#         customer they played, continues with them
# caller  a sample caller rings them, as a call to their number would
STEPS = ("agent", "passed", "caller")
# The setups a sample plays (hail-website onboarding): the AI answers, their
# phone rings first and the AI takes a missed call, or only their phone
# rings (a number with no AI).
SAMPLE_ANSWERS = ("ai", "phone_first", "phone")
# text_status and email_status: null when the run sends none.
# "sending": claimed and on its way; a send whose outcome is unknown is never
# sent again.
MESSAGE_STATUSES = ("scheduled", "sending", "sent", "skipped", "failed")
# The most a minute of a sample call may cost Hail at the carrier, in
# millionths of a US dollar: a sample rings in every
# country, through a pool line whose rate to that phone is at most this.
# Above it, or with no known rate, the call steps are skipped and the text
# and email still go. Welcome calls keep the sold-country rule.
SAMPLE_CALL_MAX_MINUTE_MICROS = 600_000
# From the request to the first ring: the person waits on the sample screen.
SAMPLE_DIAL_DELAY = timedelta(seconds=5)
# From an answered step to the next one: the person just hung up.
STEP_GAP = timedelta(seconds=5)
# "Call me again": a run that ended with no answer starts once more.
MAX_RESTARTS = 1


def sample_steps(
    answer: str | None, handover: bool, after_talk: bool = False
) -> list[str]:
    """The call steps of a sample run, in order. The AI answers: their agent
    calls them, then, with handover on, the passed call. Their phone rings
    first: a sample caller, then their agent, who takes a missed call. Only
    their phone: a sample caller. No calls: none. ``after_talk``: they just
    talked to their agent from the browser and it passed them on, so only the
    passed call rings."""
    if answer == "ai":
        if after_talk and handover:
            return ["passed"]
        return ["agent", "passed"] if handover else ["agent"]
    if answer == "phone_first":
        return ["caller", "agent"]
    if answer == "phone":
        return ["caller"]
    return []


def hail_pays(call_metadata: Mapping[str, Any] | None) -> bool:
    """True for a call Hail pays for: no usage is recorded for it."""
    return bool(call_metadata) and WELCOME_CALL_META in call_metadata


def sample_step(metadata: Mapping[str, Any] | None) -> str | None:
    """The sample step a call or dispatch plays, or None for any other."""
    step = (metadata or {}).get(SAMPLE_STEP_META)
    return step if step in STEPS else None


def prompt_direction(metadata: Mapping[str, Any]) -> str | None:
    """The direction a call's instructions are framed for. A sample's
    ``agent`` step is placed by Hail but answered like a call to the
    business: the inbound framing. The call itself stays outbound."""
    if sample_step(metadata) == "agent":
        return "inbound"
    return metadata.get("direction")


def voice_config(language: str | None = None) -> dict[str, Any]:
    """The call's voice: Hail's default, as for a call that names none, in
    ``language`` when given."""
    return VoiceConfig(language=language).model_dump()


def dispatch_metadata(
    *,
    call_id: UUID,
    welcome_call_id: UUID,
    organization_id: UUID,
    from_e164: str,
    to_e164: str,
    prompt: str,
    step: str | None = None,
    first_message: str | None = None,
    voice: dict[str, Any] | None = None,
    org_name: str = CALLER_NAME,
    ai_line: Mapping[str, Any] | None = None,
    handover_targets: list[dict] | None = None,
    follow_caller_language: bool = False,
    max_duration_seconds: int = MAX_DURATION_SECONDS,
) -> dict[str, Any]:
    """The voicebot dispatch of a welcome call: the keys ``POST /v1/calls``
    sends, set for Hail's own call. ``WELCOME_CALL_META`` tells the voicebot
    to run it on Hail's models, never the workspace's own (:func:`hail_pays`).

    A sample's step (``step``) plays the person's setup: their agent's
    opening line, voice and AI line, the business's name in the AI line,
    and, on the ``agent`` step with handover on, their agent's handover
    people (``transfer_call`` in sample mode never dials), and whether it
    follows the person into other languages. Every other call stays in its
    one language. Never the
    agent's id: its integration, HTTP and knowledge tools act on real
    systems."""
    targets = handover_targets or []
    return {
        "call_id": str(call_id),
        WELCOME_CALL_META: str(welcome_call_id),
        **({SAMPLE_STEP_META: step} if step else {}),
        "direction": "outbound",
        "from_e164": from_e164,
        "to_e164": to_e164,
        CALL_META_FROM_POOL: True,
        "await_agent_ready": True,
        "agent_id": None,
        "max_duration_seconds": max_duration_seconds,
        "organization_id": str(organization_id),
        "voice_config": voice if voice is not None else voice_config(),
        "voice_id_explicit": bool((voice or {}).get("voice_id")),
        "system_prompt": prompt,
        "llm": None,
        # None: the model opens in the call's language, after the built-in
        # AI line.
        "first_message": first_message,
        "ai_disclosure": True,
        "ai_disclosure_line": (ai_line or {}).get("ai_disclosure_line"),
        # A welcome call that reaches voicemail hangs up without a message:
        # it ends no_answer, so the redial runs (api welcome_calls).
        "leave_voicemail": False,
        LINE_TELLS_RECORDING: bool((ai_line or {}).get(LINE_TELLS_RECORDING)),
        "follow_caller_language": follow_caller_language,
        # Only the tools every call keeps: no texts, emails or transfers from
        # the user's workspace. A sample's agent keeps transfer_call, which
        # never dials in a sample.
        "tools": ["transfer_call"] if targets else [],
        "handover_targets": targets,
        "handover_max_duration_seconds": handover_limit(None),
        "org_name": org_name,
    }
