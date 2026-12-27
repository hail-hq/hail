"""Org from-number resolution shared by the phone-channel create routes.

One query shape for both /calls and /sms: explicit ``from`` → that number,
iff org-owned + active (+ capability); otherwise the org's oldest active
number. Keeping it in one place stops the two routes drifting on number-
selection policy (provisioning states, capability checks, ordering).
"""

from __future__ import annotations

from typing import Literal
from uuid import UUID

from hailhq.core.call_trial import CALL_TRIAL_LIMIT, TrialRefusal, trial_calls_used
from hailhq.core.config import settings
from hailhq.core.db import org_lock
from hailhq.core.models import Agent, PhoneNumber, SipConnection
from hailhq.core.sms_reach import (
    can_text_clause,
    number_can_text,
    unreachable_message,
)
from hailhq.core.sms_registration_gate import (
    approved_registration_ids,
    is_us,
    on_approved_registration,
    registered_sms_number,
    us_registration_block,
)
from hailhq.core.urls import join_url
from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession

__all__ = [
    "AnswerOnlyNumber",
    "connected_call_number",
    "no_call_number_refusal",
    "no_sms_number_refusal",
    "numbers_page",
    "pending_sms_number",
    "resolve_org_number",
    "resolve_sms_number",
    "sms_reach_refusal",
]


def numbers_page() -> str:
    """Where a workspace gets a number of its own, named by every refusal
    that needs one: the Numbers page of the console that serves this API
    (``HAIL_BASE_URL``). A deployment with no console (self-hosted) names
    the API route and the CLI command that buy one instead."""
    base = settings.hail_base_url
    if base:
        return join_url(base, "console/numbers")
    return "POST /v1/numbers (hail numbers acquire)"


def no_call_number() -> str:
    """POST /calls with no ``from`` when the workspace has no number that can
    place calls. Calls never go out from a number the workspace does not own
    (free trial calls aside): the caller ID would carry someone else's
    name."""
    return (
        "Calls need a phone number of your own that can place calls. "
        f"Get one at {numbers_page()}, then place the call again."
    )


# Why the call is not a free trial call (hailhq.core.call_trial), said
# before the next step.
_TRIAL_REFUSED = {
    TrialRefusal.COUNTRY: "Free trial calls do not reach this country. ",
    TrialRefusal.NONE_LEFT: (
        f"Your workspace has used its {CALL_TRIAL_LIMIT} free trial calls. "
    ),
    TrialRefusal.PHONE_USED: "This phone has used all its free trial calls. ",
}
TRIAL_CALL_HINT = (
    "Until then, you can place free trial calls to your own phone after you "
    "verify it with a code."
)


async def no_call_number_refusal(
    db: AsyncSession,
    organization_id: UUID,
    *,
    trial: TrialRefusal | None = None,
) -> str:
    """Why a call with no ``from`` has no number to go out from, with the
    next step. ``trial`` says why it is not a free trial call: the trial
    was used up or does not reach the country (said first), or the phone is
    not proved (the trial is
    offered while the workspace has trial calls left).

    A connected number whose phone system takes calls out places calls only
    when ``from`` names it, so the refusal names it. A number the workspace
    already bought that is not active yet (still being set up), or a
    connected one waiting for its ownership check, is named too, so nobody
    buys a second one. Otherwise: get a number."""
    step = await _no_call_number_step(db, organization_id)
    if trial in _TRIAL_REFUSED:
        return _TRIAL_REFUSED[trial] + step
    if (
        trial is TrialRefusal.NOT_PROVED
        and await trial_calls_used(db, organization_id) < CALL_TRIAL_LIMIT
    ):
        return f"{step} {TRIAL_CALL_HINT}"
    return step


async def connected_call_number(db: AsyncSession, organization_id: UUID) -> bool:
    """Whether the workspace has an active connected number whose phone
    system takes calls out. It places calls only when ``from`` names it, but
    it is a number of the workspace's own: a call with no ``from`` is told
    to name it, never made a free trial call."""
    return any(
        provider == "pbx" and state == "active"
        for _, provider, state in await _call_number_rows(db, organization_id)
    )


