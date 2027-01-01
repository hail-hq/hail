"""Routes for generic, cross-channel dedicated-number provisioning.

Not SMS-specific: a dedicated PhoneNumber is a shared resource across
voice, SMS, and (later) MMS. Acquisition and listing live here alongside
`POST /numbers/{id}/enable-sms`: the route is SMS-shaped (Messaging
Service attachment) but operates on a PhoneNumber resource by id, so it
stays with the rest of the `/numbers` router rather than splitting onto
`routes/sms.py`.
"""

from __future__ import annotations

import asyncio
import logging
from collections import Counter
from collections.abc import Sequence
from datetime import datetime, timedelta, timezone
from typing import Annotated, Any
from uuid import UUID, uuid4

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response
from fastapi import status as http_status
from hailhq.api import sms_registration
from hailhq.api.agent_channels import (
    ChannelField,
    audit_turned_on,
    turn_on_channels,
)
from hailhq.api.audit import actor_of, write_audit_log
from hailhq.api.connected_numbers import ConnectedNumberError, remove_connected_number
from hailhq.api.deps import Principal, get_current_principal
from hailhq.api.errors import unprocessable
from hailhq.api.funds import FUNDS_RESPONSES
from hailhq.api.idempotency import (
    IdempotencyContext,
    cache_failure,
    idempotency_dep,
    replay_cached,
)
from hailhq.api.number_orders import (
    RetryableError,
    catalog_capabilities,
    purchase_number,
)
from hailhq.api.number_setup import CHANNELS, end_named_agent
from hailhq.api.pagination import fetch_cursor_page
from hailhq.api.ratelimit import GENERAL_RATE_LIMITED_RESPONSES, enforce_route_limit
from hailhq.api.route_prefixes import request_mount_prefix
from hailhq.api.routes.calls import get_livekit_optional
from hailhq.api.routes.verifications import (
    approved_handles,
    refresh_number_verifications,
)
from hailhq.core import (
    inbound_routing,
    number_places,
    sms_setup,
    telephony_catalog,
    verification_hold,
)
from hailhq.core.call_flows import (
    FlowSaveError,
    InboundNotConfigured,
    agent_flow,
    delete_flow,
    is_plain_agent_flow,
    load_flow,
    refresh_registration,
    replace_flow,
    start_agent,
    undo_registration_on_error,
    with_agent,
)
from hailhq.core.carrier_offer import (
    SEARCH_OFFERS_PER_CARRIER,
    CarrierOffer,
    NumberOptionsResponse,
    NumberQuotesResponse,
    OfferVerification,
    PaperworkItem,
    QuoteOffer,
)
from hailhq.core.carrier_routing import CARRIERS, carrier
from hailhq.core.db import get_session, org_lock
from hailhq.core.livekit import LiveKitClient
from hailhq.core.models import Agent, CarrierVerification, NumberOffer, PhoneNumber
from hailhq.core.number_holds import count_held, held_by_others
from hailhq.core.number_offers import (
    PROVIDERS,
    by_request_offers,
    discover_offers,
    rank_offers,
)
from hailhq.core.number_options import (
    number_options,
    offer_paperwork,
    option_key,
    option_status,
)
from hailhq.core.plans import plan_number_cap_cents
from hailhq.core.providers.verification import (
    SmsRegistrationProvider,
    get_verification_provider,
)
from hailhq.core.providers.voice import CarrierNotConfigured
from hailhq.core.regions import REGIONS_RESPONSE, NumberRegionsResponse
from hailhq.core.schemas import (
    Capability,
    NumberAcquireRequest,
    NumberPlacesResponse,
    NumberQuoteRequest,
    PhoneNumberListResponse,
    PhoneNumberResponse,
    PhoneNumberRoutingUpdate,
)
from pydantic import BeforeValidator
from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession

logger = logging.getLogger(__name__)

router = APIRouter(
    prefix="/numbers", tags=["numbers"], responses=GENERAL_RATE_LIMITED_RESPONSES
)

_DEFAULT_LIST_LIMIT = 50
_MAX_LIST_LIMIT = 200

FLOW_NOT_PLAIN = "This number has a call flow. Change it with the call flow settings."
NOT_CONFIGURED = (
    "Incoming calls are not set up on this server. Contact the server's operator."
)
REGISTRATION_FAILED = (
    "Could not update incoming calls for this number. Try again in a few minutes."
)


async def _get_org_number_or_404(
    db: AsyncSession, number_id: UUID, organization_id: UUID
) -> PhoneNumber:
    """Fetch an org-scoped PhoneNumber by id, or raise 404."""
    number = (
        await db.execute(
            select(PhoneNumber).where(
                PhoneNumber.id == number_id,
                PhoneNumber.organization_id == organization_id,
            )
        )
    ).scalar_one_or_none()
    if number is None:
        raise HTTPException(
            status_code=http_status.HTTP_404_NOT_FOUND, detail="number not found"
        )
    return number


