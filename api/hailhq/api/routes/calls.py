"""Routes for the v1 outbound calls API.

POST /calls - originate an outbound call (provisions a LiveKit room,
dispatches the voicebot, and places the SIP outbound through the trunk).
GET /calls/{id} - read a single call (org-scoped).
GET /calls - cursor-paginated list (org-scoped, optional status / to filters).
"""

from __future__ import annotations

import asyncio
import logging
from datetime import datetime, timezone
from decimal import Decimal
from typing import Annotated, Any, NoReturn
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response
from fastapi import status as http_status
from hailhq.api.agent_gate import (
    RATE_LIMITED_RESPONSES,
    require_agent_send_allowed,
)
from hailhq.api.audit import actor_of, write_audit_log
from hailhq.api.consent import enforce_consent, isoformat_or_none
from hailhq.api.deps import Principal, get_current_principal
from hailhq.api.errors import unprocessable
from hailhq.api.funds import BILLING_URL, FUNDS_RESPONSES, require_funds
from hailhq.api.idempotency import (
    IdempotencyContext,
    cache_failure,
    idempotency_dep,
    replay_cached,
)
from hailhq.api.numbers import (
    AnswerOnlyNumber,
    connected_call_number,
    no_call_number_refusal,
    resolve_org_number,
)
from hailhq.api.pagination import fetch_cursor_page
from hailhq.api.ratelimit import (
    GENERAL_RATE_LIMITED_RESPONSES,
    merge_rate_limited_responses,
)
from hailhq.api.route_prefixes import request_mount_prefix
from hailhq.api.suppressions import (
    delete_channel_suppression,
    list_channel_suppressions,
)
from hailhq.core.agent_tools.registry import known_tool_names, unlisted_tool_names
from hailhq.core.billing import (
    CALL_META_BILLED,
    CALL_META_DOCUMENTS,
    get_balance_cents,
    has_paid,
)
from hailhq.core.call_allowance import (
    available_cents,
    cap_seconds,
    fees_from_plan,
    hold,
    hold_parts,
    hold_until,
    paid_minutes,
    plan_minutes_left,
    plan_split,
    shorter_limit,
)
from hailhq.core.call_analysis import call_transcript
from hailhq.core.call_end_reasons import CallEndReason
from hailhq.core.call_limits import default_call_limit_seconds, outbound_call_backstop
from hailhq.core.call_trial import (
    TrialRefusal,
    mark_dialed,
    none_left,
    trial_call_refusal,
    trial_status,
)
from hailhq.core.carrier_routing import PBX, voice_route
from hailhq.core.compliance_gate import (
    GateResult,
    SendContent,
    check_call_allowed,
    check_send_intent_released,
)
from hailhq.core.db import get_session, org_lock
from hailhq.core.disclosure import custom_line_metadata
from hailhq.core.free_tests import free_calls_left, lines_over_cost, minute_micros
from hailhq.core.handover import handover_limit, handover_targets
from hailhq.core.internal_webhook import (
    fetch_organization_name,
    quote_call_price,
    quotes_enabled,
)
from hailhq.core.knowledge.access import agent_uses_knowledge
from hailhq.core.languages import SUPPORTED_LANGUAGES
from hailhq.core.livekit import LiveKitClient, WorkerGaveUp
from hailhq.core.models import (
    Agent,
    Call,
    CallEvent,
    OrganizationCallSettings,
    PhoneNumber,
)
from hailhq.core.plans import call_limit_reached
from hailhq.core.pool import (
    CALL_META_FROM_POOL,
    claim_pool_number,
    release_pool_reservation,
)
from hailhq.core.prompts import call_details_section
from hailhq.core.provider_config import (
    load_org_provider_configs,
    own_tts_key_provider,
    provider_cipher,
)
from hailhq.core.recordings import recording_call_metadata
from hailhq.core.schemas import (
    CALL_TRIAL_META,
    TERMINAL_CALL_STATUSES,
    TRANSCRIPT_METADATA_PREFIX,
    CallCreate,
    CallListResponse,
    CallResponse,
    CallStatus,
    CallTranscriptTurn,
    CallTrialResponse,
    SuppressionListResponse,
    VoiceConfig,
)
from hailhq.core.secret_cipher import SecretKeyMissing
from hailhq.core.telemetry_identity import tag_context
from hailhq.core.transcripts import transcript_call_metadata
from hailhq.core.url_guard import UnsafeUrlError, assert_public_https_url
from hailhq.core.voice_catalog import VoiceNeedsOwnKey, with_voice_provider
from hailhq.core.webhook_fanout import call_event_data, fanout_call_event
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

logger = logging.getLogger(__name__)

router = APIRouter(
    prefix="/calls", tags=["calls"], responses=GENERAL_RATE_LIMITED_RESPONSES
)

# CallCreate fields a saved agent supplies when the request leaves them out.
_AGENT_FIELDS = (
    "system_prompt",
    "first_message",
    "ai_disclosure",
    "recording_enabled",
    "follow_caller_language",
    "voice_config",
    "tools",
)


def with_call_details(system_prompt: str | None, context: str | None) -> str | None:
    """``system_prompt`` with the call's ``context`` after it, framed as
    facts about the call (:func:`call_details_section`). Unchanged without
    a context."""
    if not context:
        return system_prompt
    parts = [(system_prompt or "").strip(), call_details_section(context)]
    return "\n\n".join(p for p in parts if p)


def apply_agent_defaults(body: CallCreate, agent: Agent) -> CallCreate:
    """The request merged over the agent: a field the caller sent explicitly
    (even to its default value) wins; everything else comes from the agent.
    ``voice_config`` merges key by key. The agent's voice (``voice_id`` with
    its ``voice_provider``) stays only while the request names neither and
    keeps the agent's language: a voice is chosen for its language, and the
    two halves of a voice never come from different sources."""
    sent = body.model_fields_set
    update: dict = {}
    for field in _AGENT_FIELDS:
        value = getattr(agent, field)
        if field == "voice_config":
            saved = dict(value or {})
            if "voice_config" in sent:
                request = body.voice_config
                keys = request.model_fields_set
                new_language = "language" in keys and (request.language or "en") != (
                    saved.get("language") or "en"
                )
                if keys & {"voice_id", "voice_provider"} or new_language:
                    saved.pop("voice_id", None)
                    saved.pop("voice_provider", None)
                saved.update(request.model_dump(include=keys))
            value = VoiceConfig.model_validate(saved)
        elif field in sent:
            continue
        update[field] = value
    return body.model_copy(update=update)