async def _no_call_number_step(db: AsyncSession, organization_id: UUID) -> str:
    rows = await _call_number_rows(db, organization_id)
    for e164, provider, state in rows:
        if provider == "pbx" and state == "active":
            return (
                f"Set from to {e164} to call through your phone system, or get "
                f"a number at {numbers_page()}."
            )
    for e164, provider, state in rows:
        if provider != "pbx" and state == "pending":
            return (
                f"Your number {e164} is still being set up. Place the call once "
                f"it is active. Its progress is at {numbers_page()}."
            )
    for e164, provider, state in rows:
        if provider == "pbx" and state == "unverified":
            return (
                f"Your connected number {e164} is waiting for its ownership "
                f"check. Finish it at {numbers_page()}, then set from to {e164}."
            )
    return no_call_number()


async def _call_number_rows(db: AsyncSession, organization_id: UUID) -> list:
    """The workspace's numbers that can place calls once active (or, on a
    connected phone system, once ``from`` names them), oldest first."""
    return (
        await db.execute(
            select(
                PhoneNumber.e164, PhoneNumber.provider, PhoneNumber.provisioning_state
            )
            .outerjoin(SipConnection, SipConnection.id == PhoneNumber.sip_connection_id)
            .where(
                PhoneNumber.organization_id == organization_id,
                PhoneNumber.capabilities.any("voice"),
                PhoneNumber.provisioning_state.in_(("active", "pending", "unverified")),
                or_(
                    PhoneNumber.provider != "pbx",
                    SipConnection.livekit_outbound_trunk_id.is_not(None),
                ),
            )
            .order_by(PhoneNumber.created_at.asc())
        )
    ).all()


class AnswerOnlyNumber(ValueError):
    """The named ``from`` is a connected number whose phone system only
    answers: Hail has no address to place calls through it."""


async def own_texting_number(
    db: AsyncSession, organization_id: UUID, to_e164: str
) -> PhoneNumber | None:
    """The workspace's own number that POST /sms with no ``from`` texts
    ``to_e164`` from, or None when no own number may."""
    if is_us(to_e164):
        registered = await registered_sms_number(db, organization_id)
        if registered is not None:
            return registered
    number = await resolve_org_number(
        db, organization_id, None, capability="sms", to_e164=to_e164
    )
    if number is None or await us_registration_block(
        db, organization_id, number, to_e164
    ):
        return None
    return number


async def resolve_org_number(
    db: AsyncSession,
    organization_id: UUID,
    explicit_e164: str | None,
    *,
    capability: str | None = None,
    to_e164: str | None = None,
) -> PhoneNumber | None:
    """Resolve the org-owned sending number for an outbound send.

    ``to_e164`` (texts only): with no ``from``, only a number that can text
    that destination is picked (:mod:`hailhq.core.sms_reach`). A named
    ``from`` is returned either way; the caller checks it with
    :func:`~hailhq.core.sms_reach.number_can_text` and names the reason.

    ``capability`` (e.g. ``"sms"``) additionally requires the number's
    ``capabilities`` array to carry it — a number can legitimately be
    voice-only. Returns ``None`` when nothing matches; the caller owns the
    failure path (calls and texts refuse with 422 and :func:`numbers_page`;
    only the self-hosted operator key falls back to the call pool). A connected
    number is returned only when named explicitly; one with no outbound trunk
    raises :class:`AnswerOnlyNumber`.
    """
    stmt = select(PhoneNumber).where(
        PhoneNumber.organization_id == organization_id,
        PhoneNumber.provisioning_state == "active",
    )
    if capability is not None:
        stmt = stmt.where(PhoneNumber.capabilities.any(capability))
    if explicit_e164 is not None:
        number = (
            await db.execute(stmt.where(PhoneNumber.e164 == explicit_e164))
        ).scalar_one_or_none()
        if number is not None and number.provider == "pbx":
            conn = (
                await db.get(SipConnection, number.sip_connection_id)
                if number.sip_connection_id
                else None
            )
            if conn is None or conn.livekit_outbound_trunk_id is None:
                raise AnswerOnlyNumber(explicit_e164)
        return number
    # A connected number (pbx) is the caller ID only when ``from`` names it:
    # the default is a carrier number, else the caller refuses.
    if to_e164 is not None:
        stmt = stmt.where(can_text_clause(to_e164))
    stmt = (
        stmt.where(PhoneNumber.provider != "pbx")
        .order_by(PhoneNumber.created_at.asc())
        .limit(1)
    )
    return (await db.execute(stmt)).scalar_one_or_none()