@router.post(
    "",
    response_model=PhoneNumberResponse,
    status_code=http_status.HTTP_201_CREATED,
    responses={
        404: {"description": "The quote does not exist for this organization."},
        422: {
            "description": (
                "quote_id is missing (request one from POST /numbers/quotes), "
                "the quote does not match the country or type, the offer is "
                "by_request (ask support for it), or the verification to buy "
                "with is unclear or not usable: you have more than one "
                "approved verification for this number (pass verification_id), "
                "verification_id is not one of your approved verifications "
                "for it, or you are not verified as the subject_type you "
                "passed."
            ),
        },
        402: {
            "description": (
                FUNDS_RESPONSES[402]["description"]
                + ". Also returned when the balance, plus the credit the "
                "verification you buy with set aside, doesn't cover this "
                "number's setup and the first month."
            ),
        },
        409: {
            "description": (
                "The quote expired, the number is taken, the price changed, "
                "expected_total_cents differs from the quoted total, or the "
                "carrier rejected or failed the order. In the last case the credit "
                "hold is refunded and the detail gives the reason. Also returned "
                "when the quote's number was released since it was bought, "
                "and while another workspace runs the ownership check on that "
                "number as a connected number."
            ),
        },
        503: {
            "description": (
                "The carrier lookup or number price is unavailable, or no "
                "inventory matched. Nothing was charged; retry shortly."
            ),
        },
    },
)
async def acquire_number(
    body: NumberAcquireRequest,
    response: Response,
    request: Request,
    principal: Annotated[Principal, Depends(get_current_principal)],
    db: Annotated[AsyncSession, Depends(get_session)],
    lk: Annotated[LiveKitClient | None, Depends(get_livekit_optional)],
    idem: Annotated[IdempotencyContext | None, Depends(idempotency_dep)] = None,
) -> PhoneNumberResponse:
    """Buy a dedicated phone number for the caller's organization.

    This purchases a real number at the carrier and starts a recurring
    monthly fee immediately — it is not a reservation. quote_id is required:
    request live offers from POST /numbers/quotes first, then buy one. The
    number is usable for voice, SMS, or both, as the quote lists.

    A number that needs verification is bought with one of your approved
    verifications. With one, it is used. With more than one (several people
    or companies), pass `verification_id`: the `id` of one of the quote's
    `verifications`, which carry the person's or company's name.
    """
    if idem is not None and idem.is_replay:
        _cached_id, cached = replay_cached(
            idem, response, request, resource_prefix="/numbers"
        )
        return PhoneNumberResponse.model_validate(cached)

    try:
        number = await purchase_number(db, principal, body, lk)
    except RetryableError:
        # Transient (no charge was made): release the in-flight sentinel
        # instead of caching, so a same-key retry can succeed once the carrier
        # recovers.
        if idem is not None:
            await idem.release()
        raise
    except HTTPException as exc:
        raise await cache_failure(idem, exc)

    response.headers["Location"] = (
        f"{request_mount_prefix(request)}/numbers/{number.id}"
    )
    number_response = PhoneNumberResponse.model_validate(number)
    if idem is not None:
        await idem.store(
            status_code=http_status.HTTP_201_CREATED,
            body=number_response.model_dump(mode="json"),
        )
    return number_response


def _reject_if_released(number: PhoneNumber) -> None:
    """422 on a released row. A released row is a tombstone: its PN is
    deleted at Twilio, so any provisioning call against it would 404 into
    an opaque 500."""
    if number.provisioning_state == "unverified":
        raise unprocessable(
            "this number is not checked yet; run the ownership check first",
            loc=["path", "number_id"],
        )
    if number.provisioning_state != "active":
        raise unprocessable(
            f"this number is {number.provisioning_state}; wait for provisioning or acquire a new number",
            loc=["path", "number_id"],
        )


async def _unlink_from_sms_registration(db: AsyncSession, number: PhoneNumber) -> None:
    """Take a number being released off its US SMS registration (Telnyx keeps
    a released number linked to its campaign). Best effort: a failure is
    logged, and the release goes on."""
    if number.sms_registration_id is None:
        return
    row = await db.get(CarrierVerification, number.sms_registration_id)
    plugin = get_verification_provider(number.provider, "sms")
    if row is None or not isinstance(plugin, SmsRegistrationProvider):
        number.sms_registration_id = None
        return
    try:
        await sms_registration.detach_number(row, plugin, number)
    except Exception as exc:
        logger.warning(
            "number %s: SMS registration unlink failed before release (%s)",
            number.id,
            type(exc).__name__,
        )
        number.sms_registration_id = None


async def release_org_number(
    db: AsyncSession, number: PhoneNumber, lk: LiveKitClient | None = None
) -> PhoneNumber:
    """Release a dedicated number at the carrier and mark the row released.

    Idempotent: an already-released row is returned unchanged, and the
    provider tolerates a number that is already gone at the carrier.
    Shared by DELETE /numbers/{id} and the internal dunning release
    (routes/internal/numbers.py) so both paths stay identical.

    A number registered for inbound is taken off the LiveKit trunk first
    (best effort: the carrier release below removes the number either way,
    and a stale trunk entry only wastes a lookup on LiveKit's side).
    """
    # Serialize against enable_sms: it re-checks provisioning_state under the
    # org-keyed advisory lock and then talks to Twilio, so a release that does
    # not contend for the same lock could delete the PN between that re-check
    # and attach_number (an opaque Twilio 404 → 500, and a Messaging Service
    # SID committed onto a tombstone). Transaction-scoped: released at the
    # commit below (or at rollback).
    await org_lock(db, number.organization_id)
    # Re-read under the lock: a concurrent release may have already
    # tombstoned the row after our caller loaded it, or the order reconciler
    # may have just activated a pending order (which sets provider_resource_id).
    await db.refresh(number)
    if number.provisioning_state == "released":
        return number
    if number.provisioning_state == "failed":
        # Dismiss: the hold was already refunded and no carrier number exists,
        # so there is nothing to release. Mark it released; no carrier call.
        if number.released_at is None:
            number.released_at = datetime.now(timezone.utc)
            await db.commit()
        return number
    if number.provisioning_state == "pending":
        raise HTTPException(
            status_code=409,
            detail="Number order is still pending; refresh its status before releasing",
        )
    if number.provider == "pbx":
        if lk is None:
            raise HTTPException(status_code=503, detail=NOT_CONFIGURED)
        try:
            return await remove_connected_number(db, lk, number)
        except ConnectedNumberError as exc:
            raise HTTPException(
                status_code=502,
                detail="could not take the number off the phone system trunk",
            ) from exc
    if number.provider not in CARRIERS:
        logger.warning(
            "number %s (org %s): release refused, carrier %s is not supported",
            number.id,
            number.organization_id,
            number.provider,
        )
        raise HTTPException(
            status_code=409,
            detail="this number cannot be released through the API yet; contact support",
        )
    if number.inbound_registered_at is not None:
        if lk is not None:
            try:
                await inbound_routing.unregister(db, lk, number)
            except inbound_routing.InboundRoutingError:
                logger.warning(
                    "number %s: inbound unregister failed before release (%s)",
                    number.id,
                    number.e164,
                    exc_info=True,
                )
        else:
            logger.warning(
                "number %s: released without LiveKit settings; its inbound "
                "trunk entry (%s) stays until removed by hand",
                number.id,
                number.e164,
            )
        # The row is a tombstone after this call: never leave it "registered".
        number.inbound_registered_at = None
    number.sms_agent_id = None
    await end_named_agent(db, number, *CHANNELS)
    await _unlink_from_sms_registration(db, number)
    try:
        await carrier(number.provider).release(number.provider_resource_id)
    except Exception as exc:
        # Keep the unregister: the row must not still say the number is
        # registered. The customer asked to give the number up, so its flow
        # goes too: the number shows no agent, and no re-check can register
        # it again. Committed here, not before the carrier call, so the org
        # lock is held until the release is done (a commit drops the lock and
        # lets enable_sms or PATCH /numbers/{id} run against a number that is
        # being deleted at the carrier).
        await delete_flow(db, number)
        await db.commit()
        if not isinstance(exc, CarrierNotConfigured):
            raise
        # Carrier not configured: an operator problem, not a server fault.
        # The customer reads this: never the carrier's name or an env var.
        logger.error("%s release failed: %s", number.provider, exc)
        raise HTTPException(
            status_code=503, detail="the carrier is not configured"
        ) from exc
    # Released at the carrier: the number takes no calls, so its flow goes.
    await delete_flow(db, number)
    number.provisioning_state = "released"
    number.released_at = datetime.now(timezone.utc)
    try:
        await db.commit()
    except Exception:
        # The carrier release already happened; until a retry converges the
        # row, the monthly-fee rater keeps billing a number that is gone at
        # Twilio. Loud on purpose.
        logger.error(
            "number %s released at carrier but the DB commit failed; "
            "retry the release to stop billing",
            number.id,
        )
        raise
    return number