_DEFAULT_LIST_LIMIT = 50
_MAX_LIST_LIMIT = 200
_CALL_SETUP_FAILED_DETAIL = "call setup failed"


# --------------------------------------------------------------------------- #
# LiveKit client dependency (overridable in tests).
# --------------------------------------------------------------------------- #


_livekit_singleton: LiveKitClient | None = None


async def get_livekit() -> LiveKitClient:
    """Return a process-wide ``LiveKitClient``.

    Built lazily on first request so import-time settings/env aren't
    required. Tests override this via ``app.dependency_overrides``.

    Must be ``async``: ``LiveKitClient()`` constructs an
    ``aiohttp.ClientSession`` which calls ``asyncio.get_running_loop()``.
    A sync FastAPI dep runs in a threadpool worker thread with no loop;
    the async form keeps us on the main event loop.
    """
    global _livekit_singleton
    if _livekit_singleton is None:
        _livekit_singleton = LiveKitClient()
    return _livekit_singleton


async def get_livekit_optional() -> LiveKitClient | None:
    """``get_livekit``, or None when LiveKit is not configured here.

    For routes that touch LiveKit only when a number is registered for
    inbound calls (number release): a server without LiveKit settings must
    still release numbers. Tests override this beside ``get_livekit``.
    """
    try:
        return await get_livekit()
    except ValueError:  # LiveKitAPI: "url must be set" / credentials missing
        return None


async def close_livekit_singleton() -> None:
    """Close the process-wide ``LiveKitClient`` if one was constructed.

    Wired into ``app.lifespan`` shutdown so the underlying aiohttp session
    is released cleanly. No-op when tests override ``get_livekit``.
    """
    global _livekit_singleton
    if _livekit_singleton is not None:
        await _livekit_singleton.aclose()
        _livekit_singleton = None


_NO_FUNDS_FOR_DESTINATION = (
    "insufficient credits for one minute to this destination; "
    f"top up at {BILLING_URL}"
)


async def _refuse_unfunded(
    db: AsyncSession,
    principal: Principal,
    idem: IdempotencyContext | None,
    legs: list[dict[str, str]],
) -> NoReturn:
    """402: the balance does not pay for one minute of the call."""
    await db.rollback()
    # Not cached under the idempotency key: a retry after a top-up must
    # place the call.
    if idem is not None:
        await idem.release()
    # Logged like the compliance gate's denials, so support can tell why
    # the call was refused. Written in its own session.
    actor_user_id, actor_kind = actor_of(principal)
    await write_audit_log(
        organization_id=principal.organization_id,
        api_key_id=principal.api_key_id,
        action="call.blocked",
        resource_type="call",
        resource_id=None,
        payload={"to": legs[0]["number_e164"], "reason": "insufficient_funds"},
        actor_user_id=actor_user_id,
        actor_kind=actor_kind,
    )
    raise HTTPException(
        status_code=http_status.HTTP_402_PAYMENT_REQUIRED,
        detail=_NO_FUNDS_FOR_DESTINATION,
    )


# Plans page: a bigger plan takes more calls at once.
_PLANS_URL = f"{BILLING_URL}#plan"

# OpenAPI doc for the calls-at-once 429, merged with the rate limits' 429s.
TOO_MANY_CALLS_RESPONSES: dict[int | str, dict[str, Any]] = {
    429: {
        "description": (
            "Also returned, without a Retry-After header, when the workspace "
            "already has the most calls at once its plan allows; try again "
            "when a call ends."
        )
    },
}


async def _refuse_blocked(
    principal: Principal,
    idem: IdempotencyContext | None,
    to: str,
    gate: GateResult,
) -> NoReturn:
    """403: the compliance gate or the send intent check refused the call."""
    actor_user_id, actor_kind = actor_of(principal)
    await write_audit_log(
        organization_id=principal.organization_id,
        api_key_id=principal.api_key_id,
        action="call.blocked",
        resource_type="call",
        resource_id=None,
        payload={"to": to, "reason": gate.reason, "checks": gate.checks},
        actor_user_id=actor_user_id,
        actor_kind=actor_kind,
    )
    raise await cache_failure(
        idem,
        HTTPException(status_code=http_status.HTTP_403_FORBIDDEN, detail=gate.reason),
    )


TRIAL_CALL_IN_PROGRESS = (
    "Your free trial call is still going. Place the next one when it ends."
)
TRIAL_CALLS_KEEP_FAILING = (
    "The last free trial calls to this phone or from your workspace could not "
    "start, so none of them was used up. If your agent uses your own AI "
    "provider key, check it. Then try again in an hour."
)
# Trial refusals that pass with time: 429, not a reason to get a number.
_TRIAL_WAITS = {
    TrialRefusal.IN_PROGRESS: TRIAL_CALL_IN_PROGRESS,
    TrialRefusal.KEEPS_FAILING: TRIAL_CALLS_KEEP_FAILING,
}


async def _refuse_no_number(
    db: AsyncSession,
    principal: Principal,
    idem: IdempotencyContext | None,
    refusal: TrialRefusal | None,
) -> NoReturn:
    """422: the workspace has no number of its own that can place calls
    with no ``from``, and this call cannot be a free trial call (``refusal``
    says why; None: it has a connected number to name). Not cached under
    the idempotency key: the caller fixes it (gets a number, or names one)
    and retries with the same key. A refusal in ``_TRIAL_WAITS`` gets
    429: the next trial call may go later."""
    if refusal in _TRIAL_WAITS:
        if idem is not None:
            await idem.release()
        raise HTTPException(
            status_code=http_status.HTTP_429_TOO_MANY_REQUESTS,
            detail=_TRIAL_WAITS[refusal],
        )
    msg = await no_call_number_refusal(db, principal.organization_id, trial=refusal)
    if idem is not None:
        await idem.release()
    raise unprocessable(
        msg,
        loc=["body", "from"],
        reason=refusal.value if refusal is not None else "no_calling_number",
    )


