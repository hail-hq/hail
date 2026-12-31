"""POST /internal/welcome-calls — hail-website → API.

hail-website calls this when a new user gives a phone number on the signup
contact card. Hail then calls that phone once, about 45 seconds later, with
its own AI voice agent, and pays for the call (``hailhq.api.welcome_calls``).

Idempotent per user: a second request for the same user returns the first
row (200) and never places a second call. The one change it makes: a call
that still waits for its first code (scheduled, never dialed, its phone not
proved) moves to the phone the request names, so a mistyped phone can be
corrected. A proved or placed call never moves. A phone another user's
welcome call holds is refused with 409. Codes to the old phone still
count toward its rate limits.

Hail's pool line rings only a phone the workspace proved with a code.
``phone_proved`` false: the website sends a phone check code (codes are
free); the call goes out once the code is typed back.

With ``sample``, the request asks instead for the free sample of the
person's own setup, before they pay (``hailhq.core.welcome_calls`` KINDS):
their agent calls them, the call it passes them, a sample caller, a sample
text and a sample email, as their setup has them. ``after_talk``: they just
talked to their agent from the browser, so only the passed call rings, at
once, and goes on from that conversation. One sample per user, per
phone and per workspace, ever; a welcome call does not count against it.
A person or phone that asked Hail not to call them again, on any row, gets
no sample (409). Each 409 names its reason in ``Hail-Error-Code``:
``run_used`` (the phone, person or workspace already had one),
``run_opted_out`` (a do-not-call request), ``run_in_other_workspace`` (the
person's run belongs to another workspace, never answered here).
``POST /internal/welcome-calls/read`` reads a run back for the sample
screen; ``POST /internal/welcome-calls/retry`` rings it again
("Call me again"). The row and its workspace are in the signed body; a
retry body also says ``"action": "retry"``, so a signed read body never
works as a retry.

Shared-secret HMAC auth, same as the rest of ``routes/internal/`` — see
``routes/internal/auth.py``. Not in the public OpenAPI spec.
"""

from __future__ import annotations

import logging
from datetime import UTC, datetime, timedelta
from typing import Annotated, Literal
from uuid import UUID

import phonenumbers
from fastapi import APIRouter, Depends, HTTPException, Response
from fastapi import status as http_status
from hailhq.api.errors import unprocessable
from hailhq.api.routes.internal.auth import verify_internal_request
from hailhq.api.welcome_calls import ring_soon
from hailhq.core.db import get_session
from hailhq.core.free_tests import free_calls_left, phone_call_fits
from hailhq.core.models import Agent, Call, WelcomeCall
from hailhq.core.pool import phone_proved_by_code
from hailhq.core.sms_trial import takes_replies
from hailhq.core.welcome_calls import (
    DIAL_DELAY,
    HOURLY_CAP,
    MAX_RESTARTS,
    SAMPLE_DIAL_DELAY,
    sample_steps,
)
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator
from sqlalchemy import func, select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

logger = logging.getLogger(__name__)

router = APIRouter(
    prefix="/internal",
    tags=["internal"],
    include_in_schema=False,
    dependencies=[Depends(verify_internal_request)],
)

_BAD_PHONE = "Enter the phone in E.164, for example +12025550123."
# Hail-Error-Code of each 409, so the website shows the right line.
RUN_USED = "run_used"
RUN_OPTED_OUT = "run_opted_out"
RUN_IN_OTHER_WORKSPACE = "run_in_other_workspace"
_PHONE_TAKEN = "This phone already had a welcome call."
_SAMPLE_TAKEN = "This phone or workspace already had a test run."
_CAP_REACHED = "Too many welcome calls this hour."
_NO_AGENT = "Name an agent of this workspace."
_NOT_FOUND = "No such welcome call."
_OPTED_OUT = "This person asked Hail not to call them again."
_OTHER_WORKSPACE = "This person's run belongs to another workspace."
_NO_RETRY = "This test run cannot ring again."