async def sms_reach_refusal(
    db: AsyncSession, organization_id: UUID, to_e164: str
) -> str | None:
    """Why no number was picked for a text to ``to_e164``: the refusal from
    :func:`~hailhq.core.sms_reach.unreachable_message` when the org has an
    active text number but none can text there. None when it has no text
    number at all, or one that can text there (the caller keeps its own
    message for those)."""
    if await resolve_org_number(db, organization_id, None, capability="sms") is None:
        return None
    if (
        await resolve_org_number(
            db, organization_id, None, capability="sms", to_e164=to_e164
        )
        is not None
    ):
        return None
    return unreachable_message(to_e164)


async def pending_sms_number(
    db: AsyncSession, organization_id: UUID, to_e164: str
) -> str | None:
    """A number the workspace already bought that can text ``to_e164`` but
    is not active yet (still being set up), or None."""
    return (
        await db.execute(
            select(PhoneNumber.e164)
            .where(
                PhoneNumber.organization_id == organization_id,
                PhoneNumber.provisioning_state == "pending",
                PhoneNumber.capabilities.any("sms"),
                PhoneNumber.provider != "pbx",
                can_text_clause(to_e164),
            )
            .order_by(PhoneNumber.created_at.asc())
            .limit(1)
        )
    ).scalar_one_or_none()


async def no_sms_number_refusal(
    db: AsyncSession, organization_id: UUID, to_e164: str
) -> str:
    """Why a text with no ``from`` has no number to go out from, with the
    next step. A number still being set up is named, so nobody buys a
    second one, as for calls. Otherwise: get a number."""
    pending = await pending_sms_number(db, organization_id, to_e164)
    if pending is not None:
        return (
            f"Your number {pending} is still being set up. Send the text once "
            f"it is active. Its progress is at {numbers_page()}."
        )
    return (
        "Texts need a phone number of your own that can text. "
        f"Get one at {numbers_page()}, then send the text again."
    )


BindResult = Literal["bound", "cannot", "locked"]


def _owes_texts():
    """SQL: the number's texts still go to the agent its purchase named."""
    # Imported here: number_setup imports the calls routes, which import this
    # module.
    from hailhq.api.number_setup import owes_texts

    return owes_texts()


async def _bind_free(
    db: AsyncSession, organization_id: UUID, agent_id: UUID, stmt
) -> tuple[PhoneNumber | None, BindResult]:
    """Bind the number ``stmt`` selects (one row, sms_agent_id still NULL) to
    the agent. Same gates as PATCH /numbers/{id}: the agent is in this org and
    answers texts. Same org lock, and the row is locked, so two calls cannot
    bind one number. Returns ``(number, "bound")``; ``(None, "cannot")`` when
    the agent may not bind, or the number's texts still go to the agent its
    purchase named (the caller may use a free number unbound); or
    ``(None, "locked")`` when no unlocked free row was found (another call
    holds it or took it: the caller must not use it)."""
    agent = (
        await db.execute(
            select(Agent).where(
                Agent.id == agent_id, Agent.organization_id == organization_id
            )
        )
    ).scalar_one_or_none()
    if agent is None or not agent.sms_enabled:
        return None, "cannot"
    await org_lock(db, organization_id)
    free = (
        await db.execute(
            stmt.where(PhoneNumber.sms_agent_id.is_(None))
            .with_for_update(skip_locked=True)
            .execution_options(populate_existing=True)
        )
    ).scalar_one_or_none()
    if free is None:
        return None, "locked"
    if await db.scalar(
        select(PhoneNumber.id).where(PhoneNumber.id == free.id, _owes_texts())
    ):
        return None, "cannot"
    free.sms_agent_id = agent_id
    await db.flush()
    # Tells the caller to audit the bind once it commits.
    db.info["auto_bound_sms_number_id"] = free.id
    return free, "bound"


