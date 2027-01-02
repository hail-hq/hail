"""POST /internal/agent/call-summary-email: voicebot → API.

After a phone call an agent took, the voicebot's call summary worker
(``hailhq.voicebot.callsummary``) posts the summary here. Hail emails it to
each person the agent names in ``call_summary_to``
(``hailhq.core.call_summary_email``), from the workspace's sender, billed
like any email, through the same funds, compliance and agent send checks as
the agent's other emails.

At most one email per person per call: each email row carries the call and
the person (``emails.metadata``), and a retried post skips a person whose
email row exists, unless SES proved it never took that email. A row another
post is still sending answers ``pending``: its end is not known yet, so the
worker asks again later. People who share an address get one email.

Shared-secret HMAC auth, like the rest of ``routes/internal/``. Not in the
public OpenAPI spec.
"""

from __future__ import annotations

import logging
from typing import Annotated, Literal
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException
from hailhq.api.audit import write_audit_log
from hailhq.api.funds import call_sends_need_funds
from hailhq.api.routes.email_domains import get_email_provider
from hailhq.api.routes.emails import deliver_email, resolve_sender
from hailhq.api.routes.internal.auth import verify_internal_request
from hailhq.core.agent_caps import check_agent_send_allowed
from hailhq.core.billing import has_funds
from hailhq.core.call_analysis import call_duration_seconds, call_transcript
from hailhq.core.call_summary_email import (
    CALL_SUMMARY_META,
    SummaryRecipient,
    summary_email_body,
    summary_email_subject,
    summary_recipients,
)
from hailhq.core.carrier_routing import PBX
from hailhq.core.compliance_gate import check_email_allowed, normalize_recipient
from hailhq.core.db import get_session, key_lock
from hailhq.core.directory import find_by_phone
from hailhq.core.email_agent import may_have_reached_someone
from hailhq.core.email_sender import from_address_for
from hailhq.core.handover import caller_extension
from hailhq.core.models import Agent, Call, Email
from hailhq.core.providers.email import EmailProvider
from hailhq.core.schemas import (
    BROWSER,
    TERMINAL_CALL_STATUSES,
    TRANSCRIPT_ERASED_META,
)
from hailhq.core.threads import is_e164
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import and_, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

logger = logging.getLogger(__name__)

router = APIRouter(
    prefix="/internal/agent",
    tags=["internal"],
    include_in_schema=False,
    dependencies=[Depends(verify_internal_request)],
)

# Longest summary the route takes: the worker cuts it at 1000.
MAX_SUMMARY_CHARS = 2000


class CallSummaryEmailRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    call_id: UUID
    summary: str | None = Field(default=None, max_length=MAX_SUMMARY_CHARS)


Outcome = Literal[
    "sent",
    "failed",
    "pending",
    "skipped:already_sent",
    "skipped:no_sender",
    "blocked:insufficient_funds",
    "blocked:compliance",
    "blocked:agent_caps",
]


class CallSummaryEmailResponse(BaseModel):
    # Wire id -> what became of that person's email.
    results: dict[str, Outcome]


def _number(value: str | None, pbx: bool) -> str | None:
    """A number to name: a full E.164 number, or on a phone system call a
    colleague's extension (as the handover notice shows it). Withheld or
    junk caller IDs name nothing."""
    if is_e164(value) or (pbx and caller_extension(value)):
        return value
    return None


async def _blocked(
    org: UUID, call_id: UUID, wire: str, reason: str, **extra: object
) -> Outcome:
    await write_audit_log(
        organization_id=org,
        api_key_id=None,
        action="agent.call_summary.email_blocked",
        resource_type="call",
        resource_id=call_id,
        payload={"contact_id": wire, "reason": reason, **extra},
        actor_kind="system",
    )
    return f"blocked:{reason}"  # type: ignore[return-value]


async def _earlier(
    db: AsyncSession, org: UUID, call_id: UUID, person: SummaryRecipient
) -> Outcome | None:
    """What an earlier post did with this person's email for this call, under
    this id or to this address (a member who is also a contact): still
    sending, or sent. None when there is none, or when SES proved it never
    took it: that one reached nobody, so this post sends it again."""
    status = (
        await db.execute(
            select(Email.status)
            .where(
                Email.organization_id == org,
                Email.metadata_["call_id"].astext == str(call_id),
                or_(
                    Email.metadata_[CALL_SUMMARY_META].astext == person.contact_id,
                    and_(
                        Email.metadata_[CALL_SUMMARY_META].astext.is_not(None),
                        func.lower(Email.to_addresses[1])
                        == normalize_recipient(person.email),
                    ),
                ),
                may_have_reached_someone(),
            )
            .limit(1)
        )
    ).scalar_one_or_none()
    if status is None:
        return None
    return "pending" if status == "queued" else "skipped:already_sent"