def _one_line(value: str) -> str:
    """Spaces and line breaks folded to single spaces: the values go into an
    email subject and a model prompt."""
    return " ".join(value.split())


class SampleIn(BaseModel):
    """What the person's setup does, so the sample plays it: who answers
    calls (``answer``, null for no calls), whether the agent passes callers
    to their phone, and whether it texts and emails."""

    model_config = ConfigDict(extra="forbid")

    # The workspace's agent. Null only for a number with no AI.
    agent_id: UUID | None = None
    answer: Literal["ai", "phone_first", "phone"] | None = None
    handover: bool = False
    # The person talked to the agent from the browser and it passes that call
    # to their phone now: the run rings only the passed call, which goes on
    # from that conversation.
    after_talk: bool = False
    texts: bool = False
    # The person ticked the optional consent to test texts on the test run
    # page. A phone in the US, its territories or Canada gets the test text
    # only with it: texts there go from Hail's shared code number, whose
    # registration sends test texts only to people who agreed to them. Other
    # countries follow the destination's own rules, as code texts do.
    text_consent: bool = False
    # The version of the consent wording the person ticked (the website's
    # trial consent version). Required with ``text_consent``; kept on the row
    # with the time of the request.
    text_consent_version: str | None = Field(default=None, max_length=64)
    email: bool = False
    # The signup email address is verified: the sample email goes only to
    # an address its owner proved.
    email_verified: bool = False

    @model_validator(mode="after")
    def _plays_something(self) -> SampleIn:
        if self.handover and self.answer != "ai":
            raise ValueError("handover needs answer 'ai'")
        if self.after_talk and not self.handover:
            raise ValueError("after_talk needs handover")
        if self.agent_id is None and (
            self.answer in ("ai", "phone_first") or self.texts or self.email
        ):
            raise ValueError("this setup needs agent_id")
        if self.text_consent and not (self.text_consent_version or "").strip():
            raise ValueError("text_consent needs text_consent_version")
        if self.answer is None and not (self.texts or self.email):
            raise ValueError("nothing to send: no calls, texts or email")
        return self


class WelcomeCallIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    user_id: UUID
    organization_id: UUID
    phone_e164: str = Field(max_length=32)
    first_name: str = Field(max_length=200)
    workspace_name: str = Field(max_length=200)
    email: str = Field(max_length=320)
    # Present: the free sample of the person's setup, not the welcome call.
    sample: SampleIn | None = None

    @field_validator("first_name", "workspace_name", "email")
    @classmethod
    def _single_line(cls, value: str) -> str:
        value = _one_line(value)
        if not value:
            raise ValueError("must not be blank")
        return value

    @field_validator("email")
    @classmethod
    def _has_at(cls, value: str) -> str:
        if "@" not in value or " " in value:
            raise ValueError("must be an email address")
        return value


class WelcomeCallOut(BaseModel):
    id: UUID
    user_id: UUID
    organization_id: UUID
    phone_e164: str
    # scheduled, calling, answered, unanswered or refused.
    status: str
    due_at: datetime
    attempts: int
    created_at: datetime
    # Whether the workspace proved the phone with a code. False: the call
    # waits, still scheduled, until a code sent to it is typed back.
    phone_proved: bool = False
    # 'welcome' or 'sample'.
    kind: str = "welcome"
    # A sample's call steps in ring order ('agent', 'passed', 'caller'), and
    # the index of the one now due or ringing.
    steps: list[str] = []
    step: int = 0
    # A sample's text and email: scheduled, sent, skipped or failed; null
    # when it sends none.
    text_status: str | None = None
    email_status: str | None = None
    # The status of the last call placed (calls.status), null before one;
    # "skipped" when a sample's call step did not ring and will not.
    call_status: str | None = None
    # True with "skipped" when the workspace's free calls are used up
    # (hailhq.core.free_tests).
    free_calls_used: bool = False
    # "Call me again" restarts used.
    restarts: int = 0