async def _refuse_too_many_calls(
    db: AsyncSession,
    principal: Principal,
    idem: IdempotencyContext | None,
    to: str,
    limit: int,
) -> NoReturn:
    """429: the workspace already has ``limit`` live phone calls."""
    await db.rollback()
    # Not cached under the idempotency key: a retry once a call ends must
    # place the call.
    if idem is not None:
        await idem.release()
    actor_user_id, actor_kind = actor_of(principal)
    await write_audit_log(
        organization_id=principal.organization_id,
        api_key_id=principal.api_key_id,
        action="call.blocked",
        resource_type="call",
        resource_id=None,
        payload={"to": to, "reason": CallEndReason.TOO_MANY_CALLS.value},
        actor_user_id=actor_user_id,
        actor_kind=actor_kind,
    )
    raise HTTPException(
        status_code=http_status.HTTP_429_TOO_MANY_REQUESTS,
        detail=(
            "too many calls at once: your workspace has the most calls in "
            f"progress its plan allows ({limit}); try again when one ends, "
            f"or upgrade your plan at {_PLANS_URL}"
        ),
    )


async def _cap_to_balance(
    db: AsyncSession,
    principal: Principal,
    idem: IdempotencyContext | None,
    max_duration_seconds: int,
    *,
    legs: list[dict[str, str]],
    documents: bool = False,
) -> tuple[int, tuple[Decimal, datetime, Decimal, Decimal, Decimal] | None]:
    """Shorten the call's time limit to what the plan and the balance pay
    for, and the hold to set aside for it (cents, until, the price per
    minute and per call, plan minutes; see hailhq.core.call_allowance).
    Takes the org lock, held until the call row is committed. 402 when the
    balance does not pay for one minute. When the price is unknown (the
    quote failed), the limit is at most the default and nothing is held, or
    402 when the balance is 0 or below: plan minutes cannot be set aside
    without a price."""
    org = principal.organization_id
    quote = await quote_call_price(str(org), legs, documents=documents)
    if quote is None:
        if await get_balance_cents(db, org) <= 0:
            await _refuse_unfunded(db, principal, idem, legs)
        logger.warning("call price unknown for org %s; default limit", org)
        return (
            shorter_limit(max_duration_seconds, default_call_limit_seconds()),
            None,
        )
    per_minute, per_call = quote.cents_per_minute, quote.cents_per_call
    await org_lock(db, org)
    now = datetime.now(timezone.utc)
    on_plan_left = (
        await plan_minutes_left(db, org, now=now)
        if quote.plan_minutes_per_minute > 0 or quote.plan_minutes_per_call > 0
        else Decimal(0)
    )
    # The per-call fee first: from the plan when its minutes cover it.
    fee_paid, on_plan_left, fee_plan = fees_from_plan(
        on_plan_left, [(per_call, quote.plan_minutes_per_call)]
    )
    fee = per_call - fee_paid
    minutes, on_plan = plan_split(
        await available_cents(db, org, now=now), on_plan_left, quote, fee
    )
    if minutes < 1:
        await _refuse_unfunded(db, principal, idem, legs)
    seconds = shorter_limit(max_duration_seconds, cap_seconds(minutes))
    cents, plan = hold_parts(quote, fee, paid_minutes(seconds), on_plan)
    until = hold_until(now, seconds)
    return seconds, (cents, until, per_minute, per_call, plan + fee_plan)


async def _cleanup_partial_livekit(
    lk: LiveKitClient,
    room_name: str | None,
    dispatch_id: str | None,
) -> None:
    """Best-effort cleanup for a partially-provisioned LiveKit call."""
    if room_name is None:
        return

    if dispatch_id is not None:
        try:
            await lk.delete_dispatch(dispatch_id, room_name)
        except Exception:  # pragma: no cover - logged, never re-raised
            logger.warning(
                "livekit dispatch cleanup failed for room=%s dispatch_id=%s",
                room_name,
                dispatch_id,
                exc_info=True,
            )

    try:
        await lk.delete_room(room_name)
    except Exception:  # pragma: no cover - logged, never re-raised
        logger.warning(
            "livekit room cleanup failed for room=%s",
            room_name,
            exc_info=True,
        )


# --------------------------------------------------------------------------- #
# POST /calls
# --------------------------------------------------------------------------- #