@router.delete(
    "/{number_id}",
    status_code=http_status.HTTP_204_NO_CONTENT,
    responses={
        404: {"description": "The number does not exist for this organization."},
        409: {
            "description": (
                "The order is still pending (refresh its status first) or the "
                "number's carrier is unsupported. A failed order is dismissed "
                "with 204 and no carrier call."
            ),
        },
        502: {
            "description": (
                "A connected phone system's number could not be taken off its "
                "inbound trunk; the number stays as it was."
            ),
        },
        503: {
            "description": (
                "The number's carrier is not configured on this server, or, "
                "for a connected phone system's number, inbound calls are not."
            ),
        },
    },
)
async def release_number(
    number_id: UUID,
    principal: Annotated[Principal, Depends(get_current_principal)],
    db: Annotated[AsyncSession, Depends(get_session)],
    lk: Annotated[LiveKitClient | None, Depends(get_livekit_optional)],
) -> None:
    """Release a dedicated number. The monthly fee stops accruing after the
    release month.

    Months already accrued stay owed (the rater bills late, never forgives). A
    number that answered calls is taken off the inbound trunk first."""
    number = await _get_org_number_or_404(db, number_id, principal.organization_id)
    # Best-effort pre-check so an idempotent re-DELETE doesn't append a
    # second audit entry (audit is a safety net, not a correctness gate).
    was_released = (
        number.provisioning_state == "released" or number.released_at is not None
    )
    await release_org_number(db, number, lk)
    if not was_released:
        actor_user_id, actor_kind = actor_of(principal)
        await write_audit_log(
            organization_id=principal.organization_id,
            api_key_id=principal.api_key_id,
            action="number.release",
            resource_type="phone_number",
            resource_id=number.id,
            payload={"e164": number.e164},
            actor_user_id=actor_user_id,
            actor_kind=actor_kind,
        )


_ROUTING_RESPONSES: dict = {
    404: {
        "description": "The number or the agent does not exist for this organization."
    },
    409: {
        "description": (
            "The number has a call flow other than one agent answering. "
            "Change it with PUT /numbers/{number_id}/call-flow."
        )
    },
    422: {"description": "The number lacks the capability the agent would answer on."},
    502: {
        "description": "The number could not be set up or taken off for incoming calls. Try again in a few minutes."
    },
    503: {
        "description": "This server is not configured for inbound calls, or not on the number's carrier."
    },
}


async def _load_org_agent_or_404(
    db: AsyncSession, agent_id: UUID, organization_id: UUID
) -> Agent:
    agent = (
        await db.execute(
            select(Agent).where(
                Agent.id == agent_id, Agent.organization_id == organization_id
            )
        )
    ).scalar_one_or_none()
    if agent is None:
        raise HTTPException(
            status_code=http_status.HTTP_404_NOT_FOUND, detail="agent not found"
        )
    return agent


def _routing_http_error(exc: inbound_routing.InboundRoutingError) -> HTTPException:
    # The customer reads this: never the carrier's name or an env var. ``exc``
    # names both (it is logged by the caller).
    if exc.config:
        return HTTPException(
            status_code=http_status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=(
                "Incoming calls are not set up for this number's carrier on this "
                "server. Contact the server's operator."
            ),
        )
    return HTTPException(
        status_code=http_status.HTTP_502_BAD_GATEWAY, detail=REGISTRATION_FAILED
    )


async def _number_responses(
    db: AsyncSession, numbers: Sequence[PhoneNumber]
) -> list[PhoneNumberResponse]:
    """The numbers as the API returns them, with whether each one's agents
    are paused."""
    ids = {
        agent_id
        for n in numbers
        for agent_id in (n.voice_agent_id, n.sms_agent_id)
        if agent_id is not None
    }
    paused = (
        set(
            (
                await db.execute(
                    select(Agent.id).where(Agent.id.in_(ids), Agent.status == "paused")
                )
            ).scalars()
        )
        if ids
        else set()
    )
    return [
        PhoneNumberResponse.model_validate(n).model_copy(
            update={
                "voice_agent_paused": n.voice_agent_id in paused,
                "sms_agent_paused": n.sms_agent_id in paused,
            }
        )
        for n in numbers
    ]


