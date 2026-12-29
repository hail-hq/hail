"""Routes for a number's call flow: GET, PUT and DELETE
``/numbers/{number_id}/call-flow``.

The graph rules, storage and inbound registration live in
:mod:`hailhq.core.call_flows`. This module adds the save checks that need
the workspace (agents, people, the number) and the HTTP shape.
"""

from __future__ import annotations

import logging
from collections import Counter
from datetime import datetime, timezone
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Response
from fastapi import status as http_status
from hailhq.api.agent_channels import audit_turned_on, turn_on_channels
from hailhq.api.audit import actor_of, write_audit_log
from hailhq.api.deps import Principal, get_current_principal
from hailhq.api.number_setup import end_named_agent
from hailhq.api.ratelimit import GENERAL_RATE_LIMITED_RESPONSES
from hailhq.api.routes.calls import get_livekit_optional
from hailhq.api.routes.numbers import (
    NOT_CONFIGURED,
    _get_org_number_or_404,
    _reject_if_released,
    _routing_http_error,
)
from hailhq.core import inbound_routing
from hailhq.core.call_flows import (
    BAD_TARGET_ID,
    FOREIGN_AGENT,
    FOREIGN_TARGET,
    MAX_EDGES,
    MAX_NODES,
    MAX_RING_TARGETS,
    FlowError,
    FlowSaveError,
    InboundNotConfigured,
    check_flow_ids,
    check_graph,
    delete_flow,
    load_flow,
    refresh_registration,
    replace_flow,
    ring_kind,
    undo_registration_on_error,
)
from hailhq.core.compliance_gate import check_handover_allowed
from hailhq.core.contact_ids import contact_wire_id, parse_contact_id
from hailhq.core.db import get_session, org_lock
from hailhq.core.handover import country_of, pbx_extension, resolve_people
from hailhq.core.livekit import LiveKitClient
from hailhq.core.models import Agent, CallFlow, PhoneNumber
from hailhq.core.phone_checks import is_hail_number, verified_phones
from hailhq.core.schemas import FlowIn, FlowOut
from hailhq.core.telephony_catalog import sells_in
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

logger = logging.getLogger(__name__)

# A forward ring target with only a phone system extension.
EXTENSION_FORWARD = (
    "{name} has only an extension, and this ring step rings phone numbers. "
    "To reach an extension, let an agent hand the call over."
)
# A handover ring target with only an extension, on a number that is not on
# a phone system.
EXTENSION_NO_PHONE_SYSTEM = (
    "{name} has only an extension, and only a connected phone system can "
    "ring one. Add a phone number for {name}, or choose someone else."
)

router = APIRouter(
    prefix="/numbers", tags=["numbers"], responses=GENERAL_RATE_LIMITED_RESPONSES
)

FLOW_CHANGED = "The call flow changed since you opened it. Reload it and try again."
NO_FLOW = "This number has no call flow. Save one first."
NO_VOICE = "This number cannot take calls. Choose a number that can."
PBX_ONLY_AGENT = (
    "A number on your phone system can only send calls to one agent. "
    "Keep one start step and one agent step."
)

_FLOW_RESPONSES: dict = {
    404: {"description": "The number, or its call flow, does not exist."},
    409: {
        "description": (
            "The call flow changed since you read it. Read it again and send its version."
        )
    },
    422: {
        "description": (
            "The flow breaks one or more rules. Each error names the step (its key) "
            "in `loc`, then the field when the rule is about one field of that step."
        )
    },
    502: {
        "description": "The number could not be registered or unregistered for inbound calls."
    },
    503: {"description": "This server is not configured for inbound calls."},
}


def _flow_422(errors: list[FlowError], *within: str) -> HTTPException:
    """Every error at once, shaped as FastAPI's own validation errors.
    ``within``: the body's field that holds the flow, when it is not the whole
    body."""
    return HTTPException(
        status_code=http_status.HTTP_422_UNPROCESSABLE_ENTITY,
        detail=[
            {
                "loc": (
                    ["body", *within]
                    if e.key is None
                    else [
                        "body",
                        *within,
                        "nodes",
                        e.key,
                        *([e.field] if e.field else []),
                    ]
                ),
                "msg": e.msg,
                "type": "value_error",
            }
            for e in errors
        ],
    )