@router.post(
    "",
    response_model=CallResponse,
    status_code=http_status.HTTP_201_CREATED,
    responses={
        **merge_rate_limited_responses(
            RATE_LIMITED_RESPONSES,
            GENERAL_RATE_LIMITED_RESPONSES,
            TOO_MANY_CALLS_RESPONSES,
        ),
        402: {
            **FUNDS_RESPONSES[402],
            "description": FUNDS_RESPONSES[402]["description"]
            + ". Also returned when the credit left, less what live calls "
            "have set aside, pays for less than one minute to this "
            "destination. A call's time limit is cut to the minutes the "
            "credit pays for.",
        },
    },
)
async def create_call(
    body: CallCreate,
    response: Response,
    request: Request,
    principal: Annotated[Principal, Depends(get_current_principal)],
    db: Annotated[AsyncSession, Depends(get_session)],
    lk: Annotated[LiveKitClient, Depends(get_livekit)],
    idem: Annotated[IdempotencyContext | None, Depends(idempotency_dep)] = None,
) -> CallResponse:
    """Place an outbound AI voice call.

    The call is placed asynchronously — this returns as soon as the call is
    queued, not when it completes. Poll GET /v1/calls/{call_id} for the final
    status and the transcript, or subscribe to webhooks: call.completed (and
    the other call.* events) for the status, call.summarized for the transcript
    and a short summary. Requires recipient_consent=true on the request body;
    Hail does not verify lawful basis to contact the recipient, the caller
    warrants it. If a call's instructions read like a sales or promotional
    pitch, set message_type to marketing; otherwise Hail refuses the call
    with 403. Hail also refuses a marketing call whose instructions show the
    recipient did not agree to hear from you.

    The call goes out from a phone number of your own: the one `from` names,
    or your oldest active number that can place calls. A new workspace with none
    can place a few free trial calls from a Hail number to its own phone,
    once that phone is verified with a code. Other calls are refused with
    422 and the page where you get a number.
    """
    # Replay before any DB or LiveKit work, a retry must not re-dispatch.
    if idem is not None and idem.is_replay:
        cached_id, cached = replay_cached(
            idem, response, request, resource_prefix="/calls"
        )
        actor_user_id, actor_kind = actor_of(principal)
        await write_audit_log(
            organization_id=principal.organization_id,
            api_key_id=principal.api_key_id,
            action="call.create.replayed",
            resource_type="call",
            resource_id=cached_id,
            payload={"to": cached.get("to_e164"), "from": cached.get("from_e164")},
            actor_user_id=actor_user_id,
            actor_kind=actor_kind,
        )
        return CallResponse.model_validate(cached)

    # Saved agent: fills every field the request left out (explicit fields
    # win), stamps calls.agent_id, and may carry its own AI line and cap.
    agent: Agent | None = None
    voice_id_explicit = bool(body.voice_config.voice_id)
    # Read before the agent fills it in: that marks voice_config as sent.
    voice_config_sent = "voice_config" in body.model_fields_set
    if body.agent_id is not None:
        agent = (
            await db.execute(
                select(Agent).where(
                    Agent.id == body.agent_id,
                    Agent.organization_id == principal.organization_id,
                )
            )
        ).scalar_one_or_none()
        if agent is None:
            raise await cache_failure(
                idem,
                HTTPException(
                    status_code=http_status.HTTP_404_NOT_FOUND,
                    detail="agent not found",
                ),
            )
        if agent.status == "paused":
            raise await cache_failure(
                idem,
                HTTPException(
                    status_code=http_status.HTTP_409_CONFLICT,
                    detail="agent is paused",
                ),
            )
        if not agent.voice_enabled:
            raise await cache_failure(
                idem,
                HTTPException(
                    status_code=http_status.HTTP_409_CONFLICT,
                    detail="agent does not answer calls",
                ),
            )
        body = apply_agent_defaults(body, agent)
    # The call's instructions: the request's or the agent's, then this
    # call's own details (``context``), so one saved agent can call each
    # lead with what that lead asked for.
    call_prompt = with_call_details(body.system_prompt, body.context)

    # SSRF guard for a per-call BYO llm.base_url, the full resolving check
    # (DNS + private/loopback/link-local/reserved address rejection), off the
    # event loop so a slow-resolving attacker domain can't stall the worker.
    # LLMConfig's pydantic validator only does cheap https/host syntax checks;
    # this is what actually proves the endpoint is public. Runs before any
    # Call row or LiveKit side effects so a bad URL 422s clean.
    llm_base_url: str | None = None
    if body.llm is not None:
        try:
            llm_base_url = await asyncio.to_thread(
                assert_public_https_url, body.llm.base_url
            )
        except UnsafeUrlError as exc:
            # Deterministic failure, cache it so a same-key retry replays the
            # 422 rather than 409ing on the in-flight sentinel idempotency_dep
            # committed on acquire (matches the consent/compliance/funds/number
            # gates below).
            raise await cache_failure(
                idem,
                HTTPException(
                    status_code=http_status.HTTP_422_UNPROCESSABLE_ENTITY,
                    detail=str(exc),
                ),
            ) from exc

    # Consent attestation gate, reject before any Call row is created.
    try:
        enforce_consent(
            recipient_consent=body.recipient_consent,
            consent_source=body.consent_source,
            message_type=body.message_type,
        )
    except HTTPException as exc:
        raise await cache_failure(idem, exc) from None

    # Tool allowlist gate, reject unknown tool names before any Call row is
    # created. `None` (omitted) means "all tools"; `[]` means "only the
    # tools every call keeps" and is passed through as-is below.
    if body.tools is not None:
        known = known_tool_names()
        unknown = sorted(set(body.tools) - known)
        if unknown:
            raise await cache_failure(
                idem,
                unprocessable(
                    f"unknown tools: {', '.join(unknown)}", loc=["body", "tools"]
                ),
            )
        # The hold tool and the settings guide may be named: every call
        # keeps them whatever the list says, so they are dropped here.
        unlisted = unlisted_tool_names()
        body = body.model_copy(
            update={"tools": [t for t in body.tools if t not in unlisted]}
        )

    # Language/provider compatibility gate, reject before any Call row is
    # created. Deterministic on request + org config, so failures are
    # cached for idempotent replay like the other 422 gates.
    org_rows = await load_org_provider_configs(db, principal.organization_id)
    default_tts = org_rows.get("tts")
    lang = body.voice_config.language or (
        default_tts.params.get("language") if default_tts else None
    )
    if lang is not None:
        body = body.model_copy(
            update={
                "voice_config": body.voice_config.model_copy(update={"language": lang})
            }
        )
        caps = SUPPORTED_LANGUAGES[lang]
        # Both layers share one consent rule: an org BYO row (STT or TTS)
        # that can't serve the requested language 422s here UNLESS the org
        # set fallback_enabled, that flag is consent to house-provider
        # rerouting, so a consenting org sails through and the mismatch is
        # handled downstream in the voicebot (STT degrades to house
        # deepgram; TTS skips the incapable BYO instance for the house
        # chain). Neither layer has a per-call provider override, the
        # org's BYO row (or its absence) is the sole source of truth, so
        # this is checked here regardless of voice_config contents.
        stt_row = org_rows.get("stt")
        if (
            stt_row is not None
            and stt_row.provider not in caps.stt
            and not stt_row.fallback_enabled
        ):
            raise await cache_failure(
                idem,
                unprocessable(
                    f"your BYO stt provider '{stt_row.provider}' does not "
                    f"support language '{lang}'; supported providers: "
                    f"{sorted(caps.stt)}",
                    loc=["body", "voice_config", "language"],
                ),
            )
        if (
            default_tts is not None
            and default_tts.provider not in caps.tts
            and not default_tts.fallback_enabled
        ):
            raise await cache_failure(
                idem,
                unprocessable(
                    f"your BYO tts provider '{default_tts.provider}' does not "
                    f"support language '{lang}'; supported providers: "
                    f"{sorted(caps.tts)}",
                    loc=["body", "voice_config", "language"],
                ),
            )

    # Compliance gate, suppression/DNC, premium-rate prefix, velocity cap.
    # Also before any Call row is created, so a denial has no resource to
    # clean up; the audit entry below carries resource_id=None.
    gate = await check_call_allowed(db, principal.organization_id, body.to)
    if not gate.allowed:
        await _refuse_blocked(principal, idem, body.to, gate)

    # The voice's provider is saved with the call, so the call never looks it
    # up. Found before the pool number is locked: a voice list can be slow.
    # The agent's own voice is not new, so its saved provider is kept. A call
    # that sends that same voice again is not choosing a new one either,
    # unless it names another provider for it: that one is checked.
    agent_voice = (agent.voice_config or {}) if agent else {}
    sent_voice = body.voice_config
    same_voice = voice_config_sent and sent_voice.voice_id == agent_voice.get(
        "voice_id"
    )
    if same_voice and agent_voice.get("voice_provider") is None:
        # An older agent saved no provider. The call keeps the voice as the
        # agent saved it: a provider named here is not trusted unchecked.
        sent_voice = sent_voice.model_copy(update={"voice_provider": None})
    saved_voice = (
        agent_voice
        if not voice_config_sent
        or (
            same_voice
            and sent_voice.voice_provider in (None, agent_voice.get("voice_provider"))
        )
        else None
    )
    try:
        voice_config = (
            await with_voice_provider(
                sent_voice,
                saved_voice,
                own_key_provider=await own_tts_key_provider(
                    db, principal.organization_id
                ),
            )
        ).model_dump()
    except VoiceNeedsOwnKey as exc:
        raise await cache_failure(
            idem, HTTPException(http_status.HTTP_422_UNPROCESSABLE_ENTITY, str(exc))
        ) from exc

    await require_agent_send_allowed(db, principal, "voice", [body.to], idem)
    # 1. Resolve the from-number: explicit `from` → org-owned active. A
    #    workspace with neither places a free trial call from a pool number
    #    to a phone it proved with a code (hailhq.core.call_trial), while it
    #    has trial calls left; any other call is refused: a pool number's
    #    caller ID carries the operator's name, so it never reaches anyone
    #    else. The self-hosted operator key (`shared`) always falls back to
    #    the pool, which is that operator's own. Pool numbers are never
    #    explicitly addressable; naming one would let a caller grab a number
    #    that isn't theirs.
    pool_number: PhoneNumber | None = None
    try:
        from_number = await resolve_org_number(
            db, principal.organization_id, body.from_, capability="voice"
        )
    except AnswerOnlyNumber:
        raise await cache_failure(
            idem,
            unprocessable(
                f"phone number {body.from_} is on a phone system that only "
                "answers calls; add the phone system's address to place calls "
                "from it",
                loc=["body", "from"],
            ),
        ) from None
    if from_number is None and body.from_ is not None:
        raise await cache_failure(
            idem,
            unprocessable(
                f"phone number {body.from_} is not registered to this "
                "organization, is not active, or lacks the voice capability",
                loc=["body", "from"],
            ),
        )
    # Before the intent check, which pays for a model call. Not cached under
    # the idempotency key: the caller fixes it (gets a number, or names one)
    # and retries with the same key. Read without the lock here; the claim
    # below decides under it.
    trial = False
    if from_number is None and principal.auth_kind != "shared":
        # A connected number places calls only when `from` names it, but it
        # is a number of the workspace's own: the refusal names it.
        if await connected_call_number(db, principal.organization_id):
            await _refuse_no_number(db, principal, idem, None)
        refusal = await trial_call_refusal(
            db, principal.organization_id, body.to, lock=False
        )
        if refusal is not None:
            await _refuse_no_number(db, principal, idem, refusal)
        trial = True
    # Trial calls are free.
    if not trial:
        await require_funds(db, principal, idem, "call")
    # Calls at once, a quick check before the pool line and the price quote;
    # the locked check runs again just before the call row.
    if principal.auth_kind != "shared":
        over = await call_limit_reached(db, principal.organization_id, lock=False)
        if over is not None:
            await _refuse_too_many_calls(db, principal, idem, body.to, over.limit)
    # The send intent check reads what the caller wrote (the agent's
    # instructions when the request left them out). It runs after every
    # check that refuses for free, so a call that fails anyway never pays
    # for the model, and before the pool number is locked: it commits and
    # waits for the model. The commit keeps the agent caps' attempt log, so
    # a call refused from here on still counts as an attempt. Calls a person
    # places in the console are not checked: the check covers sends from
    # API keys and MCP. A free trial call is not checked either: it reaches
    # only the workspace's own proved phone, and the workspace may have no
    # credits, so a refused intent (no call row, no trial used) must not
    # buy it model calls without end.
    if not principal.console_session and not trial:
        intent = await check_send_intent_released(
            db,
            SendContent(
                channel="call",
                parts={
                    "instructions": body.system_prompt or "",
                    "call_details": body.context or "",
                    "opening_line": body.first_message or "",
                },
                message_type=body.message_type,
            ),
            body.to,
        )
        gate.checks.update(intent.checks)
        if not intent.allowed:
            await _refuse_blocked(
                principal,
                idem,
                body.to,
                GateResult(allowed=False, reason=intent.reason, checks=gate.checks),
            )
    if from_number is None:
        # A trial call never goes through a line that costs too much.
        costly: tuple[UUID, ...] | None = ()
        if trial:
            left = await free_calls_left(
                db, principal.organization_id, datetime.now(timezone.utc)
            )
            costly = await lines_over_cost(db, body.to, left=left)
        if costly is None:
            await _refuse_no_number(db, principal, idem, TrialRefusal.COUNTRY)
        # Only a number that can call: an SMS-only pool number cannot.
        pool_number = await claim_pool_number(
            db, capability="voice", exclude_ids=costly
        )
        if pool_number is not None and trial:
            # Under the workspace lock until the call row is committed, so
            # two calls at the same moment cannot both take the last trial
            # call. The send intent check above committed, hence the
            # second read.
            refusal = await trial_call_refusal(
                db, principal.organization_id, body.to, lock=True
            )
            if refusal is not None:
                await db.rollback()  # frees the pool number
                await _refuse_no_number(db, principal, idem, refusal)
        if pool_number is None:
            # Transient (no dispatch happened): release the in-flight
            # idempotency sentinel so a same-key retry can succeed once the
            # pool frees up. Without this, the sentinel idempotency_dep
            # committed on acquire would 409 "still processing" on every retry
            # until the 24h TTL, the opposite of the intended behavior.
            if idem is not None:
                await idem.release()
            raise HTTPException(
                status_code=http_status.HTTP_503_SERVICE_UNAVAILABLE,
                detail="shared call line pool exhausted; try again shortly",
            )
        from_number = pool_number

    # 2. Insert the Call row. Pool path needs flush-then-bind: see
    #    claim_pool_number docstring for the FK dance.
    call_metadata = dict(body.metadata)
    if pool_number is not None:
        call_metadata[CALL_META_FROM_POOL] = True
    if trial:
        call_metadata[CALL_TRIAL_META] = True
    # Billed unless this is the unbilled self-hosted shared key. Both real API
    # keys and console/website JWTs are billed, so the mid-call agent funds
    # re-check (internal/agent._shared_denial) applies to them, keying on
    # ``api_key_id is not None`` would wrongly exempt every JWT-placed call.
    # Free trial calls are not billed either.
    call_metadata[CALL_META_BILLED] = principal.auth_kind != "shared" and not trial
    # Priced higher when the agent answers from documents: Hail sets the
    # key, never the caller.
    call_metadata.pop(CALL_META_DOCUMENTS, None)
    documents = agent is not None and await agent_uses_knowledge(
        db, principal.organization_id, agent.id
    )
    if documents:
        call_metadata[CALL_META_DOCUMENTS] = True

    org_call_settings = await db.get(
        OrganizationCallSettings, principal.organization_id
    )
    call_metadata.update(
        recording_call_metadata(
            org_call_settings,
            override=body.recording_enabled,
        )
    )
    # Only the workspace's setting says how long the transcript is kept.
    for key in [k for k in call_metadata if k.startswith(TRANSCRIPT_METADATA_PREFIX)]:
        del call_metadata[key]
    call_metadata.update(transcript_call_metadata(org_call_settings))
    max_duration_seconds = (
        (agent.max_duration_seconds if agent else None)
        or (org_call_settings.max_duration_seconds if org_call_settings else None)
        or default_call_limit_seconds()
    )
    ai_line = custom_line_metadata(agent, org_call_settings)
    # The call's own value, else the agent's, else the workspace's: off
    # unless someone turned it on. An explicit null counts as not given.
    follow_language = body.follow_caller_language
    if follow_language is None and agent is not None:
        follow_language = agent.follow_caller_language
    if follow_language is None:
        follow_language = bool(
            org_call_settings and org_call_settings.follow_caller_language
        )
    if trial:
        # Still under the workspace lock of the check above.
        rate = await minute_micros(from_number.provider, from_number.e164, body.to)
        left = await free_calls_left(
            db, principal.organization_id, datetime.now(timezone.utc)
        )
        max_duration_seconds = left.phone_seconds(rate, at_most=max_duration_seconds)
        if max_duration_seconds <= 0:
            await db.rollback()  # frees the pool number
            await _refuse_no_number(db, principal, idem, none_left(left))
    balance_hold = None
    if call_metadata[CALL_META_BILLED] and quotes_enabled():
        max_duration_seconds, balance_hold = await _cap_to_balance(
            db,
            principal,
            idem,
            max_duration_seconds,
            legs=[
                {
                    "direction": "outbound",
                    "carrier": from_number.provider,
                    "number_e164": body.to,
                    "caller_e164": from_number.e164,
                }
            ],
            documents=documents,
        )
    # Calls at once: under the org lock until the call row is committed, so
    # two calls at the same moment cannot both take the last place. Free
    # trial calls count too.
    if principal.auth_kind != "shared":
        over = await call_limit_reached(db, principal.organization_id)
        if over is not None:
            await _refuse_too_many_calls(db, principal, idem, body.to, over.limit)
    call = Call(
        organization_id=principal.organization_id,
        agent_id=agent.id if agent else None,
        from_number_id=from_number.id,
        from_e164=from_number.e164,
        # The number's carrier decides the SIP trunk (voice_route below).
        provider=from_number.provider,
        to_e164=body.to,
        direction="outbound",
        status="queued",
        voice_config=voice_config,
        # The instructions alone: the call's details (personal data about
        # the person called) go only to the agent, never into the stored row
        # or the API, and Hail's framing stays out of customer answers.
        initial_prompt=body.system_prompt,
        max_duration_seconds=max_duration_seconds,
        metadata_=call_metadata,
    )
    db.add(call)
    if pool_number is not None or balance_hold is not None:
        await db.flush()  # materialize call.id so the FK target exists.
    if pool_number is not None:
        pool_number.reserved_call_id = call.id
    if balance_hold is not None:
        cents, until, per_minute, per_call, plan = balance_hold
        await hold(
            db,
            call.id,
            cents,
            until,
            cents_per_minute=per_minute,
            cents_per_call=per_call,
            plan_minutes=plan,
        )

    await db.commit()
    await db.refresh(call)
    tag_context(
        channel="voice",
        direction="outbound",
        agent_id=call.agent_id,
        call_id=call.id,
        from_=call.from_e164,
        to=call.to_e164,
    )

    # 3. Audit log in a separate transaction; failures must not unwind the call.
    actor_user_id, actor_kind = actor_of(principal)
    await write_audit_log(
        organization_id=principal.organization_id,
        api_key_id=principal.api_key_id,
        action="call.create",
        resource_type="call",
        resource_id=call.id,
        payload={
            "to": call.to_e164,
            "from": call.from_e164,
            "recipient_consent": body.recipient_consent,
            "consent_source": body.consent_source,
            "consent_obtained_at": isoformat_or_none(body.consent_obtained_at),
            "message_type": body.message_type,
            # Compliance-relevant: record when a caller opted out of the
            # spoken AI disclosure, so the decision is attributable later.
            "ai_disclosure": body.ai_disclosure,
            # The per-call or agent choice (null = follow the workspace) and
            # the result, so "why no recording?" is answerable later.
            "recording_override": body.recording_enabled,
            "recording_enabled": call.recording_enabled,
            "compliance": gate.checks,
        },
        actor_user_id=actor_user_id,
        actor_kind=actor_kind,
    )

    # Resolve the org's display name for the spoken TCPA identity
    # disclosure (47 CFR 64.1200(b)(1)). Fail-safe: any lookup failure →
    # None → the voicebot speaks the generic fallback line instead. Run as
    # a task so the up-to-2s lookup overlaps the LiveKit room creation
    # below (only the dispatch metadata needs the result) instead of
    # adding its latency serially; the task never raises, so an abandoned
    # result on the failure path is inert.
    org_name_task = asyncio.create_task(
        fetch_organization_name(str(call.organization_id))
    )

    # 4. External calls, best-effort with status reconciliation.
    room_name: str | None = None
    dispatch_id: str | None = None
    participant = None
    setup_stage = "carrier_route"
    try:
        # Resolve the carrier route first: a carrier with no trunk configured
        # must fail before any LiveKit room exists.
        trunk_id, sip_headers = await voice_route(db, from_number)
        setup_stage = "room_create"
        room_name = await lk.create_room(call.id)
        setup_stage = "agent_dispatch"

        llm_meta: dict | None = None
        if body.llm is not None:
            llm_meta = body.llm.model_dump()
            llm_meta["base_url"] = llm_base_url  # canonicalized by the guard above
            try:
                cipher = provider_cipher()
                llm_meta["api_key_enc"] = cipher.encrypt(llm_meta.pop("api_key"))
            except SecretKeyMissing:
                # Legacy self-host without HAIL_PROVIDER_SECRET_KEY: keep the
                # historical plaintext dispatch rather than breaking mode B.
                logger.warning(
                    "HAIL_PROVIDER_SECRET_KEY unset - per-call llm.api_key "
                    "sent to LiveKit dispatch in plaintext for call_id=%s",
                    call.id,
                )

        # A free trial call reaches only the workspace's own proved phone:
        # no one to hand over to.
        targets = (
            []
            if trial
            else await handover_targets(
                db,
                agent.id if agent else None,
                call.to_e164,
                via_pbx=from_number.provider == PBX,
            )
        )
        handover_seconds = handover_limit(agent)
        transfer_enabled = body.tools is None or "transfer_call" in body.tools
        can_handover = transfer_enabled and any(not t.get("on_call") for t in targets)

        dispatch_id = await lk.dispatch_agent(
            room_name=room_name,
            agent_name="hail-voicebot",
            metadata={
                "call_id": str(call.id),
                "direction": "outbound",
                "from_e164": call.from_e164,
                "to_e164": call.to_e164,
                # A shared pool number says nothing about where the business is.
                CALL_META_FROM_POOL: pool_number is not None,
                # A free trial call keeps its time limit: no extend_call.
                CALL_TRIAL_META: trial,
                "await_agent_ready": True,
                "agent_id": str(agent.id) if agent else None,
                "max_duration_seconds": call.max_duration_seconds,
                "organization_id": str(call.organization_id),
                "voice_config": voice_config,
                "voice_id_explicit": voice_id_explicit,
                "system_prompt": call_prompt,
                "llm": llm_meta,
                "first_message": body.first_message,
                "ai_disclosure": body.ai_disclosure,
                **ai_line,
                "follow_caller_language": follow_language,
                "tools": body.tools,
                "handover_targets": targets,
                "handover_max_duration_seconds": handover_seconds,
                "org_name": await org_name_task,
            },
        )
        setup_stage = "agent_ready"

        async def worker_gave_up() -> bool:
            # The worker finalizes the row itself when it cannot build the
            # session (provider_key_error) and never signals readiness.
            status = await db.scalar(select(Call.status).where(Call.id == call.id))
            return status in TERMINAL_CALL_STATUSES

        await lk.wait_for_agent_ready(room_name, gave_up=worker_gave_up)
        if trial:
            # Kept before the dial: from here the trial call counts, even if
            # the dial fails (it may have rung) or the API stops. A trial
            # call that ended without this mark never dialed.
            try:
                await db.execute(mark_dialed(call.id))
                await db.commit()
            except Exception:
                # The branch below cleans up and writes the failure on this
                # same session. Detached, ``call`` keeps its loaded values
                # through the rollback, even with the database still down.
                db.expunge(call)
                await db.rollback()
                raise
        setup_stage = "sip_participant"
        participant = await lk.create_sip_participant(
            room_name=room_name,
            to_e164=call.to_e164,
            from_e164=call.from_e164,
            sip_trunk_id=trunk_id,
            participant_identity=f"caller-{call.id}",
            max_call_duration_seconds=outbound_call_backstop(
                call.max_duration_seconds,
                handover_seconds if can_handover else 0,
            ),
            **({"headers": sip_headers} if sip_headers else {}),
        )
    except WorkerGaveUp:
        # The worker wrote status, end_reason and the pool release before it
        # left. Nothing to dial: the row below is returned as the worker left
        # it (the `status == "queued"` guard skips the dialing transition).
        logger.info("worker finalized call_id=%s before the dial", call.id)
        await _cleanup_partial_livekit(lk, room_name, dispatch_id)
    except Exception as exc:
        logger.warning(
            "call setup failed for call_id=%s stage=%s",
            call.id,
            setup_stage,
            exc_info=True,
        )
        await _cleanup_partial_livekit(lk, room_name, dispatch_id)
        now = datetime.now(timezone.utc)
        # Coerce via CallEndReason so an unrecognized stage name fails here
        # rather than at the DB ENUM boundary.
        failure_code = (
            CallEndReason.AGENT_DISPATCH_FAILED.value
            if setup_stage == "agent_ready"
            else CallEndReason(f"{setup_stage}_failed").value
        )
        # Guard on a non-terminal status: the voicebot's own dispatch can race
        # this LiveKit-failure path and already finalize the row (e.g.
        # provider_key_error on a BYO session-build failure). This write must
        # lose cleanly rather than clobber that outcome. rowcount gates the
        # event below.
        result = await db.execute(
            update(Call)
            .where(Call.id == call.id, Call.status.not_in(TERMINAL_CALL_STATUSES))
            .values(
                status="failed",
                end_reason=failure_code,
                ended_at=now,
            )
        )
        if (result.rowcount or 0) > 0:
            db.add(
                CallEvent(
                    call_id=call.id,
                    kind="state_change",
                    payload={
                        "from": "queued",
                        "to": "failed",
                        "reason": failure_code,
                    },
                )
            )
            await fanout_call_event(
                db,
                organization_id=call.organization_id,
                event_type="call.failed",
                event_id=call.id,
                data=call_event_data(call, status="failed", end_reason=failure_code),
            )
        # No-op when this call didn't hold a pool reservation.
        await release_pool_reservation(db, call_id=call.id)
        await db.commit()
        if idem is not None:
            # Cache failures too, Stripe-style retries replay rather than
            # re-dispatching. A fresh attempt requires a new Idempotency-Key.
            await idem.store(
                status_code=http_status.HTTP_502_BAD_GATEWAY,
                body={"detail": _CALL_SETUP_FAILED_DETAIL},
            )
        raise HTTPException(
            status_code=http_status.HTTP_502_BAD_GATEWAY,
            detail=_CALL_SETUP_FAILED_DETAIL,
        ) from exc

    # Success: update Call to dialing + insert state-change CallEvent.
    # Guard on `status='queued'`: the voicebot owns the answer transition and,
    # in the rare case the SIP leg goes active before this commit lands, will
    # already have written `in_progress`. The guard makes this write lose that
    # race cleanly instead of clobbering `in_progress` back to `dialing`. The
    # event is emitted only when the row actually transitioned (rowcount).
    now = datetime.now(timezone.utc)
    sip_call_id = getattr(participant, "sip_call_id", None)
    result = await db.execute(
        update(Call)
        .where(Call.id == call.id, Call.status == "queued")
        .values(
            livekit_room=room_name,
            provider_call_sid=sip_call_id,
            status="dialing",
            started_at=now,
        )
    )
    if (result.rowcount or 0) > 0:
        db.add(
            CallEvent(
                call_id=call.id,
                kind="state_change",
                payload={"from": "queued", "to": "dialing"},
            )
        )
    await db.commit()
    await db.refresh(call)

    response.headers["Location"] = f"{request_mount_prefix(request)}/calls/{call.id}"
    call_response = CallResponse.model_validate(call)

    if idem is not None:
        # ``mode="json"`` matches what FastAPI is about to serialize, so a
        # later replay produces the byte-identical body.
        await idem.store(
            status_code=http_status.HTTP_201_CREATED,
            body=call_response.model_dump(mode="json"),
        )

    return call_response