@router.patch(
    "/{number_id}",
    response_model=PhoneNumberResponse,
    responses=_ROUTING_RESPONSES,
)
async def route_number(
    number_id: UUID,
    body: PhoneNumberRoutingUpdate,
    principal: Annotated[Principal, Depends(get_current_principal)],
    db: Annotated[AsyncSession, Depends(get_session)],
    lk: Annotated[LiveKitClient | None, Depends(get_livekit_optional)],
) -> PhoneNumberResponse:
    """Choose which agent answers this number.

    Setting ``voice_agent_id`` saves the call flow "the agent answers" and
    registers the number for inbound calls; ``null`` deletes the call flow
    and unregisters the number. A number whose call flow is anything other
    than one agent answering gets 409 (unless ``voice_agent_id`` is the
    value the number already shows, which keeps the flow): change it
    with ``PUT /numbers/{number_id}/call-flow``. ``sms_agent_id`` needs the sms
    capability and sets the number up for SMS at the carrier if that has not
    happened yet. A field left out keeps its value.

    The agent does not need the channel on first: calls turn on for the
    ``voice_agent_id`` agent, texts for the ``sms_agent_id`` agent, on every
    number that agent is on. A paused
    agent stays paused and answers nothing: ``voice_agent_paused`` and
    ``sms_agent_paused`` say so.
    """
    # Same org lock release_org_number takes: a PATCH racing a release (or
    # another PATCH) must not commit an agent onto a released row or leave a
    # registered number with no agent.
    await org_lock(db, principal.organization_id)
    number = await _get_org_number_or_404(db, number_id, principal.organization_id)
    await db.refresh(number)
    _reject_if_released(number)
    fields = body.model_fields_set
    if "voice_agent_id" in fields and body.voice_agent_id is not None:
        if "voice" not in number.capabilities:
            raise unprocessable(
                "this number has no voice capability", loc=["body", "voice_agent_id"]
            )
        await _load_org_agent_or_404(db, body.voice_agent_id, principal.organization_id)
    current_flow = None
    if "voice_agent_id" in fields:
        # Only a flow this route could have written is replaced or deleted
        # here. Checked before the SMS setup below, which reaches the carrier.
        current_flow = await load_flow(db, number.id)
        if (
            current_flow is not None
            and not is_plain_agent_flow(current_flow)
            and start_agent(current_flow) == body.voice_agent_id
        ):
            # The value the number already shows (its start agent, or null
            # for a flow with none) changes nothing: a client that sends
            # back what it read keeps its other fields and the flow.
            fields = fields - {"voice_agent_id"}
        elif current_flow is not None and not is_plain_agent_flow(current_flow):
            raise HTTPException(
                status_code=http_status.HTTP_409_CONFLICT, detail=FLOW_NOT_PLAIN
            )
    if "sms_agent_id" in fields and body.sms_agent_id is not None:
        if "sms" not in number.capabilities:
            raise unprocessable(
                "this number has no sms capability", loc=["body", "sms_agent_id"]
            )
        await _load_org_agent_or_404(db, body.sms_agent_id, principal.organization_id)

    if "sms_agent_id" in fields and body.sms_agent_id is not None:
        # Texts can only be answered once the number is set up for SMS at its
        # carrier. Normally done at purchase; this covers numbers bought
        # before that and setups that failed then. Runs before the voice
        # change: a failure here must not roll back a voice registration
        # that already happened at the carrier and LiveKit.
        try:
            await sms_setup.ensure_sms(db, number)
        except sms_setup.SmsSetupError as exc:
            await db.rollback()
            raise _sms_setup_http_error(exc) from exc
        await sms_registration.attach_if_registered(
            db, number, get_verification_provider
        )

    was_registered = number.inbound_registered_at is not None
    try:
        if "voice_agent_id" in fields:
            if body.voice_agent_id is None:
                await delete_flow(db, number)
            elif current_flow is None:
                await replace_flow(db, number, agent_flow(body.voice_agent_id))
            elif start_agent(current_flow) != body.voice_agent_id:
                await replace_flow(
                    db, number, with_agent(current_flow, body.voice_agent_id)
                )
            # LiveKit is only touched when the registration changes: a server
            # without LiveKit settings still routes texts and clears the
            # agent off an unregistered number.
            await refresh_registration(db, lk, number)
        if "sms_agent_id" in fields:
            number.sms_agent_id = body.sms_agent_id
    except FlowSaveError as exc:
        await db.rollback()
        raise unprocessable(exc.msg, loc=["body", "voice_agent_id"]) from exc
    except InboundNotConfigured as exc:
        await db.rollback()
        raise HTTPException(
            status_code=http_status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=NOT_CONFIGURED,
        ) from exc
    except inbound_routing.InboundRoutingError as exc:
        # Rollback expires the row; log the path id, not the ORM attribute.
        await db.rollback()
        logger.warning(
            "number %s inbound routing failed stage=%s",
            number_id,
            exc.stage,
            exc_info=True,
        )
        raise _routing_http_error(exc) from exc
    # Naming an agent turns its channel on, also when the number already had
    # that agent.
    wanted: dict[ChannelField, list[UUID]] = {}
    if body.voice_agent_id is not None:
        wanted["voice_enabled"] = [body.voice_agent_id]
    if body.sms_agent_id is not None:
        wanted["sms_enabled"] = [body.sms_agent_id]
    async with undo_registration_on_error(
        db, lk, number, was_registered=was_registered
    ):
        number.updated_at = datetime.now(timezone.utc)
        # Only the channels the request names are routed by hand.
        await end_named_agent(
            db,
            number,
            *(c for c in CHANNELS if f"{c}_agent_id" in body.model_fields_set),
        )
        turned_on = await turn_on_channels(db, principal.organization_id, wanted)
        await db.commit()
    await db.refresh(number)
    actor_user_id, actor_kind = actor_of(principal)
    await write_audit_log(
        organization_id=principal.organization_id,
        api_key_id=principal.api_key_id,
        action="number.route",
        resource_type="phone_number",
        resource_id=number.id,
        payload={
            "e164": number.e164,
            "voice_agent_id": (
                str(number.voice_agent_id) if number.voice_agent_id else None
            ),
            "sms_agent_id": str(number.sms_agent_id) if number.sms_agent_id else None,
        },
        actor_user_id=actor_user_id,
        actor_kind=actor_kind,
    )
    await audit_turned_on(principal, turned_on)
    return (await _number_responses(db, [number]))[0]


# Declared before "/{number_id}": that route would read "regions" as an id.
@router.get("/regions", response_model=NumberRegionsResponse)
async def list_number_regions(
    principal: Annotated[Principal, Depends(get_current_principal)],
) -> NumberRegionsResponse:
    """US states and Canadian provinces for the ``region`` field of
    ``POST /numbers/quotes``.

    In the US and Canada a city search needs one: city names repeat across
    states."""
    return REGIONS_RESPONSE


# Place searches per workspace per minute (60). A search box asks on each
# pause in typing, and each search can ask Google and the carriers: this
# keeps one workspace's keys from flooding them. Customer copy never states
# the number.
_PLACES_PER_MINUTE = 60
_PLACES_LIMITED = "Too many place searches. Wait a moment, then try again."
_PLACES_RATE_LIMITED_RESPONSES: dict[int | str, dict[str, Any]] = {
    429: {
        **GENERAL_RATE_LIMITED_RESPONSES[429],
        "description": (
            f"{_PLACES_LIMITED} The Retry-After header gives the seconds to wait."
        ),
    }
}

# The place search's default: voice and SMS, as quote_numbers and the CLI's
# quotes ask by default. FastAPI copies a query default per request, so the
# shared list is never changed.
_PLACE_CAPABILITIES: list[Capability] = list(number_places.DEFAULT_CAPABILITIES)


def _unique(value: Any) -> Any:
    """Repeats dropped before the length check: voice,voice,sms is two."""
    return list(dict.fromkeys(value)) if isinstance(value, list) else value