async def _target_errors(
    db: AsyncSession,
    org_id: UUID,
    key: str,
    wires: list[str],
    *,
    forward: bool,
    pbx: bool,
) -> list[FlowError]:
    # Only a handover ring on a phone system number rings an extension: the
    # agent's handover dials it inside that phone system, which checked it.
    # A forward ring rings phone numbers only (an extension could forward
    # the call back to the Hail number and loop: docs/operations/
    # call-flows.md, "Forward rings to phone system extensions (parked)"),
    # and a carrier number cannot dial an extension.
    extensions = pbx and not forward
    # A person with no phone, or whose phone is not confirmed (its check was
    # stopped, or the phone changed since), is no error: the flow is saved
    # with them, every ring skips them, and they come back in the step's
    # ``skipped_targets`` until their phone is confirmed.
    errs: list[FlowError] = []
    parsed: list[str] = []
    for wire in wires:
        try:
            parsed.append(contact_wire_id(*parse_contact_id(wire)))
        except ValueError:
            errs.append(FlowError(key, BAD_TARGET_ID, "targets"))
    people = await resolve_people(db, org_id, parsed) if parsed else {}
    phones = {p.phone_e164 for p in people.values() if p.phone_e164}
    checked = await verified_phones(db, org_id, phones)
    for wire in parsed:
        person = people.get(wire)
        if person is None:
            errs.append(FlowError(key, FOREIGN_TARGET, "targets"))
            continue
        phone = person.phone_e164
        if not phone:
            if pbx_extension(person.extension) and not extensions:
                msg = EXTENSION_FORWARD if forward else EXTENSION_NO_PHONE_SYSTEM
                errs.append(FlowError(key, msg.format(name=person.name), "targets"))
            continue
        if phone not in checked:
            continue
        country = country_of(phone)
        try:
            sold = country is not None and sells_in(country)
        except Exception:  # e.g. a missing catalog file
            logger.warning("call flow save: sells_in failed", exc_info=True)
            sold = False
        if not sold:
            errs.append(
                FlowError(
                    key,
                    f"Calls cannot reach the country of {person.name}'s phone. "
                    "Choose someone else.",
                    "targets",
                )
            )
            continue
        gate = await check_handover_allowed(db, org_id, phone)
        if not gate.allowed:
            errs.append(
                FlowError(
                    key,
                    f"{person.name}'s phone cannot be called. Choose someone else.",
                    "targets",
                )
            )
            continue
        if await is_hail_number(db, phone):
            errs.append(
                FlowError(
                    key,
                    f"{person.name}'s phone is a Hail number. "
                    "Use a phone that is not a Hail number.",
                    "targets",
                )
            )
    return errs


async def check_targets(
    db: AsyncSession, org_id: UUID, flow: FlowIn, *, pbx: bool = False
) -> list[FlowError]:
    """The save checks for each person a ring step rings: in the workspace
    and, once their phone is confirmed, a country Hail calls, allowed by the
    compliance gate and not a Hail number. A person whose phone is not
    confirmed passes: rings skip them. A person with only a phone system
    extension skips the phone checks on a handover ring of a phone system
    number (``pbx``); any other ring refuses them, since it rings phone
    numbers only. Does not run :func:`check_graph`.

    A ring step with more people than allowed is skipped: ``check_graph``
    already refuses it, and the checks stay bounded."""
    errs: list[FlowError] = []
    for node in flow.nodes:
        if node.kind != "ring" or not node.targets:
            continue
        if len(node.targets) > MAX_RING_TARGETS:
            continue
        errs.extend(
            await _target_errors(
                db,
                org_id,
                node.key,
                node.targets,
                forward=ring_kind(flow, node.key) == "forward",
                pbx=pbx,
            )
        )
    return errs


def _pbx_errors(flow: FlowIn) -> list[FlowError]:
    """A connected phone system number takes only ``start -> agent``: its
    outbound path belongs to the customer's system."""
    kinds = Counter(n.kind for n in flow.nodes)
    nodes = {n.key: n.kind for n in flow.nodes}
    ok = (
        kinds == Counter({"start": 1, "agent": 1})
        and len(flow.edges) == 1
        and flow.edges[0].kind == "next"
        and nodes.get(flow.edges[0].from_key) == "start"
        and nodes.get(flow.edges[0].to_key) == "agent"
    )
    return [] if ok else [FlowError(None, PBX_ONLY_AGENT)]


async def _agent_errors(
    db: AsyncSession, org_id: UUID, flow: FlowIn
) -> list[FlowError]:
    """Each agent step's agent is in the workspace. One with calls turned off
    passes: the save turns calls on. A paused agent passes too: pause is
    checked when a call comes in."""
    ids = {n.agent_id for n in flow.nodes if n.agent_id is not None}
    if not ids:
        return []
    known = set(
        (
            await db.execute(
                select(Agent.id).where(
                    Agent.id.in_(ids), Agent.organization_id == org_id
                )
            )
        ).scalars()
    )
    return [
        FlowError(node.key, FOREIGN_AGENT, "agent_id")
        for node in flow.nodes
        if node.agent_id is not None and node.agent_id not in known
    ]