async def resolve_sms_number(
    db: AsyncSession,
    organization_id: UUID,
    agent_id: UUID | None,
    dialed: PhoneNumber | None,
    to_e164: str | None = None,
) -> PhoneNumber | None:
    """The org number an agent texts from. Order:

    1. the number the person dialed, if it can text and is not routed to
       another agent. Routed to this agent: used. Free: bound to the agent when
       the agent is in the org and ``sms_enabled``, else used unbound.
    2. the oldest text number already routed to this agent.
    3. the oldest text number with no agent: bound to the agent when it is
       ``sms_enabled``, else used unbound. One that still owes its texts to
       the agent its purchase named comes last, and is only used unbound.
    4. None.

    For a US recipient (``to_e164``) whose dialed number is not on an
    approved US SMS registration, the same order is tried first among
    registered numbers only: the send gate lets a US text leave only those.
    With none, the order above applies to every number.

    With ``to_e164``, every step takes only a number that can text that
    destination (:mod:`hailhq.core.sms_reach`); None when no number can.

    A number routed to another agent is never taken. Every automatic bind sets
    ``db.info["auto_bound_sms_number_id"]``; an unbound use sets nothing.
    """
    if (
        to_e164 is not None
        and is_us(to_e164)
        and not await on_approved_registration(db, organization_id, dialed)
    ):
        registered = await _resolve_sms_number(
            db, organization_id, agent_id, None, to_e164, registered_only=True
        )
        if registered is not None:
            return registered
    return await _resolve_sms_number(db, organization_id, agent_id, dialed, to_e164)


async def _resolve_sms_number(
    db: AsyncSession,
    organization_id: UUID,
    agent_id: UUID | None,
    dialed: PhoneNumber | None,
    to_e164: str | None,
    *,
    registered_only: bool = False,
) -> PhoneNumber | None:
    """One pass of :func:`resolve_sms_number`. ``registered_only`` limits
    every step to numbers on an approved US SMS registration."""
    if (
        dialed is not None
        and to_e164 is not None
        and not number_can_text(dialed.provider, dialed.country_code, to_e164)
    ):
        dialed = None  # cannot text this destination: pick as if none was dialed
    if agent_id is None:
        if (
            dialed is not None
            and dialed.provisioning_state == "active"
            and "sms" in dialed.capabilities
        ):
            return dialed
        if registered_only:
            # US destinations only: an approved US registration's numbers are
            # US numbers, which can text the US.
            return await registered_sms_number(db, organization_id)
        return await resolve_org_number(
            db, organization_id, None, capability="sms", to_e164=to_e164
        )
    if (
        dialed is not None
        and dialed.organization_id == organization_id
        and dialed.provisioning_state == "active"
        and "sms" in dialed.capabilities
    ):
        if dialed.sms_agent_id == agent_id:
            return dialed
        if dialed.sms_agent_id is None:
            bound, result = await _bind_free(
                db,
                organization_id,
                agent_id,
                select(PhoneNumber).where(PhoneNumber.id == dialed.id),
            )
            if bound is not None:
                return bound
            if result == "cannot":
                return dialed  # free, agent cannot bind: used unbound
            # "locked": another call is binding it; skip it, never use it.
    base = (
        select(PhoneNumber)
        .where(
            PhoneNumber.organization_id == organization_id,
            PhoneNumber.provisioning_state == "active",
            PhoneNumber.capabilities.any("sms"),
        )
        .order_by(PhoneNumber.created_at)
        .limit(1)
    )
    if to_e164 is not None:
        base = base.where(can_text_clause(to_e164))
    if registered_only:
        base = base.where(
            PhoneNumber.sms_registration_id.in_(
                approved_registration_ids(organization_id)
            )
        )
    routed = (
        await db.execute(base.where(PhoneNumber.sms_agent_id == agent_id))
    ).scalar_one_or_none()
    if routed is not None:
        return routed
    # A number that still owes its texts to the agent its purchase named comes
    # last, and is never bound.
    free = base.where(~_owes_texts())
    bound, result = await _bind_free(db, organization_id, agent_id, free)
    if bound is not None:
        return bound
    unbound = PhoneNumber.sms_agent_id.is_(None)
    if result == "cannot":
        # The agent cannot bind: use the oldest free number unbound.
        found = (await db.execute(free.where(unbound))).scalar_one_or_none()
        if found is not None:
            return found
    return (await db.execute(base.where(unbound, _owes_texts()))).scalar_one_or_none()