# Declared before "/{number_id}": that route would read "places" as an id.
@router.get(
    "/places",
    response_model=NumberPlacesResponse,
    responses=_PLACES_RATE_LIMITED_RESPONSES,
)
async def find_number_places(
    request: Request,
    principal: Annotated[Principal, Depends(get_current_principal)],
    db: Annotated[AsyncSession, Depends(get_session)],
    country_code: Annotated[
        str,
        Query(
            min_length=2,
            max_length=2,
            pattern="^[A-Za-z]{2}$",
            description="ISO alpha-2 country code, such as US. Case-insensitive.",
        ),
    ],
    query: Annotated[
        str,
        Query(
            min_length=2,
            max_length=64,
            description=(
                "What the person typed, 2 to 64 characters: a city, a nickname "
                "such as NYC, or a part of a city such as Brooklyn."
            ),
        ),
    ],
    capabilities: Annotated[
        list[Capability],
        BeforeValidator(_unique),
        Query(
            min_length=1,
            max_length=2,
            description=(
                "Channels the number must support: voice, sms, or both "
                "(repeat the parameter). Default both. Send the same "
                "capabilities to POST /numbers/quotes."
            ),
        ),
    ] = _PLACE_CAPABILITIES,
    stock: Annotated[
        bool,
        Query(
            description=(
                "Check that each place has numbers in stock. Default true. "
                "With false the answer comes much sooner and a place may "
                "have no numbers: POST /numbers/quotes shows if it has. "
                "Use it for a city's own name. A nickname (NYC) or a part "
                "of a city (Brooklyn) needs the full search, and so does "
                "any text that gets an empty list."
            ),
        ),
    ] = True,
) -> NumberPlacesResponse:
    """Places that match what a person typed and have local numbers in stock.

    Turns a city, a nickname (NYC) or a part of a city (Brooklyn) into up to
    5 places, best match first, each with a local number that has
    `capabilities` (default voice and SMS) in stock now. Only local numbers
    belong to a city. Send a place's `city` and `region` to POST
    /numbers/quotes with `number_type: local` and the same `capabilities`.
    When the place lookup names the city a part of a city belongs to, the
    place comes back with that city (`city` "New York" for Brooklyn), and
    `label` still names the part. In the US and Canada a place has a
    `region` when its numbers name one. When none of the matching places has stock, the
    text as typed is checked as an exact city name too, since a carrier can
    list a city under another spelling. No match is an empty `places` list,
    not an error. `incomplete: true` means the place lookup or a carrier did
    not answer, so the list may be short: try again in a moment.
    Answers are kept for 10 minutes. Too many searches in a short time
    return 429: wait a moment, then try again."""
    country = country_code.upper()
    text = query.strip()
    if len(text) < 2:
        raise unprocessable(
            "query must have at least 2 characters", loc=["query", "query"]
        )
    if telephony_catalog.capabilities(country, "local", "auto") is None:
        raise unprocessable(
            f"we don't offer local numbers in {country} yet",
            loc=["query", "country_code"],
        )
    # Counted only for searches that run: a refused request costs nothing.
    enforce_route_limit(
        request,
        "number-places",
        _PLACES_PER_MINUTE,
        key=f"org:{principal.organization_id}",
        detail=_PLACES_LIMITED,
    )
    # Google and the carriers take seconds. End the transaction the auth
    # lookup opened so this request does not hold a pooled connection.
    await db.commit()
    found = await number_places.find_number_places(
        principal.organization_id, country, text, capabilities, stock=stock
    )
    return NumberPlacesResponse(places=found.places, incomplete=found.incomplete)


# Declared before "/{number_id}": that route would read "options" as an id.
@router.get(
    "/options",
    response_model=NumberOptionsResponse,
    response_model_by_alias=True,
)
async def get_number_options(
    principal: Annotated[Principal, Depends(get_current_principal)],
    db: Annotated[AsyncSession, Depends(get_session)],
    country_code: Annotated[
        str,
        Query(
            min_length=2,
            max_length=2,
            pattern="^[A-Za-z]{2}$",
            description="ISO alpha-2 country code, such as CH.",
        ),
    ],
    capabilities: Annotated[
        list[Capability] | None,
        Query(
            max_length=2,
            description=(
                "Optional. Keep only options that do all these jobs, priced "
                "and listed for these jobs only, the same as /numbers/quotes. "
                "Without it, options are priced for every job they do, and "
                "each number type shows its best option in this order: "
                "buy now before order by hand, then ready now, then options "
                "that do every job the type offers (even when a number that "
                "does fewer jobs costs less), then lower price, then fewer "
                "papers."
            ),
        ),
    ] = None,
) -> NumberOptionsResponse:
    """The number types sold in a country, one row each.

    For a person and for a business it gives the best option: price,
    capabilities, the papers needed, and whether this organization already has
    them verified. Reads the bundled catalog and your verifications. It calls
    no carrier, so prices are catalog prices and the live quote may differ
    slightly."""
    verifications = await _offer_verifications(db, principal.organization_id)
    return number_options(
        country_code.upper(),
        verifications,
        list(dict.fromkeys(capabilities)) if capabilities else None,
    )


@router.get(
    "/{number_id}",
    response_model=PhoneNumberResponse,
)
async def get_number(
    number_id: UUID,
    principal: Annotated[Principal, Depends(get_current_principal)],
    db: Annotated[AsyncSession, Depends(get_session)],
) -> PhoneNumberResponse:
    """Fetch one dedicated number by id, including its capabilities and state.

    Org-scoped: returns 404 for a number belonging to a different
    organization. Read-only: a pending order is advanced by the background
    reconciler, never by this request.
    """
    number = await _get_org_number_or_404(db, number_id, principal.organization_id)
    return (await _number_responses(db, [number]))[0]


@router.get(
    "",
    response_model=PhoneNumberListResponse,
)
async def list_numbers(
    principal: Annotated[Principal, Depends(get_current_principal)],
    db: Annotated[AsyncSession, Depends(get_session)],
    cursor: str | None = Query(default=None),
    limit: int = Query(default=_DEFAULT_LIST_LIMIT, ge=1, le=_MAX_LIST_LIMIT),
) -> PhoneNumberListResponse:
    """List dedicated numbers owned by the caller's organization.

    Cursor-paginated, newest first. Only org-owned numbers are listed —
    shared pool numbers used for outbound calls never appear here. Failed
    orders that were dismissed (DELETE) are not listed.
    """
    stmt = select(PhoneNumber).where(
        PhoneNumber.organization_id == principal.organization_id,
        PhoneNumber.is_pool.is_(False),
        # A dismissed failed order is hidden; normally released numbers stay
        # listed as tombstones.
        or_(
            PhoneNumber.provisioning_state != "failed",
            PhoneNumber.released_at.is_(None),
        ),
    )
    rows, next_cursor = await fetch_cursor_page(
        db,
        stmt,
        PhoneNumber.created_at,
        PhoneNumber.id,
        cursor=cursor,
        limit=limit,
        newest_first=True,
    )
    return PhoneNumberListResponse(
        items=await _number_responses(db, rows),
        next_cursor=next_cursor,
    )