async def flow_save_errors(
    db: AsyncSession, number: PhoneNumber, flow: FlowIn
) -> list[FlowError]:
    """The save checks that need the workspace and the number (its
    capabilities, agents, people to ring). ``check_graph`` runs apart.
    Shared with hailhq.api.number_setup, which saves a flow with no
    request."""
    org_id = number.organization_id
    errs: list[FlowError] = []
    if "voice" not in number.capabilities:
        errs.append(FlowError(None, NO_VOICE))
    if number.sip_connection_id is not None:
        errs.extend(_pbx_errors(flow))
    pbx = number.sip_connection_id is not None
    return errs + await _workspace_errors(db, org_id, flow, pbx=pbx)


async def _workspace_errors(
    db: AsyncSession, org_id: UUID, flow: FlowIn, *, pbx: bool = False
) -> list[FlowError]:
    # Oversized input already failed check_graph: keep the queries bounded.
    if len(flow.nodes) > MAX_NODES or len(flow.edges) > MAX_EDGES:
        return []
    return await _agent_errors(db, org_id, flow) + await check_targets(
        db, org_id, flow, pbx=pbx
    )


async def check_flow_before_number(
    db: AsyncSession, org_id: UUID, flow: FlowIn, *within: str
) -> None:
    """Refuse (422) a call flow for a number the workspace does not have yet,
    by every rule of :func:`put_call_flow` that does not need the number.
    ``within``: the body's field that holds it."""
    errors = check_graph(flow) + await _workspace_errors(db, org_id, flow)
    if errors:
        raise _flow_422(errors, *within)
    try:
        await check_flow_ids(db, org_id, flow)
    except FlowSaveError as exc:
        raise _flow_422([FlowError(exc.key, exc.msg, exc.field)], *within) from exc


async def _locked_number(
    db: AsyncSession, number_id: UUID, principal: Principal
) -> PhoneNumber:
    # The org lock orders this write against other flow saves, routing
    # changes and releases of the workspace's numbers.
    await org_lock(db, principal.organization_id)
    number = await _get_org_number_or_404(db, number_id, principal.organization_id)
    await db.refresh(number)
    _reject_if_released(number)
    return number


async def _refresh_or_raise(
    db: AsyncSession,
    lk: LiveKitClient | None,
    number: PhoneNumber,
    number_id: UUID,
) -> None:
    """Register or unregister the number to match its flow. On failure,
    roll back (the flow write too) and raise the HTTP error."""
    try:
        await refresh_registration(db, lk, number)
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
            "number %s call flow: inbound routing failed stage=%s",
            number_id,
            exc.stage,
            exc_info=True,
        )
        raise _routing_http_error(exc) from exc


@router.get(
    "/{number_id}/call-flow",
    response_model=FlowOut,
    responses={404: _FLOW_RESPONSES[404]},
)
async def get_call_flow(
    number_id: UUID,
    principal: Annotated[Principal, Depends(get_current_principal)],
    db: Annotated[AsyncSession, Depends(get_session)],
) -> FlowOut:
    """The number's call flow: its steps, arrows, people to ring, layout,
    settings and version. Send the version back with your next save."""
    number = await _get_org_number_or_404(db, number_id, principal.organization_id)
    flow = await load_flow(db, number.id)
    if flow is None:
        raise HTTPException(status_code=http_status.HTTP_404_NOT_FOUND, detail=NO_FLOW)
    return flow