# --------------------------------------------------------------------------- #
# GET /calls/{id}
# --------------------------------------------------------------------------- #


@router.get("/trial", response_model=CallTrialResponse)
async def get_call_trial(
    principal: Annotated[Principal, Depends(get_current_principal)],
    db: Annotated[AsyncSession, Depends(get_session)],
) -> CallTrialResponse:
    """Read the workspace's free trial calls.

    A new workspace with no number of its own that can place calls can place a
    few free trial calls from a Hail number, only to a phone it verified
    with a code. Shows how many it used and has left, whether one is still
    going, and the phones a trial call can reach. ``available`` is false
    when POST /calls would not make a trial call, for example because the
    workspace has a number of its own.
    """
    org_id = principal.organization_id
    # The same rules POST /calls applies before it makes a trial call.
    available = (
        principal.auth_kind != "shared"
        and await resolve_org_number(db, org_id, None, capability="voice") is None
        and not await connected_call_number(db, org_id)
        and not await has_paid(db, org_id)
    )
    return CallTrialResponse(available=available, **await trial_status(db, org_id))


# --------------------------------------------------------------------------- #
# GET /calls/suppressions, DELETE /calls/suppressions/{number}
#
# Registered above GET /{call_id}, which would take "suppressions" as an id.
# --------------------------------------------------------------------------- #