async def _out(db: AsyncSession, row: WelcomeCall) -> WelcomeCallOut:
    out = WelcomeCallOut.model_validate(row, from_attributes=True)
    out.phone_proved = await phone_proved_by_code(
        db, row.organization_id, row.phone_e164
    )
    if row.kind == "sample" and row.status == "refused":
        # The current step's call did not ring and will not (its cost, the
        # compliance gate, its agent gone, no free calls left): the screen says so.
        out.call_status = "skipped"
        left = await free_calls_left(db, row.organization_id, datetime.now(UTC))
        out.free_calls_used = (
            not left.live and await phone_call_fits(db, row.phone_e164, left) is False
        )
    elif row.last_call_id is not None:
        out.call_status = await db.scalar(
            select(Call.status).where(Call.id == row.last_call_id)
        )
    return out


async def _move_if_waiting(
    db: AsyncSession, row: WelcomeCall, organization_id: UUID, phone: str
) -> None:
    """Move the user's call to ``phone`` while it still waits for its first
    code: same workspace, scheduled, never dialed, its phone not proved.
    The request time stays, so a move does not renew the wait for proof
    (``PROOF_WAIT``)."""
    if (
        row.phone_e164 == phone
        or row.organization_id != organization_id
        or row.status != "scheduled"
        or row.attempts
        or row.opted_out_at is not None
        or await phone_proved_by_code(db, row.organization_id, row.phone_e164)
    ):
        return
    taken = await db.scalar(
        select(WelcomeCall.id).where(
            WelcomeCall.phone_e164 == phone,
            WelcomeCall.kind == row.kind,
            WelcomeCall.id != row.id,
        )
    )
    if taken is not None:
        raise _conflict(RUN_USED, _PHONE_TAKEN)
    # Only a row still waiting: a worker that picked it meanwhile wins. The
    # phone's unique key is not deferred, so a request that took the phone
    # since the check above fails the UPDATE itself, not the commit.
    try:
        moved = await db.scalar(
            update(WelcomeCall)
            .where(
                WelcomeCall.id == row.id,
                WelcomeCall.status == "scheduled",
                WelcomeCall.attempts == 0,
            )
            .values(phone_e164=phone)
            .returning(WelcomeCall.id)
        )
        await db.commit()
    except IntegrityError:
        await db.rollback()
        raise _conflict(RUN_USED, _PHONE_TAKEN) from None
    await db.refresh(row)
    if moved is not None:
        logger.info("welcome call %s moved to a corrected phone", row.id)


def _normalize(phone: str) -> str:
    try:
        parsed = phonenumbers.parse(phone, None)
    except phonenumbers.NumberParseException:
        raise unprocessable(_BAD_PHONE, loc=["body", "phone_e164"]) from None
    # Valid, not only possible, and 7 to 15 digits like the table's E.164
    # CHECK: a short number (+431111) would fail the insert with a 500
    # instead of this 422.
    if not phonenumbers.is_valid_number(parsed):
        raise unprocessable(_BAD_PHONE, loc=["body", "phone_e164"])
    e164 = phonenumbers.format_number(parsed, phonenumbers.PhoneNumberFormat.E164)
    if not 7 <= len(e164) - 1 <= 15:
        raise unprocessable(_BAD_PHONE, loc=["body", "phone_e164"])
    return e164


async def _by_user(db: AsyncSession, user_id: UUID, kind: str) -> WelcomeCall | None:
    return (
        await db.execute(
            select(WelcomeCall).where(
                WelcomeCall.user_id == user_id, WelcomeCall.kind == kind
            )
        )
    ).scalar_one_or_none()


async def _check_agent(db: AsyncSession, body: WelcomeCallIn) -> None:
    """422 unless the sample's agent is one of the request's workspace."""
    sample = body.sample
    if sample is None or sample.agent_id is None:
        return
    owner = await db.scalar(
        select(Agent.organization_id).where(Agent.id == sample.agent_id)
    )
    if owner != body.organization_id:
        raise unprocessable(_NO_AGENT, loc=["body", "sample", "agent_id"])