@router.post("/call-summary-email", response_model=CallSummaryEmailResponse)
async def call_summary_email(
    body: CallSummaryEmailRequest,
    db: Annotated[AsyncSession, Depends(get_session)],
    email_provider: Annotated[EmailProvider, Depends(get_email_provider)],
) -> CallSummaryEmailResponse:
    """Email the call's summary to each person its agent names."""
    call = await db.get(Call, body.call_id)
    if (
        call is None
        or call.agent_id is None
        or call.status not in TERMINAL_CALL_STATUSES
    ):
        return CallSummaryEmailResponse(results={})
    org = call.organization_id
    agent = (
        await db.execute(
            select(Agent).where(Agent.id == call.agent_id, Agent.organization_id == org)
        )
    ).scalar_one_or_none()
    if agent is None or not agent.call_summary_to:
        return CallSummaryEmailResponse(results={})
    people = await summary_recipients(db, org, list(agent.call_summary_to))
    if not people:
        return CallSummaryEmailResponse(results={})
    # In the list's order, one per address: a member can also be a contact.
    by_address: dict[str, SummaryRecipient] = {}
    for wire in agent.call_summary_to:
        if (person := people.get(wire)) is not None:
            by_address.setdefault(normalize_recipient(person.email), person)
    waiting = list(by_address.values())
    # Everything read from the call and the agent comes before resolve_sender:
    # a race on minting the hail-mail row rolls the session back, which
    # expires the loaded rows.
    inbound = call.direction == "inbound"
    pbx = call.provider == PBX
    browser = call.transport == BROWSER
    other = _number(call.from_e164 if inbound else call.to_e164, pbx)
    hail_number = call.to_e164 if inbound else call.from_e164
    known = await find_by_phone(db, org, other) if other else None
    turns = await call_transcript(db, call.id)
    subject = summary_email_subject(agent.name, other, browser=browser)
    text = summary_email_body(
        call_id=call.id,
        inbound=inbound,
        other_party=other,
        other_party_name=known.name if known else None,
        hail_number=_number(hail_number, pbx),
        started_at=call.answered_at or call.created_at,
        duration_seconds=call_duration_seconds(call),
        summary=body.summary,
        turns=turns,
        browser=browser,
    )
    # Plain values: a rollback below expires the loaded rows.
    call_id = call.id
    needs_funds = call_sends_need_funds(call)
    try:
        # As for the agent's other emails: a call cannot pick a sending domain.
        sd = await resolve_sender(db, org, None, allow_ambiguous=True)
    except HTTPException:
        return CallSummaryEmailResponse(
            results={p.contact_id: "skipped:no_sender" for p in waiting}
        )
    sender_id, from_address = sd.id, from_address_for(sd, None)
    # resolve_sender may mint the workspace's hail-mail row with a flush
    # only: keep it before a skipped person's rollback below discards it.
    await db.commit()
    results: dict[str, Outcome] = {}
    for person in waiting:
        wire = person.contact_id
        # One email per person per call, also when two posts race: the
        # lock holds until this person's row is committed (or skipped).
        await key_lock(
            db, f"call-summary:{call_id}:{normalize_recipient(person.email)}"
        )
        # Cleared since the worker read the transcript
        # (hailhq.core.transcripts): no summary of it is stored again. The
        # call row is locked for the read, so a sweep that clears the call
        # either finished before it, or skips the call until this person's
        # row is committed and clears that row on a later pass.
        if await db.scalar(
            select(Call.metadata_.has_key(TRANSCRIPT_ERASED_META))
            .where(Call.id == call_id)
            .with_for_update(read=True)
        ):
            await db.rollback()
            break
        if (earlier := await _earlier(db, org, call_id, person)) is not None:
            await db.rollback()
            results[wire] = earlier
            continue
        if needs_funds and not await has_funds(db, org, "email"):
            await db.rollback()
            results[wire] = await _blocked(org, call_id, wire, "insufficient_funds")
            continue
        gate = await check_email_allowed(db, org, [person.email])
        if not gate.allowed:
            await db.rollback()
            results[wire] = await _blocked(
                org,
                call_id,
                wire,
                "compliance",
                detail=gate.reason,
                checks=gate.checks,
            )
            continue
        cap = await check_agent_send_allowed(
            db, org, "email", [normalize_recipient(person.email)]
        )
        if cap is not None:
            # Keep the attempt log, as the agent's other sends do.
            await db.commit()
            results[wire] = await _blocked(
                org, call_id, wire, "agent_caps", detail=cap.reason
            )
            continue
        email = Email(
            organization_id=org,
            email_domain_id=sender_id,
            from_address=from_address,
            to_addresses=[person.email],
            subject=subject,
            body_text=text,
            status="queued",
            provider="ses",
            metadata_={"call_id": str(call_id), CALL_SUMMARY_META: wire},
        )
        db.add(email)
        await db.commit()
        await db.refresh(email)
        await write_audit_log(
            organization_id=org,
            api_key_id=None,
            action="agent.call_summary.email",
            resource_type="email",
            resource_id=email.id,
            payload={
                "call_id": str(call_id),
                "contact_id": wire,
                "message_type": "transactional",
                "compliance": gate.checks,
            },
            actor_kind="system",
        )
        err = await deliver_email(db, email_provider, email, at_most_once=True)
        if err is not None:
            logger.warning("call_id=%s call summary email failed: %s", call_id, err)
            results[wire] = "failed"
        else:
            results[wire] = "sent"
    return CallSummaryEmailResponse(results=results)