@router.get("/suppressions", response_model=SuppressionListResponse)
async def list_call_suppressions(
    principal: Annotated[Principal, Depends(get_current_principal)],
    db: Annotated[AsyncSession, Depends(get_session)],
    cursor: str | None = Query(default=None),
    limit: int = Query(default=_DEFAULT_LIST_LIMIT, ge=1, le=_MAX_LIST_LIMIT),
) -> SuppressionListResponse:
    """List phone numbers your calls may not reach, newest first.

    Cursor-paginated. A number gets here when the person asked on a call not
    to be called again (``source`` is ``call_request``). POST /v1/calls to it
    answers 403 until you remove it with DELETE /v1/calls/suppressions/{number}.
    """
    return await list_channel_suppressions(
        db,
        organization_id=principal.organization_id,
        channel="voice",
        cursor=cursor,
        limit=limit,
    )


@router.delete(
    "/suppressions/{number}",
    status_code=http_status.HTTP_204_NO_CONTENT,
)
async def delete_call_suppression(
    number: str,
    principal: Annotated[Principal, Depends(get_current_principal)],
    db: Annotated[AsyncSession, Depends(get_session)],
) -> None:
    """Remove one number from the call suppression list, so you can call it again.

    Use it to fix a mistake, such as a person who only said they were not
    interested. It is not consent to call: you need a lawful reason to call
    the person again. Returns 404 if the number was not on the list.
    """
    await delete_channel_suppression(
        db, organization_id=principal.organization_id, recipient=number, channel="voice"
    )