async def _opted_out(db: AsyncSession, user_id: UUID, phone: str) -> bool:
    """A row of either kind says this person or this phone asked Hail not
    to call them again."""
    return (
        await db.scalar(
            select(WelcomeCall.id)
            .where(
                WelcomeCall.opted_out_at.is_not(None),
                (WelcomeCall.user_id == user_id) | (WelcomeCall.phone_e164 == phone),
            )
            .limit(1)
        )
    ) is not None


def _sample_values(sample: SampleIn | None, phone: str) -> dict:
    """The new row's sample columns: none for a welcome call. The text only
    when the setup texts and, to a phone in the US, its territories or
    Canada, the person agreed to test texts."""
    if sample is None:
        return {"kind": "welcome", "due_at": func.now() + DIAL_DELAY}
    return {
        "kind": "sample",
        # A call being passed on rings at once.
        "due_at": func.now() if sample.after_talk else func.now() + SAMPLE_DIAL_DELAY,
        "agent_id": sample.agent_id,
        "steps": sample_steps(sample.answer, sample.handover, sample.after_talk),
        "text_status": (
            "scheduled"
            if sample.texts and (sample.text_consent or not takes_replies(phone))
            else None
        ),
        "email_status": (
            None
            if not sample.email
            else "scheduled" if sample.email_verified else "skipped"
        ),
        **(
            {
                "text_consent_version": (sample.text_consent_version or "").strip(),
                "text_consent_at": func.now(),
            }
            if sample.text_consent
            else {}
        ),
    }


def _conflict(code: str, detail: str) -> HTTPException:
    """409 with its Hail-Error-Code."""
    return HTTPException(
        status_code=http_status.HTTP_409_CONFLICT,
        detail=detail,
        headers={"Hail-Error-Code": code},
    )


def _own_run(row: WelcomeCall, organization_id: UUID) -> WelcomeCall:
    """``row``, the person's run, only when it is this workspace's: another
    workspace's run is never answered."""
    if row.organization_id != organization_id:
        raise _conflict(RUN_IN_OTHER_WORKSPACE, _OTHER_WORKSPACE)
    return row


@router.post(
    "/welcome-calls",
    response_model=WelcomeCallOut,
    status_code=http_status.HTTP_201_CREATED,
    responses={
        200: {"description": "The user already has a welcome call: that row."},
        409: {"description": "This phone already had a welcome call."},
        422: {"description": "The phone is not a valid number, or a field is bad."},
        429: {"description": "The hourly cap on new welcome calls is reached."},
    },
)
async def create_welcome_call(
    body: WelcomeCallIn,
    response: Response,
    db: Annotated[AsyncSession, Depends(get_session)],
) -> WelcomeCallOut:
    phone = _normalize(body.phone_e164)
    kind = "sample" if body.sample is not None else "welcome"
    existing = await _by_user(db, body.user_id, kind)
    if existing is not None:
        # Never a second run, and never a run reshaped in flight.
        _own_run(existing, body.organization_id)
        response.status_code = http_status.HTTP_200_OK
        if kind == "welcome":
            await _move_if_waiting(db, existing, body.organization_id, phone)
        return await _out(db, existing)
    await _check_agent(db, body)
    if kind == "sample" and await _opted_out(db, body.user_id, phone):
        raise _conflict(RUN_OPTED_OUT, _OPTED_OUT)
    # One request at a time past this point, until the transaction ends, so
    # requests at the same moment cannot all pass the count below.
    await db.execute(select(func.pg_advisory_xact_lock(func.hashtext("welcome_calls"))))
    recent = await db.scalar(
        select(func.count())
        .select_from(WelcomeCall)
        .where(WelcomeCall.created_at > func.now() - timedelta(hours=1))
    )
    # One cap for both kinds: each row can place calls Hail pays for.
    if (recent or 0) >= HOURLY_CAP:
        logger.warning("welcome call refused: hourly cap of %d reached", HOURLY_CAP)
        raise HTTPException(
            status_code=http_status.HTTP_429_TOO_MANY_REQUESTS, detail=_CAP_REACHED
        )
    # Both unique keys at once: two requests at the same moment, for one
    # user or one phone, insert one row.
    inserted = await db.scalar(
        pg_insert(WelcomeCall)
        .values(
            user_id=body.user_id,
            organization_id=body.organization_id,
            phone_e164=phone,
            first_name=body.first_name,
            workspace_name=body.workspace_name,
            email=body.email,
            **_sample_values(body.sample, phone),
        )
        .on_conflict_do_nothing()
        .returning(WelcomeCall.id)
    )
    await db.commit()
    if inserted is None:
        existing = await _by_user(db, body.user_id, kind)
        if existing is not None:
            _own_run(existing, body.organization_id)
            response.status_code = http_status.HTTP_200_OK
            return await _out(db, existing)
        raise _conflict(RUN_USED, _SAMPLE_TAKEN if kind == "sample" else _PHONE_TAKEN)
    row = await db.get(WelcomeCall, inserted)
    assert row is not None
    logger.info("welcome call %s scheduled (%s)", row.id, kind)
    if body.sample is not None and body.sample.after_talk:
        ring_soon()
    return await _out(db, row)


