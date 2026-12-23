"""Vocabulary for ``calls.end_reason``.

The DB owns the canonical list as the ``call_end_reason`` Postgres ENUM
(see ``hail/api/migrations/versions/0003_call_end_reason_enum.py``). This
module is the Python view of the same vocabulary — a :class:`StrEnum` for
type-safe writes, plus a pre-built :class:`sqlalchemy.dialects.postgresql.ENUM`
the ORM column binds to.

Keep these in sync when adding values: extend the migration AND the enum
below, otherwise INSERTs will fail at the DB boundary.
"""

from __future__ import annotations

from enum import StrEnum

from sqlalchemy.dialects.postgresql import ENUM as PgEnum


class CallEndReason(StrEnum):
    """Reasons a call row transitions to a terminal status."""

    # happy path
    NORMAL_HANGUP = "normal_hangup"
    SOFT_CAP_REACHED = "soft_cap_reached"

    # SIP outcomes (callee side)
    USER_UNAVAILABLE = "user_unavailable"  # → status=no_answer
    USER_REJECTED = "user_rejected"  # → status=busy

    # answering machine detection (callee picked up, but not a person)
    VOICEMAIL_REACHED = "voicemail_reached"  # → status=no_answer
    MACHINE_UNAVAILABLE = "machine_unavailable"  # → status=no_answer

    # SIP failures (transport / media / trunk)
    SIP_TRUNK_FAILURE = "sip_trunk_failure"
    CONNECTION_TIMEOUT = "connection_timeout"
    MEDIA_FAILURE = "media_failure"

    # API-side dispatch failures
    # The from-number's carrier has no LiveKit trunk configured (operator
    # config error, e.g. LIVEKIT_DIDWW_SIP_OUTBOUND_TRUNK_ID unset). Raised
    # before any LiveKit room exists.
    CARRIER_ROUTE_FAILED = "carrier_route_failed"
    ROOM_CREATE_FAILED = "room_create_failed"
    AGENT_DISPATCH_FAILED = "agent_dispatch_failed"
    SIP_PARTICIPANT_FAILED = "sip_participant_failed"

    # voicebot-side anomalies
    AGENT_ERROR = "agent_error"
    WORKER_SHUTDOWN = "worker_shutdown"
    # A BYO provider key was rejected at session build and the org had
    # fallback disabled - fails fast by design. Mid-call provider failures
    # map to agent_error, except a per-call (mode B) BYO llm endpoint that
    # fails repeatedly, which maps to llm_endpoint_failed below.
    PROVIDER_KEY_ERROR = "provider_key_error"
    # A per-call BYO llm endpoint (mode B) returned non-recoverable errors on
    # 3 consecutive turns. Mode B has no failover by design, so the voicebot
    # says a short goodbye and ends the call instead of burning the caller's
    # minutes until the wall-clock soft cap.
    LLM_ENDPOINT_FAILED = "llm_endpoint_failed"

    # inbound calls Hail refused before answering
    INSUFFICIENT_FUNDS = "insufficient_funds"  # org balance is zero
    NO_AGENT = "no_agent"  # number has no live voice agent
    # the workspace already had its limit of live calls (hailhq.core.plans)
    TOO_MANY_CALLS = "too_many_calls"
    # this caller already had CALLS_PER_CALLER live calls (hailhq.core.plans)
    TOO_MANY_CALLS_FROM_CALLER = "too_many_calls_from_caller"

    # backstop (sweeper force-released the call after max_duration + grace)
    SWEEPER_TIMEOUT = "sweeper_timeout"

    # catch-all
    UNKNOWN = "unknown"


# SQLAlchemy column type. ``create_type=True`` so ``Base.metadata.create_all``
# (used in tests against a fresh DB) emits the CREATE TYPE before the table
# CREATE; in production we never run create_all, so the migration's explicit
# CREATE TYPE is what actually owns this in real environments.
CallEndReasonDB = PgEnum(
    *(v.value for v in CallEndReason),
    name="call_end_reason",
    create_type=True,
)


# Hail-side failures before the dial started: the phone never rang.
PRE_DIAL_FAILURES: tuple[str, ...] = (
    CallEndReason.CARRIER_ROUTE_FAILED.value,
    CallEndReason.ROOM_CREATE_FAILED.value,
    CallEndReason.AGENT_DISPATCH_FAILED.value,
)
# With a failed dial. ``sip_participant_failed`` proves no ring only where
# the writer sets it for a dial refused before any INVITE (the ownership
# check call does); POST /calls sets it for any failed dial, which may have
# rung the phone, so its callers use ``PRE_DIAL_FAILURES``.
SETUP_FAILURES: tuple[str, ...] = (
    *PRE_DIAL_FAILURES,
    CallEndReason.SIP_PARTICIPANT_FAILED.value,
)


__all__ = ["PRE_DIAL_FAILURES", "SETUP_FAILURES", "CallEndReason", "CallEndReasonDB"]