@router.get(
    "/{call_id}",
    response_model=CallResponse,
)
async def get_call(
    call_id: UUID,
    principal: Annotated[Principal, Depends(get_current_principal)],
    db: Annotated[AsyncSession, Depends(get_session)],
) -> CallResponse:
    """Fetch one call by id, including its current status, end reason and
    transcript.

    Org-scoped: returns 404 for a call belonging to a different organization
    (not 403, to avoid confirming the id exists). Use this to poll for the
    final outcome of a call placed with POST /v1/calls. The transcript grows
    while the call runs.
    """
    stmt = select(Call).where(
        Call.transport == "phone",
        Call.id == call_id,
        Call.organization_id == principal.organization_id,
    )
    call = (await db.execute(stmt)).scalar_one_or_none()
    if call is None:
        raise HTTPException(
            status_code=http_status.HTTP_404_NOT_FOUND,
            detail="call not found",
        )
    response = CallResponse.model_validate(call)
    response.transcript = [
        CallTranscriptTurn.model_validate(turn)
        for turn in await call_transcript(db, call.id)
    ]
    return response


# --------------------------------------------------------------------------- #
# GET /calls
# --------------------------------------------------------------------------- #


@router.get(
    "",
    response_model=CallListResponse,
)
async def list_calls(
    principal: Annotated[Principal, Depends(get_current_principal)],
    db: Annotated[AsyncSession, Depends(get_session)],
    cursor: str | None = Query(default=None),
    limit: int = Query(default=_DEFAULT_LIST_LIMIT, ge=1, le=_MAX_LIST_LIMIT),
    status: CallStatus | None = Query(default=None),
    to: str | None = Query(default=None),
) -> CallListResponse:
    """List calls for the caller's organization, newest first.

    Cursor-paginated: pass the returned next_cursor to fetch the next page;
    a null next_cursor means there are no more results. Filter by status or
    destination number (to) to narrow the list.
    """
    stmt = select(Call).where(
        Call.transport == "phone", Call.organization_id == principal.organization_id
    )
    if status is not None:
        stmt = stmt.where(Call.status == status)
    if to is not None:
        stmt = stmt.where(Call.to_e164 == to)
    rows, next_cursor = await fetch_cursor_page(
        db,
        stmt,
        Call.created_at,
        Call.id,
        cursor=cursor,
        limit=limit,
        newest_first=True,
    )

    return CallListResponse(
        items=[CallResponse.model_validate(c) for c in rows],
        next_cursor=next_cursor,
    )


__all__ = ["get_livekit", "router"]