async def _workspace_row(
    db: AsyncSession, row_id: UUID, organization_id: UUID
) -> WelcomeCall:
    row = await db.get(WelcomeCall, row_id)
    if row is None or row.organization_id != organization_id:
        raise HTTPException(
            status_code=http_status.HTTP_404_NOT_FOUND, detail=_NOT_FOUND
        )
    return row


class WelcomeCallRead(BaseModel):
    """Which run to read. Both ids are in the signed body, so a signature
    made for one read never reads another row."""

    model_config = ConfigDict(extra="forbid")

    id: UUID
    organization_id: UUID


@router.post(
    "/welcome-calls/read",
    response_model=WelcomeCallOut,
    responses={404: {"description": "No such run in this workspace."}},
)
async def read_welcome_call(
    body: WelcomeCallRead,
    db: Annotated[AsyncSession, Depends(get_session)],
) -> WelcomeCallOut:
    """A welcome call or sample run, as ``POST /internal/welcome-calls``
    answers it: the sample screen polls this while the person's phone
    rings."""
    return await _out(db, await _workspace_row(db, body.id, body.organization_id))


class WelcomeCallRetry(WelcomeCallRead):
    """Which run to ring again. ``action`` is required and a read body
    forbids it, so a body signed for a read never fits a retry, nor the
    other way round."""

    action: Literal["retry"]


@router.post(
    "/welcome-calls/retry",
    response_model=WelcomeCallOut,
    responses={
        404: {"description": "No such run in this workspace."},
        409: {"description": "The run cannot ring again."},
    },
)
async def retry_sample(
    body: WelcomeCallRetry,
    db: Annotated[AsyncSession, Depends(get_session)],
) -> WelcomeCallOut:
    """ "Call me again" on the sample screen: a step waiting for its second
    try rings now; a run that ended with no answer starts its step again,
    once (``MAX_RESTARTS``). Never for a person or phone that opted out."""
    row = await _workspace_row(db, body.id, body.organization_id)
    await db.refresh(row, with_for_update=True)
    waiting = row.status == "scheduled" and row.attempts > 0
    ended = row.status == "unanswered" and row.restarts < MAX_RESTARTS
    if (
        row.kind != "sample"
        or not (waiting or ended)
        or row.step >= len(row.steps)
        or await _opted_out(db, row.user_id, row.phone_e164)
    ):
        await db.rollback()
        raise HTTPException(status_code=http_status.HTTP_409_CONFLICT, detail=_NO_RETRY)
    if ended:
        row.status = "scheduled"
        row.attempts = 0
        row.restarts += 1
        # The waits count from the restart, not the signup.
        row.step_started_at = func.now()
        # One team summary per run start: the restarted call gets its own,
        # with its own opt-out check, listing every call of the run.
        row.summary_sent_at = None
        row.summary_claimed_at = None
    row.due_at = func.now()
    await db.commit()
    await db.refresh(row)
    logger.info("sample %s rings again", row.id)
    return await _out(db, row)