@router.post(
    "/{number_id}/enable-sms",
    response_model=PhoneNumberResponse,
    responses={
        404: {"description": "The number does not exist for this organization."},
        502: {
            "description": "SMS could not be enabled on this number; the reason is in the server log."
        },
        503: {
            "description": "SMS is not configured for this number's carrier on this server."
        },
    },
)
async def enable_sms(
    number_id: UUID,
    principal: Annotated[Principal, Depends(get_current_principal)],
    db: Annotated[AsyncSession, Depends(get_session)],
) -> PhoneNumberResponse:
    """Set up a dedicated number for SMS at its carrier.

    Hail does this itself when an sms-capable number becomes active and when
    a texts agent is assigned, so this call is only needed to repair a number
    whose setup failed, or an older one whose service lacks the inbound
    text settings. Idempotent — an already-enabled number gets those settings
    set again and returns its current state. A US long code is also put on
    the org's approved US SMS registration. Fails with 422 for a released
    number or one that lacks sms capability.
    """
    number = await _get_org_number_or_404(db, number_id, principal.organization_id)

    _reject_if_released(number)

    if "sms" not in number.capabilities:
        raise unprocessable(
            "this number does not support sms (fixed at purchase time by the "
            "carrier); acquire a new number with sms capability instead",
            loc=["path", "number_id"],
        )

    # Idempotent: an already-enabled number is attached to its Messaging
    # Service; re-attaching would error at Twilio. The service's inbound
    # settings are set again (older services lack them), then the current
    # state is returned.
    if number.messaging_service_sid is not None:
        try:
            await sms_setup.refresh_sms(number)
        except sms_setup.SmsSetupError as exc:
            raise _sms_setup_http_error(exc) from exc
        # Repairs a number whose attach to the org's approved SMS
        # registration failed. Under the org lock: a person's registration
        # takes one number, so two attaches at once must not both pass.
        await org_lock(db, principal.organization_id)
        await sms_registration.attach_if_registered(
            db, number, get_verification_provider
        )
        await db.commit()
        return (await _number_responses(db, [number]))[0]

    # Serialize with purchases, routing and releases in this org (see
    # ``org_lock``): two parallel enables would otherwise both see no service
    # and each create one. Re-read under the lock: a concurrent enable may
    # have attached THIS number, a concurrent release may have tombstoned it.
    await org_lock(db, principal.organization_id)
    await db.refresh(number, ["messaging_service_sid", "provisioning_state"])
    _reject_if_released(number)
    try:
        await sms_setup.ensure_sms(db, number)
    except sms_setup.SmsSetupError as exc:
        raise _sms_setup_http_error(exc) from exc
    await sms_registration.attach_if_registered(db, number, get_verification_provider)
    await db.commit()
    return (await _number_responses(db, [number]))[0]


def _sms_setup_http_error(exc: sms_setup.SmsSetupError) -> HTTPException:
    # The customer reads this: never the carrier's name, its reason or an
    # env var (those are in the log for the operator).
    if exc.stage == "unavailable":
        return HTTPException(
            status_code=503, detail="SMS is not available on this number's carrier"
        )
    return HTTPException(
        status_code=http_status.HTTP_502_BAD_GATEWAY,
        detail="SMS could not be enabled on this number right now. "
        "Try again later or contact support.",
    )


