"""Call time limits: the soft end, extensions, and native SIP backstops.

Native backstops are measured from before dialing rather than answer.
LiveKit cannot extend an existing leg's timer on handover or after an
extend_call. Reserve the possible handover and the most extra time on the
caller leg; the worker still enforces each phase.
https://docs.livekit.io/reference/telephony/sip-api/#createsipparticipant
See docs/operations/call-duration-limits.md.
"""

from math import ceil

from hailhq.core.config import settings

# LiveKit's documented upper bound for outbound ringing, without changing
# the trunk's current ring window. Native duration includes this time.
SIP_RINGING_MAX_SECONDS = 80
# Covers the bounded goodbye (10s) and teardown (up to 8s), with slack.
SIP_HANGUP_GRACE_SECONDS = 30

HANDOVER_RING_SECONDS = 30
# A silent pickup is checked before the contact is connected.
HANDOVER_SILENCE_SECONDS = 15.0
# An immediate hangup after speech must not count as a successful handover.
HANDOVER_SETTLE_SECONDS = 10.0
# The longest pickup check before a dialed person is connected: the silence
# check, or a call flow's press 1 prompt and key time
# (hailhq.core.call_flows.ANSWER_WAIT_SECONDS). A voicebot test keeps it at
# least both.
HANDOVER_PICKUP_CHECK_SECONDS = 27.0

# extend_call adds 1..EXTEND_STEP_MAX_MINUTES per use, and a call gets at
# most EXTEND_MAX_TOTAL_SECONDS extra in total. The native caller backstop
# reserves the total, since it cannot grow after the dial.
EXTEND_STEP_MAX_MINUTES = 10
EXTEND_MAX_TOTAL_SECONDS = 10 * 60
# In the call's metadata: its limit before the first extension, kept so the
# total stays within EXTEND_MAX_TOTAL_SECONDS.
EXTEND_BASE_META = "extend_base_seconds"

# Every call has a time limit. This one applies when neither the call nor
# HAIL_VOICE_MAX_DURATION_SECONDS gives a positive one.
DEFAULT_CALL_LIMIT_SECONDS = 300


def default_call_limit_seconds() -> int:
    """The limit of a call that sets none: the deployment's setting when it
    is positive, else ``DEFAULT_CALL_LIMIT_SECONDS``. Never 0: a call with
    no limit could stay open, and on hold, until the carrier ends it."""
    configured = settings.hail_voice_max_duration_seconds
    return configured if configured > 0 else DEFAULT_CALL_LIMIT_SECONDS


# The agent's private note that time is nearly up comes this long before
# the limit, or a quarter of the limit on a shorter call.
SOFT_END_LEAD_SECONDS = 120


def soft_end_lead_seconds(limit_seconds: int, left: float | None = None) -> float:
    """How long before the limit the soft-end note comes. ``left`` (the
    time left when re-armed after an extension) keeps it at most half of
    that time, so the note does not come right after the extension."""
    lead = float(min(SOFT_END_LEAD_SECONDS, limit_seconds / 4))
    if left is not None:
        lead = min(lead, left / 2)
    return max(0.0, lead)


def duration_words(seconds: float) -> str:
    """``seconds`` as the model can say it: whole minutes, or seconds under
    one minute."""
    seconds = max(0, int(seconds))
    if seconds < 60:
        return f"{seconds} seconds"
    minutes = round(seconds / 60)
    return "1 minute" if minutes == 1 else f"{minutes} minutes"


def outbound_call_backstop(
    agent_seconds: int | None, handover_seconds: int = 0
) -> int | None:
    if agent_seconds is None or agent_seconds <= 0:
        # A transfer may start arbitrarily late when the agent cap is off.
        return None
    # extend_call is on every call with a limit: hold the most it can add.
    seconds = (
        agent_seconds
        + SIP_RINGING_MAX_SECONDS
        + SIP_HANGUP_GRACE_SECONDS
        + EXTEND_MAX_TOTAL_SECONDS
    )
    if handover_seconds > 0:
        seconds += (
            handover_seconds + HANDOVER_PICKUP_CHECK_SECONDS + HANDOVER_SETTLE_SECONDS
        )
    return ceil(seconds)


def handover_call_backstop(
    handover_seconds: int, ring_seconds: float = HANDOVER_RING_SECONDS
) -> int | None:
    """The native limit of a dialed person's leg. ``ring_seconds`` is the
    longest time before that person is connected: a call flow ring step
    rings longer than the agent's own handover and adds the key window."""
    if handover_seconds <= 0:
        return None
    return ceil(
        handover_seconds
        + ring_seconds
        + HANDOVER_SILENCE_SECONDS
        + HANDOVER_SETTLE_SECONDS
        + SIP_HANGUP_GRACE_SECONDS
    )