@router.put(
    "/{number_id}/call-flow",
    response_model=FlowOut,
    responses=_FLOW_RESPONSES,
)
async def put_call_flow(
    number_id: UUID,
    body: FlowIn,
    principal: Annotated[Principal, Depends(get_current_principal)],
    db: Annotated[AsyncSession, Depends(get_session)],
    lk: Annotated[LiveKitClient | None, Depends(get_livekit_optional)],
) -> FlowOut:
    """Replace the number's whole call flow.

    Send ``version`` as you last read it, or leave it out to create the
    first flow. A 422 lists every broken rule at once, each with the step's
    key. A person whose phone is not confirmed does not stop the save: Hail
    keeps them in the flow, lists them in the step's ``skipped_targets`` and
    rings them once their phone is confirmed. Saving registers the number for
    inbound calls while the flow can answer, and unregisters it when it
    cannot. The agent of the ``start -> agent`` arrow becomes the number's
    ``voice_agent_id``. Calls turn on for each agent in the flow that had
    them off. A paused agent stays paused: its step has ``agent_paused``.
    """
    number = await _locked_number(db, number_id, principal)
    current = (
        await db.execute(
            select(CallFlow.version).where(CallFlow.phone_number_id == number.id)
        )
    ).scalar_one_or_none()
    if current != body.version:
        raise HTTPException(
            status_code=http_status.HTTP_409_CONFLICT, detail=FLOW_CHANGED
        )

    errors = check_graph(body) + await flow_save_errors(db, number, body)
    if errors:
        raise _flow_422(errors)
    was_registered = number.inbound_registered_at is not None
    try:
        await replace_flow(db, number, body)
    except FlowSaveError as exc:
        await db.rollback()
        raise _flow_422([FlowError(exc.key, exc.msg, exc.field)]) from exc
    await _refresh_or_raise(db, lk, number, number_id)

    async with undo_registration_on_error(
        db, lk, number, was_registered=was_registered
    ):
        flow = await load_flow(db, number.id)
        if flow is None:
            # Written above, in this transaction: never expected.
            logger.error(
                "number %s call flow: not found right after its save", number_id
            )
            raise HTTPException(
                status_code=http_status.HTTP_500_INTERNAL_SERVER_ERROR,
                detail="The call flow could not be saved. Try again.",
            )
        e164 = number.e164
        voice_agent_id = number.voice_agent_id
        number.updated_at = datetime.now(timezone.utc)
        await end_named_agent(db, number, "voice")
        turned_on = await turn_on_channels(
            db,
            principal.organization_id,
            {"voice_enabled": [n.agent_id for n in body.nodes if n.agent_id]},
        )
        await db.commit()

    skipped = [wire for node in flow.nodes for wire in node.skipped_targets]
    if skipped:
        logger.info(
            "number %s call flow: saved with %d targets Hail cannot ring",
            number_id,
            len(skipped),
        )

    actor_user_id, actor_kind = actor_of(principal)
    await write_audit_log(
        organization_id=principal.organization_id,
        api_key_id=principal.api_key_id,
        action="number.call_flow.update",
        resource_type="phone_number",
        resource_id=number_id,
        payload={
            "e164": e164,
            "version": flow.version,
            "voice_agent_id": str(voice_agent_id) if voice_agent_id else None,
            "skipped_targets": skipped,
        },
        actor_user_id=actor_user_id,
        actor_kind=actor_kind,
    )
    await audit_turned_on(principal, turned_on)
    return flow


@router.delete(
    "/{number_id}/call-flow",
    status_code=http_status.HTTP_204_NO_CONTENT,
    response_class=Response,
    responses={
        404: {"description": "The number does not exist."},
        **{k: v for k, v in _FLOW_RESPONSES.items() if k in (502, 503)},
    },
)
async def delete_call_flow(
    number_id: UUID,
    principal: Annotated[Principal, Depends(get_current_principal)],
    db: Annotated[AsyncSession, Depends(get_session)],
    lk: Annotated[LiveKitClient | None, Depends(get_livekit_optional)],
) -> Response:
    """Remove the number's call flow. The number is unregistered for
    inbound calls and loses its ``voice_agent_id``.

    A number with no flow and no agent returns 204 and is not changed."""
    number = await _locked_number(db, number_id, principal)
    # An agent with no flow row (written by an older API during a deploy)
    # still answers calls: clear it and unregister too.
    had_agent = (
        number.voice_agent_id is not None or number.inbound_registered_at is not None
    )
    await end_named_agent(db, number, "voice")
    if not await delete_flow(db, number) and not had_agent:
        # The number itself has nothing to change.
        await db.commit()
        return Response(status_code=http_status.HTTP_204_NO_CONTENT)
    was_registered = number.inbound_registered_at is not None
    await _refresh_or_raise(db, lk, number, number_id)
    async with undo_registration_on_error(
        db, lk, number, was_registered=was_registered
    ):
        e164 = number.e164
        number.updated_at = datetime.now(timezone.utc)
        await db.commit()

    actor_user_id, actor_kind = actor_of(principal)
    await write_audit_log(
        organization_id=principal.organization_id,
        api_key_id=principal.api_key_id,
        action="number.call_flow.delete",
        resource_type="phone_number",
        resource_id=number_id,
        payload={"e164": e164},
        actor_user_id=actor_user_id,
        actor_kind=actor_kind,
    )
    return Response(status_code=http_status.HTTP_204_NO_CONTENT)