@router.post("/quotes", response_model=NumberQuotesResponse)
async def quote_numbers(
    body: NumberQuoteRequest,
    principal: Annotated[Principal, Depends(get_current_principal)],
    db: Annotated[AsyncSession, Depends(get_session)],
):
    """Compare live, org-specific offers. Prices include setup + monthly rent.

    Recommends a ready offer with the lowest monthly rent, then setup cost.
    Blocked offers sort by verification effort. SMS capability does not waive
    messaging registration requirements. `provider` is ignored: Hail compares
    every carrier. A US or Canada `toll_free` search that asks for `sms`
    returns only carriers whose toll-free numbers Hail can register for
    texting.

    A number support orders by hand comes back as an offer with
    `by_request: true` and no `e164`, after the offers you can buy. It is never
    recommended and POST /numbers refuses it: ask support. Its `quote_id`
    works for GET /verifications/requirements and POST /verifications. Only
    without `area_code`, `city`, `contains`, `ends_with` and `e164`.

    Search by digits with `contains` (such as 777) or `ends_with` (such as
    2026): every offer has those digits after the country code. A search
    (digits, `area_code`, `city` or one `number_type`) returns a longer list
    than a plain look. No match is an empty `offers` list, not an error.

    Send `e164` to quote one exact number again, for example after its quote
    expired, with the same `capabilities` and `number_type` as before. The
    answer holds its offer while it is still free, or no offers once it is no
    longer available.

    Each offer lists `subject_types` (who may verify for it: a person, a
    business, or both) and the `verifications` you can buy it with, each
    with the name of its person or company (`subject_name`), approved first:
    yours of an accepted subject type that are under review, and the
    approved ones the carrier still accepts for this offer. Pass an approved
    one's `id` as `verification_id` to POST /numbers. An offer that needs
    verification is `ready` when one of them is approved.

    Send `subject_type` (`person` or `business`) to get offers for that
    subject only: offers that do not accept it are left out, the rest come
    best first in the same order as GET /numbers/options, and each lists the
    `paperwork` that subject must give. Without it, nothing changes.
    """

    # Numbers support orders by hand: catalog offers, not live stock, so a
    # place or digit search (area code, city, digits, one exact number)
    # leaves them out. Only carriers Hail
    # can file a verification with.
    def asked_by_request(kind: str) -> list[CarrierOffer]:
        if body.area_code or body.city or body.contains or body.ends_with or body.e164:
            return []
        return by_request_offers(
            body.country_code,
            kind,
            body.capabilities,
            [p for p in PROVIDERS if get_verification_provider(p) is not None],
        )

    # Only number types some carrier sells, or lists by request with an
    # offer for this search, are searched. A kind with neither is not
    # offered: 422, never an empty list. ``body.provider`` is deprecated and
    # ignored.
    by_request_by_kind: dict[str, list[CarrierOffer]] = {}
    if body.number_type:
        by_request_by_kind[body.number_type] = asked_by_request(body.number_type)
        if not by_request_by_kind[body.number_type]:
            catalog_capabilities(body.country_code, body.number_type, "auto")
        kinds = [body.number_type]
    else:
        kinds = []
        for k in ("local", "mobile", "national", "toll_free"):
            by_request_by_kind[k] = asked_by_request(k)
            if (
                telephony_catalog.capabilities(body.country_code, k, "auto") is not None
                or by_request_by_kind[k]
            ):
                kinds.append(k)
        if not kinds:
            raise unprocessable(
                f"we don't offer numbers in {body.country_code} yet",
                loc=["body", "country_code"],
            )
    # A verification the carrier approved since it was last read counts for
    # this quote. Then Hail's approved rows per number type: the carriers
    # only confirm each is still valid.
    await refresh_number_verifications(
        db,
        get_verification_provider,
        principal.organization_id,
        body.country_code,
        kinds,
    )
    approvals = {
        kind: await approved_handles(
            db,
            get_verification_provider,
            principal.organization_id,
            body.country_code,
            kind,
            PROVIDERS,
        )
        for kind in kinds
    }
    verifications = await _offer_verifications(db, principal.organization_id)
    # A search shows a longer list to pick from; a plain look, or one exact
    # number, keeps each carrier's usual few (limits and stored rows:
    # carrier_offer.py).
    searched = body.number_type is not None or any(
        v is not None
        for v in (body.area_code, body.city, body.contains, body.ends_with)
    )
    count = SEARCH_OFFERS_PER_CARRIER if searched and body.e164 is None else None
    city = body.city
    if body.e164:
        # Quoted before (its price ran out, for example): where it was listed
        # helps the carrier find it again, as in the purchase check.
        city = await db.scalar(
            select(NumberOffer.offer["locality"].astext)
            .where(
                NumberOffer.organization_id == principal.organization_id,
                NumberOffer.offer["e164"].astext == body.e164,
                NumberOffer.offer["locality"].astext.is_not(None),
            )
            .order_by(NumberOffer.expires_at.desc())
            .limit(1)
        )
    # Held numbers are left out below: ask for that many more, so they never
    # fill a carrier's whole answer. At most 50, so one search stays small.
    held_now = await count_held(db, principal.organization_id, body.country_code, kinds)
    wider = min(SEARCH_OFFERS_PER_CARRIER + held_now, 50)
    if count is not None:
        count = wider
    # Carrier discovery takes seconds. End the transaction the auth lookup
    # opened so this request does not hold a pooled connection while it waits.
    await db.commit()

    async def discover(count: int | None) -> list[tuple[list[CarrierOffer], list[str]]]:
        return await asyncio.gather(
            *(
                discover_offers(
                    principal.organization_id,
                    body.country_code,
                    kind,
                    body.capabilities,
                    # Ask only the carriers whose own catalog lists this kind:
                    # the purchase checks the quoted carrier's catalog, and a
                    # quote must never show an offer the purchase would refuse.
                    providers=[
                        p
                        for p in PROVIDERS
                        if telephony_catalog.capabilities(body.country_code, kind, p)
                        is not None
                    ],
                    e164=body.e164,
                    area_code=body.area_code,
                    city=city,
                    region=body.region,
                    approvals=approvals[kind],
                    contains=body.contains,
                    ends_with=body.ends_with,
                    count=count,
                )
                for kind in kinds
            )
        )

    batches = await discover(count)
    by_request = [offer for kind in kinds for offer in by_request_by_kind[kind]]
    offers = rank_offers(
        [offer for batch, _ in batches for offer in batch] + by_request
    )

    # A number another workspace has on hold is not for sale now.
    async def not_held(found: list[CarrierOffer]) -> list[CarrierOffer]:
        held = await held_by_others(
            db, principal.organization_id, {o.e164 for o in found if o.e164}
        )
        return [o for o in found if o.e164 not in held]

    unavailable = {p for _, failures in batches for p in failures}
    free = await not_held(offers)
    if len(free) < len(offers) and count is None and body.e164 is None:
        # A plain look asks each carrier for a few numbers only, and a held
        # one took a place: look further, and keep as many as before.
        places = Counter((o.provider, o.number_type) for o in offers if o.e164)
        await db.commit()
        more = await discover(wider)
        found = await not_held([o for batch, _ in more for o in batch])
        seen = {o.e164 for o in free}
        places.subtract((o.provider, o.number_type) for o in free if o.e164)
        for o in rank_offers(found):
            if o.e164 not in seen and places[(o.provider, o.number_type)] > 0:
                places[(o.provider, o.number_type)] -= 1
                free.append(o)
        free = rank_offers(free)
        # A place left empty by a carrier that did not answer this time is
        # not "no more numbers".
        unavailable |= {
            p
            for kind, (_, failures) in zip(kinds, more)
            for p in failures
            if places[(p, kind)] > 0
        }
    if count is not None:
        # Asked for more than a list shows: each carrier keeps its first ones.
        shown: Counter[tuple[str, str]] = Counter()
        listed = []
        for o in free:
            shown[(o.provider, o.number_type)] += 1
            if (
                o.by_request
                or shown[(o.provider, o.number_type)] <= SEARCH_OFFERS_PER_CARRIER
            ):
                listed.append(o)
        free = listed
    offers = free
    if unavailable:
        logger.warning(
            "number quotes incomplete for org %s: no answer from %s",
            principal.organization_id,
            ", ".join(sorted(unavailable)),
        )
    paperwork: dict[int, list[PaperworkItem]] = {}
    ready_for_subject: set[int] = set()
    if body.subject_type:
        offers, paperwork, ready_for_subject = _for_subject(
            offers, body.subject_type, verifications
        )
    approved_kinds = {
        (country, kind)
        for (_, country, kind), rows in verifications.items()
        if any(
            v.state == "approved"
            and (not body.subject_type or v.subject_type == body.subject_type)
            for v in rows
        )
    }
    expires = datetime.now(timezone.utc) + timedelta(minutes=10)
    for offer in offers:
        row = NumberOffer(
            id=uuid4(),
            organization_id=principal.organization_id,
            # The purchase re-check must search with what was asked for, not
            # with every channel the number happens to support.
            offer={
                **offer.model_dump(mode="json"),
                "requested_capabilities": body.capabilities,
            },
            expires_at=expires,
        )
        db.add(row)
        offer.quote_id = row.id
        rows = _usable_verifications(
            offer,
            verifications.get(
                (offer.provider, offer.country_code, offer.number_type), []
            ),
        )
        # Approved first, then newest first (a stable sort keeps the order).
        offer.verifications = sorted(rows, key=lambda v: v.state != "approved")
        offer.verification = _purchase_verification(offer, rows)
        if offer.by_request and any(v.state == "approved" for v in rows):
            # The catalog says verification is needed; this org has it.
            offer.readiness, offer.regulatory_friction = "ready", "none"
            offer.requirements = []
        # Approved for this kind of number, but not for this one. A number
        # that takes no verification, or whose own is approved, can still
        # wait for something else (a carrier address): another verification
        # would not help it.
        ready = offer.readiness == "ready" and (
            not body.subject_type or offer.by_request or id(offer) in ready_for_subject
        )
        covered = not offer.subject_types or any(
            v.state == "approved"
            and (not body.subject_type or v.subject_type == body.subject_type)
            for v in rows
        )
        offer.reverification = (
            not ready
            and not covered
            and (offer.country_code, offer.number_type) in approved_kinds
        )
    await db.commit()
    # Never a by-request offer: it cannot be bought here.
    # With a subject, only an offer ready for that subject: an approval of the
    # other subject would make the purchase use the wrong verification.
    recommended = next(
        (
            o
            for o in offers
            if o.readiness == "ready"
            and not o.by_request
            and (not body.subject_type or id(o) in ready_for_subject)
        ),
        None,
    )
    # What the plan pays toward the first month of a new number, the same
    # for every offer of this organization: the purchase subtracts it from
    # what credits pay, and decides it again then. A shared key is not billed.
    plan_cap = (
        0
        if principal.auth_kind == "shared"
        else await plan_number_cap_cents(db, principal.organization_id)
    )
    # The public offer drops the carrier and its ids; the stored quote above
    # keeps them for the purchase.
    return NumberQuotesResponse(
        offers=[
            QuoteOffer.model_validate(
                {
                    **o.model_dump(),
                    "paperwork": paperwork.get(id(o)),
                    # Support orders a by-request number: no purchase here.
                    "plan_cents": (
                        0 if o.by_request else min(o.monthly_cents, plan_cap)
                    ),
                }
            )
            for o in offers
        ],
        recommended_quote_id=recommended.quote_id if recommended else None,
        incomplete=bool(unavailable),
        expires_at=expires,
    )


