"""``POST /internal/agent/opt-out``: the opt_out_of_calls tool saves a
do-not-call request made on a call.

The phone comes from the call row, never from the model: the person Hail
called. Only calls Hail placed save a row: Hail dialed that number, so the
person on the line holds it. A caller ID on a call Hail answers can be
faked, and a faked number would stop the workspace from ever calling the
real person. Hail does not record the carrier's caller ID check
(STIR/SHAKEN) on a call yet; once it does, an inbound call with full
attestation can save a row too. The row is a ``voice``
suppression in the call's workspace (source ``call_request``), the same
kind of row a text STOP adds for texts. The call compliance gate
(``compliance_gate.check_call_allowed``) then refuses the next call to that
phone from this workspace.

Nothing is saved for the workspace's own team: a member's profile phone, a
phone the workspace confirmed (``phone_checks.verified_phones``, the check
call flows and handovers use) or proved with a code, its trial phone
included (``pool.phone_proved_by_code``). Those are the phones the
workspace rings for handovers, call flows and trial calls, and a voice row
would make those calls fail. Nothing is saved for a browser call either: there is no
phone. Nor for Hail's own welcome call: it records its opt-out itself
(``welcome_calls``). On a call of a new user's sample (also Hail's, to the
workspace's own phone) the request marks the run instead
(``welcome_calls.opted_out_at``): the rest of the sample and every later
Hail call to that phone or person stop.

The call's status is not checked: a resent request after the person hung
up must still save. ``add_suppression`` keeps one row per workspace and
phone, so a second request adds nothing.
"""

from __future__ import annotations

import logging
from typing import Annotated, Literal
from uuid import UUID

from fastapi import APIRouter, Depends
from hailhq.api.routes.internal.auth import verify_internal_request
from hailhq.core.agent_tools.opt_out_of_calls import SOURCE
from hailhq.core.compliance_gate import add_suppression
from hailhq.core.db import get_session
from hailhq.core.directory import has_member_phone
from hailhq.core.models import Call, WelcomeCall
from hailhq.core.phone_checks import verified_phones
from hailhq.core.pool import phone_proved_by_code
from hailhq.core.threads import is_e164
from hailhq.core.welcome_calls import WELCOME_CALL_META, hail_pays, sample_step
from pydantic import BaseModel, ConfigDict
from sqlalchemy import func
from sqlalchemy.ext.asyncio import AsyncSession

logger = logging.getLogger(__name__)

router = APIRouter(
    prefix="/internal/agent",
    tags=["internal"],
    include_in_schema=False,
    dependencies=[Depends(verify_internal_request)],
)

# ``suppressions.reason``: the customer reads it in the error of a call
# the gate refuses.
REASON = "the person asked on a call not to be called again"

Refusal = Literal["no_call", "inbound", "no_phone", "own_team", "welcome"]


class OptOutRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    call_id: UUID


class OptOutResponse(BaseModel):
    ok: bool
    reason: Refusal | None = None


def _called_phone(call: Call) -> str | None:
    """The phone Hail dialed. None on a browser call."""
    return call.to_e164 if call.transport == "phone" else None


async def _mark_sample(db: AsyncSession, call: Call) -> bool:
    """Mark the sample run this call belongs to as opted out. False when the
    call names no run of its own workspace and phone."""
    try:
        run_id = UUID(str(call.metadata_.get(WELCOME_CALL_META)))
    except ValueError:
        return False
    run = await db.get(WelcomeCall, run_id, with_for_update=True)
    if (
        run is None
        or run.organization_id != call.organization_id
        or run.phone_e164 != call.to_e164
    ):
        return False
    if run.opted_out_at is None:
        run.opted_out_at = func.now()
    await db.commit()
    logger.info("call %s: the sample's person opted out of calls", call.id)
    return True


@router.post("/opt-out", response_model=OptOutResponse)
async def opt_out(
    body: OptOutRequest,
    db: Annotated[AsyncSession, Depends(get_session)],
) -> OptOutResponse:
    call = await db.get(Call, body.call_id)
    if call is None:
        return OptOutResponse(ok=False, reason="no_call")
    if call.direction == "inbound":
        return OptOutResponse(ok=False, reason="inbound")
    if hail_pays(call.metadata_):
        if sample_step(call.metadata_) is not None and await _mark_sample(db, call):
            return OptOutResponse(ok=True)
        return OptOutResponse(ok=False, reason="welcome")
    phone = _called_phone(call)
    if not is_e164(phone):
        return OptOutResponse(ok=False, reason="no_phone")
    assert phone is not None
    org = call.organization_id
    if (
        await has_member_phone(db, org, phone)
        or await verified_phones(db, org, {phone})
        or await phone_proved_by_code(db, org, phone)
    ):
        return OptOutResponse(ok=False, reason="own_team")
    added = await add_suppression(
        db,
        organization_id=org,
        recipient=phone,
        channel="voice",
        reason=REASON,
        source=SOURCE,
    )
    await db.commit()
    logger.info(
        "call %s: the other party opted out of calls (new=%s)", body.call_id, added
    )
    return OptOutResponse(ok=True)


__all__ = ["REASON", "router"]