def _for_subject(
    offers: list[CarrierOffer],
    subject: str,
    verifications: dict[tuple[str, str, str], list[OfferVerification]],
) -> tuple[list[CarrierOffer], dict[int, list[PaperworkItem]], set[int]]:
    """Keep the offers that accept ``subject``, best first by the same order
    as GET /numbers/options called with the same capabilities, and the papers
    each one needs from that subject (keyed by ``id(offer)``), and the ids of
    offers ready for ``subject``."""
    ranked: list[tuple[tuple[int, ...], CarrierOffer]] = []
    papers: dict[int, list[PaperworkItem]] = {}
    ready: set[int] = set()
    for offer in offers:
        if offer.subject_types and subject not in offer.subject_types:
            continue
        needs = bool(offer.subject_types)
        found_papers = offer_paperwork(
            offer.country_code, offer.number_type, offer.provider, subject, needs
        )
        if not found_papers.accepted:
            continue
        usable = _usable_verifications(
            offer,
            verifications.get(
                (offer.provider, offer.country_code, offer.number_type), []
            ),
        )
        status, _ = option_status(needs, offer.by_request, subject, usable)
        papers[id(offer)] = found_papers.items
        if status == "ready":
            ready.add(id(offer))
        key = option_key(
            status,
            "by_request" if offer.by_request else "buy",
            0,  # /quotes names its capabilities, so no "missing jobs" term
            len(found_papers.items),
            offer.monthly_cents,
            offer.setup_cents,
            found_papers.known,
        )
        ranked.append((key, offer))
    # A stable sort keeps the live order for offers that tie.
    ranked.sort(key=lambda pair: pair[0])
    return [offer for _, offer in ranked], papers, ready


def _usable_verifications(
    offer: CarrierOffer, rows: list[OfferVerification]
) -> list[OfferVerification]:
    """The verifications this offer can be bought with: of a subject type
    it accepts, and, once approved, one the carrier still accepts for it
    (``offer.approvals``). A by-request offer has no carrier check, so any
    approved one counts. Rows still under review stay: they say what is
    on the way."""
    valid = {a.row_id for a in offer.approvals}
    return [
        v
        for v in rows
        if v.subject_type in offer.subject_types
        and (v.state != "approved" or offer.by_request or v.id in valid)
    ]


def _purchase_verification(
    offer: CarrierOffer, rows: list[OfferVerification]
) -> OfferVerification | None:
    """The deprecated ``verification`` field: the row a purchase without
    verification_id would use. That is the one approved verification the
    carrier accepts, else the newest usable one. ``rows`` is
    ``_usable_verifications``."""
    approved = [v for v in rows if v.state == "approved"]
    if len(approved) == 1:
        return approved[0]
    # ``rows`` is in newest-first order.
    return next(iter(rows), None)


async def _offer_verifications(
    db: AsyncSession, organization_id: UUID
) -> dict[tuple[str, str, str], list[OfferVerification]]:
    """The org's number verifications per carrier, country and number type,
    leaving out cancelled and rejected ones, newest first."""
    rows = (
        (
            await db.execute(
                select(CarrierVerification)
                .where(
                    CarrierVerification.organization_id == organization_id,
                    CarrierVerification.purpose == "number",
                    CarrierVerification.state.not_in(("cancelled", "rejected")),
                )
                .order_by(CarrierVerification.created_at.desc(), CarrierVerification.id)
            )
        )
        .scalars()
        .all()
    )
    held = await verification_hold.open_holds(db, organization_id, [r.id for r in rows])
    out: dict[tuple[str, str, str], list[OfferVerification]] = {}
    for r in rows:
        out.setdefault((r.provider, r.country_code, r.number_type), []).append(
            OfferVerification(
                id=r.id,
                state=r.state,
                subject_type=r.subject_type,
                subject_name=r.subject_name,
                held_cents=held[r.id],
            )
        )
    return out


__all__ = ["release_org_number", "router"]
