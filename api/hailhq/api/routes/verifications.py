"""Carrier verification: collect a customer's details and documents, build the
carrier-side record and submit it. A superadmin can still approve a draft the
carrier did not take at creation.

Number-verification files and details go to the carrier. Hail also keeps
them so a rejected filing can be fixed and sent again
(``POST /verifications/{id}/resubmit``): the typed answers (fields, address,
document options) in ``provider_refs.application``, encrypted with
``HAIL_PROVIDER_SECRET_KEY`` when it is set (``_seal``), and an encrypted copy of
each file as a ``verification_kept`` upload (``core/.../file_uploads.py``).
A registration the credit does not cover yet is saved the same way, as a
'draft' the carrier never saw, and filed once it is paid (``_park``,
``submit_verification``, ``_file_draft``).
Both are deleted 30 days after submit (a draft: after it was saved, or after
the carrier refused its address when it was filed; one refused before submit:
after the refusal), or sooner when the registration is
approved or cancelled or the account closes (``forget_kept_registrations``,
run by the verification worker, plus the same deletes inline where those
happen). ``GET /verifications/{id}/application`` returns the answers and the
file names, never the files.
``POST /verifications/document-check`` (below; reading in
``core/.../verification/document_check.py``, files loaded by
``api/verification_files.py``) also sends the files to an AI model to read
them before submit. ``POST /verifications/document-cautions`` checks the
typed form again against those reads, with no file and no model.
SMS applications keep submitted text fields and address privately for repair;
only the organization-scoped application endpoint returns them. Files sent as
``file.<slot>`` parts are stored only as the kept copies above. A document
uploaded with an upload link (``POST /uploads``, named here as
``upload.<slot>``) is kept in the mail bucket until a verification using it is
saved, then deleted; the GC deletes any left 1 hour after upload. Other
identifying data is not written to disk or logs, except
the name of the person or company (``subject_name``), which the
database keeps so the customer can tell verifications apart. It is never
logged. One more exception: when the carrier rejects a verification, its own reason is
kept in the audit row (``payload.carrier_reason``) and never logged. A US
texting reason (``rejection_reason``, ``Problem.message``) quotes it to the
workspace after Hail's sentence, so never log those either. That text can
quote a value the customer sent.
The multipart body is parsed here with an in-memory parser and a hard size cap,
so no part is ever spooled to a temporary file.
"""

from __future__ import annotations

import asyncio
import copy
import hashlib
import json
import logging
import math
import time
from collections.abc import AsyncIterator, Callable, Collection, Sequence
from contextlib import asynccontextmanager
from dataclasses import asdict
from datetime import datetime, timedelta, timezone
from typing import Annotated, Literal, NamedTuple, Protocol
from uuid import UUID

import phonenumbers
from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response
from fastapi import status as http_status
from hailhq.api import verification_decisions  # noqa: F401 (session listeners)
from hailhq.api.audit import actor_of, write_audit_log
from hailhq.api.deps import Principal, get_current_principal, get_s3_mail_optional
from hailhq.api.errors import unprocessable
from hailhq.api.funds import BILLING_URL
from hailhq.api.multipart import parse_capped_form
from hailhq.api.number_setup import (
    made_for,
    pick_of,
    purchase_of,
    short_purchases_cents,
)
from hailhq.api.ratelimit import GENERAL_RATE_LIMITED_RESPONSES, enforce_route_limit
from hailhq.api.sms_registration import (
    attach_org_numbers,
    detach_org_numbers,
    reconcile_approved_registrations,
)
from hailhq.api.superadmin import require_superadmin
from hailhq.api.verification_files import (
    MAX_PARALLEL_FETCHES,
    MAX_REQUEST_BYTES,
    CollectedFiles,
    collect_files,
    fetch_files,
)
from hailhq.core import (
    sms_registration_fees,
    sms_setup,
    telephony_catalog,
    verification_hold,
)
from hailhq.core.billing import get_balance_cents, get_ledger_cents
from hailhq.core.carrier_offer import Approval
from hailhq.core.carrier_routing import PBX, carrier_http_status
from hailhq.core.config import SELF_HOSTED_ORG_ID, settings
from hailhq.core.db import (
    get_session,
    independent_session_scope,
    org_lock,
    try_org_lock,
)
from hailhq.core.document_reads import (
    release_document_reads,
    reserve_document_reads,
)
from hailhq.core.file_uploads import (
    KEPT_PURPOSE,
    REGISTRATION_KEPT_FOR,
    KeptFile,
    delete_kept_files,
    delete_upload_objects,
    discard_stored_files,
    keep_verification_files,
    kept_filename,
    store_verification_files,
)
from hailhq.core.integrations.closing import delete_closed_org_connections
from hailhq.core.internal_webhook import (
    notify_balance_debited,
    notify_sms_registration_changed,
    rate_sms_registration,
    tell_staff_of_address,
    tollfree_verification_supported,
)
from hailhq.core.models import (
    AccountCredit,
    CarrierVerification,
    FileUpload,
    NumberOffer,
    PhoneNumber,
)
from hailhq.core.plans import current_allowance
from hailhq.core.providers.llm.document_reader import document_reader_configured
from hailhq.core.providers.verification import (
    Address,
    DocumentInput,
    Problem,
    ProviderStatus,
    Requirements,
    SmsRegistrationProvider,
    SubjectType,
    SubmitRefused,
    UnsupportedSubjectType,
    UploadedFile,
    VerificationProvider,
    VerificationProviderError,
    VerificationRequirements,
    get_verification_provider,
    length_problems,
)
from hailhq.core.providers.verification.address_doubt import address_doubt
from hailhq.core.providers.verification.base import (
    DiscardRefused,
    counted_discard,
)
from hailhq.core.providers.verification.document_check import (
    check_documents,
    document_cautions,
)
from hailhq.core.providers.verification.forms import number_words, validate_input
from hailhq.core.providers.verification.sms_form import (
    campaign_text,
    faster_lane_ok,
    low_volume,
)
from hailhq.core.providers.verification.sms_review import same_sender
from hailhq.core.retention import (
    REGISTRATION_ANSWER_REFS,
    clear_closed_org_registrations,
    org_closed,
    org_is_closed,
)
from hailhq.core.s3_mail import S3MailClient
from hailhq.core.schemas import (
    KeptFileInfo,
    SmsApplicationAmendRequest,
    SmsApplicationResponse,
    VerificationAddressCheckRequest,
    VerificationAddressCheckResponse,
    VerificationAddressProblem,
    VerificationCheckFile,
    VerificationCheckResponse,
    VerificationDocumentCautionsRequest,
    VerificationDocumentCautionsResponse,
    VerificationDocumentCheckResponse,
    VerificationResponse,
    VerificationSuggestedAddress,
)
from hailhq.core.secret_cipher import SecretCipher
from hailhq.core.sms_registration_gate import US_SMS_COUNTRY_CODES
from hailhq.core.sms_trial import (
    registration_trial_number,
    registrations_kept_for_trial,
)
from pydantic import BaseModel, ConfigDict, Field, ValidationError
from sqlalchemy import (
    DateTime,
    Row,
    String,
    and_,
    case,
    cast,
    delete,
    func,
    or_,
    select,
    text,
    update,
)
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm.attributes import flag_modified, get_history

logger = logging.getLogger(__name__)

NUMBER_TYPES = {"local", "mobile", "toll_free", "national"}
_LIVE_STATES = ("draft", "awaiting_review", "submitting", "submitted", "approved")
_POLLED_STATES = ("submitting", "submitted")
_POLL_INTERVAL_S = 60
# Wrong confirmation codes allowed per code the carrier sends. The count
# lives in provider_refs['confirm_attempts']; the plug-in resets it to 0
# whenever it sends a new code.
_MAX_CONFIRM_ATTEMPTS = 5
# A row left in 'submitting' this long was cut off mid-submit (see
# _submit_row). Reads then ask the carrier what really happened.
_SUBMITTING_STUCK_AFTER = timedelta(minutes=5)
# When this process last asked the carrier about a submitted verification.
_last_polled: dict[UUID, float] = {}
# The form of each carrier, country, number type and subject, for
# POST /verifications/document-cautions only: the console calls it after
# each edit, and the carrier's form API is not cached. Successes only.
_CAUTION_FORM_TTL_S = 600
# A cached form older than this is fetched again when a request names a slot
# it does not have: the carrier may have added the slot since.
_CAUTION_FORM_REFRESH_S = 30
# Each kept form with when it was fetched and when it was last checked (a
# fetch, or a refresh that failed: the next refresh waits as long again).
_caution_forms: dict[tuple[str, str, str, str], tuple[float, float, Requirements]] = {}
# The carrier call running for each key: requests that miss at once share it.
_caution_fetches: dict[tuple[str, str, str, str], asyncio.Task[Requirements]] = {}
# Each carrier refusal (a 4xx: it no longer serves this form), with when it
# came, kept as long as a form: the console asks after every edit.
_caution_refusals: dict[tuple[str, str, str, str], tuple[float, HTTPException]] = {}

PURPOSES = {"number", "sms"}

# An approved number verification keeps its credit set aside this long for
# the purchase; after that the sweeper gives it back.
HOLD_AFTER_APPROVAL_DAYS = 30

# (name, purpose) -> plug-in
Registry = Callable[[str, str], VerificationProvider | None]


def get_verification_registry() -> Registry:
    """Dependency so tests can swap in a fake carrier."""
    return get_verification_provider


def _hold_402(cents: int) -> HTTPException:
    """402 for a number verification the balance cannot set aside, on a
    server that cannot keep the papers until it is paid (``_can_park``)."""
    return HTTPException(
        status_code=http_status.HTTP_402_PAYMENT_REQUIRED,
        detail=(
            "not enough credit to start verification; setup and the first "
            f"month cost ${cents / 100:.2f}; add credit first"
        ),
    )


# On a number registration saved before it is paid (state 'draft'):
# ``{"setup_cents": ..., "monthly_cents": ... (the quote's price when it was
# saved), "file_slots": [...], "filing_at": <ISO time, while it is being
# filed>}``. No answers and no carrier ids: nothing was sent to the carrier.
DRAFT_REF = "draft"
# How many drafts one organization keeps at a time.
MAX_SAVED_DRAFTS = 20
# A filing of a draft cut off (a crash, a restart) may start again after this.
_DRAFT_FILING_FOR = timedelta(minutes=10)
# After a lost connection its session can hold the row lock for long: these
# reads give up, and the draft starts again once its filing time is over.
_SHORT_LOCK_WAIT = "SET LOCAL lock_timeout = '5s'"
# The longest the address check before a filing may take, all its carrier
# calls together: the person waits for it with the form open.
_ADDRESS_CHECK_SECONDS = 15
# Address checks per workspace per minute. One check can ask the carrier
# several times, on the account every workspace shares: this keeps one
# workspace's keys from using up its limit.
_ADDRESS_CHECKS_PER_MINUTE = 30


# In ``provider_refs[DRAFT_REF]``: the carrier does not accept the address and
# the customer cannot tell why. Staff settle it (``admin_correct_address``);
# until then nothing files the draft.
ADDRESS_CHECK = "address_check"
# Beside it, once the email to staff got through (``_tell_staff``).
STAFF_TOLD = "staff_told"


def _address_with_staff(row: CarrierVerification) -> bool:
    return is_unpaid_draft(row) and ADDRESS_CHECK in row.provider_refs[DRAFT_REF]


def is_unpaid_draft(row: CarrierVerification) -> bool:
    """A number registration Hail saved but has not sent to the carrier: it
    waits for credit, or is being filed right now. The carrier holds nothing Hail knows of, so ending it needs no
    carrier call."""
    return (
        row.purpose == "number"
        and row.state == "draft"
        and DRAFT_REF in (row.provider_refs or {})
    )


def _quote_required(where: str) -> HTTPException:
    """422 for a number verification sent without the offer's quote_id."""
    return unprocessable(
        "quote_id is required for purpose=number: get offers from "
        "POST /numbers/quotes and pass the quote_id of the offer to verify for",
        loc=[where, "quote_id"],
    )


async def _quote_offer(
    db: AsyncSession,
    organization_id: UUID,
    quote_id: UUID,
    country_code: str,
    number_type: str,
    where: str,
) -> dict:
    """The stored offer of a number quote. Its ``provider`` is the carrier,
    so a client can verify for an offer without knowing which carrier backs
    it. The quote must be for the same country and number type as the
    request."""
    offer = (
        await db.execute(
            select(NumberOffer.offer).where(
                NumberOffer.id == quote_id,
                NumberOffer.organization_id == organization_id,
            )
        )
    ).scalar_one_or_none()
    if offer is None:
        raise HTTPException(
            status_code=http_status.HTTP_404_NOT_FOUND,
            detail="Number quote not found; quote again and pass the new quote_id",
        )
    if (
        offer.get("country_code", "").upper() != country_code.upper()
        or offer.get("number_type") != number_type
    ):
        raise unprocessable(
            "quote_id is for a different country_code or number_type",
            loc=[where, "quote_id"],
        )
    # A quote made before Hail stopped selling this kind of number at this
    # carrier (telephony_catalog.not_sold) must not start a verification.
    if telephony_catalog.not_sold(
        offer.get("provider", ""),
        (offer.get("country_code") or "").upper(),
        offer.get("number_type"),
    ):
        raise HTTPException(
            status_code=http_status.HTTP_409_CONFLICT,
            detail="This offer is no longer available; quote again and pass the new quote_id",
        )
    return offer


async def _sms_number(
    db: AsyncSession, organization_id: UUID, number_id: UUID
) -> PhoneNumber:
    number = (
        await db.execute(
            select(PhoneNumber).where(
                PhoneNumber.id == number_id,
                PhoneNumber.organization_id == organization_id,
                PhoneNumber.provisioning_state == "active",
                PhoneNumber.capabilities.any("sms"),
            )
        )
    ).scalar_one_or_none()
    if number is None or not (
        (number.country_code in US_SMS_COUNTRY_CODES and number.number_type == "local")
        or (number.country_code in {"US", "CA"} and number.number_type == "toll_free")
    ):
        raise HTTPException(
            status_code=404,
            detail="Number not found among your active US local or US/Canadian toll-free numbers that can text",
        )
    return number


async def _sms_carriers(
    db: AsyncSession, organization_id: UUID, number_id: UUID | None
) -> list[str]:
    if number_id is not None:
        return [(await _sms_number(db, organization_id, number_id)).provider]
    query = select(PhoneNumber.provider).where(
        PhoneNumber.organization_id == organization_id,
        PhoneNumber.provisioning_state == "active",
        PhoneNumber.country_code.in_(US_SMS_COUNTRY_CODES),
        PhoneNumber.number_type == "local",
        PhoneNumber.capabilities.any("sms"),
    )
    return list((await db.execute(query.distinct())).scalars().all())


def _one_carrier(carriers: list[str], where: str) -> str:
    """422 when the org's US numbers are with more than one carrier."""
    if len(carriers) > 1:
        raise unprocessable(
            "Your US numbers are with more than one carrier. Pass number_id: "
            "the id of the number to register.",
            loc=[where, "number_id"],
        )
    return carriers[0]


async def _sms_provider_name(
    db: AsyncSession,
    organization_id: UUID,
    number_id: UUID | None,
    where: str,
    *,
    country_code: str | None = None,
    number_type: str | None = None,
) -> str:
    """The carrier for an SMS registration: the carrier of the number passed
    as ``number_id``, else the carrier of the org's active US long codes that
    can text."""
    if number_type is not None and not (
        (country_code == "US" and number_type == "local")
        or (country_code in {"US", "CA"} and number_type == "toll_free")
    ):
        raise unprocessable(
            "SMS registration supports US local and US/Canadian toll-free numbers.",
            loc=[where, "country_code"],
        )
    if number_type == "toll_free" and number_id is None:
        raise unprocessable(
            "Choose the toll-free number to verify with number_id.",
            loc=[where, "number_id"],
        )
    if number_id is not None:
        number = await _sms_number(db, organization_id, number_id)
        expected_country = (
            "US" if number.number_type == "local" else number.country_code
        )
        if (country_code is not None and country_code != expected_country) or (
            number_type is not None and number_type != number.number_type
        ):
            raise unprocessable(
                "country_code and number_type must match the selected number.",
                loc=[where, "number_id"],
            )
        if telephony_catalog.tollfree_sms_unverifiable(
            number.provider, number.country_code, number.number_type
        ):
            raise unprocessable(
                "Toll-free texting verification is not available for this number. Contact support.",
                loc=[where, "number_id"],
            )
        return number.provider
    carriers = await _sms_carriers(db, organization_id, number_id)
    if not carriers:
        raise unprocessable(
            "Buy a US number first, then register it for texting.",
            loc=[where, "number_id"],
        )
    return _one_carrier(carriers, where)


router = APIRouter(
    prefix="/verifications",
    tags=["verifications"],
    responses=GENERAL_RATE_LIMITED_RESPONSES,
)

# Not in the public OpenAPI spec. Every route needs the superadmin role.
admin_router = APIRouter(
    prefix="/admin/verifications",
    tags=["admin"],
    include_in_schema=False,
    dependencies=[Depends(require_superadmin)],
)


def _provider_or_404(
    registry: Registry, name: str, purpose: str = "number"
) -> VerificationProvider:
    provider = registry(name, purpose)
    if provider is None:
        raise HTTPException(
            status_code=http_status.HTTP_404_NOT_FOUND,
            detail="no verification provider is configured for this carrier",
        )
    return provider


def _log_carrier_refusal(
    problems: list[Problem],
    organization_id: UUID,
    verification_id: UUID | None,
    carrier: str,
) -> None:
    """Log which fields the carrier refused, for the operator. Never the
    carrier's own text, nor ``Problem.message``, which can quote it: it can
    hold the customer's personal data, and logs leave this server. The
    customer gets ``Problem.message``."""
    for p in problems:
        logger.warning(
            "carrier %s refused verification details (org %s, verification %s, "
            "field %r)",
            carrier,
            organization_id,
            verification_id,
            p.field,
        )


# On a cancelled or rejected row whose carrier delete was refused
# (``DiscardRefused``), or a number's unlink from it refused, so the row
# ended in Hail while the carrier still holds a record: ``{"status": <HTTP
# status or null>, "at": <ISO time>, "held": <the carrier ids>}``, plus
# ``"unlinks": [{"number_id", "provider_resource_id", "status"}]`` for the
# numbers the carrier kept linked. Ops deletes what it names by hand
# (docs/operations/carrier-verification.md).
DISCARD_REFUSED = "discard_refused"


def _refusal_mark(
    row: CarrierVerification,
    exc: BaseException | None,
    now: datetime,
    unlinks: list[tuple[PhoneNumber, BaseException]] | None = None,
) -> dict:
    """``{DISCARD_REFUSED: ...}`` for a row whose ``discard`` raised
    ``exc`` (a ``DiscardRefused``; None when only ``unlinks`` were
    refused). ``held`` keeps carrier ids, flags and times, never what the
    customer typed (``REGISTRATION_ANSWER_REFS``) or a poll's credit
    reservation. ``status`` is the discard's, else the first refused
    unlink's. Logged with ids and the status only."""
    refs = row.provider_refs or {}
    dropped = {
        *REGISTRATION_ANSWER_REFS,
        "campaign_reserved_at",
        DISCARD_REFUSED,
        KEPT_FROM,
    }
    # A row refused before (a rejected row then dismissed) keeps what the
    # carrier held then.
    held = {
        **(refs.get(DISCARD_REFUSED) or {}).get("held", {}),
        **{k: v for k, v in refs.items() if k not in dropped},
    }
    refused_unlinks = [
        {
            "number_id": str(number.id),
            "provider_resource_id": number.provider_resource_id,
            "status": carrier_http_status(error),
        }
        for number, error in unlinks or []
    ]
    if exc is not None:
        status = carrier_http_status(exc)
    else:
        status = refused_unlinks[0]["status"]
    logger.warning(
        "verification %s (org %s): the carrier refused the delete (HTTP %s, "
        "%d number unlinks refused); the row ends in Hail, its carrier ids "
        "are kept in %s",
        row.id,
        row.organization_id,
        status,
        len(refused_unlinks),
        DISCARD_REFUSED,
    )
    mark = {"status": status, "at": now.isoformat(), "held": held}
    if refused_unlinks:
        mark["unlinks"] = refused_unlinks
    return {DISCARD_REFUSED: mark}


def _wiped_refs(row: CarrierVerification, *, rejected: bool = False) -> dict:
    """``provider_refs`` once emptied. A filing that reused a brand keeps the
    mark: the fee rater reads it on every sweep, and without it would bill
    the submission. So do a low-volume filing (``low_volume``; without it
    the rater would bill a vetted brand) and its faster lane
    (``faster_lane_at``). A ``DISCARD_REFUSED`` mark stays: it names what the
    carrier still holds. A number registration keeps its answers only when
    it is being ``rejected`` (for a resubmit), never on a cancel. Refused
    before submit, their 30 days start again (``KEPT_FROM``), so the time it
    waited does not shorten the time to fix it."""
    refs = row.provider_refs or {}
    kept = {"brand_reused": True} if refs.get("brand_reused") else {}
    if refs.get("low_volume"):
        # The rater prices a low-volume row's brand and monthly fees from it.
        kept["low_volume"] = True
    if refs.get("faster_lane_at"):
        # And charges its faster lane (the brand's vetting) from this one.
        kept["faster_lane_at"] = refs["faster_lane_at"]
    if DISCARD_REFUSED in refs:
        kept[DISCARD_REFUSED] = copy.deepcopy(refs[DISCARD_REFUSED])
    # Expired answers are not carried over: a dismissal stamps a new
    # ``cancelled_at``, which would make them readable for 30 more days.
    if (
        row.purpose == "sms"
        and isinstance(refs.get("application"), dict)
        and not _application_expired(row, datetime.now(timezone.utc))
    ):
        kept["application"] = copy.deepcopy(refs["application"])
    now = datetime.now(timezone.utc)
    if rejected and _number_answers_kept(row, now):
        kept["application"] = copy.deepcopy(refs["application"])
        if row.submitted_at is None:
            # One filed late started them again then: once at most. One still
            # a draft waited for staff: that time is not the customer's.
            filed_late = None if DRAFT_REF in refs else refs.get(KEPT_FROM)
            kept[KEPT_FROM] = filed_late or now.isoformat()
    return kept


def _number_answers_kept(row: CarrierVerification, now: datetime) -> bool:
    """True while a number registration's saved answers may be kept and
    read: not approved or cancelled, and before ``_kept_until``."""
    return (
        row.purpose == "number"
        and isinstance((row.provider_refs or {}).get("application"), dict)
        and row.state not in ("approved", "cancelled")
        and _kept_until(row) > now
    )


# On a number registration saved before payment and filed later, or refused
# before its submit: when that was (ISO), the first of the two. On a draft the
# carrier refused the address of: when staff got it; a refusal starts it again.
# Its answers and files are kept 30 days from then, until a submit starts them
# again.
KEPT_FROM = "kept_from"


def _kept_until(row: CarrierVerification) -> datetime:
    """When a number registration's saved answers and files end: 30 days
    after submit, or after it was filed late, held for staff or refused
    before submit (``KEPT_FROM``), or after it was saved while it is none of
    these."""
    start = row.submitted_at
    if start is None:
        kept_from = (row.provider_refs or {}).get(KEPT_FROM)
        start = datetime.fromisoformat(kept_from) if kept_from else row.created_at
    return start + REGISTRATION_KEPT_FOR


def _kept_from():
    """SQL twin of ``_kept_until``, without the 30 days."""
    return func.coalesce(
        CarrierVerification.submitted_at,
        _refs_time(KEPT_FROM),
        CarrierVerification.created_at,
    )


def _number_kept_ended(now: datetime):
    """SQL: a number registration whose kept answers and files must go now
    (approved, cancelled, or ``REGISTRATION_KEPT_FOR`` over). Account
    close is checked apart: ``org_closed``."""
    v = CarrierVerification
    return or_(
        v.state.in_(("approved", "cancelled")),
        _kept_from() <= now - REGISTRATION_KEPT_FOR,
    )


async def _kept_brand(
    db: AsyncSession, organization_id: UUID, provider_name: str, subject_type: str
) -> str | None:
    """The brand the organization's last filing left at the carrier for the
    next one (``discard_rejected``). Only the last filing counts: once a
    newer filing exists, an older kept brand may be in use or gone."""
    row = (
        await db.execute(
            select(CarrierVerification.state, CarrierVerification.provider_refs)
            .where(
                CarrierVerification.organization_id == organization_id,
                CarrierVerification.provider == provider_name,
                CarrierVerification.purpose == "sms",
                CarrierVerification.subject_type == subject_type,
            )
            .order_by(CarrierVerification.created_at.desc())
            .limit(1)
        )
    ).first()
    if row is None or row.state != "cancelled":
        return None
    return (row.provider_refs or {}).get("kept_brand_id")


# An ISO 8601 date, or date and time, that Postgres casts to timestamptz:
# the API writes isoformat(). Month, day, hour and offset are in range.
_ISO_TIME = (
    r"^[1-9][0-9]{3}-(0[1-9]|1[0-2])-(0[1-9]|[12][0-9]|3[01])"
    r"([T ]([01][0-9]|2[0-3]):[0-5][0-9](:[0-5][0-9](\.[0-9]+)?)?"
    r"(Z|[+-](0[0-9]|1[0-5])(:?[0-5][0-9])?)?)?$"
)


def _refs_time(key: str):
    """``provider_refs[key]`` as a timestamptz, or NULL. Cast only an ISO
    8601 date or time (``_ISO_TIME``; the API writes isoformat() or the
    database's own now()): anything else is not a time and must not fail
    the read."""
    value = CarrierVerification.provider_refs[key].astext
    return case(
        (value.op("~")(_ISO_TIME), cast(value, DateTime(timezone=True))),
        else_=None,
    )


class _SmsStep(NamedTuple):
    """A US texting row's uncharged step, with what prices it."""

    id: UUID
    provider: str
    subject_type: str
    low_volume: bool
    # The faster lane is allowed and not bought yet (``_lane_owed``).
    lane_owed: bool


def _lane_owed(refs: dict | None) -> bool:
    """A low-volume row whose faster lane (the brand's vetting) may still be
    bought: the box is ticked, no ``faster_lane_at`` yet, and the networks
    have not verified the brand (``brand_verified``, which the plug-in
    writes; once verified the lane is never bought). The credit checks
    count it as the worst case."""
    refs = refs or {}
    return bool(
        refs.get("low_volume")
        and refs.get("faster_lane_ok")
        and not refs.get("faster_lane_at")
        and not refs.get("brand_verified")
    )


async def _uncharged_sms_steps(
    db: AsyncSession, organization_id: UUID, step: str
) -> list[_SmsStep]:
    """The organization's US texting rows whose ``step`` ('submission',
    'review' or 'faster_lane') happened in the last day with
    no ledger row yet: the website's rater charges each one shortly after.
    A step is settled by its debit (``sms_registration:<id>:<step>``), or by
    the one-time debit of a filing made before fees were charged per step.
    A submission happens at filing, except for a filing that reused a brand
    (never charged one); a review once the campaign is filed; a faster lane
    at ``faster_lane_at``. Exact refs, so the ledger's (organization, ref)
    index is used."""
    if step == "faster_lane":
        lane = _refs_time("faster_lane_at")
        happened = [lane > func.now() - text("interval '1 day'")]
    elif step == "submission":
        happened = [
            CarrierVerification.created_at > func.now() - text("interval '1 day'"),
            CarrierVerification.provider_refs["brand_reused"].astext.is_distinct_from(
                "true"
            ),
        ]
    else:
        filed = _refs_time("campaign_filed_at")
        happened = [filed > func.now() - text("interval '1 day'")]
    ref = func.concat("sms_registration:", cast(CarrierVerification.id, String))
    found = await db.execute(
        select(
            CarrierVerification.id,
            CarrierVerification.provider,
            CarrierVerification.subject_type,
            CarrierVerification.provider_refs["low_volume"].astext == "true",
            CarrierVerification.provider_refs,
        ).where(
            CarrierVerification.organization_id == organization_id,
            CarrierVerification.purpose == "sms",
            CarrierVerification.number_type != "toll_free",
            *happened,
            ~select(AccountCredit.id)
            .where(
                AccountCredit.organization_id == organization_id,
                AccountCredit.ref.in_([ref, func.concat(ref, f":{step}")]),
            )
            .exists(),
        )
    )
    return [
        _SmsStep(i, str(p), str(t), bool(low), _lane_owed(refs))
        for i, p, t, low, refs in found
    ]


# The longest US texting reason stored for a refused or held filing (billed
# at filing, refused in the background pass or at an admin approve, or read
# on a poll). It quotes the carrier; other purposes are not cut.
_SMS_REASON_MAX = 2000


def _cap_reason(reason: str, purpose: str) -> str:
    """A US texting ``reason`` (it quotes the carrier) cut to the cap, with
    an ellipsis where it was cut. Other purposes keep their reason whole."""
    if purpose != "sms" or len(reason) <= _SMS_REASON_MAX:
        return reason
    return reason[: _SMS_REASON_MAX - 1].rstrip() + "\u2026"


def _joined_problems(problems: list[Problem]) -> str:
    """Every problem in one stored reason, each named by its field (a
    refusal in the background pass or at an admin approve)."""
    return "; ".join(
        f"{p.field}: {p.message}" if p.field else p.message for p in problems
    )


def _billed_reason(reason: str, purpose: str) -> str:
    """The stored reason of a refusal billed at filing. Only US texting
    carriers bill at filing today; they get the US texting cap. Another
    purpose, if one ever bills, is cut at 500 characters."""
    return _cap_reason(reason, purpose) if purpose == "sms" else reason[:500]


async def _record_billed_refusal(
    db: AsyncSession,
    principal: Principal,
    provider_name: str,
    sub,
    subject_name: str | None,
    billed_refs: dict,
    reason: str,
    requirements_version: str,
) -> None:
    """The carrier made and bills part of a filing that then failed (a
    brand it registered, then refused). Keep it as a rejected registration,
    so the submission is charged and support can trace the carrier id. It
    holds no live state, so it never blocks a new filing."""
    row = CarrierVerification(
        organization_id=principal.organization_id,
        provider=provider_name,
        purpose=sub.purpose,
        country_code=sub.country_code,
        number_type=sub.number_type,
        subject_type=sub.subject_type,
        subject_name=subject_name,
        state="rejected",
        # Each message caps the carrier's words, not their sum: cap it too.
        rejection_reason=_billed_reason(reason, sub.purpose),
        provider_refs={**billed_refs, "refused_at_filing": True},
        requirements_version=requirements_version,
    )
    db.add(row)
    await db.commit()
    await write_audit_log(
        principal.organization_id,
        None,
        "verification.reject",
        "carrier_verification",
        row.id,
        {"rejected_by": None, "reason": row.rejection_reason, "at_filing": True},
        actor_user_id=None,
        actor_kind="system",
    )
    _notify_billing([row])


def _problems_422(
    problems: list[Problem],
    organization_id: UUID,
    carrier: str,
    verification_id: UUID | None = None,
) -> HTTPException:
    """422 with one entry per problem: the field as ``loc`` and
    ``Problem.message`` as ``msg``: Hail's wording, which for US texting
    quotes the carrier's words. Returned to the workspace, never logged."""
    _log_carrier_refusal(problems, organization_id, verification_id, carrier)
    return HTTPException(status_code=422, detail=_problem_details(problems))


def _problem_details(problems: list[Problem]) -> list[dict]:
    """The 422 ``detail``: one entry per problem, the field as ``loc``. The
    closest address found, when there is one, is ``ctx.suggested_address``."""
    return [
        {
            "loc": ["body", *(p.field.split(".") if p.field else [])],
            "msg": p.message,
            "type": "verification_problem",
            **(
                {"ctx": {"suggested_address": p.suggested_address}}
                if p.suggested_address
                else {}
            ),
        }
        for p in problems
    ]


async def _requirements(
    provider: VerificationProvider,
    country_code: str,
    number_type: str,
    subject_type: SubjectType,
    where: str = "query",
    log: bool = True,
) -> Requirements:
    """``where`` names the request part the inputs came from, for error paths.
    ``log=False`` leaves logging a carrier failure to the caller."""
    if number_type not in NUMBER_TYPES:
        raise unprocessable("unknown number_type", loc=[where, "number_type"])
    try:
        return await provider.requirements(
            country_code.upper(), number_type, subject_type
        )
    except UnsupportedSubjectType as exc:
        error = unprocessable(str(exc), loc=[where, "subject_type"])
        error.detail[0]["ctx"] = {"subject_types": list(exc.allowed)}
        raise error from exc
    except Exception as exc:
        if log:
            logger.exception("verification requirements lookup failed")
        raise HTTPException(
            status_code=http_status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="carrier unavailable; try again later",
        ) from exc


def _pollable(row: CarrierVerification) -> bool:
    """True when the carrier has something to say about this row: it is
    submitted, or was cut off while submitting long enough ago that no approve
    can still be running. An SMS row held for the customer is not, except
    one held because its faster lane failed (``faster_lane_failed``): the
    plug-in keeps reading its brand, and ends the hold if it is verified."""
    if row.state not in _POLLED_STATES:
        return False
    refs = row.provider_refs or {}
    if (
        row.purpose == "sms"
        and refs.get("needs_information")
        and not refs.get("faster_lane_failed")
    ):
        return False
    if row.state == "submitting":
        return datetime.now(timezone.utc) - row.updated_at >= _SUBMITTING_STUCK_AFTER
    return True


def _recheck_approved(row: CarrierVerification, registry: Registry) -> bool:
    """An approved number registration its plug-in must read again before a
    number is offered with it (``recheck_approved``)."""
    if row.state != "approved" or row.purpose != "number":
        return False
    provider = registry(row.provider, row.purpose)
    return provider is not None and provider.recheck_approved(row.provider_refs or {})


def _poll_due(row: CarrierVerification, now: float) -> bool:
    """`_pollable` and not asked in the last minute. Marks the row as asked."""
    return _pollable(row) and _ask_due(row, now)


def _ask_due(row: CarrierVerification, now: float) -> bool:
    """Not asked in the last minute. Marks the row as asked."""
    if now - _last_polled.get(row.id, -_POLL_INTERVAL_S) < _POLL_INTERVAL_S:
        return False
    _last_polled[row.id] = now
    return True


async def _fetch_status(
    row: CarrierVerification,
    registry: Registry,
    *,
    may_file_campaign: bool,
) -> ProviderStatus | None:
    """Ask the carrier about a verification. None when there is nothing to
    apply. An SMS plug-in files the campaign inside status() and stores its
    id in the refs: ``_plugin_call`` stamps it, and keeps only the ids a
    failed call added. ``may_file_campaign`` False: the plug-in skips that
    paid filing (``_campaign_may_go``) and runs every other step."""
    provider = registry(row.provider, row.purpose)
    if provider is None:
        return None
    try:
        async with _plugin_call(row, provider):
            if isinstance(provider, SmsRegistrationProvider):
                return await provider.status(
                    row.provider_refs, may_file_campaign=may_file_campaign
                )
            return await provider.status(row.provider_refs)
    except Exception:
        logger.warning("verification status poll failed", exc_info=True)
        return None


def _apply_status(row: CarrierVerification, status: ProviderStatus | None) -> bool:
    """Copy the carrier's view onto the row. True when the row changed.

    A row stuck in 'submitting' settles here: the carrier says whether the
    submit went through ('pending' -> submitted) or not ('draft' ->
    awaiting_review, so an admin can approve again)."""
    if status is None:
        return False
    now = datetime.now(timezone.utc)
    if row.state == "submitting" and status.state in (
        "pending",
        "approved",
        "rejected",
    ):
        # The interrupted approve did submit; record when we learned that.
        row.submitted_at = now
    if status.state == "approved":
        if row.state == "approved":  # read again (_recheck_approved): still good
            return False
        row.state, row.approved_at, row.updated_at = "approved", now, now
        # Nothing to resubmit once approved: the answers go now, the files
        # right after the commit (_refresh).
        _drop_number_answers(row)
    elif status.state == "rejected":
        row.state, row.updated_at = "rejected", now
        row.rejection_reason = (
            _cap_reason(status.reason, row.purpose) if status.reason else None
        )
    elif row.state == "submitting" and status.state == "pending":
        row.state, row.submitted_at, row.updated_at = "submitted", now, now
        if status.reason and (row.provider_refs or {}).get("needs_information"):
            # Held for answers on this same poll: most held rows are not
            # polled again, so keep the repair guidance now.
            row.rejection_reason = _cap_reason(status.reason, row.purpose)
    elif row.state == "submitting" and status.state == "draft":
        row.state, row.approved_by, row.updated_at = "awaiting_review", None, now
    elif (
        status.state == "pending"
        and status.reason
        and (row.provider_refs or {}).get("needs_information")
        and row.rejection_reason != _cap_reason(status.reason, row.purpose)
    ):
        # A filing held for the customer's answers: say what to fix. The
        # amend route clears it.
        row.rejection_reason = _cap_reason(status.reason, row.purpose)
        row.updated_at = now
    else:
        return False
    _last_polled.pop(row.id, None)
    return True


def _drop_number_answers(row: CarrierVerification) -> bool:
    """Remove a number registration's saved answers from the row (the
    caller commits). True when there were some."""
    refs = row.provider_refs or {}
    if row.purpose != "number" or "application" not in refs:
        return False
    row.provider_refs = {k: v for k, v in refs.items() if k != "application"}
    flag_modified(row, "provider_refs")
    return True


async def _forget_kept_files(
    db: AsyncSession,
    verification_ids: list[UUID],
    s3: S3MailClient | None = None,
    *,
    loaded: tuple[CarrierVerification, ...] = (),
) -> int:
    """Delete the kept files of these verifications now. Best effort: a
    file whose delete fails stays for the verification worker, and any
    error only logs, so the caller's request still answers. ``loaded`` are
    rows the caller still reads: a rollback here reloads them. Commits."""
    try:
        return await _delete_kept_of(db, verification_ids, s3)
    except Exception as exc:
        await db.rollback()
        logger.warning(
            "could not delete kept registration files now (%s); the "
            "verification worker tries again",
            type(exc).__name__,
        )
        await _reload(db, loaded)
        return 0


async def _reload(db: AsyncSession, rows: tuple[CarrierVerification, ...]) -> None:
    """Reload rows a rollback expired, for a caller that still reads them.
    Best effort: a failed reload (the connection is gone) only logs."""
    try:
        for row in rows:
            await db.refresh(row)
    except Exception as exc:
        await db.rollback()
        logger.warning("could not reload verifications (%s)", type(exc).__name__)


async def _delete_kept_of(
    db: AsyncSession, verification_ids: list[UUID], s3: S3MailClient | None
) -> int:
    ids = (
        (
            await db.execute(
                select(FileUpload.id).where(
                    FileUpload.purpose == KEPT_PURPOSE,
                    FileUpload.verification_id.in_(verification_ids),
                    # One still being written is left to the worker, or its
                    # object would land after its row is gone.
                    FileUpload.uploaded_at.is_not(None),
                )
            )
        )
        .scalars()
        .all()
    )
    await db.commit()
    if not ids:
        return 0
    return await delete_kept_files(db, s3 or get_s3_mail_optional(), list(ids))


async def _forget_approved_files(
    db: AsyncSession,
    rows: list[CarrierVerification],
    *,
    loaded: list[CarrierVerification] | None = None,
) -> None:
    """After a poll's commit: delete the kept files of the number
    registrations it approved (their answers went in ``_apply_status``).
    ``loaded``: every row the caller still reads (default: ``rows``)."""
    approved = [r for r in rows if r.purpose == "number" and r.state == "approved"]
    if approved:
        await _forget_kept_files(
            db, [r.id for r in approved], loaded=tuple(loaded or rows)
        )


async def _settle_sms_approval(
    db: AsyncSession,
    row: CarrierVerification,
    status: ProviderStatus | None,
    registry: Registry,
) -> ProviderStatus | None:
    """For an SMS registration the carrier approved, attach the org's numbers.
    The row is approved even when a number fails to attach: that number is
    logged, and attach_if_registered or POST /numbers/{id}/enable-sms
    attaches it later."""
    if status is None or status.state != "approved" or row.purpose != "sms":
        return status
    provider = registry(row.provider, "sms")
    if not isinstance(provider, SmsRegistrationProvider):
        return status
    # No org lock here: this holds the verification row lock, and
    # cancel_verification takes the org lock before it writes a row, so the
    # two would wait on each other. A number the carrier already holds is
    # locked by its own row instead (sms_registration._free_number).
    attached, failed = await attach_org_numbers(db, row, provider)
    if attached or failed:
        await write_audit_log(
            row.organization_id,
            None,
            "verification.sms_attached",
            "carrier_verification",
            row.id,
            {"numbers": attached, "failed": failed},
            actor_kind="system",
        )
    return status


async def _poll_and_apply(
    db: AsyncSession,
    row: CarrierVerification,
    status: ProviderStatus | None,
    registry: Registry,
    refs_before: dict,
) -> bool:
    """Apply a fetched status. True when the row needs a commit: its state
    changed, or a plug-in call (status, attaching numbers) wrote new ids
    into ``provider_refs`` (the JSONB column does not track in-place
    changes, so mark it)."""
    status = await _settle_sms_approval(db, row, status, registry)
    changed = _apply_status(row, status)
    if (
        (refs_before or {}).get("faster_lane_failed")
        and not (row.provider_refs or {}).get("faster_lane_failed")
        and row.state == "submitted"
        and row.rejection_reason is not None
    ):
        # The carrier verified the company after the failed faster lane:
        # the hold ended, so its guidance goes too.
        row.rejection_reason, row.updated_at = None, datetime.now(timezone.utc)
        changed = True
    if changed and status is not None and status.state == "rejected":
        await _audit_carrier_rejection(row, status.raw_reason)
        await _release_number_hold(db, row)
    elif (
        changed
        and status is not None
        and status.state == "pending"
        and status.reason
        and (row.provider_refs or {}).get("campaign_needs_repair")
    ):
        # A refused campaign held for the customer's answers (a legacy
        # evidence hold is no refusal). The carrier's text can quote
        # personal data: audit row only, never the log.
        await write_audit_log(
            row.organization_id,
            None,
            "verification.campaign_refused",
            "carrier_verification",
            row.id,
            {"reason": row.rejection_reason, "carrier_reason": status.raw_reason},
            actor_kind="system",
        )
    if row.provider_refs != refs_before:
        flag_modified(row, "provider_refs")
        changed = True
    return changed


def _campaign_filed(provider: object, refs: dict | None) -> bool:
    """``SmsRegistrationProvider.campaign_filed``; False for any other
    plug-in, or none."""
    if not isinstance(provider, SmsRegistrationProvider):
        return False
    return provider.campaign_filed(refs)


# A US texting registration in these states has its campaign still to file.
_BEFORE_CAMPAIGN_STATES = ("awaiting_review", "submitting", "submitted")
# States a registration never leaves for one before its campaign.
_SETTLED_STATES = ("approved", "rejected", "cancelled")
# A poll the credit check lets file a campaign marks its row with
# ``provider_refs.campaign_reserved_at`` (database statement time) and clears
# it when its carrier call returns. While set, and for at most this long
# (a process that died in the call), the row keeps first claim on the
# credit: another check during the call (the org lock is released by then)
# cannot hand the same credit to another row. Longer than a slow carrier
# call (each request has its own network timeout).
_CAMPAIGN_RESERVED_FOR = timedelta(minutes=15)


def _campaign_reserved_sql():
    """SQL: the row's campaign reservation still holds, by the database's
    clock (one clock for every API process and worker)."""
    return func.coalesce(
        _refs_time("campaign_reserved_at")
        > func.statement_timestamp() - _CAMPAIGN_RESERVED_FOR,
        False,
    )


async def _drop_reservation(
    db: AsyncSession,
    verification_id: UUID,
    reserved_at: str | None = None,
    *,
    skip_locked: bool = False,
) -> None:
    """Remove ``campaign_reserved_at`` from the row's refs: only the value
    ``reserved_at`` when given (not one another poll has kept since). With
    ``skip_locked``, leave it when another transaction holds the row (it
    then runs out on its own)."""
    target = CarrierVerification.id == verification_id
    if reserved_at is not None:
        target = target & (
            CarrierVerification.provider_refs["campaign_reserved_at"].astext
            == reserved_at
        )
    if skip_locked:
        target = target & CarrierVerification.id.in_(
            select(CarrierVerification.id)
            .where(CarrierVerification.id == verification_id)
            .with_for_update(skip_locked=True)
            .scalar_subquery()
        )
    await db.execute(
        update(CarrierVerification)
        .where(target)
        .values(
            provider_refs=CarrierVerification.provider_refs.op("-")(
                "campaign_reserved_at"
            )
        )
        .execution_options(synchronize_session=False)
    )


def _billed_sms(row: CarrierVerification | Row) -> bool:
    """A US texting registration of an organization that pays for it: the
    self-hosted organization (the shared key's) is not billed."""
    return (
        row.purpose == "sms"
        and row.number_type != "toll_free"
        and row.organization_id != SELF_HOSTED_ORG_ID
    )


def _campaign_gated(row: CarrierVerification | Row, registry: Registry) -> bool:
    """True when the next billed step of this US texting registration is
    filing its campaign, and its organization pays for it (``_billed_sms``).
    The filing itself was paid for at creation (create_verification checks
    the credit)."""
    if not _billed_sms(row) or row.state not in _BEFORE_CAMPAIGN_STATES:
        return False
    if (row.provider_refs or {}).get("needs_information"):
        return False  # waits for the customer's repair, not for credit
    provider = registry(row.provider, "sms")
    return isinstance(provider, SmsRegistrationProvider) and not _campaign_filed(
        provider, row.provider_refs
    )


class _FeeLookup(Protocol):
    """A carrier fee from ``sms_registration_fees``, by carrier, subject and
    the company's low-volume choice."""

    def __call__(
        self, provider: str, subject_type: str, *, low_volume: bool = ...
    ) -> int: ...


def _carrier_fee(
    fee: _FeeLookup,
    provider: str,
    subject_type: str,
    low_volume: bool = False,
) -> int | None:
    """``fee(provider, subject_type, low_volume=...)`` from
    ``sms_registration_fees``; None for a carrier with no SMS registration
    fees."""
    try:
        return fee(provider, subject_type, low_volume=low_volume)
    except KeyError:
        return None


async def _uncharged_cents(
    db: AsyncSession, organization_id: UUID, *, filing_default: int | None = None
) -> int:
    """Carrier costs of the organization's US texting steps not charged yet
    (``_uncharged_sms_steps``): new brands, filed campaigns and bought
    faster lanes. They count against the balance, so one credit does not
    pay for two steps.

    ``filing_default`` given: the check before a new filing. Each uncharged
    filing then counts whole, as the new one does (its brand, its campaign
    review and, while it is owed, its faster lane: ``filing_fee_cents``); a
    carrier with no fees counts ``filing_default``. A campaign review of a
    row whose filing is already charged (filed over a day ago, or one that
    reused a brand) counts on its own."""
    filings = await _uncharged_sms_steps(db, organization_id, "submission")
    lanes = sum(
        _faster_lane_fee(s.provider)
        for s in await _uncharged_sms_steps(db, organization_id, "faster_lane")
    )
    campaigns = await _uncharged_sms_steps(db, organization_id, "review")
    campaign = sms_registration_fees.campaign_fee_cents
    if filing_default is not None:
        whole = 0
        for s in filings:
            try:
                whole += sms_registration_fees.filing_fee_cents(
                    s.provider,
                    s.subject_type,
                    low_volume=s.low_volume,
                    faster_lane=s.lane_owed,
                )
            except KeyError:
                whole += filing_default
        counted = {s.id for s in filings}
        reviews = sum(
            _carrier_fee(campaign, s.provider, s.subject_type, s.low_volume) or 0
            for s in campaigns
            if s.id not in counted
        )
        return whole + reviews + lanes
    brand = sms_registration_fees.brand_fee_cents
    return (
        sum(
            _carrier_fee(brand, s.provider, s.subject_type, s.low_volume) or 0
            for s in filings
        )
        + sum(
            _carrier_fee(campaign, s.provider, s.subject_type, s.low_volume) or 0
            for s in campaigns
        )
        + lanes
    )


def _filed_daily_texts(refs: dict) -> str:
    """The daily volume answer a filed row stands for: low volume, or more
    than 2,000 a day (a vetted brand, and every row filed before the
    question existed)."""
    return "UP_TO_2000" if refs.get("low_volume") else "OVER_2000"


def _carrier_daily_texts(
    provider: str, fields: dict[str, str], subject_type: str
) -> dict[str, str]:
    """``fields`` as the carrier files them. A carrier with no low-volume
    filing (``sms_registration_fees.has_low_volume``) files a company that
    chose low volume as a vetted brand, so its answer becomes "more than
    2,000": the fee check, the plug-in's brand and campaign, and the saved
    answers then agree."""
    if low_volume(fields, subject_type) and not sms_registration_fees.has_low_volume(
        provider
    ):
        return {**fields, "daily_texts": "OVER_2000"}
    return fields


def _faster_lane_fee(provider: str) -> int:
    """The carrier's faster lane fee; 0 for a carrier with none."""
    try:
        return sms_registration_fees.faster_lane_fee_cents(provider)
    except KeyError:
        return 0


# What _campaign_gated and _campaign_unfunded read of a row.
_GATE_COLUMNS = (
    CarrierVerification.id,
    CarrierVerification.organization_id,
    CarrierVerification.purpose,
    CarrierVerification.state,
    CarrierVerification.provider,
    CarrierVerification.subject_type,
    CarrierVerification.number_type,
    CarrierVerification.provider_refs,
    CarrierVerification.created_at,
)


async def _campaign_unfunded(
    db: AsyncSession, rows: list[CarrierVerification], registry: Registry
) -> dict[UUID, int]:
    """The rows whose campaign is still to file (``_campaign_gated``) while
    the credit does not cover the carrier's campaign fee, each with the
    credit it still needs, in cents. Their polls file no campaign until a
    top-up. The public API knows no Hail prices; the carrier's cost is the
    floor, as for the filing.

    The credit is the balance less the steps not yet charged
    (``_uncharged_cents``). It goes to the organization's registrations
    still before their campaign, reserved ones first (``_campaign_reserved_sql``)
    then oldest first, each using up its fee, so
    one credit never pays for two campaigns. All of them count, not only
    ``rows``, so every path gives the credit to the same registration.

    The credit needed is per row and adds up: the first row left without
    credit needs its fee less what is left once every covered row has
    taken its own (more than its fee when that is below zero), each later
    one its whole fee. So the sum over an organization's waiting rows is
    the one top-up that lets them all go."""
    given = {row.id for row in rows}
    # From every US texting row given, not only those gated in the caller's
    # copy: a copy can be stale. The stored rows decide below.
    orgs = {
        row.organization_id
        for row in rows
        if _billed_sms(row) and row.state not in _SETTLED_STATES
    }
    unfunded: dict[UUID, int] = {}
    for org in orgs:
        # The stored rows, not the caller's copies: a copy can be stale (the
        # sweeper reads all rows first). Columns only, so the rows the caller
        # holds are not reloaded.
        found = await db.execute(
            select(*_GATE_COLUMNS, _campaign_reserved_sql().label("reserved")).where(
                CarrierVerification.organization_id == org,
                CarrierVerification.purpose == "sms",
                CarrierVerification.state.in_(_BEFORE_CAMPAIGN_STATES),
            )
        )
        found = found.all()
        if not any(_campaign_gated(r, registry) for r in found):
            continue
        # One read of the ledger: the check uses the balance as
        # get_balance_cents reads it (truncated toward zero).
        ledger = await get_ledger_cents(db, org)
        balance = int(ledger)
        left = balance - await _uncharged_cents(db, org)
        # A reserved row (its campaign may be in flight) keeps its claim.
        order = sorted(found, key=lambda r: (not r.reserved, r.created_at, r.id))
        waiting: list[tuple[UUID, int]] = []
        for row in order:
            if not _campaign_gated(row, registry):
                continue
            fee = _carrier_fee(
                sms_registration_fees.campaign_fee_cents,
                row.provider,
                row.subject_type,
                bool((row.provider_refs or {}).get("low_volume")),
            )
            if fee is None:
                continue
            if _lane_owed(row.provider_refs):
                # The poll may buy the faster lane before the campaign: the
                # worst case, as at filing. The plug-in buys neither unless
                # this check lets it (``may_file_campaign``). Not once the
                # brand is verified: the lane is no longer owed.
                fee += _faster_lane_fee(row.provider)
            if left < fee:
                waiting.append((row.id, fee))
            else:
                left -= fee
        # A top-up adds whole cents and the check truncates the sum toward
        # zero: below zero, a fraction of a cent costs one more cent.
        left -= balance - math.floor(ledger)
        # ``left`` only falls, so it is below each waiting row's fee: the
        # first one needs more than zero, the later ones their whole fee.
        for row_id, fee in waiting:
            unfunded[row_id] = fee - left
            left = 0
    return {row_id: need for row_id, need in unfunded.items() if row_id in given}


async def _plan_cap_cents(db: AsyncSession, org: UUID) -> int:
    """The most the workspace's plan pays toward the month of one included
    number. 0 with no plan on, or one that includes no number. Other numbers
    and registrations are not counted: the purchase decides what the plan
    really pays (hailhq.core.plans) and charges the rest then."""
    plan = await current_allowance(db, org)
    if plan is None or plan.included_numbers <= 0:
        return 0
    return max(0, int(plan.number_fee_cap_cents))


def _hold_cents(price: dict, plan_cap: int) -> int:
    """What a number registration sets aside: setup and the first month of
    ``price``, less what the plan pays toward one included number."""
    monthly = int(price.get("monthly_cents", 0))
    return int(price.get("setup_cents", 0)) + monthly - min(monthly, plan_cap)


class _Credit(NamedTuple):
    """What a registration needs from the credits, in cents."""

    # Still missing. None: it does not wait for credit.
    needed: int | None = None
    # An unpaid draft: what is set aside when it is filed, or already is.
    hold: int | None = None


async def _drafts_credit(
    db: AsyncSession, rows: list[CarrierVerification]
) -> dict[UUID, _Credit]:
    """The unpaid drafts among ``rows`` (``is_unpaid_draft``), each with what
    it sets aside and what it still needs. The one place that decides both:
    the responses and the filing read it.

    An amount is the price saved with the draft, less what the plan pays
    today (``_hold_cents``): a plan may have come or gone since. The balance,
    less the US texting fees owed but not charged yet and what approved
    purchases still wait for (``short_purchases_cents``), goes to the drafts
    oldest first, the order the background pass files them in, so one credit
    never pays for two; the needs add up to the one top-up that covers them
    all. Those whose address staff settle come after the others. Nothing is reserved: a purchase or an ordinary filing may use the
    credit first. A draft whose amount is already set aside (the carrier was
    down) keeps that amount and waits for nothing. One whose number is bought
    or on order (``_bought_since``) is left out: it is not filed."""
    given = {row.id for row in rows}
    out: dict[UUID, _Credit] = {}
    for org in {row.organization_id for row in rows if is_unpaid_draft(row)}:
        found = (
            await db.execute(
                select(
                    CarrierVerification.id,
                    CarrierVerification.provider_refs,
                    CarrierVerification.created_at,
                    CarrierVerification.provider,
                    CarrierVerification.country_code,
                    CarrierVerification.number_type,
                    CarrierVerification.subject_type,
                    CarrierVerification.filed_quote_id,
                    CarrierVerification.filed_e164,
                )
                .where(
                    CarrierVerification.organization_id == org,
                    _unpaid_draft_sql(),
                )
                .order_by(*_DRAFT_ORDER)
            )
        ).all()
        bought = await _bought_since(db, org, found)
        found = [r for r in found if r.id not in bought]
        # Last, one that waits for staff: it cannot be filed yet, so it must
        # not keep the credit from one that can.
        found.sort(key=lambda r: ADDRESS_CHECK in r.provider_refs[DRAFT_REF])
        holds = await verification_hold.open_holds(db, org, [r.id for r in found])
        left = math.floor(
            await get_ledger_cents(db, org)
            - await _uncharged_cents(db, org)
            - await short_purchases_cents(db, org)
        )
        plan_cap = await _plan_cap_cents(db, org)
        waiting: list[tuple[UUID, int]] = []
        for draft in found:
            cents = _hold_cents(draft.provider_refs[DRAFT_REF], plan_cap)
            cents = holds[draft.id] or cents
            out[draft.id] = _Credit(hold=cents)
            if not cents or holds[draft.id]:
                continue
            if left < cents:
                waiting.append((draft.id, cents))
            else:
                left -= cents
        for draft_id, cents in waiting:
            out[draft_id] = out[draft_id]._replace(needed=cents - left)
            left = 0
    return {k: v for k, v in out.items() if k in given}


def _unpaid_draft_sql():
    """SQL twin of ``is_unpaid_draft``."""
    v = CarrierVerification
    return and_(
        v.purpose == "number",
        v.state == "draft",
        v.provider_refs.has_key(DRAFT_REF),
    )


# The order unpaid drafts get the credit in.
_DRAFT_ORDER = (CarrierVerification.created_at, CarrierVerification.id)


async def _credit_state(
    db: AsyncSession, rows: list[CarrierVerification], registry: Registry
) -> dict[UUID, _Credit]:
    """What each row needs from the credits: US texting campaigns that wait
    for credit, and number registrations saved before payment. A row that
    needs none is left out."""
    campaigns = await _campaign_unfunded(db, rows, registry)
    return {
        **{row_id: _Credit(needed=cents) for row_id, cents in campaigns.items()},
        **await _drafts_credit(db, rows),
    }


class _CreditCheck(NamedTuple):
    """``_campaign_may_go``'s answer."""

    may_file: bool
    reserved_at: str | None
    gated: bool


async def _campaign_may_go(
    db: AsyncSession,
    row: CarrierVerification | Row,
    registry: Registry,
    *,
    wait: bool = True,
) -> _CreditCheck:
    """The campaign credit check of one row, before a poll that may file
    its campaign. ``may_file`` True: the poll may file it (covered, or no
    check applies). False: the poll skips only that paid filing and runs
    every other step (brand reads, rejections, code resends, adopting a
    campaign whose answer was lost): not covered, the org lock is busy
    (``wait`` False), the row is held, or the row already carries a
    running reservation (``_CAMPAIGN_RESERVED_FOR``) another poll made.
    ``reserved_at``: the reservation this poll wrote (only with
    ``may_file``), the one value it may drop. ``gated``: the stored row
    needed the check (the caller's copy can be stale); a row gone from the
    database files nothing.

    Reads the stored row and the balance under the organization's lock
    (``org_lock``), after the billing writes in flight, as the filing check
    does, then commits to release it: it is not held through the row lock
    and the carrier call that follows, which can take seconds while the
    website's rater and other billing writes wait for the same lock.
    Background and GET polls do not wait for it (like the row lock); a
    confirmed code does, so its campaign is filed at once unless another
    poll's reservation is running on the row or another poll holds the row
    lock."""
    if not _billed_sms(row):  # purpose and organization never change
        return _CreditCheck(True, None, False)
    # A first read without the lock: most polls (a campaign already filed)
    # need no check and must not compete for the lock. A row that becomes
    # gated after this read is caught by _refresh's re-read (fail closed).
    first = (
        await db.execute(select(*_GATE_COLUMNS).where(CarrierVerification.id == row.id))
    ).one_or_none()
    if first is None:
        return _CreditCheck(False, None, False)
    if not _campaign_gated(first, registry):
        return _CreditCheck(True, None, False)
    if wait:
        await org_lock(db, row.organization_id)
    elif not await try_org_lock(db, row.organization_id):
        await db.commit()
        return _CreditCheck(False, None, True)
    stored = (
        await db.execute(
            select(*_GATE_COLUMNS, _campaign_reserved_sql().label("reserved")).where(
                CarrierVerification.id == row.id
            )
        )
    ).one_or_none()
    if stored is None or not _campaign_gated(stored, registry):
        await db.commit()  # ends the org lock
        return _CreditCheck(stored is not None, None, False)
    if stored.reserved or await _campaign_unfunded(db, [stored], registry):
        # A running reservation is another poll's: its call is in flight,
        # or failed and may have filed a campaign the next answer shows.
        await db.commit()  # ends the org lock
        return _CreditCheck(False, None, True)
    # Funded: reserve the credit before the lock is released. Not when
    # another poll holds the row (it is asking the carrier now): waiting
    # here would hold the org lock through that call, and this poll would
    # skip the row anyway.
    held = (
        await db.execute(
            select(CarrierVerification.id)
            .where(CarrierVerification.id == row.id)
            .with_for_update(skip_locked=True)
        )
    ).scalar_one_or_none()
    reserved_at = None
    if held is not None:
        refs = func.coalesce(
            func.nullif(CarrierVerification.provider_refs, text("'null'::jsonb")),
            text("'{}'::jsonb"),
        )
        reserved_at = (
            await db.execute(
                update(CarrierVerification)
                .where(CarrierVerification.id == row.id)
                .values(
                    provider_refs=refs.op("||")(
                        func.jsonb_build_object(
                            "campaign_reserved_at", func.statement_timestamp()
                        )
                    )
                )
                .returning(
                    CarrierVerification.provider_refs["campaign_reserved_at"].astext
                )
                .execution_options(synchronize_session=False)
            )
        ).scalar_one()
    await db.commit()  # ends the org lock (and the row lock)
    return _CreditCheck(held is not None, reserved_at, True)


def _added_only(before: dict, after: dict) -> dict:
    """``before`` (a private copy) plus the ids ``after`` added: new keys,
    empty values filled in (None, False, ""), items appended to a list, and
    the same inside nested dicts. Keys removed or changed go back to their
    ``before`` value."""
    out = dict(before)
    for key, new in after.items():
        old = before.get(key)
        # ``is`` for None and False: ``0 in (False,)`` is True, so a zero
        # would count as empty.
        empty = old is None or old is False or old == ""
        if key not in before or (empty and new):
            out[key] = new
        elif isinstance(old, list) and isinstance(new, list):
            if new[: len(old)] == old:
                out[key] = new
        elif isinstance(old, dict) and isinstance(new, dict):
            out[key] = _added_only(old, new)
    return out


def _stamp_campaign_filed(provider: object, refs: dict) -> None:
    """Write ``campaign_filed_at`` once a US texting campaign is filed, under
    whatever key the carrier keeps it (``campaign_ref``). The billing
    service charges the carriers' review on this one key, so a new carrier
    needs nothing more than its ``campaign_ref``. Call it after every
    plug-in call that can file a campaign, before the commit."""
    filed_at = refs.get("campaign_filed_at")
    # Missing unless a non-empty string: the rule campaign_filed and the
    # billing service read.
    if not (isinstance(filed_at, str) and filed_at) and _campaign_filed(provider, refs):
        refs["campaign_filed_at"] = datetime.now(timezone.utc).isoformat()


@asynccontextmanager
async def _plugin_call(
    row: CarrierVerification, provider: object
) -> AsyncIterator[None]:
    """Around each plug-in call whose writes into ``row.provider_refs`` (in
    place) outlive it: check, submit, status, and the discard of a refused
    draft or a superadmin reject. After it: stamp a filed campaign, and
    mark the refs changed when they did, so the caller's next commit saves
    them (JSONB does not track in-place changes). When the call raises
    partway, only the ids it added are kept (``_added_only``; one it filed
    may be billed). The caller commits. A cancel (a restart) commits
    nothing, so the refs are left as they are (a plug-in thread may still
    be writing them).
    A customer cancel and the create rollback are not wrapped: the refs are
    wiped or rolled back right after."""
    before = copy.deepcopy(row.provider_refs)
    try:
        yield
    except Exception:
        kept = _added_only(before, row.provider_refs)
        row.provider_refs.clear()
        row.provider_refs.update(kept)
        raise
    finally:
        try:
            _stamp_campaign_filed(provider, row.provider_refs)
        except Exception:
            # Plug-in code: never turn a call that worked into a failure.
            logger.exception("campaign stamp failed for %s", row.id)
        if row.provider_refs != before:
            flag_modified(row, "provider_refs")


def _notify_billing(rows: list[CarrierVerification]) -> None:
    """Tell the website's fee rater about US texting rows that changed and
    are committed (a new filing and a campaign sent for review are billed
    steps). Call it after every commit that changes a row's state or refs;
    the rater is idempotent."""
    for row in rows:
        if row.purpose == "sms" and row.number_type != "toll_free":
            notify_sms_registration_changed(str(row.id))


BillingView = tuple[str, dict]


def _billing_view(row: CarrierVerification) -> BillingView:
    """What the fee rater reads of a row: its state and refs (a copy)."""
    return row.state, copy.deepcopy(row.provider_refs)


def _notify_if_changed(row: CarrierVerification, before: BillingView | None) -> None:
    """``_notify_billing`` for a committed row whose state or refs differ
    from ``before`` (its ``_billing_view`` before the change). ``before``
    None means a new row: always told."""
    if before is None or _billing_view(row) != before:
        _notify_billing([row])


async def _rate_before_wipe(
    db: AsyncSession, row: CarrierVerification, provider: object
) -> bool:
    """Before ``provider_refs`` is emptied: the rater charges the carrier
    review by the campaign id in the refs, so let it read them first. A
    campaign's ping when it was filed can be lost; once the id is gone,
    neither a ping nor the rater's sweep can charge it. Awaited, not
    fire-and-forget, so the rater reads before the wipe is committed.

    Commits first (True when it did), which ends any row lock. Never call
    it while holding the organization's lock (``org_lock``): the rater
    takes the same lock.

    Safe before a cancel that then rolls back (a carrier outage, 503): the
    stamp only records that a campaign was filed, which stays true, and is
    never overwritten (``_stamp_campaign_filed``). The rater is idempotent:
    one ledger row per registration and step, keyed on its ref, so the
    review it charges here is owed whether or not the cancel goes through,
    and a later ping or sweep does not charge it again."""
    if (
        row.purpose != "sms"
        or row.number_type == "toll_free"
        or not _campaign_filed(provider, row.provider_refs)
    ):
        return False
    # Saved with the stamp, so the rater reads a campaign filed just now.
    _stamp_campaign_filed(provider, row.provider_refs)
    flag_modified(row, "provider_refs")
    await db.commit()
    await rate_sms_registration(str(row.id))
    return True


async def _audit_carrier_rejection(
    row: CarrierVerification, raw_reason: str | None
) -> None:
    """The carrier rejected a submitted verification. The row holds the
    reason for the customer, which can quote the carrier's text; the
    carrier's own text alone is kept in the audit row. Neither is logged
    (they can quote personal data)."""
    logger.warning(
        "carrier %s rejected verification %s (org %s)",
        row.provider,
        row.id,
        row.organization_id,
    )
    await write_audit_log(
        row.organization_id,
        None,
        "verification.reject",
        "carrier_verification",
        row.id,
        {
            "rejected_by": None,
            "reason": row.rejection_reason,
            "carrier_reason": raw_reason,
        },
        actor_user_id=None,
        actor_kind="system",
    )


async def _lock_for_poll(db: AsyncSession, row: CarrierVerification) -> bool:
    """Lock a verification row before asking the carrier about it, and
    re-read it. False when another poll holds the lock: that poll is in
    flight, so this one skips the row. Two polls at once would both apply
    the carrier's answer: an SMS plug-in would create two campaigns, and the
    owners would get two decision emails. The lock is held until the caller
    commits."""
    locked = (
        await db.execute(
            select(CarrierVerification)
            .where(CarrierVerification.id == row.id)
            .with_for_update(skip_locked=True)
            .execution_options(populate_existing=True)
        )
    ).scalar_one_or_none()
    return locked is not None


async def _refresh(
    db: AsyncSession,
    row: CarrierVerification,
    registry: Registry,
    *,
    wait_for_org_lock: bool = False,
) -> None:
    """Pull a submitted verification's outcome from the carrier.

    A row cut off in 'submitting' that the carrier reports as submitted (or
    already reviewed) gets the audit row its interrupted submit never wrote;
    approved_by was saved before the carrier call, so the trail names the
    admin when one approved it."""
    was_submitting = row.state == "submitting"
    if not _pollable(row):
        return
    # Not covered, or the org lock is busy (another poll or a billing
    # write: the next poll asks): the poll runs, without the campaign filing.
    check = await _campaign_may_go(db, row, registry, wait=wait_for_org_lock)
    may_file, reserved = check.may_file, check.reserved_at
    if not await _lock_for_poll(db, row):
        if reserved:
            # No carrier call here. The holder is usually another poll: it
            # finds this reservation running, files nothing, and drops it
            # when its call returns. If the row is free again, drop it now;
            # if a non-poll holds it, it runs out (_CAMPAIGN_RESERVED_FOR).
            # Only the value this poll wrote.
            await _drop_reservation(db, row.id, reserved, skip_locked=True)
            await db.commit()
        return
    if not _pollable(row):  # another poll settled it before the lock
        if "campaign_reserved_at" in (row.provider_refs or {}):
            # Settled, or on hold: no campaign to claim credit for.
            await _drop_reservation(db, row.id)
        await db.commit()
        return
    reserved_now = (row.provider_refs or {}).get("campaign_reserved_at")
    if may_file and check.gated and reserved_now != reserved:
        # The reservation this poll made is gone (another poll's call
        # returned and dropped it): no claim, so no campaign this poll.
        may_file = False
    if not check.gated and _campaign_gated(row, registry):
        # It changed after it was read and got no credit check: fail closed,
        # no campaign on this poll; the next one checks.
        may_file = False
    # Not the plug-in's, and not a billed change: kept out of the refs it
    # sees and the change check (``before``).
    reserved_at = (row.provider_refs or {}).pop("campaign_reserved_at", None)
    before = copy.deepcopy(row.provider_refs)
    status = await _fetch_status(row, registry, may_file_campaign=may_file)
    if reserved_at is not None:
        if status is None:
            # The call failed: a campaign it filed may come to light on the
            # next poll. The reservation holds until then (or runs out).
            row.provider_refs["campaign_reserved_at"] = reserved_at
            before["campaign_reserved_at"] = reserved_at
        else:
            await _drop_reservation(db, row.id, reserved_at)
    changed = await _poll_and_apply(db, row, status, registry, before)
    await db.commit()  # also ends the row lock
    if not changed:
        return
    await _forget_approved_files(db, [row])
    _notify_billing([row])
    if was_submitting and row.state in ("submitted", "approved", "rejected"):
        # approved_by is set only by a superadmin's approve; an automatic
        # submit (creation or the sweeper) that was cut off has none.
        approved = row.approved_by is not None
        await write_audit_log(
            row.organization_id,
            None,
            "verification.approve" if approved else "verification.submit",
            "carrier_verification",
            row.id,
            {
                "approved_by": str(row.approved_by) if row.approved_by else None,
                "recovered": True,
            },
            actor_user_id=row.approved_by,
            actor_kind="superadmin" if approved else "system",
        )


def _sms_progress(
    row: CarrierVerification, registry: Registry
) -> tuple[str | None, str | None]:
    """``(confirmation, step)`` of an SMS registration in progress: how the
    person must confirm ('code', 'reply' or None) and where the filing is.
    A draft not yet submitted is still being filed."""
    if row.purpose != "sms":
        return None, None
    if row.state == "awaiting_review":
        return None, "filing"
    if row.state not in _POLLED_STATES:
        return None, None
    provider = registry(row.provider, "sms")
    if not isinstance(provider, SmsRegistrationProvider):
        return None, None
    refs = row.provider_refs or {}
    return provider.confirmation(refs), provider.step(refs)


def _out(
    row: CarrierVerification,
    registry: Registry,
    model: type[VerificationResponse] = VerificationResponse,
    *,
    credit: _Credit = _Credit(),
    kept_for_trial: bool = False,
) -> VerificationResponse:
    """The response for a row, with ``confirmation``, ``step`` and
    ``identity_confirmed`` filled in. ``credit``: the row's
    entry of ``_credit_state`` (the caller reads the balance). ``kept_for_trial``: the row
    covers a trial texting number (``registration_trial_number``), so it
    cannot be cancelled."""
    refs = row.provider_refs or {}
    identity_confirmed = bool(refs.get("kept_brand_id"))
    if row.purpose == "sms" and row.state == "rejected":
        provider = registry(row.provider, "sms")
        identity_confirmed = isinstance(
            provider, SmsRegistrationProvider
        ) and provider.keeps_brand(refs)
    confirmation, step = _sms_progress(row, registry)
    # Sealed answers need the key to read them back. Not decrypted here:
    # this runs for every row of every list.
    kept = _number_answers_kept(row, datetime.now(timezone.utc)) and (
        "sealed" not in row.provider_refs["application"]
        or bool(settings.hail_provider_secret_key)
    )
    price = refs[DRAFT_REF] if is_unpaid_draft(row) else {}
    return model.model_validate(row).model_copy(
        update={
            "confirmation": confirmation,
            "step": step,
            "identity_confirmed": identity_confirmed,
            "campaign_accepted": bool(refs.get("campaign_accepted"))
            or (row.purpose == "sms" and row.state == "approved"),
            "runtime_ready": (
                refs.get("runtime_ready") if row.purpose == "sms" else None
            ),
            "cancellable": _can_cancel(row) and not kept_for_trial,
            "kept_until": _kept_until(row) if kept else None,
            "resubmittable": kept and row.state == "rejected",
            "address_check": _address_with_staff(row),
            "waiting_for_credit": credit.needed is not None,
            "credit_needed_cents": credit.needed,
            "hold_cents": credit.hold,
            "setup_cents": price.get("setup_cents"),
            "monthly_cents": price.get("monthly_cents"),
        }
    )


async def _out_checked(
    db: AsyncSession,
    row: CarrierVerification,
    registry: Registry,
    model: type[VerificationResponse] = VerificationResponse,
) -> VerificationResponse:
    """``_out`` with ``waiting_for_credit``, ``credit_needed_cents`` and
    ``hold_cents`` read from the balance and the plan."""
    credit = await _credit_state(db, [row], registry)
    return _out(
        row,
        registry,
        model,
        credit=credit.get(row.id, _Credit()),
        kept_for_trial=await registration_trial_number(db, row) is not None,
    )


async def approved_handles(
    db: AsyncSession,
    registry: Registry,
    organization_id: UUID,
    country_code: str,
    number_type: str,
    providers: list[str] | tuple[str, ...],
) -> dict[str, list[Approval]]:
    """The org's approved number verifications for this country and number
    type, per carrier and newest first, with the carrier ids a purchase
    needs. An org may hold several of one subject type (several people or
    companies). Hail's rows decide which approvals exist; the carrier only
    confirms each is still valid (``Carrier.offers``).

    Approved rows only, and no carrier call: the purchase route must not
    wait on the carrier here. A submitted verification becomes approved
    when it is read (GET refreshes) or when numbers are quoted."""
    rows = (
        await db.execute(
            select(CarrierVerification)
            .where(
                CarrierVerification.organization_id == organization_id,
                CarrierVerification.provider.in_(list(providers)),
                CarrierVerification.country_code == country_code,
                CarrierVerification.number_type == number_type,
                CarrierVerification.purpose == "number",
                CarrierVerification.state == "approved",
            )
            .order_by(CarrierVerification.created_at.desc(), CarrierVerification.id)
        )
    ).scalars()
    out: dict[str, list[Approval]] = {}
    for row in rows:
        provider = registry(row.provider, "number")
        if provider is None:
            continue
        handle = await provider.purchase_handle(row.provider_refs)
        out.setdefault(row.provider, []).append(
            Approval(
                row_id=row.id,
                subject_type=row.subject_type,
                subject_name=row.subject_name,
                verification_id=handle.get("verification_id"),
                address_id=handle.get("address_id"),
            )
        )
    return out


async def _sold_with(
    db: AsyncSession, organization_id: UUID, country_code: str
) -> Callable[[CarrierVerification], bool]:
    """Whether the org bought a number with a registration, also one it
    released since: the carrier sold with it, so it is good. An order still
    running counts: its registration must stay as it is. The purchase stores
    the registration's row id and carrier id in the offer; the oldest ones
    hold the carrier id only."""
    offer = PhoneNumber.provisioning_metadata["offer"]
    used = (
        await db.execute(
            select(
                offer["verification_row_id"].astext, offer["verification_id"].astext
            ).where(
                PhoneNumber.organization_id == organization_id,
                PhoneNumber.country_code == country_code,
                PhoneNumber.provisioning_state.in_(("active", "released", "pending")),
            )
        )
    ).all()
    ids = {value for pair in used for value in pair if value}
    return lambda r: (
        str(r.id) in ids
        or any(
            isinstance(v, str) and v in ids for v in (r.provider_refs or {}).values()
        )
    )


async def refresh_number_verifications(
    db: AsyncSession,
    registry: Registry,
    organization_id: UUID,
    country_code: str,
    number_types: list[str],
) -> None:
    """Ask the carrier about the org's submitted number verifications for
    this country and these number types, so one the carrier approved is
    used by the quote that follows, and about an approved one that must be
    read again (``recheck_approved``), so one the carrier will not sell with
    is rejected and can be filed again. Throttled like the list route: a row
    asked in the last minute is skipped. Carrier errors are logged and
    skipped (``_fetch_status``). Commits when a row was asked."""
    rows = (
        (
            await db.execute(
                select(CarrierVerification).where(
                    CarrierVerification.organization_id == organization_id,
                    CarrierVerification.country_code == country_code,
                    CarrierVerification.number_type.in_(number_types),
                    CarrierVerification.purpose == "number",
                    CarrierVerification.state.in_((*_POLLED_STATES, "approved")),
                )
            )
        )
        .scalars()
        .all()
    )

    def readable(r: CarrierVerification) -> bool:
        return _pollable(r) or _recheck_approved(r, registry)

    if any(_recheck_approved(r, registry) for r in rows):
        proven = await _sold_with(db, organization_id, country_code)
        rows = [r for r in rows if r.state != "approved" or not proven(r)]
    now = time.monotonic()
    asked = [r for r in rows if readable(r) and _ask_due(r, now)]
    if not asked:
        return
    # Locked and re-read first (see _lock_for_poll).
    due = [r for r in asked if await _lock_for_poll(db, r) and readable(r)]
    before = [copy.deepcopy(r.provider_refs) for r in due]
    # Fail closed: a row that needs the credit check got none here.
    statuses = await asyncio.gather(
        *(
            _fetch_status(
                r, registry, may_file_campaign=not _campaign_gated(r, registry)
            )
            for r in due
        )
    )
    if any(
        r.state == "approved" and st is not None and st.state == "rejected"
        for r, st in zip(due, statuses)
    ):
        # An order may have started during the carrier calls.
        proven = await _sold_with(db, organization_id, country_code)
        statuses = [
            None if r.state == "approved" and proven(r) else st
            for r, st in zip(due, statuses)
        ]
    changed = [
        r
        for r, st, b in zip(due, statuses, before)
        if await _poll_and_apply(db, r, st, registry, b)
    ]
    await db.commit()  # saves changes and ends the row locks
    await _forget_approved_files(db, changed, loaded=rows)
    _notify_billing(changed)


# -- customer routes ------------------------------------------------------


@router.get(
    "/requirements",
    response_model=VerificationRequirements,
    operation_id="get_verification_requirements",
)
async def get_requirements(
    principal: Annotated[Principal, Depends(get_current_principal)],
    db: Annotated[AsyncSession, Depends(get_session)],
    registry: Annotated[Registry, Depends(get_verification_registry)],
    country_code: Annotated[str, Query(min_length=2, max_length=2)],
    number_type: str,
    subject_type: Annotated[
        SubjectType,
        Query(
            description="Who is verifying: 'person' (you) or 'business' "
            "(your company). Required. Ask the user which one."
        ),
    ],
    provider: Annotated[
        str | None,
        Query(
            deprecated=True,
            description="Deprecated and ignored. Hail picks the carrier from "
            "quote_id or number_id.",
        ),
    ] = None,
    purpose: str = "number",
    quote_id: Annotated[
        UUID | None,
        Query(
            description="Required for purpose=number: quote_id of an offer "
            "from POST /numbers/quotes that needs verification. The carrier "
            "is read from it."
        ),
    ] = None,
    number_id: Annotated[
        UUID | None,
        Query(
            description="For purpose=sms: id of an owned US local or US/Canadian toll-free number. Required for toll-free verification. The "
            "carrier is read from it. Needed when your US numbers are with "
            "more than one carrier."
        ),
    ] = None,
) -> VerificationRequirements:
    """What the carrier needs from you: the fields, the documents, and whether
    an address is needed.

    `purpose=number` (default) is for buying a number; it requires the offer's
    `quote_id` (422 without it) and returns the form for that offer.
    `purpose=sms` is for registering to send SMS in the US; it uses the carrier
    of your US numbers, or of the number passed as `number_id`. Build your form
    from it. `provider` is ignored."""
    if purpose not in PURPOSES:
        raise unprocessable("unknown purpose", loc=["query", "purpose"])
    if purpose == "sms" and quote_id is not None:
        raise unprocessable(
            "quote_id is only for purpose=number", loc=["query", "quote_id"]
        )
    if purpose != "sms" and number_id is not None:
        raise unprocessable(
            "number_id is only for purpose=sms", loc=["query", "number_id"]
        )
    if purpose == "sms":
        name = await _sms_provider_name(
            db,
            principal.organization_id,
            number_id,
            "query",
            country_code=country_code.upper(),
            number_type=number_type,
        )
    elif quote_id is not None:
        name = (
            await _quote_offer(
                db,
                principal.organization_id,
                quote_id,
                country_code,
                number_type,
                "query",
            )
        )["provider"]
    else:
        raise _quote_required("query")
    requirements = await _requirements(
        _provider_or_404(registry, name, purpose),
        country_code,
        number_type,
        subject_type,
    )
    # The public form leaves out which carrier it is for.
    return VerificationRequirements.model_validate(
        requirements.model_dump(exclude={"provider", "address_scope"})
    )


def _application_record(
    subject_type: SubjectType,
    requirements: Requirements,
    fields: dict[str, str],
    address: Address | None,
) -> dict:
    """The private saved SMS answers (``provider_refs.application``): only
    the form's own fields and the address, never files or extra parts."""
    return {
        "schema_version": 1,
        "subject_type": subject_type,
        "fields": {
            spec.name: fields[spec.name]
            for spec in requirements.fields
            if spec.name in fields
        },
        "address": address.model_dump() if address else None,
    }


def _number_application_record(
    sub: _Submission, requirements: Requirements, quote_id: UUID | None
) -> dict | None:
    """The private saved answers of a number registration
    (``provider_refs.application``), for a resubmit: the form's fields, the
    address, each slot's document option and fields, and the quote it was
    filed for. Never the files: they are ``verification_kept`` uploads."""
    record = _application_record(
        sub.subject_type, requirements, sub.fields, sub.address
    )
    slots = {slot.name for slot in requirements.documents}
    record["documents"] = {
        slot: {"option": value.option, "fields": dict(value.fields)}
        for slot, value in sub.documents.items()
        if slot in slots
    }
    record["quote_id"] = str(quote_id) if quote_id else None
    return _seal(record)


def _seal(record: dict) -> dict | None:
    """A number registration's saved answers as stored: the answers
    encrypted (Fernet, ``HAIL_PROVIDER_SECRET_KEY``) under ``sealed``, with
    only ``schema_version`` and ``quote_id`` left readable (the quote purge
    reads it). Without the key (a self-host that did not set it) they are
    stored as they are."""
    if not settings.hail_provider_secret_key:
        return record
    plain = {k: v for k, v in record.items() if k not in ("schema_version", "quote_id")}
    try:
        sealed = SecretCipher(settings.hail_provider_secret_key).encrypt(
            json.dumps(plain)
        )
    except Exception as exc:
        # A key that is set but unusable: keep nothing rather than block the
        # filing or store the answers in the clear.
        logger.warning("could not seal registration answers (%s)", type(exc).__name__)
        return None
    return {
        "schema_version": record["schema_version"],
        "quote_id": record.get("quote_id"),
        "sealed": sealed,
    }


def _unseal(application: dict) -> dict | None:
    """The saved answers in the clear, or None when they cannot be read (the
    key changed, or was removed). Never logs a value."""
    if "sealed" not in application:
        return application
    try:
        plain = json.loads(
            SecretCipher(settings.hail_provider_secret_key).decrypt(
                application["sealed"]
            )
        )
    except Exception as exc:
        logger.warning("saved registration answers unreadable (%s)", type(exc).__name__)
        return None
    return {**application, **plain}


async def _sms_mobile_problems(
    db: AsyncSession, subject_type: SubjectType, fields: dict[str, str]
) -> list[Problem]:
    """A Hail number cannot be the person's independently owned mobile.

    This local check covers every provider; the carrier's identity flow still
    establishes ownership. Unknown or invalid inputs are handled by preflight.
    """
    if subject_type != "person" or not fields.get("mobile_phone_number"):
        return []
    try:
        parsed = phonenumbers.parse(fields["mobile_phone_number"])
        mobile = phonenumbers.format_number(parsed, phonenumbers.PhoneNumberFormat.E164)
    except phonenumbers.NumberParseException:
        return []
    owned = (
        await db.execute(
            select(PhoneNumber.id)
            .where(
                PhoneNumber.e164 == mobile,
                # A connected number before its ownership check proves
                # nothing: it must not block the person's own mobile.
                PhoneNumber.provisioning_state.not_in(("released", "unverified")),
            )
            .limit(1)
        )
    ).scalar_one_or_none()
    if owned is not None:
        return [
            Problem(
                field="mobile_phone_number",
                message="Use your own mobile number, not a Hail number.",
            )
        ]
    return []


def _address_problem_out(found: Problem) -> VerificationAddressProblem:
    return VerificationAddressProblem(
        message=found.message,
        suggested_address=(
            VerificationSuggestedAddress(**found.suggested_address)
            if found.suggested_address
            else None
        ),
    )


class SmsPreviewRequest(BaseModel):
    subject_type: SubjectType = Field(
        description="Sender route to preview: person or business."
    )
    number_id: UUID | None = Field(
        default=None,
        description="Owned US local or US/Canadian toll-free number. Required for toll-free verification or when the carrier is ambiguous.",
    )
    fields: dict[str, str] = Field(description="Current registration form answers.")
    address: Address | None = Field(
        default=None, description="Sender address required by the registration form."
    )


def _may_look_up_address(request: Request, principal: Principal) -> bool:
    """False once the workspace has used its address checks of this minute (the
    count `/address-check` shares): the preview or check then goes on without."""
    try:
        enforce_route_limit(
            request,
            "verification-address-check",
            _ADDRESS_CHECKS_PER_MINUTE,
            key=f"org:{principal.organization_id}",
        )
    except HTTPException:
        return False
    return True


@router.post("/sms/preview", operation_id="preview_sms_application")
async def preview_sms_application(
    request: Request,
    body: SmsPreviewRequest,
    response: Response,
    principal: Annotated[Principal, Depends(get_current_principal)],
    db: Annotated[AsyncSession, Depends(get_session)],
    registry: Annotated[Registry, Depends(get_verification_registry)],
) -> dict:
    """Compile the exact campaign text without creating or charging a filing.

    `address_problem` asks about a postal code or state that does not go with
    the street and city, and offers the address found; null for none.

    Checks answers locally. This does not establish policy accessibility,
    carrier acceptance, identity ownership or runtime messaging readiness.
    """
    provider_name = await _sms_provider_name(
        db, principal.organization_id, body.number_id, "body"
    )
    provider = _provider_or_404(registry, provider_name, "sms")
    if not isinstance(provider, SmsRegistrationProvider):
        raise HTTPException(status_code=404, detail="SMS registration is unavailable.")
    number = (
        await _sms_number(db, principal.organization_id, body.number_id)
        if body.number_id
        else None
    )
    number_type = number.number_type if number else "local"
    country_code = number.country_code if number_type == "toll_free" else "US"
    requirements = await _requirements(
        provider, country_code, number_type, body.subject_type, where="body"
    )
    if (number_type == "toll_free") != (
        body.fields.get("registration_kind") == "toll_free"
    ):
        raise unprocessable(
            "Use the registration form for the selected number type.",
            loc=["body", "fields", "registration_kind"],
        )
    problems = length_problems(requirements, body.fields, {})
    problems.extend(
        provider.validate_application(body.fields, body.address, body.subject_type)
    )
    if number_type != "toll_free":
        problems.extend(await _sms_mobile_problems(db, body.subject_type, body.fields))
    if problems:
        raise _problems_422(problems, principal.organization_id, provider_name)
    response.headers["Cache-Control"] = "no-store"
    doubt = None
    if body.address is not None and requirements.address_required:
        # Nothing is written. End the read transaction before the lookup.
        await db.rollback()
        if _may_look_up_address(request, principal):
            doubt = await address_doubt(body.address)
    return {
        **asdict(campaign_text(body.fields, body.subject_type)),
        "address_problem": _address_problem_out(doubt) if doubt else None,
    }


class _DocumentPart(BaseModel):
    option: str = ""
    fields: dict[str, str] = Field(default_factory=dict)


class _Submission(BaseModel):
    # Deprecated and ignored: old clients still send it.
    provider: str | None = None
    quote_id: UUID | None = None
    number_id: UUID | None = None
    purpose: str = "number"
    country_code: str = Field(min_length=2, max_length=2)
    number_type: str
    subject_type: SubjectType
    fields: dict[str, str] = Field(default_factory=dict)
    address: Address | None = None
    documents: dict[str, _DocumentPart] = Field(default_factory=dict)
    # The customer says the address is right, whatever the closest one is.
    keep_address: bool = False


def _duplicate_detail(subject_type: str, subject_name: str | None) -> str:
    """The 409 for a second live verification of the same kind and name. It
    names the person or company back to the customer who typed it; the
    detail is not logged."""
    who = "a person" if subject_type == "person" else "a company"
    if subject_name is None:
        return (
            f"You already have a verification as {who} for this number type "
            "with no name on it."
        )
    return (
        f"You already have a verification for {subject_name} as {who} "
        "for this number type."
    )


def _form_values(form) -> dict:
    """The named parts of a verification form, read the same way for
    submit, check and the document check."""
    return {
        "provider": _text_part(form, "provider") or None,
        "quote_id": _text_part(form, "quote_id") or None,
        "number_id": _text_part(form, "number_id") or None,
        "purpose": _text_part(form, "purpose", "number"),
        "country_code": _text_part(form, "country_code").upper(),
        "number_type": _text_part(form, "number_type"),
        "subject_type": _text_part(form, "subject_type"),
        "fields": _json_part(form, "fields", {}),
        "address": _json_part(form, "address", None),
        "documents": _json_part(form, "documents", {}),
        "keep_address": _text_part(form, "keep_address", "false"),
    }


def _form_422(exc: ValidationError) -> HTTPException:
    """422 for a form that does not fit its model, naming each field."""
    return unprocessable(
        "; ".join(f"{'.'.join(map(str, e['loc']))}: {e['msg']}" for e in exc.errors()),
    )


def _text_part(form, name: str, default: str = "") -> str:
    raw = form.get(name)
    if raw is None or raw == "":
        return default
    if not isinstance(raw, str):
        raise unprocessable(f"{name} must be text", loc=["body", name])
    return raw


def _json_part(form, name: str, default):
    raw = _text_part(form, name)
    if raw == "":
        return default
    try:
        return json.loads(raw)
    except (TypeError, ValueError) as exc:
        raise unprocessable(f"{name} must be valid JSON", loc=["body", name]) from exc


# Text parts of a verification form: about 10 named parts plus one
# ``upload.<slot>`` per file, and a file may be sent either way (20 at most).
MAX_FORM_FIELDS = 40


async def _parse_form(request: Request):
    return await parse_capped_form(
        request,
        max_bytes=MAX_REQUEST_BYTES,
        max_files=20,
        max_fields=MAX_FORM_FIELDS,
    )


class _Prepared(NamedTuple):
    """A submission that passed every check Hail runs before filing."""

    sub: _Submission
    offer: dict
    provider_name: str
    provider: VerificationProvider
    # Set aside when a number registration is filed: 0 when the plan pays all
    # of it, None when nothing is ever set aside. And how much of it the
    # balance lacks (0: file it now; else it is saved until it is paid).
    hold_cents: int | None
    short_cents: int
    # Unpaid drafts of the same person or company: this filing replaces them.
    replaces: list[UUID]
    requirements: Requirements
    subject_name: str | None
    documents: dict[str, DocumentInput]
    draft_kwargs: dict
    # The ``upload.<slot>`` rows read, as (id, s3_key), and every file read,
    # for the check.
    uploads: list[tuple[UUID, str]]
    files: list[VerificationCheckFile]
    # The name of each slot's file, as the customer sent it. Kept with the
    # file's copy; never sent to the carrier, never logged.
    names: dict[str, str]
    # Resubmit: the kept file rows sent again, by slot. They move to the new
    # filing instead of being copied.
    reused: dict[str, UUID]
    # US local texting: the markers the fee rater reads, from the same
    # decision the credit check priced (``low_volume``, ``faster_lane_ok``).
    sms_refs: dict
    # Resubmit: the waiting purchase the refused filing was made for. The new
    # filing stays that purchase's, also with another quote or name.
    purchase: UUID | None = None


async def _prepare_submission(
    request: Request,
    principal: Principal,
    db: AsyncSession,
    registry: Registry,
    s3: S3MailClient | None,
    *,
    lock: bool,
    form=None,
    kept: dict[str, FileUpload] | None = None,
) -> _Prepared:
    """Every step of ``POST /verifications`` before anything is filed:
    the form and purpose rules, the carrier pick, the carrier's form (a
    read), the duplicate check (409), the credit checks (402 for US texting,
    ``short_cents`` for a number), the length limits and the files. Shared with ``POST /verifications/check``, which
    passes ``lock=False``: it saves nothing, so it takes no lock, and with
    ``POST /verifications/{id}/resubmit``, which passes the ``form`` it
    built from the kept answers and the ``kept`` files of each slot, used
    where the request sends no file for that slot.
    """
    if form is None:
        form = await _parse_form(request)
    if _text_part(form, "subject_type") not in ("person", "business"):
        raise unprocessable(
            "subject_type is required: 'person' (you) or 'business' (your company)",
            loc=["body", "subject_type"],
        )

    try:
        sub = _Submission(**_form_values(form))
    except ValidationError as exc:
        raise _form_422(exc) from exc

    if sub.purpose not in PURPOSES:
        raise unprocessable("unknown purpose", loc=["body", "purpose"])
    if sub.purpose == "sms" and (
        not (
            (sub.country_code == "US" and sub.number_type == "local")
            or (sub.country_code in {"US", "CA"} and sub.number_type == "toll_free")
        )
    ):
        raise unprocessable(
            "SMS registration supports US local and US/Canadian toll-free numbers",
            loc=["body", "country_code"],
        )

    if sub.purpose == "sms" and sub.quote_id is not None:
        raise unprocessable(
            "quote_id is only for purpose=number", loc=["body", "quote_id"]
        )
    if sub.purpose != "sms" and sub.number_id is not None:
        raise unprocessable(
            "number_id is only for purpose=sms", loc=["body", "number_id"]
        )
    offer: dict = {}
    if sub.purpose == "sms":
        provider_name = await _sms_provider_name(
            db,
            principal.organization_id,
            sub.number_id,
            "body",
            country_code=sub.country_code,
            number_type=sub.number_type,
        )
    elif sub.quote_id is not None:
        offer = await _quote_offer(
            db,
            principal.organization_id,
            sub.quote_id,
            sub.country_code,
            sub.number_type,
            "body",
        )
        provider_name = offer["provider"]
    else:
        raise _quote_required("body")
    provider = _provider_or_404(registry, provider_name, sub.purpose)

    # A billed number verification sets aside setup and the first month, less
    # the plan's part, until the number is bought (a by-request offer is ordered by hand, so
    # no purchase would give it back). Read here, and again under the lock
    # when the row is saved. Too little credit stops nothing here: the
    # papers are saved and filed once it is paid (_park).
    hold_cents, short_cents = None, 0
    if (
        sub.purpose == "number"
        and principal.auth_kind != "shared"
        and not offer.get("by_request")
    ):
        hold_cents = _hold_cents(
            offer, await _plan_cap_cents(db, principal.organization_id)
        )

    if lock and sub.purpose == "sms":
        # Held until the row is saved: a second filing at the same time
        # waits here, then sees the first row and gets 409.
        await org_lock(db, principal.organization_id)
    # The form for this offer. A read from the carrier; nothing is filed.
    # Some plug-ins need its field labels to find the name below.
    requirements = await _requirements(
        provider, sub.country_code, sub.number_type, sub.subject_type, where="body"
    )
    if sub.purpose == "sms" and (
        (sub.number_type == "toll_free")
        != (sub.fields.get("registration_kind") == "toll_free")
    ):
        raise unprocessable(
            "Use the registration form for the selected number type.",
            loc=["body", "fields", "registration_kind"],
        )
    if not requirements.required:
        raise unprocessable(
            "this number does not need verification", loc=["body", "number_type"]
        )

    # The name the customer typed, as the plug-in reads it from this form.
    # Some plug-ins read it from a document's fields; none reads the files,
    # so they are not read yet. Stored on the row; never logged.
    typed = {
        slot: DocumentInput(option=value.option, fields=value.fields)
        for slot, value in sub.documents.items()
    }
    subject_name = provider.subject_name(requirements, sub.fields, sub.address, typed)

    # Every 409 comes before the uploads are checked and copied, and before
    # any filing with the carrier. Number: several live verifications per
    # subject type, but not the same name twice, and only one with no name.
    # SMS: one live registration. (The live unique indexes on carrier_verifications.)
    live = select(CarrierVerification).where(
        CarrierVerification.organization_id == principal.organization_id,
        CarrierVerification.provider == provider_name,
        CarrierVerification.purpose == sub.purpose,
        CarrierVerification.country_code == sub.country_code,
        CarrierVerification.number_type == sub.number_type,
        CarrierVerification.state.in_(_LIVE_STATES),
    )
    if sub.purpose == "sms" and sub.number_type == "toll_free":
        live = live.where(CarrierVerification.number_id == sub.number_id)
    if sub.purpose == "number":
        live = live.where(
            CarrierVerification.subject_type == sub.subject_type,
            (
                CarrierVerification.subject_name.is_(None)
                if subject_name is None
                else func.lower(CarrierVerification.subject_name)
                == func.lower(subject_name)
            ),
        )
    found = (await db.execute(live)).scalars().all()
    # One saved and not paid yet is no duplicate: this filing replaces it.
    # Not when the form holds no name: it may be another person's papers.
    replaces = [
        row.id for row in found if subject_name is not None and is_unpaid_draft(row)
    ]
    existing = next((row for row in found if row.id not in replaces), None)
    if existing is not None:
        raise HTTPException(
            status_code=http_status.HTTP_409_CONFLICT,
            detail=(
                _duplicate_detail(sub.subject_type, subject_name)
                + (
                    " It is saved and not sent yet. Cancel it first to send this one."
                    if is_unpaid_draft(existing)
                    else ""
                )
                if sub.purpose == "number"
                else f"a verification already exists ({existing.state}); id {existing.id}"
            ),
        )

    # A plan that pays all of it needs no credit, also below a zero balance.
    if hold_cents:
        # What a replaced draft had set aside comes back with it.
        returned = await verification_hold.open_holds(
            db, principal.organization_id, replaces
        )
        ledger = await get_ledger_cents(db, principal.organization_id)
        short_cents = max(0, hold_cents - math.floor(ledger) - sum(returned.values()))
    if short_cents:
        await _check_draft_room(db, principal.organization_id, replaces)

    # Hail's own check of the form's limits (max_length), for every carrier:
    # some plug-ins check nothing. Before any file is read or anything filed.
    too_long = length_problems(requirements, sub.fields, typed)
    if too_long:
        raise HTTPException(status_code=422, detail=_problem_details(too_long))

    # The files: the shared loader (verification_files.py) checks type,
    # size, owner, age and the 30 MB total, then fetches the uploads.
    collected = await collect_files(
        form, sub.documents, db, principal.organization_id, s3
    )
    uploads = list({row.id: row.s3_key for row in collected.rows.values()}.items())
    names = {
        slot: kept_filename(getattr(form.get(f"file.{slot}"), "filename", None))
        for slot in collected.parts
    }
    names.update({slot: row.filename for slot, row in collected.rows.items()})
    reused = {
        slot: row
        for slot, row in (kept or {}).items()
        if slot in sub.documents
        and slot not in collected.rows
        and slot not in collected.parts
    }
    if reused:
        if s3 is None:
            raise HTTPException(
                status_code=http_status.HTTP_503_SERVICE_UNAVAILABLE,
                detail="file storage is not configured on this server",
            )
        # fetch_files checks the 30 MB total again on the bytes read.
        collected = collected._replace(rows={**collected.rows, **reused})
        names.update({slot: row.filename for slot, row in reused.items()})
        # A kept file whose object is gone (the bucket's backstop expired it)
        # must be sent again: say which, never a 503 on every retry.
        for slot, row in reused.items():
            try:
                present = await s3.count_prefix(row.s3_key, up_to=1)
            except Exception:
                present = 1  # unknown: fetch_files reports it
            if not present:
                raise unprocessable(
                    f"Hail no longer has the file for {slot}; send it again "
                    f"as file.{slot} or upload.{slot}",
                    loc=["body", f"file.{slot}"],
                )
    loaded = await fetch_files(collected, sub.documents, s3)
    documents: dict[str, DocumentInput] = {}
    files: list[VerificationCheckFile] = []
    for slot, value in sub.documents.items():
        file = loaded.get(slot)
        if file is not None:
            row = collected.rows.get(slot)
            files.append(
                VerificationCheckFile(
                    slot=slot,
                    upload_id=row.id if row is not None else None,
                    size_bytes=len(file.data),
                    sha256=hashlib.sha256(file.data).hexdigest(),
                )
            )
        documents[slot] = DocumentInput(
            option=value.option, fields=value.fields, file=file
        )

    if sub.purpose == "sms" and sub.number_type != "toll_free":
        mobile_problems = await _sms_mobile_problems(db, sub.subject_type, sub.fields)
        if mobile_problems:
            raise _problems_422(
                mobile_problems, principal.organization_id, provider_name
            )

    draft_kwargs: dict = {}
    sms_refs: dict = {}
    if sub.purpose == "sms" and sub.number_type == "toll_free":
        # Free TFV rows must never reach an older website's 10DLC sweep.
        if not await tollfree_verification_supported():
            raise HTTPException(
                status_code=503,
                detail="Toll-free texting verification is temporarily unavailable. Try again later.",
            )
        number = await _sms_number(db, principal.organization_id, sub.number_id)
        draft_kwargs.update(
            provider_resource_id=number.provider_resource_id, e164=number.e164
        )
    if sub.purpose == "sms" and sub.number_type != "toll_free":
        # Hail Cloud charges each step of the filing from prepaid credit (the
        # website prices it; this repo holds no prices). The carrier's own
        # cost is the floor the balance must cover before anything is filed.
        kept_brand_id = await _kept_brand(
            db, principal.organization_id, provider_name, sub.subject_type
        )
        # A low-volume company files an unvetted brand: its own, lower
        # carrier cost. With the faster lane allowed, the worst case adds
        # the brand's vetting. One decision: it prices the filing, goes to
        # the plug-in, and is written to the row (``sms_refs``). A carrier
        # with no low-volume filing files the vetted brand.
        sub.fields = _carrier_daily_texts(provider_name, sub.fields, sub.subject_type)
        low = low_volume(sub.fields, sub.subject_type)
        # Only a carrier with a faster lane reads the box; others ignore it.
        lane = bool(getattr(provider, "faster_lane", False)) and faster_lane_ok(
            sub.fields, sub.subject_type
        )
        if low:
            sms_refs["low_volume"] = True
            draft_kwargs["low_volume"] = True
        if lane:
            sms_refs["faster_lane_ok"] = True
        try:
            floor_cents = sms_registration_fees.filing_fee_cents(
                provider_name,
                sub.subject_type,
                brand_kept=bool(kept_brand_id),
                low_volume=low,
                faster_lane=lane,
            )
            full_cents = sms_registration_fees.filing_fee_cents(
                provider_name, sub.subject_type, low_volume=low, faster_lane=lane
            )
        except KeyError:
            raise HTTPException(
                status_code=http_status.HTTP_404_NOT_FOUND,
                detail="no SMS registration for this carrier",
            )
        new_brand_funded = True
        if principal.auth_kind != "shared":
            balance = await get_balance_cents(db, principal.organization_id)
            # Filings the website has not charged yet (it charges a moment
            # later) count too, or an account could file again and again on
            # the same credit.
            # Each at its own carrier cost, its owed faster lane included.
            unsettled = await _uncharged_cents(
                db, principal.organization_id, filing_default=full_cents
            )
            if balance < floor_cents + unsettled:
                raise HTTPException(
                    status_code=http_status.HTTP_402_PAYMENT_REQUIRED,
                    detail="not enough credit to file; add credit first",
                )
            new_brand_funded = balance >= full_cents + unsettled
        if kept_brand_id:
            draft_kwargs["kept_brand_id"] = kept_brand_id
            # The floor above assumes the brand is reused. Only the carrier
            # can tell, so the plug-in stops if it needs a new one.
            draft_kwargs["new_brand_funded"] = new_brand_funded
        draft_kwargs["messaging_service_sid"] = (
            await sms_setup.org_messaging_service_sid(
                db, principal.organization_id, provider_name
            )
        )

    return _Prepared(
        sub=sub,
        offer=offer,
        provider_name=provider_name,
        provider=provider,
        hold_cents=hold_cents,
        short_cents=short_cents,
        replaces=replaces,
        requirements=requirements,
        subject_name=subject_name,
        documents=documents,
        draft_kwargs=draft_kwargs,
        # Not the kept files: they belong to the registration they came from.
        uploads=uploads,
        files=files,
        names=names,
        reused={slot: row.id for slot, row in reused.items()},
        sms_refs=sms_refs,
    )


@router.post(
    "",
    response_model=VerificationResponse,
    status_code=http_status.HTTP_201_CREATED,
    operation_id="create_verification",
    responses={
        402: {
            "description": (
                "A US SMS registration needs its filing fee in credit. Nothing "
                "is filed. A number verification is saved instead and waits "
                "for payment (`state: draft`); it answers 402 only on a "
                "self-hosted server with no file storage to keep the papers."
            ),
        },
    },
)
async def create_verification(
    request: Request,
    principal: Annotated[Principal, Depends(get_current_principal)],
    db: Annotated[AsyncSession, Depends(get_session)],
    registry: Annotated[Registry, Depends(get_verification_registry)],
    s3: Annotated[S3MailClient | None, Depends(get_s3_mail_optional)],
) -> VerificationResponse:
    """Submit your details and documents (multipart/form-data).

    Parts: `purpose` (`number`, the default, or `sms` to register to send SMS
    in the US; use US/local for 10DLC, or US/CA and toll_free with number_id for free per-number toll-free verification; 10DLC fees
    are charged from credit per step, when the details are submitted and when
    the carriers start their review, and 402 means there is not enough credit
    to file, also when a kept brand cannot be reused and the credit does not
    cover a new one), `country_code`, `number_type`, `subject_type` (required:
    `person` for you, `business` for your company; ask the user which),
    `quote_id` (required for `number`: the offer to verify for), `number_id`
    (optional, for `sms`: one of your US numbers; needed when your US numbers
    are with more than one carrier),
    `fields` (JSON object), `address` (JSON object, when required), `documents`
    (JSON object: slot name to `{"option": ..., "fields": {...}}`), and for
    each slot either a file part named `file.<slot>` or a text part named
    `upload.<slot>` holding the id of a `verification_document` uploaded
    with `POST /uploads` less than 1 hour ago (not both). Files are JPG, PNG
    or PDF, 10 MB each at most. Get the slot and field names from
    `GET /verifications/requirements`. `keep_address` (`true`, optional): the
    address is right as it is, although the 422 named a closest one. Used uploads are deleted once the
    verification is saved; after a failed submit they stay for a retry.

    The name of the person or company comes from the form you send (for
    example the business name, or the first and last name) and is shown
    back as `subject_name`. For a number you may hold several verifications
    of each subject type (several people, several companies); a second live
    one of the same subject type and the same name is a 409, and so is a
    second live one of the same subject type when the form holds no name.
    A 409 comes before your files are checked and before anything is filed.

    A number verification is filed once your credit covers the offer's setup
    and first month (`setup_cents` + `monthly_cents` of the quote), less what
    your plan pays toward one included number. With less credit, your papers
    are checked and saved on hold. The carrier may check the address and
    stores nothing; nothing else goes to it yet. The
    answer is 201 with `state: draft`, `waiting_for_credit: true` and the
    missing amount in `credit_needed_cents`. Get a plan or add credit and it
    is sent by itself, with no second call
    (`POST /v1/verifications/{id}/submit` starts it at once). Saved
    registrations start oldest first. A new filing for the same person or
    company replaces one that is still on hold. The amount is set aside from
    your balance when it is filed, while the carrier checks your papers. It
    pays toward the number you buy with this verification, and comes back if
    the verification is rejected or cancelled, or if no number is bought with
    it within 30 days of approval. The purchase charges what is due then, so
    a number your plan does not include needs credit for its first month.
    A by-request offer sets nothing aside and is filed at once.

    When it is filed, the carrier checks the details right away. Problems come
    back as 422 with the field named, and nothing is kept. When it passes, the
    verification is submitted to the carrier for its review; read it back to
    follow the state.

    An address the carrier does not know, with no closest one to name, is no
    422: the papers are saved (`state: draft`, `address_check: true`), Hail
    settles the address with the carrier and files them. Nothing more to do.

    For a number registration Hail keeps your answers (fields, address,
    document options) and an encrypted copy of each file for 30 days after
    submit, so a rejected filing can be fixed and sent again
    (`POST /v1/verifications/{id}/resubmit`). One saved and not sent yet is
    kept for 30 days, then cancelled; the 30 days start again when the carrier
    refuses its address and Hail settles it. One refused before submit is kept
    for 30 days after the refusal. They are deleted sooner when the
    registration is approved or cancelled, or the account closes.
    A `provider` part is deprecated and ignored: Hail picks the carrier.
    """
    prepared = await _prepare_submission(
        request, principal, db, registry, s3, lock=True
    )
    return await _file_or_park(prepared, principal, db, registry, s3)


def _form_problems(
    provider: VerificationProvider,
    requirements: Requirements,
    fields: dict[str, str],
    address: Address | None,
    documents: dict[str, DocumentInput],
) -> list[Problem]:
    """Every problem Hail can find in a filled form with no carrier call:
    the shared rules, then the carrier plug-in's own. Run before papers are
    saved, so nobody pays first for a form the plug-in would refuse."""
    return validate_input(
        requirements, fields, address, documents
    ) or provider.own_problems(requirements, address, documents)


async def _address_problems(
    provider: VerificationProvider,
    requirements: Requirements,
    address: Address | None,
) -> list[Problem]:
    """What the carrier refuses in the address, before the papers are saved
    or paid for. No answer in time, or one that cannot be read, is no
    problem: the filing asks again. Call it with no open transaction."""
    try:
        async with asyncio.timeout(_ADDRESS_CHECK_SECONDS):
            return await provider.address_problems(requirements, address)
    except Exception as exc:
        logger.warning(
            "address check skipped: carrier %s (%s)",
            provider.name,
            type(exc).__name__,
        )
        return []


def _staff_settle_address(
    prepared: _Prepared, problems: list[Problem], s3: S3MailClient | None
) -> bool:
    """Whether to save the papers and let staff settle the address, in place
    of a 422: the address is all that is wrong, and the customer has no
    closest one to take, or says theirs is right (``keep_address``). Not
    where papers cannot be saved."""
    return (
        prepared.sub.purpose == "number"
        and prepared.hold_cents is not None
        and s3 is not None
        and all(p.field == "address" for p in problems)
        and (
            prepared.sub.keep_address
            # Staff cannot know a house number the customer left out.
            or (
                not any(p.suggested_address for p in problems)
                and prepared.sub.address is not None
                and bool(number_words(prepared.sub.address.street))
            )
        )
    )


async def _file_or_park(
    prepared: _Prepared,
    principal: Principal,
    db: AsyncSession,
    registry: Registry,
    s3: S3MailClient | None,
    *,
    source_id: UUID | None = None,
) -> VerificationResponse:
    """File a checked submission, or save it until its credit is there."""
    step = _park if prepared.short_cents else _file
    return await step(prepared, principal, db, registry, s3, source_id=source_id)


async def _check_draft_room(
    db: AsyncSession, organization_id: UUID, replaces: list[UUID]
) -> None:
    """409 when the organization already keeps ``MAX_SAVED_DRAFTS`` drafts,
    without the ones this filing replaces."""
    saved = await db.scalar(
        select(func.count())
        .select_from(CarrierVerification)
        .where(
            CarrierVerification.organization_id == organization_id,
            _unpaid_draft_sql(),
            CarrierVerification.id.notin_(replaces),
        )
    )
    if saved >= MAX_SAVED_DRAFTS:
        raise HTTPException(
            status_code=http_status.HTTP_409_CONFLICT,
            detail=(
                f"{MAX_SAVED_DRAFTS} saved registrations already wait to be "
                "sent. Pay for one or cancel one, then send this one again."
            ),
        )


async def _park(
    prepared: _Prepared,
    principal: Principal,
    db: AsyncSession,
    registry: Registry,
    s3: S3MailClient | None,
    *,
    source_id: UUID | None = None,
    address_check: bool = False,
) -> VerificationResponse:
    """Save a number registration the credit does not cover yet, as a
    'draft': the sealed answers and an encrypted copy of each file, stored
    as for a resubmit. No carrier write and no credit set aside; every check
    that needs no carrier runs first (422), then the carrier's address
    check, which stores nothing. ``_file_draft`` files it once it is paid:
    the background pass, or ``submit_verification``.

    The kept files are the only copy, so they are stored first. One
    transaction then saves the draft with them, cancels the draft it
    replaces and takes a resubmit's source. When storage fails (503) or the
    draft is not saved (409), both stay as they were.

    One whose address staff must settle (``_staff_settle_address``) is saved
    the same way, paid or not; ``address_check``: the carrier refused the
    address already."""
    problems = _form_problems(
        prepared.provider,
        prepared.requirements,
        prepared.sub.fields,
        prepared.sub.address,
        prepared.documents,
    )
    if problems:
        raise HTTPException(status_code=422, detail=_problem_details(problems))
    record = _number_application_record(
        prepared.sub, prepared.requirements, prepared.sub.quote_id
    )
    file_slots = [slot for slot, doc in prepared.documents.items() if doc.file]
    if record is None or (file_slots and s3 is None):
        raise _hold_402(prepared.hold_cents)  # nowhere to keep the papers
    org = principal.organization_id
    # Again: a filing whose credit was spent meanwhile (_file) gets here with
    # no check yet.
    await _check_draft_room(db, org, prepared.replaces)
    await db.commit()  # no transaction is held through the calls below
    if not address_check:
        problems = await _address_problems(
            prepared.provider, prepared.requirements, prepared.sub.address
        )
        address_check = bool(problems) and _staff_settle_address(prepared, problems, s3)
        if problems and not address_check:
            raise _problems_422(problems, org, prepared.provider.name)
    stored: list[FileUpload] = []
    if s3 is not None:
        try:
            stored = await store_verification_files(
                s3, org, _files_to_keep(prepared, set(prepared.reused))
            )
        except Exception as exc:
            logger.warning(
                "could not store the files of a new registration (%s)",
                type(exc).__name__,
            )
            raise _storage_unavailable() from exc
    try:
        await org_lock(db, org)
        # Under the lock: requests sent together are counted one by one.
        await _check_draft_room(db, org, prepared.replaces)
        await _cancel_drafts(db, prepared.replaces)
        row = _new_row(
            prepared,
            org,
            "draft",
            {
                "application": record,
                DRAFT_REF: {
                    "setup_cents": int(prepared.offer["setup_cents"]),
                    "monthly_cents": int(prepared.offer["monthly_cents"]),
                    "file_slots": file_slots,
                    **({ADDRESS_CHECK: True} if address_check else {}),
                },
            },
        )
        db.add(row)
        await db.flush()
        for file in stored:
            file.verification_id = row.id
        db.add_all(stored)
        moved_files = await _take_source(db, row, source_id, prepared)
        if len(moved_files) != len(prepared.reused):
            raise _storage_unavailable()  # a kept file went meanwhile
        await db.commit()
    except (IntegrityError, HTTPException) as exc:
        # Certainly not saved. After any other error it may be (a commit cut
        # off), so the files stay: the bucket's expiry rule removes them.
        await db.rollback()
        if s3 is not None:
            await discard_stored_files(s3, stored)
        if isinstance(exc, HTTPException):
            raise
        raise HTTPException(
            status_code=http_status.HTTP_409_CONFLICT,
            detail=_duplicate_detail(prepared.sub.subject_type, prepared.subject_name),
        ) from exc
    await db.refresh(row)
    out = await _out_checked(db, row, registry)
    await db.commit()
    await _delete_used_uploads(db, s3, prepared.uploads)
    if prepared.replaces:
        await _forget_kept_files(db, prepared.replaces, s3)
    if source_id is not None:
        await _touch_kept(s3, moved_files)
        await _dismiss_resubmitted(db, source_id, registry, s3)
    return out


def _storage_unavailable() -> HTTPException:
    return HTTPException(
        status_code=http_status.HTTP_503_SERVICE_UNAVAILABLE,
        detail="storage unavailable; try again",
    )


def _new_row(
    prepared: _Prepared, organization_id: UUID, state: str, refs: dict
) -> CarrierVerification:
    sub = prepared.sub
    return CarrierVerification(
        organization_id=organization_id,
        provider=prepared.provider_name,
        purpose=sub.purpose,
        country_code=sub.country_code,
        number_type=sub.number_type,
        number_id=(
            sub.number_id
            if sub.number_type == "toll_free" and sub.purpose == "sms"
            else None
        ),
        subject_type=sub.subject_type,
        subject_name=prepared.subject_name,
        # The number it was filed for, kept after the approval deletes the
        # answers: a purchase that waits for it buys with this one.
        filed_quote_id=(
            prepared.purchase or sub.quote_id if sub.purpose == "number" else None
        ),
        filed_e164=prepared.offer.get("e164") if sub.purpose == "number" else None,
        state=state,
        provider_refs=refs,
        requirements_version=prepared.requirements.version,
    )


async def _cancel_drafts(db: AsyncSession, verification_ids: list[UUID]) -> None:
    """Cancel the unpaid drafts a new filing replaces, in its transaction
    and before its row is added (one live row per name). The caller holds
    the organization's lock. One that was filed meanwhile stays: the unique
    index then refuses the new row (409). One being filed right now is
    cancelled too: its filing sees that and removes the carrier's copy."""
    for verification_id in verification_ids:
        row = await _lock_draft(db, verification_id)
        if row is not None:
            await cancel_locked(db, row, None)
    await db.flush()


async def _take_source(
    db: AsyncSession,
    row: CarrierVerification,
    source_id: UUID | None,
    prepared: _Prepared,
) -> list:
    """In a resubmit's transaction: take the kept answers from the
    registration it files again, and move the files sent again to the new
    row, so no storage error can lose them. Returns the moved files
    (slot, key, type)."""
    if source_id is None:
        return []
    await _take_kept_answers(db, source_id)
    if not prepared.reused:
        return []
    await db.flush()
    moved = await db.execute(
        update(FileUpload)
        .where(
            FileUpload.id.in_(list(prepared.reused.values())),
            FileUpload.verification_id == source_id,
        )
        .values(verification_id=row.id)
        .returning(FileUpload.slot, FileUpload.s3_key, FileUpload.content_type)
        .execution_options(synchronize_session=False)
    )
    return list(moved.all())


async def _file(
    prepared: _Prepared,
    principal: Principal,
    db: AsyncSession,
    registry: Registry,
    s3: S3MailClient | None,
    *,
    source_id: UUID | None = None,
) -> VerificationResponse:
    """File a checked submission: the carrier draft, the row, the hold, the
    submit, the kept files. ``source_id`` is the rejected registration a
    resubmit files again: its kept answers are taken in the same commit as
    the new row (only once: a second resubmit at the same time is a 409),
    and once the new row is filed it is dismissed."""
    try:
        draft = await prepared.provider.create_draft(
            organization_id=str(principal.organization_id),
            contact_email=settings.hail_support_email,
            requirements=prepared.requirements,
            fields=prepared.sub.fields,
            address=prepared.sub.address,
            documents=prepared.documents,
            **prepared.draft_kwargs,
        )
    except VerificationProviderError as exc:
        raise HTTPException(
            status_code=http_status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="carrier unavailable; try again later",
        ) from exc
    except Exception as exc:
        logger.exception("verification draft failed")
        raise HTTPException(
            status_code=http_status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="carrier unavailable; try again later",
        ) from exc
    if draft.needs_new_brand_credit:
        raise HTTPException(
            status_code=http_status.HTTP_402_PAYMENT_REQUIRED,
            detail=(
                "The details changed or cannot be reused, so a submission fee "
                f"applies. Add credit at {BILLING_URL} and file again."
            ),
        )
    if prepared.sub.purpose == "sms":
        # Stored privately for rejected-application repair; no files, provider
        # feedback, or arbitrary extra multipart fields belong in this record.
        draft.refs["application"] = _application_record(
            prepared.sub.subject_type,
            prepared.requirements,
            prepared.sub.fields,
            prepared.sub.address,
        )
    else:
        # Kept privately for a resubmit (30 days, see _number_answers_kept).
        record = _number_application_record(
            prepared.sub, prepared.requirements, prepared.sub.quote_id
        )
        if record is not None:
            draft.refs["application"] = record

    # The rater's markers (a refused brand is billed too).
    draft.refs.update(prepared.sms_refs)
    if draft.billed_refs:
        draft.billed_refs.update(prepared.sms_refs)
    _stamp_campaign_filed(prepared.provider, draft.refs)
    if draft.billed_refs:
        if prepared.sub.purpose == "sms":
            draft.billed_refs["application"] = copy.deepcopy(draft.refs["application"])
        _stamp_campaign_filed(prepared.provider, draft.billed_refs)
    if draft.problems:
        if draft.billed_refs:
            await _record_billed_refusal(
                db,
                principal,
                prepared.provider_name,
                prepared.sub,
                prepared.subject_name,
                draft.billed_refs,
                # The messages alone (each a full sentence, so a space between
                # them): the form shows each field's problem.
                " ".join(p.message for p in draft.problems),
                prepared.requirements.version,
            )
        elif "application" in draft.refs and _staff_settle_address(
            prepared, draft.problems, s3
        ):
            return await _park(
                prepared,
                principal,
                db,
                registry,
                s3,
                source_id=source_id,
                address_check=True,
            )
        raise _problems_422(
            draft.problems, principal.organization_id, prepared.provider_name
        )

    row = _new_row(prepared, principal.organization_id, "awaiting_review", draft.refs)
    if prepared.hold_cents is not None or prepared.replaces:
        # Not held across the carrier calls above: a top-up must not wait.
        await org_lock(db, principal.organization_id)
        await _cancel_drafts(db, prepared.replaces)
    if prepared.hold_cents is not None:
        # Again under the lock: the plan may have changed.
        plan_cap = await _plan_cap_cents(db, principal.organization_id)
        prepared = prepared._replace(hold_cents=_hold_cents(prepared.offer, plan_cap))
    if (
        prepared.hold_cents
        and await get_balance_cents(db, principal.organization_id) < prepared.hold_cents
    ):
        await db.rollback()
        # The credit was spent meanwhile. Nothing of the customer's is
        # left at the carrier; the papers wait for payment in Hail.
        try:
            await prepared.provider.discard(draft.refs)
        except Exception:
            logger.exception("verification draft discard failed")
        return await _park(prepared, principal, db, registry, s3, source_id=source_id)
    db.add(row)
    try:
        if prepared.hold_cents:
            await db.flush()
            await verification_hold.place_hold(
                db,
                principal.organization_id,
                row.id,
                prepared.hold_cents,
                channel="voice" if "voice" in prepared.offer["capabilities"] else "sms",
            )
        moved_files = await _take_source(db, row, source_id, prepared)
        await db.commit()
    except Exception as exc:
        # The carrier record exists but the row does not: remove it, or it
        # would be left behind with the customer's details.
        await db.rollback()
        # Not a reused brand: this request did not make it, and a filing that
        # won the race may be using it.
        if not draft.refs.get("brand_reused"):
            await prepared.provider.discard_draft(draft.refs)
        if isinstance(exc, IntegrityError):
            raise HTTPException(
                status_code=http_status.HTTP_409_CONFLICT,
                detail=(
                    _duplicate_detail(prepared.sub.subject_type, prepared.subject_name)
                    if prepared.sub.purpose == "number"
                    else "a verification already exists for this number type"
                ),
            ) from exc
        raise
    await db.refresh(row)
    # No human gate: the draft goes to the carrier now. If the carrier is
    # down, the row stays 'awaiting_review' and the sweeper retries it.
    # A new row: _submit_row pings the fee rater whatever the outcome.
    await _submit_row(
        db,
        row,
        prepared.provider,
        before=None,
        actor=actor_of(principal),
        action="verification.submit" if source_id is None else "verification.resubmit",
        extra=None if source_id is None else {"resubmitted_from": str(source_id)},
    )
    # After the carrier's answer: a refused filing has its hold back already,
    # so the website's auto top-up reads the real balance.
    if prepared.hold_cents:
        notify_balance_debited(str(principal.organization_id))
    # The filing is with the carrier: the response is built now, from the
    # row as it stands, so no best-effort cleanup below (each may roll back,
    # which expires the ORM objects) can turn it into an error.
    out = _out(row, registry)
    keeps = _keeps_files(row)
    row_id, purpose = row.id, row.purpose
    # Whatever the submit did: a filing the carrier refused is the one to fix.
    # A slot whose kept file did not move (it was deleted meanwhile) keeps
    # the bytes just sent.
    if keeps:
        await _keep_files(
            db, s3, row, prepared, moved={slot for slot, _, _ in moved_files}
        )
    await _delete_used_uploads(db, s3, prepared.uploads)
    if prepared.replaces:
        await _forget_kept_files(db, prepared.replaces, s3)
    if purpose == "number" and not keeps:
        await _forget_kept_files(db, [row_id], s3)
    if source_id is not None:
        if keeps:  # else the moved files were just deleted
            await _touch_kept(s3, moved_files)
        await _dismiss_resubmitted(db, source_id, registry, s3)
    return out


def _keeps_files(row: CarrierVerification) -> bool:
    """The one rule for what a filing keeps for a resubmit: a number
    registration, not approved (nothing to resubmit), with its answers
    stored (no answers, no files)."""
    return (
        row.purpose == "number"
        and row.state != "approved"
        and "application" in (row.provider_refs or {})
    )


async def _touch_kept(s3: S3MailClient | None, files: list) -> None:
    """Restart the bucket's expiry clock of kept files a resubmit moved: the
    new filing keeps them 30 days from now, past the lifecycle rule counted
    from the first upload. Best effort: on a failure the rule may delete one
    early, and a resubmit then asks for that file again."""
    if s3 is None or not files:
        return
    results = await asyncio.gather(
        *(s3.touch(key, content_type, encrypt=True) for _, key, content_type in files),
        return_exceptions=True,
    )
    for result in results:
        if isinstance(result, BaseException):
            logger.warning("could not renew a kept file (%s)", type(result).__name__)


async def _touch_restarted(
    db: AsyncSession, row: CarrierVerification, s3: S3MailClient | None = None
) -> None:
    """After a refusal that restarted the 30 days (``KEPT_FROM``): restart
    the bucket's expiry clock of its files too. Best effort."""
    if KEPT_FROM in (row.provider_refs or {}):
        await _touch_row_files(db, row, s3)


async def _touch_row_files(
    db: AsyncSession, row: CarrierVerification, s3: S3MailClient | None = None
) -> None:
    """Restart the bucket's expiry clock of every kept file of ``row``. Best
    effort. Commits."""
    files = [(f.slot, f.s3_key, f.content_type) for f in await _kept_rows(db, row)]
    await db.commit()
    await _touch_kept(s3 or get_s3_mail_optional(), files)


async def _take_kept_answers(db: AsyncSession, source_id: UUID) -> None:
    """In the new filing's transaction: remove the kept answers from the
    registration a resubmit files again. 409 when another resubmit took
    them first, or it is no longer rejected."""
    v = CarrierVerification
    taken = await db.execute(
        update(v)
        .where(
            v.id == source_id,
            v.state == "rejected",
            v.provider_refs.has_key("application"),
            # Not past the keep window: the worker may be deleting them.
            _kept_from() > func.now() - REGISTRATION_KEPT_FOR,
        )
        .values(
            provider_refs=v.provider_refs.op("-")("application"),
            updated_at=func.now(),
        )
        .execution_options(synchronize_session=False)
    )
    if taken.rowcount != 1:
        raise HTTPException(
            status_code=http_status.HTTP_409_CONFLICT,
            detail=(
                "This registration was already sent again or changed. Refresh "
                "the list of verifications."
            ),
        )


async def _dismiss_resubmitted(
    db: AsyncSession,
    source_id: UUID,
    registry: Registry,
    s3: S3MailClient | None,
) -> None:
    """After a resubmit is filed: delete the old registration's kept files
    and dismiss it (as ``DELETE /verifications/{id}``: the carrier's copy
    of the rejected filing is discarded). Best effort: the new filing
    stands, so a failure only logs. An outage leaves the old row rejected,
    with nothing kept; the customer can dismiss it later."""
    try:
        await _forget_kept_files(db, [source_id], s3)
        source = await db.get(CarrierVerification, source_id)
        if source is None:
            return
        await org_lock(db, source.organization_id)
        await db.refresh(source, with_for_update=True)
        if source.state != "rejected":
            await db.commit()
            return
        await cancel_locked(
            db, source, registry(source.provider, source.purpose), mark_refused=True
        )
        await db.commit()
        _notify_billing([source])
    except Exception as exc:
        await db.rollback()
        logger.warning(
            "could not dismiss resubmitted verification %s (%s)",
            source_id,
            type(exc).__name__,
        )


async def _keep_files(
    db: AsyncSession,
    s3: S3MailClient | None,
    row: CarrierVerification,
    prepared: _Prepared,
    *,
    moved: set[str] = frozenset(),
) -> None:
    """Keep encrypted copies of a number registration's files for a
    resubmit. Best effort: the filing is already with the carrier, so a
    storage error only logs (ids and the error type, never a name) and the
    customer adds the files again on a resubmit. No bucket: nothing kept."""
    if not _keeps_files(row) or s3 is None:
        return
    # A kept file sent again already belongs to this filing (_file).
    files = _files_to_keep(prepared, moved)
    if not files:
        return
    verification_id = row.id
    try:
        await keep_verification_files(
            db, s3, row.organization_id, verification_id, files
        )
    except Exception as exc:
        # The caller built its response before this: the rollback expires
        # its rows.
        await db.rollback()
        logger.warning(
            "could not keep the files of verification %s (%s)",
            verification_id,
            type(exc).__name__,
        )


def _files_to_keep(prepared: _Prepared, moved: set[str]) -> list[KeptFile]:
    """The files of a submission to store, without the slots in ``moved``."""
    return [
        KeptFile(
            slot=slot,
            filename=prepared.names.get(slot, ""),
            content_type=doc.file.content_type,
            data=doc.file.data,
        )
        for slot, doc in prepared.documents.items()
        if doc.file is not None and slot not in moved
    ]


async def _delete_used_uploads(
    db: AsyncSession,
    s3: S3MailClient | None,
    targets: list[tuple[UUID, str]],
) -> None:
    """Delete the uploads a saved verification used, given as plain
    ``(id, s3_key)`` values (a rollback expires ORM objects). Best effort:
    the GC removes any left after ``VERIFICATION_UPLOAD_TTL``."""
    if not targets or s3 is None:
        return
    results = await asyncio.gather(
        *(delete_upload_objects(s3, s3_key) for _, s3_key in targets),
        return_exceptions=True,
    )
    deleted = []
    for (upload_id, _), result in zip(targets, results):
        if isinstance(result, BaseException):
            # The row stays, so the GC tries the object again.
            logger.warning(
                "could not delete used verification upload %s (%s); the GC "
                "removes it later",
                upload_id,
                type(result).__name__,
            )
        else:
            deleted.append(upload_id)
    if not deleted:
        return
    try:
        await db.execute(delete(FileUpload).where(FileUpload.id.in_(deleted)))
        await db.commit()
    except Exception as exc:
        await db.rollback()
        logger.warning(
            "could not delete %d used verification upload row(s) (%s); the GC "
            "removes them later",
            len(deleted),
            type(exc).__name__,
        )


@router.post(
    "/check",
    response_model=VerificationCheckResponse,
    operation_id="check_verification",
    responses={
        402: {
            "description": (
                "`purpose=sms`: not enough credit to submit this form. Same "
                "rule as `POST /verifications`."
            ),
        },
        409: {"description": "Submit would be a duplicate. Same rule as submit."},
    },
)
async def check_verification(
    request: Request,
    principal: Annotated[Principal, Depends(get_current_principal)],
    db: Annotated[AsyncSession, Depends(get_session)],
    registry: Annotated[Registry, Depends(get_verification_registry)],
    s3: Annotated[S3MailClient | None, Depends(get_s3_mail_optional)],
) -> VerificationCheckResponse:
    """Check a verification form without filing anything (multipart/form-data).

    Takes the same parts as `POST /verifications` and runs every check Hail
    can run before filing: the purpose rules, the credit check, the
    carrier's form (a read), the duplicate check (409), field lengths, the
    files (`file.<slot>` and `upload.<slot>`: type, size, owner, age), and
    the form's own rules (required fields, documents, address; for `sms`
    the US texting application). The address of a number registration is
    checked with the carrier when it can be: an error on `address` may carry
    the closest address found in `ctx.suggested_address`. Errors are the
    same codes and shapes submit gives. A number verification your credit does not cover yet passes:
    `credit_needed_cents` is what it still needs before it is filed.

    Nothing is filed at the carrier, saved, held or charged, and uploads
    are not used up. The carrier runs its own checks when you submit.
    """
    prepared = await _prepare_submission(
        request, principal, db, registry, s3, lock=False
    )
    sub, provider = prepared.sub, prepared.provider
    if sub.purpose == "sms" and isinstance(provider, SmsRegistrationProvider):
        problems = provider.validate_application(
            sub.fields, sub.address, sub.subject_type
        )
    else:
        problems = _form_problems(
            provider,
            prepared.requirements,
            sub.fields,
            sub.address,
            prepared.documents,
        )
    # Nothing was written; end the read transaction.
    await db.rollback()
    # Past the minute's checks the address is not asked about: submit does.
    if (
        sub.purpose == "number"
        and not problems
        and _may_look_up_address(request, principal)
    ):
        problems = await _address_problems(provider, prepared.requirements, sub.address)
        if problems and _staff_settle_address(prepared, problems, s3):
            problems = []  # saved, and settled by staff: nothing to fix
    if problems:
        raise HTTPException(status_code=422, detail=_problem_details(problems))
    return VerificationCheckResponse(
        ok=True,
        files=prepared.files,
        note="The carrier runs its own checks when you submit.",
        credit_needed_cents=prepared.short_cents or None,
    )


class _DocumentCheckPart(_DocumentPart):
    # Other slots this slot's file also stands for (one passport for several
    # proofs): the file is sent once, here, and read once for all of them.
    covers: list[str] = Field(default_factory=list)


class _DocumentCheckForm(BaseModel):
    quote_id: UUID | None = None
    country_code: str = Field(min_length=2, max_length=2)
    number_type: str
    subject_type: str
    fields: dict[str, str] = Field(default_factory=dict)
    address: dict[str, str] = Field(default_factory=dict)
    documents: dict[str, _DocumentCheckPart] = Field(default_factory=dict)


@router.post(
    "/document-check",
    response_model=VerificationDocumentCheckResponse,
    operation_id="check_verification_documents",
)
async def check_verification_documents(
    request: Request,
    principal: Annotated[Principal, Depends(get_current_principal)],
    db: Annotated[AsyncSession, Depends(get_session)],
    registry: Annotated[Registry, Depends(get_verification_registry)],
    s3: Annotated[S3MailClient | None, Depends(get_s3_mail_optional)],
) -> VerificationDocumentCheckResponse:
    """Read the documents of a number verification form before you submit it
    (multipart/form-data).

    Send the documents first: the same parts as `POST /verifications`, with
    a file per slot to read (`file.<slot>`, or `upload.<slot>` with the id
    of a `verification_document` upload). Only the slots with a file in
    this request are read. A file that stands for other slots too (one
    passport for several proofs) is sent once, for its slot, with
    `documents.<slot>.covers` listing the other slots: it is read once and
    fills all of them. One file given for several slots uses one read. A
    `file.<slot>` part for a slot not in `documents` is not read and comes
    back `read` false. `quote_id`, `country_code`, `number_type` and
    `subject_type` are required. `documents` may leave out `option` while
    the type is not chosen; `fields` and `address` may be empty or partial.

    Returns the values the files show, by the carrier's field names, to
    fill the form (`fields`, `address`, `documents.<slot>.fields`, and the
    document type each file looks like in `documents.<slot>.option`). Also
    returns `warnings`: an unreadable, upside-down or expired document, a
    file that does not match the chosen document type, or a typed name that
    differs from the printed one. Show each warning with its fix. You can
    still submit.

    A file nothing was read from has `read` false: with an `unreadable`
    warning when the file is not clear, else with no warning (the read
    failed or took too long, the file is over the size or page limits, or
    the workspace used its 30 reads for today). Nothing is filed, saved,
    held or charged, and uploads are not used up. The files are read by an
    Anthropic AI model, on AWS (Amazon Bedrock) or Anthropic's API, for this
    check only.
    """
    form = await _parse_form(request)
    values = _form_values(form)
    try:
        sub = _DocumentCheckForm(
            quote_id=values["quote_id"],
            country_code=values["country_code"],
            number_type=values["number_type"],
            subject_type=values["subject_type"],
            # May be partial or empty: the files fill them. Only JSON null
            # becomes empty; another wrong type is a 422, as for submit.
            fields={} if values["fields"] is None else values["fields"],
            address={} if values["address"] is None else values["address"],
            documents={} if values["documents"] is None else values["documents"],
        )
    except ValidationError as exc:
        raise _form_422(exc) from exc
    if sub.subject_type not in ("person", "business"):
        raise unprocessable(
            "subject_type is required: 'person' (you) or 'business' (your company)",
            loc=["body", "subject_type"],
        )
    if sub.quote_id is None:
        raise _quote_required("body")
    offer = await _quote_offer(
        db,
        principal.organization_id,
        sub.quote_id,
        sub.country_code,
        sub.number_type,
        "body",
    )
    provider = _provider_or_404(registry, offer["provider"], "number")
    # Nothing is written. End the read transaction before the carrier call.
    await db.rollback()
    requirements = await _requirements(
        provider,
        sub.country_code,
        sub.number_type,
        sub.subject_type,  # type: ignore[arg-type]
        where="body",
    )
    # Every slot must be in the form before any part is read or any upload
    # row is looked up.
    slots = [s.name for s in requirements.documents]
    for slot in sub.documents:
        if slot not in slots:
            raise unprocessable(
                "this slot is not in the form", loc=["body", "documents", slot]
            )
    covered_by: dict[str, str] = {}
    for slot, part in sub.documents.items():
        for other in part.covers:
            if other not in slots or other == slot:
                raise unprocessable(
                    "covers names a slot that is not in the form",
                    loc=["body", "documents", slot, "covers"],
                )
            covered_by.setdefault(other, slot)
    # A file.<slot> part for a slot not in documents is not read, as submit
    # does; it comes back read: false so the caller can see that.
    stray = [
        key.partition(".")[2]
        for key in form
        if key.startswith("file.")
        and key.partition(".")[2] in slots
        and key.partition(".")[2] not in sub.documents
    ]
    collected = await collect_files(
        form, sub.documents, db, principal.organization_id, s3, require_s3=False
    )
    # The upload rows are detached, then the transaction ends before the
    # slow calls (the bucket, the model): a rollback expires loaded rows, and
    # reading an expired row would need the database again.
    for row in collected.rows.values():
        if row in db:
            db.expunge(row)
    await db.rollback()

    # One read per distinct file: an upload, or the same file part, given
    # for several slots, and the slots a file covers, are read once for all
    # of them. Each group is named by its first slot (the lead); the same
    # groups go to check_documents, so the reads reserved, sent and given
    # back are named the same way. Each part is hashed once, here.
    own_file = [s for s in slots if s in collected.rows or s in collected.parts]
    groups: dict[str, list[str]] = {}
    for slot in own_file:
        row = collected.rows.get(slot)
        key = (
            f"upload:{row.id}"
            if row is not None
            else f"part:{hashlib.sha256(collected.parts[slot].data).hexdigest()}"
        )
        groups.setdefault(key, []).append(slot)
    # Until nothing changes: a slot covered by a covered slot (A covers B,
    # B covers C) joins its file's group whatever the order they came in.
    changed = True
    while changed:
        changed = False
        for other, holder in covered_by.items():
            if other in own_file:
                continue  # its own file wins
            for group in groups.values():
                if holder in group and other not in group:
                    group.append(other)
                    changed = True
    with_file = [slot for group in groups.values() for slot in group]
    # A covered slot whose holder sent no file: read false, as it is not read.
    orphans = [slot for slot in covered_by if slot not in with_file]
    # An upload cannot be read without the bucket: read false, no read used.
    if s3 is None:
        groups = {
            k: g for k, g in groups.items() if not any(s in collected.rows for s in g)
        }
    leads = [group[0] for group in groups.values()]

    # The daily cap, before any file is fetched or decoded: the reads of
    # this request are reserved in one short transaction of their own. A
    # slot over the cap is not read. A read is used right before its file
    # is sent to the model, whatever happens to the call after. A reserved
    # read whose file was never sent is given back below. A failure here
    # (the database, the lock) reserves nothing: every slot is read false.
    reserved: dict[str, UUID] = {}
    over_limit: list[str] = []
    if document_reader_configured() and leads:
        try:
            async with independent_session_scope() as counter:
                reserved = await reserve_document_reads(
                    counter, principal.organization_id, leads
                )
            # The cap refused the rest: their slots say so.
            over_limit = [
                slot for g in groups.values() if g[0] not in reserved for slot in g
            ]
        except Exception as exc:
            logger.warning("document check: no reads reserved (%s)", type(exc).__name__)
            reserved = {}
    to_read = [g for g in groups.values() if g[0] in reserved]
    sent: set[str] = set()
    try:
        # Each file once, a few at a time. A failed fetch makes only its
        # slots read false (and its read is given back); the other files are
        # still read. So does a file past the request's total.
        gate = asyncio.Semaphore(MAX_PARALLEL_FETCHES)
        results = await asyncio.gather(
            *(fetch_files(collected, [g[0]], s3, gate=gate) for g in to_read),
            return_exceptions=True,
        )
        files: dict[str, UploadedFile] = {}
        read_groups: list[list[str]] = []
        total = 0
        for group, result in zip(to_read, results):
            if isinstance(result, BaseException):
                logger.warning(
                    "document check: a file was not fetched (%s)",
                    type(result).__name__,
                )
                continue
            total += len(result[group[0]].data)
            if total > MAX_REQUEST_BYTES:
                total -= len(result[group[0]].data)
                logger.warning("document check: a file is past the total size")
                continue
            for slot in group:
                files[slot] = result[group[0]]
            read_groups.append(group)
        documents = {
            slot: DocumentInput(
                option=part.option, fields=part.fields, file=files.get(slot)
            )
            for slot, part in sub.documents.items()
        }
        for slot in with_file:
            if slot not in documents:
                # A covered slot with no entry of its own still gets its read.
                documents[slot] = DocumentInput(option="", file=files.get(slot))
        return await check_documents(
            requirements,
            sub.fields,
            sub.address,
            documents,
            today=datetime.now(timezone.utc).date(),
            on_send=sent.add,
            groups=read_groups,
            # Over the cap, no model, not fetched, or a file part left out:
            # read false, no warning.
            skipped=[s for s in [*with_file, *stray, *orphans] if s not in files],
            over_limit=over_limit,
        )
    finally:
        unsent = [row_id for slot, row_id in reserved.items() if slot not in sent]
        if unsent:
            try:
                async with independent_session_scope() as counter:
                    await release_document_reads(counter, unsent)
            except Exception as exc:
                # Never hide the request's own outcome; the reads stay used.
                logger.warning(
                    "could not give back %d document read(s) (%s)",
                    len(unsent),
                    type(exc).__name__,
                )


def _refusal(exc: HTTPException) -> HTTPException:
    """A fresh copy of a kept refusal, so no request changes the kept one."""
    return HTTPException(
        status_code=exc.status_code,
        detail=copy.deepcopy(exc.detail),
        headers=exc.headers,
    )


async def _caution_form(
    provider_name: str,
    provider: VerificationProvider,
    country_code: str,
    number_type: str,
    subject_type: SubjectType,
    slots: Collection[str] = (),
) -> Requirements:
    """``_requirements``, kept ``_CAUTION_FORM_TTL_S`` in this process. A
    kept form that lacks one of ``slots`` and was checked
    ``_CAUTION_FORM_REFRESH_S`` ago or more is fetched again (the carrier
    may have added the slot). When the carrier is down for that refresh,
    the kept form answers and the next refresh waits as long again. When
    the carrier refuses (a 4xx), the kept form is dropped and the refusal is
    kept instead, as long as a form. An outage is never kept. Requests that
    miss at once share one carrier call; a request that is cancelled does
    not stop it for the others. Each request logs its own outcome."""
    key = (provider_name, country_code.upper(), number_type, subject_type)
    now = time.monotonic()
    refused = _caution_refusals.get(key)
    if refused is not None:
        if now - refused[0] < _CAUTION_FORM_TTL_S:
            raise _refusal(refused[1])
        del _caution_refusals[key]
    kept = _caution_forms.get(key)
    if kept is not None and now - kept[0] >= _CAUTION_FORM_TTL_S:
        kept = None
    if kept is not None:
        _, checked_at, form = kept
        if now - checked_at < _CAUTION_FORM_REFRESH_S:
            return form
        names = {s.name for s in form.documents}
        if all(s in names for s in slots):
            return form
    task = _caution_fetches.get(key)
    if task is None:

        async def fetch() -> Requirements:
            try:
                # Logged by each caller below, by what it answers.
                requirements = await _requirements(
                    provider,
                    country_code,
                    number_type,
                    subject_type,
                    where="body",
                    log=False,
                )
            except HTTPException as exc:
                at = time.monotonic()
                held = _caution_forms.get(key)
                if exc.status_code < 500:
                    _caution_forms.pop(key, None)
                    _caution_refusals[key] = (at, _refusal(exc))
                elif held is not None:
                    _caution_forms[key] = (held[0], at, held[2])
                raise
            finally:
                _caution_fetches.pop(key, None)
            at = time.monotonic()
            for old in [
                k
                for k, (fetched, _, _) in _caution_forms.items()
                if at - fetched >= _CAUTION_FORM_TTL_S
            ]:
                del _caution_forms[old]
            _caution_forms[key] = (at, at, requirements)
            return requirements

        task = _caution_fetches[key] = asyncio.ensure_future(fetch())
        # Read its outcome even when every caller has gone.
        task.add_done_callback(lambda t: t.cancelled() or t.exception())
    try:
        return await asyncio.shield(task)
    except HTTPException as exc:
        if exc.status_code < 500:
            raise
        cause = type(exc.__cause__).__name__
        if kept is not None:
            # The carrier is down: the kept form answers (a missing slot
            # then gets its 422).
            logger.warning(
                "verification requirements refresh failed (%s); kept form used",
                cause,
            )
            return kept[2]
        logger.exception("verification requirements lookup failed")
        raise


@router.post(
    "/document-cautions",
    response_model=VerificationDocumentCautionsResponse,
    operation_id="check_verification_document_cautions",
)
async def check_verification_document_cautions(
    body: VerificationDocumentCautionsRequest,
    principal: Annotated[Principal, Depends(get_current_principal)],
    db: Annotated[AsyncSession, Depends(get_session)],
    registry: Annotated[Registry, Depends(get_verification_registry)],
) -> VerificationDocumentCautionsResponse:
    """Check the typed names and chosen document types again, against the
    reads an earlier `POST /verifications/document-check` returned (JSON).

    Send the form as it is now, with each slot's earlier read in
    `documents.<slot>.read` (the `documents.<slot>` that check returned).
    Only slots with a read are checked. Returns the `name`, `document_type`
    and `expired` warnings that check would give for this form. No file is
    sent, no AI model runs, no daily read is used, and nothing is saved.
    """
    offer = await _quote_offer(
        db,
        principal.organization_id,
        body.quote_id,
        body.country_code,
        body.number_type,
        "body",
    )
    provider = _provider_or_404(registry, offer["provider"], "number")
    # Nothing is written. End the read transaction before any carrier call.
    await db.rollback()
    requirements = await _caution_form(
        offer["provider"],
        provider,
        body.country_code,
        body.number_type,
        body.subject_type,
        slots=body.documents,
    )
    slots = {s.name for s in requirements.documents}
    for slot in body.documents:
        if slot not in slots:
            raise unprocessable(
                "this slot is not in the form", loc=["body", "documents", slot]
            )
    return VerificationDocumentCautionsResponse(
        warnings=document_cautions(
            requirements,
            body.fields,
            body.address,
            {
                slot: DocumentInput(option=doc.option, fields=doc.fields)
                for slot, doc in body.documents.items()
            },
            {
                slot: doc.read
                for slot, doc in body.documents.items()
                if doc.read is not None
            },
            today=datetime.now(timezone.utc).date(),
        )
    )


@router.post(
    "/address-check",
    response_model=VerificationAddressCheckResponse,
    operation_id="check_verification_address",
)
async def check_verification_address(
    request: Request,
    body: VerificationAddressCheckRequest,
    principal: Annotated[Principal, Depends(get_current_principal)],
    db: Annotated[AsyncSession, Depends(get_session)],
    registry: Annotated[Registry, Depends(get_verification_registry)],
) -> VerificationAddressCheckResponse:
    """Check the address of a number registration with the carrier (JSON).

    Use it as soon as the address is known, for example right after
    `POST /verifications/document-check` read it from a file, so the customer
    corrects it before the rest of the form. An address written another way
    ("07" for "7") is no problem. Nothing is filed, saved, held or charged.
    """
    offer = await _quote_offer(
        db,
        principal.organization_id,
        body.quote_id,
        body.country_code,
        body.number_type,
        "body",
    )
    provider = _provider_or_404(registry, offer["provider"], "number")
    # Counted only for checks that run: a refused request costs nothing.
    enforce_route_limit(
        request,
        "verification-address-check",
        _ADDRESS_CHECKS_PER_MINUTE,
        key=f"org:{principal.organization_id}",
    )
    # Nothing is written. End the read transaction before any carrier call.
    await db.rollback()
    try:
        # One limit for the form and the address together.
        async with asyncio.timeout(_ADDRESS_CHECK_SECONDS):
            requirements = await _caution_form(
                offer["provider"],
                provider,
                body.country_code,
                body.number_type,
                body.subject_type,
            )
            problems = provider.place_problems(
                requirements, body.address
            ) or await _address_problems(provider, requirements, body.address)
            if (
                not problems
                and requirements.address_required
                and not provider.checks_address
                and (doubt := await address_doubt(body.address))
            ):
                problems = [doubt]
    except TimeoutError:
        logger.warning("address check skipped: carrier %s (timeout)", provider.name)
        problems = []
    except HTTPException as exc:
        # A carrier that is down is no problem of the address (the form
        # lookup logged it). A refused form is the caller's to fix.
        if exc.status_code < 500:
            raise
        problems = []
    if not problems:
        return VerificationAddressCheckResponse(problem=None)
    return VerificationAddressCheckResponse(problem=_address_problem_out(problems[0]))


async def _submit_row(
    db: AsyncSession,
    row: CarrierVerification,
    provider: VerificationProvider,
    *,
    before: BillingView | None,
    actor: tuple[UUID | None, str],
    action: str,
    extra: dict | None = None,
    raise_refused: bool = False,
) -> bool:
    """Send an 'awaiting_review' draft the carrier has already evaluated
    (create_draft or check). True when it is now 'submitted'; False when the
    carrier was unreachable (the row stays 'awaiting_review' for the next try)
    or refused the draft (the row is 'rejected'; 'awaiting_review' when the
    discard failed; as it is when it changed meanwhile).
    Never raises for carrier trouble: creation must still answer 201 and the
    sweeper must keep going. With ``raise_refused`` a refusal re-raises
    SubmitRefused after the row is rejected (or kept), so a superadmin sees
    why.

    The row is saved as 'submitting' before the carrier call so a crash in
    between cannot submit twice; _refresh settles a stuck 'submitting' row.
    approved_by names the superadmin who approved, or nobody for the
    automatic submits.

    ``before`` is the row's ``_billing_view`` before the caller touched it
    (None for a new row). An exit pings the fee rater only when the row's
    state or refs differ from it: a retry that found the carrier down
    changed nothing and is not told."""
    actor_user_id, actor_kind = actor
    approved_by = actor_user_id if actor_kind == "superadmin" else None
    row.state, row.updated_at = "submitting", datetime.now(timezone.utc)
    row.approved_by = approved_by
    await db.commit()
    try:
        async with _plugin_call(row, provider):
            await provider.submit(row.provider_refs)
    except SubmitRefused as exc:
        # The same draft would be refused on every retry: reject it so the
        # customer sees why and can start again. If the discard fails, wait
        # for the next try, as when the carrier is down.
        outcome = await _refuse_row(  # pings when rejected
            db,
            row,
            provider,
            exc.problems,
            kept_state="awaiting_review",
        )
        if outcome != "rejected":
            _notify_if_changed(row, before)
        # A row moved on is not the admin's refusal to see, unless it is
        # waiting again: then the same draft would be refused again.
        if raise_refused and (outcome != "moved" or row.state == "awaiting_review"):
            raise
        return False
    except Exception:
        logger.exception("verification submit failed for %s", row.id)
        row.state, row.updated_at = "awaiting_review", datetime.now(timezone.utc)
        row.approved_by = None
        await db.commit()
        _notify_if_changed(row, before)
        return False
    now = datetime.now(timezone.utc)
    row.state, row.submitted_at, row.updated_at = "submitted", now, now
    await db.commit()
    _notify_if_changed(row, before)
    await write_audit_log(
        row.organization_id,
        None,
        action,
        "carrier_verification",
        row.id,
        {"approved_by": str(approved_by) if approved_by else None, **(extra or {})},
        actor_user_id=actor_user_id,
        actor_kind=actor_kind,
    )
    return True


# What ``_file_draft`` did: 'filed' (at the carrier, or waiting there for the
# next submit try); 'rejected' (the customer must fix it; credit back);
# 'held' (staff settle the address; its amount stays set aside);
# 'retry' (the carrier or the storage was down: still a draft, its amount
# stays set aside); 'short' (still not enough credit); 'moved' (nothing to
# do: being filed, already filed, cancelled, expired).
DraftOutcome = Literal["filed", "rejected", "held", "retry", "short", "moved"]


async def _lock_draft(
    db: AsyncSession, verification_id: UUID, claim: str | None = None
) -> CarrierVerification | None:
    """The row, locked and read again, if it is still an unpaid draft. With
    ``claim``, only while that filing owns it."""
    row = (
        await db.execute(
            select(CarrierVerification)
            .where(CarrierVerification.id == verification_id, _unpaid_draft_sql())
            .with_for_update()
            .execution_options(populate_existing=True)
        )
    ).scalar_one_or_none()
    if row is None or (
        claim is not None and row.provider_refs[DRAFT_REF].get("filing_at") != claim
    ):
        return None
    return row


async def _reject_draft(
    db: AsyncSession,
    row: CarrierVerification,
    reason: str,
    carrier_reason: str | None = None,
    actor: tuple[UUID | None, str] = (None, "system"),
) -> DraftOutcome:
    """End a locked draft as 'rejected', so the customer sees what to fix:
    the answers and files stay for a resubmit, the credit goes back. No
    carrier call: the carrier kept nothing. Commits."""
    row.provider_refs = _wiped_refs(row, rejected=True)
    row.state, row.rejection_reason = "rejected", reason
    row.updated_at = datetime.now(timezone.utc)
    await _release_number_hold(db, row)
    await db.commit()
    await _touch_restarted(db, row)
    await write_audit_log(
        row.organization_id,
        None,
        "verification.reject",
        "carrier_verification",
        row.id,
        {
            "rejected_by": str(actor[0]) if actor[0] else None,
            "reason": reason,
            "carrier_reason": carrier_reason,
        },
        actor_user_id=actor[0],
        actor_kind=actor[1],
    )
    return "rejected"


_OFFER_GONE = (
    "This number is no longer on offer. Get a new quote and send your papers "
    "again with it."
)


async def _bought_since(
    db: AsyncSession, org: UUID, rows: Sequence[CarrierVerification | Row]
) -> dict[UUID, str]:
    """The registrations of ``rows`` whose number was bought since they were
    saved, each with that number's state ("active" first, or "pending"): the
    number itself, or the one the purchase they were made for got instead
    (``number_setup.made_for``, whatever the subject type)."""
    if not rows:
        return {}
    numbers = (
        await db.execute(
            select(
                PhoneNumber.id,
                PhoneNumber.e164,
                PhoneNumber.created_at,
                PhoneNumber.provisioning_state,
            )
            .where(
                PhoneNumber.organization_id == org,
                PhoneNumber.provisioning_state.in_(("active", "pending")),
                PhoneNumber.provider != PBX,
                PhoneNumber.created_at >= min(r.created_at for r in rows),
            )
            .order_by(PhoneNumber.provisioning_state.desc())
        )
    ).all()
    purchases = await db.scalars(
        select(NumberOffer).where(
            NumberOffer.number_id.in_(n.id for n in numbers),
            NumberOffer.buy_when_approved_at.is_not(None),
        )
    )
    picks = {p.number_id: pick_of(p) for p in purchases}
    return {
        row.id: n.provisioning_state
        for row in rows
        for n in numbers
        if n.created_at >= row.created_at
        and (
            n.e164 == row.filed_e164
            or (
                (pick := picks.get(n.id)) is not None
                and made_for(row, pick._replace(subject_type=row.subject_type))
            )
        )
    }


async def _file_draft(
    db: AsyncSession,
    verification_id: UUID,
    registry: Registry,
    s3: S3MailClient | None,
    *,
    actor: tuple[UUID | None, str],
) -> DraftOutcome:
    """File a registration saved before payment. Safe to call any number of
    times, from the submit route and the background pass at once.

    Under the organization's lock: work out the amount again
    (``_drafts_credit``: the price it was saved with, less what the plan pays
    now), set it aside, and mark the draft as being filed, in one commit. Then,
    with no lock, the carrier steps (``_send_draft``). A carrier outage
    leaves the draft and its set aside amount for the next try, which does
    not set it aside twice. A mark left by a crash runs out after
    ``_DRAFT_FILING_FOR``. A draft whose number was bought meanwhile is
    cancelled (``_bought_since``)."""
    now = datetime.now(timezone.utc)
    org = await db.scalar(
        select(CarrierVerification.organization_id).where(
            CarrierVerification.id == verification_id
        )
    )
    if org is None:
        return "moved"
    await org_lock(db, org)
    row = await _lock_draft(db, verification_id)
    marker = row.provider_refs[DRAFT_REF] if row is not None else {}
    filing_at = marker.get("filing_at")
    if (
        row is None
        or not _number_answers_kept(row, now)
        or (filing_at and datetime.fromisoformat(filing_at) > now - _DRAFT_FILING_FOR)
        or await org_is_closed(db, org, now)
    ):
        await db.rollback()
        return "moved"
    bought = (await _bought_since(db, org, [row])).get(row.id)
    if bought == "pending":
        # The order can fail and the purchase then need these papers.
        await db.rollback()
        return "moved"
    if bought is not None:
        # Another approval bought it: filed now, these papers would set
        # credit aside for a number the workspace has already.
        await cancel_locked(db, row, None, now=now)
        await db.commit()
        logger.info(
            "verification draft %s ended: its number is bought", verification_id
        )
        await _forget_kept_files(db, [verification_id], s3)
        return "moved"
    if ADDRESS_CHECK in marker:
        await db.rollback()
        return "moved"  # staff settle the address first
    quote_id = row.provider_refs["application"].get("quote_id")
    offer = await db.scalar(
        select(NumberOffer.offer).where(
            NumberOffer.id == UUID(quote_id), NumberOffer.organization_id == org
        )
    )
    if offer is None or telephony_catalog.not_sold(
        row.provider, row.country_code, row.number_type
    ):
        return await _reject_draft(db, row, _OFFER_GONE)
    credit = (await _drafts_credit(db, [row]))[verification_id]
    if credit.needed is not None:
        # Also when the balance alone would do: the oldest draft comes first.
        await db.rollback()
        return "short"
    placed = False
    if credit.hold and not await verification_hold.open_hold_cents(
        db, org, verification_id
    ):
        await verification_hold.place_hold(
            db,
            org,
            verification_id,
            credit.hold,
            channel="voice" if "voice" in offer["capabilities"] else "sms",
        )
        placed = True
    claim = now.isoformat()
    row.provider_refs = {
        **row.provider_refs,
        DRAFT_REF: {**marker, "filing_at": claim},
    }
    row.updated_at = now
    await db.commit()
    try:
        return await _send_draft(db, row, claim, registry, s3, actor=actor)
    except Exception:
        await db.rollback()
        logger.exception("could not file verification %s; tried again", verification_id)
        try:
            await db.execute(text(_SHORT_LOCK_WAIT))
            row = await _lock_draft(db, verification_id, claim)
            if row is not None:
                row.provider_refs = {**row.provider_refs, DRAFT_REF: marker}
                row.updated_at = datetime.now(timezone.utc)
            await db.commit()
        except Exception:
            # The claim stays and runs out by itself (_DRAFT_FILING_FOR).
            await db.rollback()
            logger.exception("could not free verification %s", verification_id)
        return "retry"
    finally:
        # After the carrier's answer, as in _file: a refused one has its
        # credit back already.
        if placed:
            notify_balance_debited(str(org))


async def _ids_not_saved(db: AsyncSession, verification_id: UUID, ids: dict) -> bool:
    """After a commit that raised: True when the row does not hold these
    carrier ids. The commit may have worked with its answer lost: the row is
    then 'submitting' and settles from the carrier (``_refresh``), so the
    carrier's copy must stay. Read by id alone, then compared here: the row
    lock waits for a commit still running, and a condition on the ids would
    be tested before it. No answer: False, the copy stays, and its ids are
    logged so staff can remove it."""
    try:
        await db.execute(text(_SHORT_LOCK_WAIT))
        refs = await db.scalar(
            select(CarrierVerification.provider_refs)
            .where(CarrierVerification.id == verification_id)
            .with_for_update()
        )
        await db.rollback()
    except Exception:
        logger.exception(
            "verification %s: could not read if the carrier ids %s were saved",
            verification_id,
            ids,
        )
        return False
    return not ids.items() <= (refs or {}).items()


async def _send_draft(
    db: AsyncSession,
    row: CarrierVerification,
    claim: str,
    registry: Registry,
    s3: S3MailClient | None,
    *,
    actor: tuple[UUID | None, str],
) -> DraftOutcome:
    """The carrier steps of ``_file_draft``, from the saved answers and
    files. Raises when it must be tried again. What the customer must fix
    ends the draft as 'rejected'. The draft may be cancelled or replaced
    while the carrier answers: the carrier's copy is then removed."""
    verification_id = row.id

    async def reject(reason: str, carrier_reason: str | None = None) -> DraftOutcome:
        mine = await _lock_draft(db, verification_id, claim)
        if mine is None:
            await db.rollback()
            return "moved"
        return await _reject_draft(db, mine, reason, carrier_reason)

    provider = _provider_or_404(registry, row.provider)
    file_slots = row.provider_refs[DRAFT_REF]["file_slots"]
    saved = _unseal(row.provider_refs["application"])
    if saved is None:
        return await reject("The saved answers cannot be read. Fill in the form again.")
    kept = {file.slot: file for file in await _kept_rows(db, row)}
    await db.commit()  # no transaction is held through the calls below
    try:
        requirements = await _requirements(
            provider, row.country_code, row.number_type, row.subject_type
        )
    except HTTPException as exc:
        if exc.status_code == 422:
            return await reject(_OFFER_GONE)  # not for this kind of buyer now
        raise
    if not requirements.required:
        return await reject(
            "This number needs no registration any more. Buy it with a new quote."
        )
    labels = {slot.name: slot.label for slot in requirements.documents}
    missing = []
    for slot in file_slots:
        if slot in kept and s3 is None:
            raise RuntimeError("file storage is not configured")
        # Gone from the bucket: only the customer can bring it back.
        if slot not in kept or not await s3.count_prefix(kept[slot].s3_key, up_to=1):
            missing.append(f"Add the file for {labels.get(slot, slot)} again.")
    if missing:
        return await reject(" ".join(missing))
    parts = {
        slot: _DocumentPart(**(value or {}))
        for slot, value in (saved.get("documents") or {}).items()
    }
    files = await fetch_files(
        CollectedFiles(rows={s: kept[s] for s in file_slots}, parts={}), parts, s3
    )
    documents = {
        slot: DocumentInput(option=v.option, fields=v.fields, file=files.get(slot))
        for slot, v in parts.items()
    }
    fields = saved.get("fields") or {}
    address = Address(**saved["address"]) if saved.get("address") else None
    # The carrier's form may have changed since the papers were saved.
    problems = length_problems(requirements, fields, documents) or _form_problems(
        provider, requirements, fields, address, documents
    )
    if problems:
        return await reject(_joined_problems(problems))
    draft = await provider.create_draft(
        organization_id=str(row.organization_id),
        contact_email=settings.hail_support_email,
        requirements=requirements,
        fields=fields,
        address=address,
        documents=documents,
    )
    if draft.problems:
        _log_carrier_refusal(
            draft.problems, row.organization_id, verification_id, row.provider
        )
        if all(p.field == "address" for p in draft.problems):
            # The customer sent it and may have paid: never back to them for
            # an address the carrier does not know.
            mine = await _lock_draft(db, verification_id, claim)
            if mine is None:
                await db.rollback()
                return "moved"
            marker = dict(mine.provider_refs[DRAFT_REF])
            marker.pop("filing_at", None)
            marker.pop(STAFF_TOLD, None)  # of an earlier address
            mine.provider_refs = {
                **mine.provider_refs,
                DRAFT_REF: {**marker, ADDRESS_CHECK: True},
                # The time it waited for payment is not taken from staff.
                KEPT_FROM: datetime.now(timezone.utc).isoformat(),
            }
            mine.updated_at = datetime.now(timezone.utc)
            await db.commit()
            await _touch_kept(
                s3, [(s, f.s3_key, f.content_type) for s, f in kept.items()]
            )
            return "held"
        return await reject(
            _joined_problems(draft.problems),
            "; ".join(p.raw.replace("\n", "; ") for p in draft.problems if p.raw)
            or None,
        )
    saving = False
    try:
        mine = await _lock_draft(db, verification_id, claim)
        if mine is not None:
            # From here on it is an ordinary filing: an outage at submit is
            # the background pass's usual retry. The time it waited for
            # payment does not count against its 30 days.
            mine.provider_refs = {
                **draft.refs,
                KEPT_FROM: datetime.now(timezone.utc).isoformat(),
                "application": mine.provider_refs["application"],
            }
            mine.requirements_version = requirements.version
            # 'submitting' in the same commit, as _submit_row sets it: a cancel
            # that waited for this row lock must not take it before the submit.
            mine.state = "submitting"
            mine.updated_at = datetime.now(timezone.utc)
            saving = True
        await db.commit()
    except Exception:
        await db.rollback()
        if not saving or await _ids_not_saved(db, verification_id, draft.refs):
            await provider.discard_draft(draft.refs)
        raise
    if mine is None:
        await provider.discard_draft(draft.refs)
        return "moved"
    await _submit_row(
        db, mine, provider, before=None, actor=actor, action="verification.submit"
    )
    if mine.state != "rejected" and _keeps_files(mine):  # else _reject_row did it
        await _touch_kept(s3, [(s, f.s3_key, f.content_type) for s, f in kept.items()])
    return "rejected" if mine.state == "rejected" else "filed"


async def _tell_staff(db: AsyncSession) -> None:
    """Email staff about each draft whose address they must settle, once. One
    that does not get through is sent again on the next pass: the customer was
    told there is nothing to do, so nobody else would act on it."""
    v = CarrierVerification
    marker = v.provider_refs[DRAFT_REF]
    ids = (
        await db.execute(
            select(v.id).where(
                _unpaid_draft_sql(),
                marker.has_key(ADDRESS_CHECK),
                ~marker.has_key(STAFF_TOLD),
                ~org_closed(v.organization_id, datetime.now(timezone.utc)),
            )
        )
    ).scalars()
    waiting = ids.all()
    await db.commit()  # no transaction is held through the calls below
    for verification_id in waiting:
        try:
            if not await tell_staff_of_address(str(verification_id)):
                continue
            row = await _lock_draft(db, verification_id)
            if row is not None and _address_with_staff(row):
                told = {**row.provider_refs[DRAFT_REF], STAFF_TOLD: True}
                row.provider_refs = {**row.provider_refs, DRAFT_REF: told}
            await db.commit()
        except Exception:
            await db.rollback()
            logger.exception("could not tell staff of draft %s", verification_id)


async def _sweep_drafts(
    db: AsyncSession, registry: Registry, now: datetime
) -> tuple[int, int]:
    """Cancel the unpaid drafts whose 30 days are over (or whose answers are
    gone). File the others that are paid by now, oldest first: any credit or
    plan starts them, also after a closed tab or a slow bank payment. One
    that fails does not stop the others. Returns (filed, ended)."""
    v = CarrierVerification
    drafts = (
        select(v.id)
        .where(_unpaid_draft_sql(), ~org_closed(v.organization_id, now))
        .order_by(*_DRAFT_ORDER)
    )
    over = or_(
        _kept_from() <= now - REGISTRATION_KEPT_FOR,
        ~v.provider_refs.has_key("application"),
    )
    ended = filed = 0
    expired = (await db.execute(drafts.where(over))).scalars().all()
    await db.commit()
    for verification_id in expired:
        try:
            org = await db.scalar(
                select(v.organization_id).where(v.id == verification_id)
            )
            await org_lock(db, org)
            row = await _lock_draft(db, verification_id)
            # Read again: held for staff meanwhile, its 30 days started again.
            if row is not None and not _number_answers_kept(row, now):
                await cancel_locked(db, row, None, now=now)
                ended += 1
            await db.commit()
        except Exception:
            await db.rollback()
            logger.exception("could not end verification draft %s", verification_id)
    # Not one touched a moment ago: the customer's own submit comes first.
    # One whose address staff settle is not filed, but ends when its number is
    # bought meanwhile (``_file_draft``).
    settled = drafts.where(~over, v.updated_at <= now - _RETRY_SUBMIT_AFTER)
    waiting = (await db.execute(settled)).scalars().all()
    await db.commit()
    for verification_id in waiting:
        try:
            outcome = await _file_draft(
                db,
                verification_id,
                registry,
                get_s3_mail_optional(),
                actor=(None, "system"),
            )
            filed += outcome == "filed"
        except Exception:
            await db.rollback()
            logger.exception("could not file verification draft %s", verification_id)
    return filed, ended


# An 'awaiting_review' row this old was not submitted at creation (the
# carrier was down); the sweeper retries it.
_RETRY_SUBMIT_AFTER = timedelta(minutes=2)
# How long a cancelled or rejected US texting application keeps the saved
# answers (address, tax id, mobile, email) so the customer can file again.
APPLICATION_KEPT_FOR = timedelta(days=30)


def _application_expired(row: CarrierVerification, now: datetime) -> bool:
    """True once a cancelled or rejected application is past
    ``APPLICATION_KEPT_FOR`` (from ``cancelled_at``, else ``updated_at``)."""
    return (
        row.state in ("cancelled", "rejected")
        and (row.cancelled_at or row.updated_at) <= now - APPLICATION_KEPT_FOR
    )


async def _lock_waiting(
    db: AsyncSession, verification_id: UUID
) -> CarrierVerification | None:
    """The row, locked, if it is still 'awaiting_review'. None when an admin
    holds it (admin_approve locks the same way) or it moved on."""
    return (
        await db.execute(
            select(CarrierVerification)
            .where(
                CarrierVerification.id == verification_id,
                CarrierVerification.state == "awaiting_review",
            )
            .with_for_update(skip_locked=True)
        )
    ).scalar_one_or_none()


async def _commit_and_notify(
    db: AsyncSession, row: CarrierVerification, before: BillingView
) -> None:
    """Commit (after a failed plug-in call: the refs ``_plugin_call`` kept,
    an id it filed may be billed), and ping the rater when the row
    changed."""
    await db.commit()
    _notify_if_changed(row, before)


async def _retry_submit(
    db: AsyncSession, verification_id: UUID, registry: Registry
) -> bool:
    """One sweeper retry of an unsent draft. The carrier evaluates it first:
    a draft it refuses becomes 'rejected' with the carrier's reason, so the
    customer sees why and can start over; it is not retried again. The
    submit costs nothing for a US texting draft; the poll that files its
    campaign checks the credit (``_refresh``)."""
    row = await _lock_waiting(db, verification_id)
    if row is None:
        return False
    provider = registry(row.provider, row.purpose)
    if provider is None:
        await db.rollback()
        return False
    before = _billing_view(row)
    try:
        async with _plugin_call(row, provider):
            problems = await provider.check(row.provider_refs)
    except Exception:
        logger.exception("verification check failed for %s", row.id)
        await _commit_and_notify(db, row, before)
        return False
    if problems:
        outcome = await _refuse_row(db, row, provider, problems)  # pings when rejected
        if outcome != "rejected":
            _notify_if_changed(row, before)
        return False
    submitted = await _submit_row(
        db,
        row,
        provider,
        before=before,
        actor=(None, "system"),
        action="verification.submit",
    )
    if submitted and _keeps_files(row):
        # The 30 days count from this submit, so the bucket's clock does too.
        await _touch_row_files(db, row)
    return submitted


async def _refuse_row(
    db: AsyncSession,
    row: CarrierVerification,
    provider: VerificationProvider,
    problems: list[Problem],
    *,
    kept_state: str | None = None,
) -> RejectOutcome:
    """Reject a draft the carrier refused, with its per-field reasons."""
    _log_carrier_refusal(problems, row.organization_id, row.id, row.provider)
    return await _reject_row(
        db,
        row,
        provider,
        _cap_reason(_joined_problems(problems), row.purpose),
        # One separator: a problem's raw holds one carrier reason per line.
        carrier_reason="; ".join(p.raw.replace("\n", "; ") for p in problems if p.raw)
        or None,
        kept_state=kept_state,
    )


async def _relock(
    db: AsyncSession, row: CarrierVerification, state: str, changed_at: datetime
) -> bool:
    """Lock the row again after a commit ended its lock, waiting for a poll
    that holds it, and reload it. False when it changed meanwhile (its
    state or ``updated_at`` differ): leave it as it is."""
    relocked = (
        await db.execute(
            select(CarrierVerification)
            .where(
                CarrierVerification.id == row.id,
                CarrierVerification.state == state,
                CarrierVerification.updated_at == changed_at,
            )
            .with_for_update()
            .execution_options(populate_existing=True)
        )
    ).scalar_one_or_none()
    return relocked is not None


# What _reject_row did: 'rejected'; 'kept' (the discard failed, the row
# keeps its refs); 'moved' (the row changed meanwhile and is left as it is).
RejectOutcome = Literal["rejected", "kept", "moved"]


async def _reject_row(
    db: AsyncSession,
    row: CarrierVerification,
    provider: VerificationProvider,
    reason: str,
    carrier_reason: str | None = None,
    *,
    kept_state: str | None = None,
) -> RejectOutcome:
    """The carrier refused the draft before submission: record why (Hail's
    wording on the row, the carrier's own text in the audit row), discard
    the draft so nothing of the customer's is left at the carrier, and audit
    it as a system action (no person rejected it). If the discard fails the
    row keeps its refs, moves to ``kept_state`` (default: keeps its state)
    and is tried again next tick; the sweeper never dies on carrier trouble.
    """
    state, changed_at = row.state, row.updated_at
    rate = (
        row.purpose == "sms"
        and row.number_type != "toll_free"
        and _campaign_filed(provider, row.provider_refs)
    )
    if rate or get_history(row, "provider_refs").has_changes():
        # Saved before the discard: the ids the plug-in call wrote (a filed
        # campaign is billed) must survive a failed discard, or a restart
        # during it. The commit ends the row lock. Nothing changed: nothing
        # is written, so the lock query cannot write stale refs.
        await db.commit()
    if rate:
        # The rater charges the review by the campaign id: before the wipe.
        await rate_sms_registration(str(row.id))
    # Lock the row (again after a commit; the submit path holds no lock).
    if not await _relock(db, row, state, changed_at):
        await db.rollback()
        await db.refresh(row)
        return "moved"
    refused: dict = {}
    try:
        async with _plugin_call(row, provider):
            await counted_discard(provider.discard(row.provider_refs))
    except DiscardRefused as exc:
        # The carrier keeps the draft: rejected in Hail all the same, so the
        # pass does not submit and discard it again on every tick.
        refused = _refusal_mark(row, exc, datetime.now(timezone.utc))
    except Exception:
        logger.exception("verification discard failed for %s", row.id)
        if kept_state is not None:
            row.state, row.approved_by = kept_state, None
            row.updated_at = datetime.now(timezone.utc)
        await db.commit()
        return "kept"
    # Wiped before the state moves: the row has not ended yet, so its
    # answers are kept however long it waited.
    row.provider_refs = {**_wiped_refs(row, rejected=True), **refused}
    row.state, row.rejection_reason = "rejected", reason
    row.approved_by = None
    row.updated_at = datetime.now(timezone.utc)
    await _release_number_hold(db, row)
    await db.commit()
    await _touch_restarted(db, row)
    _notify_billing([row])
    await write_audit_log(
        row.organization_id,
        None,
        "verification.reject",
        "carrier_verification",
        row.id,
        {"rejected_by": None, "reason": reason, "carrier_reason": carrier_reason},
        actor_user_id=None,
        actor_kind="system",
    )
    return "rejected"


async def sweep_verifications(db: AsyncSession, registry: Registry) -> dict[str, int]:
    """Background pass: file the number registrations saved before payment
    that are paid by now, submit drafts that are still waiting, pull the
    carrier's answer for submitted ones, and delete saved answers that must
    go (30 days after an end, or at account close). Closed orgs are skipped
    except for that delete; ``hailhq.api.org_close`` releases their numbers
    and cancels their registrations first (the worker runs it before this).
    Returns counts for the log."""
    now = datetime.now(timezone.utc)
    submitted = refreshed = 0
    drafts_filed, drafts_ended = await _sweep_drafts(db, registry, now)
    await _tell_staff(db)  # after it: a filing can hold a draft for staff
    waiting = (
        (
            await db.execute(
                select(CarrierVerification.id).where(
                    CarrierVerification.state == "awaiting_review",
                    CarrierVerification.updated_at <= now - _RETRY_SUBMIT_AFTER,
                    # A closed org files nothing: the close step cancels it.
                    ~org_closed(CarrierVerification.organization_id, now),
                )
            )
        )
        .scalars()
        .all()
    )
    for verification_id in waiting:
        if await _retry_submit(db, verification_id, registry):
            submitted += 1
    polled = (
        (
            await db.execute(
                select(CarrierVerification).where(
                    CarrierVerification.state.in_(_POLLED_STATES),
                    # A poll can file a campaign: never for a closed org.
                    ~org_closed(CarrierVerification.organization_id, now),
                )
                # Oldest first: with credit for one campaign, the oldest
                # registration gets it, as in the list.
                .order_by(CarrierVerification.created_at)
            )
        )
        .scalars()
        .all()
    )
    for row in polled:
        before = row.state
        await _refresh(db, row, registry)
        if row.state != before:
            refreshed += 1
    # Before the repair pass: a carrier error there must not keep holds.
    await _release_unused_holds(db, now)
    await reconcile_approved_registrations(db, registry, now)
    forgotten = await forget_old_applications(db, now)
    # Last: a refresh above may have written a closed org's answers back.
    closed = await clear_closed_org_registrations(db, now)
    kept_answers, kept_files = await forget_kept_registrations(db, now)
    # Retry of the account-closing step that deletes help desk sign-ins.
    try:
        integrations = await delete_closed_org_connections(db, now)
    except Exception as exc:
        await db.rollback()
        logger.warning(
            "closed orgs: integration connection sweep failed (%s)",
            type(exc).__name__,
        )
        integrations = 0
    return {
        "drafts_filed": drafts_filed,
        "drafts_ended": drafts_ended,
        "submitted": submitted,
        "refreshed": refreshed,
        "forgotten": forgotten,
        "closed": closed,
        "kept_answers_deleted": kept_answers,
        "kept_files_deleted": kept_files,
        "integration_connections_deleted": integrations,
    }


# A kept file still without ``uploaded_at`` this long after its row was made
# was cut off before or during its S3 write.
_KEPT_WRITE_CUT_OFF_AFTER = timedelta(hours=1)


async def forget_kept_registrations(
    db: AsyncSession,
    now: datetime,
    s3: S3MailClient | None = None,
    organization_id: UUID | None = None,
) -> tuple[int, int]:
    """Delete the answers and files a number registration keeps for a
    resubmit once they must go: approved, cancelled, ``REGISTRATION_KEPT_FOR``
    after submit, or the account closed (one org when ``organization_id`` is
    given). A kept file also goes once its registration has no answers left
    (a resubmit took them, or a delete above), and when its write was cut
    off. The inline deletes (approval, cancel, resubmit) are the fast path;
    this is the rule. Returns (rows that lost answers, files deleted). Never
    logs a value."""
    v = CarrierVerification
    must_go = or_(_number_kept_ended(now), org_closed(v.organization_id, now))
    answers = (
        update(v)
        .where(
            v.purpose == "number",
            v.provider_refs.has_key("application"),
            must_go,
        )
        .values(provider_refs=v.provider_refs.op("-")("application"))
        .execution_options(synchronize_session=False)
    )
    if organization_id is not None:
        answers = answers.where(v.organization_id == organization_id)
    forgotten = (await db.execute(answers)).rowcount or 0
    await db.commit()

    f = FileUpload
    files = (
        select(f.id, f.verification_id)
        .join(v, v.id == f.verification_id)
        .where(
            f.purpose == KEPT_PURPOSE,
            or_(
                f.uploaded_at.is_not(None),
                f.created_at <= now - _KEPT_WRITE_CUT_OFF_AFTER,
            ),
            or_(
                must_go,
                ~v.provider_refs.has_key("application"),
                f.uploaded_at.is_(None),
            ),
        )
    )
    if organization_id is not None:
        files = files.where(f.organization_id == organization_id)
    picked = (await db.execute(files)).all()
    await db.commit()
    deleted = (
        await delete_kept_files(
            db,
            s3 or get_s3_mail_optional(),
            [file_id for file_id, _ in picked],
            # A resubmit may have moved one to its new filing meanwhile.
            verification_ids=list({vid for _, vid in picked}),
        )
        if picked
        else 0
    )
    return forgotten, deleted


async def forget_old_applications(db: AsyncSession, now: datetime) -> int:
    """Delete the saved answers of US texting applications cancelled or
    rejected more than ``APPLICATION_KEPT_FOR`` ago. Only the ``application``
    key goes: the other refs still dismiss the filing and bill it right.
    Returns how many rows lost their answers."""
    ended = func.coalesce(
        CarrierVerification.cancelled_at, CarrierVerification.updated_at
    )
    ids = (
        (
            await db.execute(
                select(CarrierVerification.id).where(
                    CarrierVerification.purpose == "sms",
                    CarrierVerification.state.in_(("cancelled", "rejected")),
                    CarrierVerification.provider_refs.has_key("application"),
                    ended <= now - APPLICATION_KEPT_FOR,
                )
            )
        )
        .scalars()
        .all()
    )
    forgotten = 0
    for verification_id in ids:
        row = await db.get(CarrierVerification, verification_id)
        if row is None:
            continue
        await db.refresh(row, with_for_update=True)
        refs = row.provider_refs or {}
        # Re-checked under the lock: an amend or a new state may have won.
        if "application" in refs and _application_expired(row, now):
            row.provider_refs = {k: v for k, v in refs.items() if k != "application"}
            flag_modified(row, "provider_refs")
            forgotten += 1
        await db.commit()
    return forgotten


async def _release_number_hold(db: AsyncSession, row: CarrierVerification) -> None:
    """Give back the credit a number verification set aside, in the
    caller's transaction. Call it wherever a row becomes rejected or
    cancelled. A second call, or a row with no hold, adds nothing."""
    if row.purpose == "number":
        await verification_hold.release_hold(db, row.organization_id, row.id)


async def _release_unused_holds(db: AsyncSession, now: datetime) -> None:
    """Give back the hold of approved number verifications no number was
    bought with within ``HOLD_AFTER_APPROVAL_DAYS`` of approval. A purchase
    releases the hold itself, so a row with an open hold this old was not
    used. Each release runs under the organization lock, like a purchase."""

    def ledger_row(source: str):
        # The SQL form of hold_ref / release_ref: "<source>:<verification id>".
        return select(AccountCredit.id).where(
            AccountCredit.organization_id == CarrierVerification.organization_id,
            AccountCredit.ref
            == func.concat(f"{source}:", CarrierVerification.id.cast(String)),
        )

    stale = (
        await db.execute(
            select(CarrierVerification.id, CarrierVerification.organization_id).where(
                CarrierVerification.purpose == "number",
                CarrierVerification.state == "approved",
                CarrierVerification.approved_at
                <= now - timedelta(days=HOLD_AFTER_APPROVAL_DAYS),
                ledger_row(verification_hold.HOLD_SOURCE).exists(),
                ~ledger_row(verification_hold.RELEASE_SOURCE).exists(),
            )
        )
    ).all()
    await db.commit()
    for verification_id, org in stale:
        # One failed release must not stop the others; it is tried again
        # on the next pass.
        try:
            await org_lock(db, org)
            await verification_hold.release_hold(db, org, verification_id)
            await db.commit()
        except Exception:
            await db.rollback()
            logger.exception("verification hold release failed for %s", verification_id)


async def _org_row_or_404(
    db: AsyncSession, principal: Principal, verification_id: UUID
) -> CarrierVerification:
    row = (
        await db.execute(
            select(CarrierVerification).where(
                CarrierVerification.id == verification_id,
                CarrierVerification.organization_id == principal.organization_id,
            )
        )
    ).scalar_one_or_none()
    if row is None:
        raise HTTPException(
            status_code=http_status.HTTP_404_NOT_FOUND, detail="not found"
        )
    return row


@router.get(
    "", response_model=list[VerificationResponse], operation_id="list_verifications"
)
async def list_verifications(
    principal: Annotated[Principal, Depends(get_current_principal)],
    db: Annotated[AsyncSession, Depends(get_session)],
    registry: Annotated[Registry, Depends(get_verification_registry)],
    purpose: str | None = None,
) -> list[VerificationResponse]:
    """Your organization's verifications, newest first. Pass `purpose`
    (`number` or `sms`) to list only that kind."""
    query = select(CarrierVerification).where(
        CarrierVerification.organization_id == principal.organization_id
    )
    if purpose is not None:
        query = query.where(CarrierVerification.purpose == purpose)
    rows = (
        (await db.execute(query.order_by(CarrierVerification.created_at.desc())))
        .scalars()
        .all()
    )
    # Ask the carrier about rows not asked in the last minute, all at once.
    # Only the carrier calls run concurrently; the session is used in order.
    now = time.monotonic()
    asked = [r for r in rows if _poll_due(r, now)]
    # A campaign still to file needs the credit check under the org lock:
    # those rows go through _refresh one at a time, after the others, so
    # the lock is not held through the other rows' carrier calls.
    gated = [r for r in asked if _campaign_gated(r, registry)]
    asked = [r for r in asked if r not in gated]
    # Locked and re-read first (see _lock_for_poll).
    due = [r for r in asked if await _lock_for_poll(db, r) and _pollable(r)]
    before = [copy.deepcopy(r.provider_refs) for r in due]
    # Gated rows go through _refresh, which checks their credit. A row that
    # became gated after it was read (re-read under the lock) got no check:
    # fail closed, no campaign on this poll.
    statuses = await asyncio.gather(
        *(
            _fetch_status(
                r, registry, may_file_campaign=not _campaign_gated(r, registry)
            )
            for r in due
        )
    )
    changed = [
        r
        for r, s, b in zip(due, statuses, before)
        if await _poll_and_apply(db, r, s, registry, b)
    ]
    if asked:
        await db.commit()  # saves changes and ends the row locks
    await _forget_approved_files(db, changed, loaded=rows)
    _notify_billing(changed)
    for row in sorted(gated, key=lambda r: r.created_at):  # oldest first
        await _refresh(db, row, registry)
    credit = await _credit_state(db, rows, registry)
    kept = await registrations_kept_for_trial(db, rows)
    return [
        _out(
            r,
            registry,
            credit=credit.get(r.id, _Credit()),
            kept_for_trial=r.id in kept,
        )
        for r in rows
    ]


@router.get(
    "/{verification_id}",
    response_model=VerificationResponse,
    operation_id="get_verification",
)
async def get_verification(
    verification_id: UUID,
    principal: Annotated[Principal, Depends(get_current_principal)],
    db: Annotated[AsyncSession, Depends(get_session)],
    registry: Annotated[Registry, Depends(get_verification_registry)],
) -> VerificationResponse:
    """One verification of your organization. Once submitted, its state is
    updated from the carrier each time you read it."""
    row = await _org_row_or_404(db, principal, verification_id)
    await _refresh(db, row, registry)
    return await _out_checked(db, row, registry)


@router.get(
    "/{verification_id}/application",
    response_model=SmsApplicationResponse,
    operation_id="get_verification_application",
)
async def get_verification_application(
    verification_id: UUID,
    response: Response,
    principal: Annotated[Principal, Depends(get_current_principal)],
    db: Annotated[AsyncSession, Depends(get_session)],
    registry: Annotated[Registry, Depends(get_verification_registry)],
) -> SmsApplicationResponse:
    """Read your organization's saved answers, including after rejection.

    A number registration (`purpose=number`) keeps its answers (fields,
    address, document options) and its files for 30 days after submit, so a
    rejected filing can be fixed and sent again
    (`POST /v1/verifications/{id}/resubmit`). They are deleted sooner when
    it is approved or cancelled, or the account closes; then this returns
    404. `files` lists the kept files by name; their bytes are never
    returned.

    For US texting (`purpose=sms`): answers of a cancelled or rejected
    registration are kept for 30 days after it ended; after that this
    returns 404.

    Older applications may recover their verified sender identity through
    read-only provider calls; a 404 asks for original details and support when
    these cannot be recovered. The ordinary list never contains application
    fields or addresses. No records are filed or charged here.
    """
    row = await _org_row_or_404(db, principal, verification_id)
    if row.purpose == "number":
        response.headers["Cache-Control"] = "no-store"
        # An approval the carrier made since the last poll deletes the
        # answers: never return them after it.
        await _refresh(db, row, registry)
        return await _number_application(db, row, principal)
    # Answers past APPLICATION_KEPT_FOR are gone, even before the background
    # pass deletes them, and are not rebuilt from the carrier either.
    expired = _application_expired(row, datetime.now(timezone.utc))
    application = None if expired else (row.provider_refs or {}).get("application")
    if row.purpose == "sms" and not isinstance(application, dict) and not expired:
        provider = registry(row.provider, "sms")
        if isinstance(provider, SmsRegistrationProvider):
            try:
                identity = await provider.application_identity(
                    row.provider_refs or {}, row.subject_type
                )
            except VerificationProviderError as exc:
                raise _carrier_unavailable() from exc
            if identity and all(
                isinstance((identity.get("address") or {}).get(key), str)
                and identity["address"][key].strip()
                for key in ("street", "city", "region", "postal_code", "country_code")
            ):
                fields = {
                    key: value
                    for key, value in identity.get("fields", {}).items()
                    if isinstance(value, str)
                }
                address = {
                    **identity["address"],
                    "customer_name": row.subject_name or "Sender",
                }
                application = {
                    "schema_version": 1,
                    "subject_type": row.subject_type,
                    "fields": fields,
                    "address": address,
                }
    if row.purpose != "sms" or not isinstance(application, dict):
        raise HTTPException(
            status_code=404,
            detail="Saved answers are unavailable. Complete the current registration form with the original sender details; contact support if the original identity cannot be verified.",
        )
    response.headers["Cache-Control"] = "no-store"
    return SmsApplicationResponse.model_validate(application)


async def _kept_rows(db: AsyncSession, row: CarrierVerification) -> list[FileUpload]:
    """The kept files of a number registration, written in full."""
    return list(
        (
            await db.execute(
                select(FileUpload)
                .where(
                    FileUpload.purpose == KEPT_PURPOSE,
                    FileUpload.verification_id == row.id,
                    FileUpload.uploaded_at.is_not(None),
                )
                .order_by(FileUpload.slot)
            )
        )
        .scalars()
        .all()
    )


def _no_kept_answers() -> HTTPException:
    return HTTPException(
        status_code=404,
        detail=(
            "Hail no longer keeps the answers of this registration. Start a "
            "new one with POST /v1/verifications."
        ),
    )


async def _number_application(
    db: AsyncSession, row: CarrierVerification, principal: Principal
) -> SmsApplicationResponse:
    """A number registration's kept answers and file names, or 404."""
    if not _number_answers_kept(row, datetime.now(timezone.utc)):
        raise _no_kept_answers()
    application = _unseal(row.provider_refs["application"])
    if application is None:
        raise _no_kept_answers()
    return SmsApplicationResponse.model_validate(
        {
            "schema_version": application.get("schema_version", 1),
            "subject_type": application.get("subject_type", row.subject_type),
            "fields": application.get("fields") or {},
            "address": application.get("address"),
            "documents": application.get("documents") or {},
            "files": [
                KeptFileInfo(
                    slot=kept.slot or "",
                    filename=kept.filename,
                    content_type=kept.content_type,
                    size_bytes=kept.size_bytes or 0,
                )
                for kept in await _kept_rows(db, row)
            ],
            "kept_until": _kept_until(row),
            "quote_id": application.get("quote_id"),
            # A shared key sets nothing aside, as on create.
            "hold_cents": (
                None
                if principal.auth_kind == "shared"
                else (
                    # No entry: it was filed or cancelled since it was read.
                    (await _drafts_credit(db, [row])).get(row.id, _Credit()).hold
                    if is_unpaid_draft(row)
                    else await _kept_hold(db, row, application.get("quote_id"))
                )
            ),
        }
    )


async def _kept_hold(
    db: AsyncSession, row: CarrierVerification, quote_id: str | None
) -> int | None:
    """What a resubmit with the kept quote sets aside, as create does: setup
    and the first month less the plan's part, nothing for a by-request offer.
    None when the quote is gone."""
    if not quote_id:
        return None
    offer = (
        await db.execute(
            select(NumberOffer.offer).where(
                NumberOffer.id == UUID(quote_id),
                NumberOffer.organization_id == row.organization_id,
            )
        )
    ).scalar_one_or_none()
    if (
        offer is None
        or offer.get("by_request")
        or telephony_catalog.not_sold(
            offer.get("provider", ""),
            (offer.get("country_code") or "").upper(),
            offer.get("number_type"),
        )
    ):
        return None
    return _hold_cents(offer, await _plan_cap_cents(db, row.organization_id))


@router.patch(
    "/{verification_id}/application",
    response_model=VerificationResponse,
    operation_id="amend_sms_application",
)
async def amend_sms_application(
    verification_id: UUID,
    body: SmsApplicationAmendRequest,
    principal: Annotated[Principal, Depends(get_current_principal)],
    db: Annotated[AsyncSession, Depends(get_session)],
    registry: Annotated[Registry, Depends(get_verification_registry)],
) -> VerificationResponse:
    """Repair missing evidence on the same sender, brand and registration.

    No paid provider action occurs here. Only the campaign answers change;
    carrier review resumes on a later poll. Original sender identity/address
    must match stored or authoritative provider details. An identical retry
    is safe even after the campaign has subsequently been filed.
    """
    row = await _org_row_or_404(db, principal, verification_id)
    await org_lock(db, principal.organization_id)
    await db.refresh(row, with_for_update=True)
    provider = registry(row.provider, row.purpose)
    if row.purpose != "sms" or not isinstance(provider, SmsRegistrationProvider):
        raise HTTPException(
            status_code=409, detail="Only an existing SMS registration can be amended."
        )
    raw = json.dumps(
        body.model_dump(mode="json"), sort_keys=True, separators=(",", ":")
    )
    digest = hashlib.sha256(raw.encode()).hexdigest()
    refs = row.provider_refs or {}
    # A row held again after this same amendment (the carrier refused it, or
    # the customer fixed a public page) takes the same answers once more.
    if (
        refs.get("application_amendment_hash") == digest
        and row.state in ("submitted", "approved")
        and not refs.get("needs_information")
    ):
        return await _out_checked(db, row, registry)
    if (
        row.state != "submitted"
        or not refs.get("needs_information")
        or (row.number_type != "toll_free" and provider.campaign_filed(refs))
    ):
        raise HTTPException(
            status_code=409,
            detail="This registration is not waiting for application information. Keep its existing filing and contact support for changes.",
        )
    requirements = await _requirements(
        provider, row.country_code, row.number_type, row.subject_type, where="body"
    )
    local = row.number_type != "toll_free"
    if (
        local
        and row.subject_type == "business"
        and not (body.fields.get("daily_texts") or "").strip()
    ):
        # No answer keeps the filed one (blank alone would mean low volume).
        body = body.model_copy(
            update={"fields": {**body.fields, "daily_texts": _filed_daily_texts(refs)}}
        )
    if local and not refs.get("low_volume"):
        # A vetted brand filed at a carrier with no low-volume filing keeps
        # its answer, as at filing.
        body = body.model_copy(
            update={
                "fields": _carrier_daily_texts(
                    row.provider, body.fields, row.subject_type
                )
            }
        )
    problems = length_problems(requirements, body.fields, {})
    problems.extend(
        provider.validate_application(body.fields, body.address, row.subject_type)
    )
    if local:
        problems.extend(await _sms_mobile_problems(db, row.subject_type, body.fields))
        if not any(p.field == "daily_texts" for p in problems) and low_volume(
            body.fields, row.subject_type
        ) != bool(refs.get("low_volume")):
            # The brand is filed as vetted or low volume; only a new
            # registration can change that.
            problems.append(
                Problem(
                    field="daily_texts",
                    message="This cannot change after filing. Keep your first answer, or cancel this registration and register again.",
                )
            )
    if problems:
        raise _problems_422(problems, row.organization_id, row.provider)
    lane = (
        local
        and bool(getattr(provider, "faster_lane", False))
        and faster_lane_ok(body.fields, row.subject_type)
    )
    if (
        lane
        and not refs.get("faster_lane_ok")
        and not refs.get("faster_lane_at")
        and not refs.get("brand_verified")
        and principal.auth_kind != "shared"
    ):
        # Turning the faster lane on may start a paid step: the brand's
        # vetting, on the next pass. The credit must cover it, as at filing.
        fee = _faster_lane_fee(row.provider)
        balance = await get_balance_cents(db, principal.organization_id)
        if fee and balance < fee + await _uncharged_cents(
            db, principal.organization_id
        ):
            raise HTTPException(
                status_code=http_status.HTTP_402_PAYMENT_REQUIRED,
                detail="not enough credit for the faster lane; add credit first",
            )
    original = refs.get("application")
    try:
        if not isinstance(original, dict):
            original = await provider.application_identity(refs, row.subject_type)
        if (
            not original
            or body.address is None
            or not same_sender(original, body.fields, body.address, row.subject_type)
        ):
            raise HTTPException(
                status_code=409,
                detail="The original sender identity or address cannot be verified against these answers. Keep the original sender details and contact support; this registration and its paid brand have been retained.",
            )
        # A previous create may have succeeded while its response was lost.
        # Recover it under the same lock before permitting campaign edits.
        if row.number_type != "toll_free" and await provider.recover_campaign(refs):
            _stamp_campaign_filed(provider, refs)
            flag_modified(row, "provider_refs")
            await db.commit()
            _notify_billing([row])
            raise HTTPException(
                status_code=409,
                detail="The carrier already has this campaign. Its existing filing has been recovered; wait for review instead of amending it.",
            )
    except VerificationProviderError as exc:
        raise _carrier_unavailable() from exc
    if row.number_type == "toll_free":
        if body.fields.get("registration_kind") != "toll_free":
            raise unprocessable(
                "Use the toll-free registration form.",
                loc=["body", "fields", "registration_kind"],
            )
        try:
            await provider.amend_filed_application(
                refs, body.fields, body.address, row.subject_type
            )
        except VerificationProviderError as exc:
            raise _carrier_unavailable() from exc
    else:
        refs["campaign"] = asdict(campaign_text(body.fields, row.subject_type))
        if lane:
            # The next pass asks for the vetting if the brand still needs it.
            refs["faster_lane_ok"] = True
        else:
            refs.pop("faster_lane_ok", None)
    refs["application"] = _application_record(
        row.subject_type, requirements, body.fields, body.address
    )
    refs["application_amendment_hash"] = digest
    refs.pop("needs_information", None)
    refs.pop("campaign_needs_repair", None)
    refs.pop("faster_lane_failed", None)
    row.provider_refs = refs
    row.requirements_version = requirements.version
    row.updated_at = datetime.now(timezone.utc)
    row.rejection_reason = None
    flag_modified(row, "provider_refs")
    _last_polled.pop(row.id, None)
    await db.commit()
    actor_user_id, actor_kind = actor_of(principal)
    # Records who amended it, never the answers (personal data).
    await write_audit_log(
        row.organization_id,
        principal.api_key_id,
        "verification.amend",
        "carrier_verification",
        row.id,
        {"requirements_version": row.requirements_version},
        actor_user_id=actor_user_id,
        actor_kind=actor_kind,
    )
    return await _out_checked(db, row, registry)


# The parts a resubmit may not change: they stay as filed. Other parts are
# ignored, as on ``POST /verifications`` (``provider`` too).
_RESUBMIT_FIXED = (
    "purpose",
    "country_code",
    "number_type",
    "subject_type",
    "number_id",
)


@router.post(
    "/{verification_id}/resubmit",
    response_model=VerificationResponse,
    status_code=http_status.HTTP_201_CREATED,
    operation_id="resubmit_verification",
    responses={
        404: {"description": "Not found, or Hail no longer keeps its answers."},
        409: {
            "description": (
                "Not a rejected number registration, or it was already sent "
                "again. Nothing is filed."
            ),
        },
    },
)
async def resubmit_verification(
    verification_id: UUID,
    request: Request,
    principal: Annotated[Principal, Depends(get_current_principal)],
    db: Annotated[AsyncSession, Depends(get_session)],
    registry: Annotated[Registry, Depends(get_verification_registry)],
    s3: Annotated[S3MailClient | None, Depends(get_s3_mail_optional)],
) -> VerificationResponse:
    """Fix a rejected number registration and file it again
    (multipart/form-data), without typing everything again.

    Hail keeps a number registration's answers and files for 30 days after
    submit (`kept_until` on the verification; read them with
    `GET /v1/verifications/{id}/application`). This files a new
    registration from them, with your changes. Every part is optional:

    * `fields` (JSON object), `address` (JSON object) and `documents` (JSON
      object: slot name to `{"option": ..., "fields": {...}}`) each replace
      the kept value whole when sent;
    * `file.<slot>`, or `upload.<slot>` (an upload id, as in
      `POST /v1/verifications`), replaces the kept file of that slot. A slot
      with no new file reuses the kept one, while it keeps the document
      `option` it was filed with (a new option needs a new file). A kept
      file whose slot is no longer in `documents` is not sent;
    * `quote_id`: the offer to verify for. Default: the quote of the
      rejected filing, which Hail keeps while the answers are kept. Pass a
      new one for a newer price, or when that offer is no longer sold (409);
    * `keep_address`: as in `POST /v1/verifications`.

    The purpose, country, number type and subject type stay as filed:
    sending one of them with another value is a 422. The new registration goes through every check of
    `POST /v1/verifications` (422, 409, the credit set aside) and
    answers the same way, as a new verification with its own id: `state: draft`
    when it waits for payment. Once it is saved, the rejected one is dismissed (as `DELETE /v1/verifications/{id}`)
    and its kept answers and files are deleted. Only one resubmit of a
    registration can succeed; another one sent at the same time is a 409.
    """
    source = await _org_row_or_404(db, principal, verification_id)
    if source.purpose != "number" or source.state != "rejected":
        raise HTTPException(
            status_code=http_status.HTTP_409_CONFLICT,
            detail="Only a rejected number registration can be sent again.",
        )
    if not _number_answers_kept(source, datetime.now(timezone.utc)):
        raise _no_kept_answers()
    sent = await _parse_form(request)
    filed = {
        "purpose": "number",
        "country_code": source.country_code,
        "number_type": source.number_type,
        "subject_type": source.subject_type,
        "number_id": "",
    }
    for key in _RESUBMIT_FIXED:
        value = _text_part(sent, key)
        if value and value.upper() != filed[key].upper():
            raise unprocessable(
                f"{key} cannot be changed on a resubmit", loc=["body", key]
            )
    saved = _unseal(source.provider_refs["application"])
    if saved is None:
        raise _no_kept_answers()

    def part(name: str, kept_value) -> str:
        value = _text_part(sent, name)
        return value if value != "" else json.dumps(kept_value)

    form: dict = {
        "purpose": "number",
        "country_code": source.country_code,
        "number_type": source.number_type,
        "subject_type": source.subject_type,
        "quote_id": _text_part(sent, "quote_id") or saved.get("quote_id") or "",
        "fields": part("fields", saved.get("fields") or {}),
        "address": part("address", saved.get("address")),
        "documents": part("documents", saved.get("documents") or {}),
        "keep_address": _text_part(sent, "keep_address"),
    }
    for key in sent:
        if key.startswith(("file.", "upload.")):
            form[key] = sent.get(key)
    # A kept file goes again only for a slot that keeps the document type it
    # was filed with: a new type needs a new file.
    options = {
        slot: (value or {}).get("option")
        for slot, value in (saved.get("documents") or {}).items()
    }
    try:
        new_options = {
            slot: (value or {}).get("option")
            for slot, value in json.loads(form["documents"]).items()
            if isinstance(value, dict)
        }
    except (TypeError, ValueError, AttributeError):
        new_options = {}  # _prepare_submission answers 422 for it
    kept = {
        row.slot: row
        for row in await _kept_rows(db, source)
        if row.slot and new_options.get(row.slot) == options.get(row.slot)
    }
    source_id = source.id
    purchase = await purchase_of(db, source)
    prepared = await _prepare_submission(
        request, principal, db, registry, s3, lock=True, form=form, kept=kept
    )
    prepared = prepared._replace(purchase=purchase)
    return await _file_or_park(
        prepared, principal, db, registry, s3, source_id=source_id
    )


@router.post(
    "/{verification_id}/submit",
    response_model=VerificationResponse,
    operation_id="submit_verification",
    responses={
        409: {
            "description": (
                "Cancelled, its papers are no longer kept, or not a number "
                "registration."
            )
        },
    },
)
async def submit_verification(
    verification_id: UUID,
    principal: Annotated[Principal, Depends(get_current_principal)],
    db: Annotated[AsyncSession, Depends(get_session)],
    registry: Annotated[Registry, Depends(get_verification_registry)],
    s3: Annotated[S3MailClient | None, Depends(get_s3_mail_optional)],
) -> VerificationResponse:
    """Start a saved number registration (`state: draft`) now, if it is paid.

    You do not have to call this. A saved registration is on hold until your
    plan or your credit covers it, then it is sent by itself within minutes.
    Call this right after a payment to start it at once. No body.

    When it is covered, it is filed now and `hold_cents` is set aside from
    your balance. Saved registrations start oldest first. When it is
    not covered, nothing changes and the answer is the same draft, with the
    missing amount in `credit_needed_cents`. To drop the registration
    instead, `DELETE /v1/verifications/{id}`.

    Read `state` in the answer:

    * `submitted`: the carrier is reviewing it;
    * `rejected`: something must be fixed (`rejection_reason`). The amount is
      back in your balance; send it again with
      `POST /v1/verifications/{id}/resubmit`;
    * `draft` with `waiting_for_credit: true`: still on hold;
    * `draft` with `waiting_for_credit: false`: paid. It is being filed, or
      the carrier is not reachable right now. It is filed by itself; nothing
      more to do;
    * `awaiting_review`: the carrier has the details, and the submit is tried
      again by itself.

    Safe to repeat: a registration already filed is returned as it is, and
    nothing is set aside twice.
    """
    row = await _org_row_or_404(db, principal, verification_id)
    if row.purpose != "number":
        raise HTTPException(
            status_code=http_status.HTTP_409_CONFLICT,
            detail="Only a number registration can be submitted here.",
        )
    if is_unpaid_draft(row):
        if not _number_answers_kept(row, datetime.now(timezone.utc)):
            # Its 30 days are over and the background pass is about to cancel
            # it: never let someone pay for it.
            raise HTTPException(
                status_code=http_status.HTTP_409_CONFLICT,
                detail=(
                    "The papers of this registration are no longer kept. Start "
                    "a new one with POST /v1/verifications."
                ),
            )
        await _file_draft(
            db,
            verification_id,
            registry,
            s3,
            actor=actor_of(principal),
        )
        await db.refresh(row)
    if row.state == "cancelled":
        bought = await _bought_since(db, row.organization_id, [row])
        raise HTTPException(
            status_code=http_status.HTTP_409_CONFLICT,
            detail=(
                "This number is already yours, so these papers are not needed."
                if bought.get(row.id) == "active"
                else "This registration is cancelled. Start a new one with "
                "POST /v1/verifications."
            ),
        )
    return await _out_checked(db, row, registry)


def _can_cancel(row: CarrierVerification) -> bool:
    if row.state in ("awaiting_review", "rejected") or is_unpaid_draft(row):
        return True
    refs = row.provider_refs or {}
    return row.purpose == "sms" and (
        row.state == "approved"
        or (
            row.state == "submitted"
            and refs.get("campaign_accepted") is True
            and refs.get("runtime_ready") is False
        )
        # Held for the customer before any campaign (a low-volume brand the
        # networks could not verify, answers to repair): no review is
        # running. A failed faster lane may still end on its own (the
        # brand is verified later), but the customer need not wait.
        # Toll-free rows too: they never set ``campaign_filed_at``, so one
        # held after a rejection the customer may edit can be cancelled.
        or (
            row.state == "submitted"
            and bool(refs.get("needs_information"))
            and not refs.get("campaign_filed_at")
        )
    )


@router.delete(
    "/{verification_id}",
    response_model=VerificationResponse,
    operation_id="cancel_verification",
)
async def cancel_verification(
    verification_id: UUID,
    principal: Annotated[Principal, Depends(get_current_principal)],
    db: Annotated[AsyncSession, Depends(get_session)],
    registry: Annotated[Registry, Depends(get_verification_registry)],
) -> VerificationResponse:
    """Withdraw a verification that has not been sent for review, or dismiss
    a rejected one.

    One saved and not sent yet (`state: draft`) was never sent: it is
    cancelled in Hail, with its answers and files.

    The draft is discarded either way, except a person's confirmed brand on a
    rejected US SMS registration: it stays at the carrier for the next filing.
    One that is under review cannot be cancelled: wait for the result; if it is
    rejected, dismiss it. A US SMS registration that waits for your answers
    before its campaign is filed (`step: needs_information`) can be cancelled.
    So can a toll-free registration that waits for your answers.

    An accepted campaign waiting on runtime setup can be cancelled, as can
    an approved US SMS registration (`purpose=sms`):
    its numbers leave the campaign, the campaign is deleted at the carrier,
    and US-to-US texts from those numbers get 422 again. Its monthly fee is
    charged through the month of the cancellation, then stops. Some carriers
    bill a minimum number of monthly fees from approval: a registration
    cancelled sooner is still charged for that many months (prices: see the
    console).

    When the carrier is down or rate-limits the delete, the call answers
    503 and changes nothing: try again later. When the carrier refuses the
    delete, the verification is cancelled in Hail all the same and Hail's
    fees stop as above."""
    row = await _org_row_or_404(db, principal, verification_id)
    await db.refresh(row, with_for_update=True)
    if not _can_cancel(row):
        raise HTTPException(
            status_code=409,
            detail="This verification is under review or cannot be cancelled in its current state.",
        )
    if await registration_trial_number(db, row) is not None:
        # The number moved into Hail's trial texting pool: the cancel would
        # delete its toll-free verification at the carrier.
        raise HTTPException(
            status_code=409,
            detail="This registration covers a Hail trial texting number and cannot be cancelled.",
        )
    provider = registry(row.provider, row.purpose)
    # Billing releases the transaction so its own org lock can be acquired.
    # Re-read under both locks afterwards: a poll may have approved/attached
    # the campaign, or another cancellation may have completed meanwhile.
    await _rate_before_wipe(db, row, provider)
    await db.commit()
    await org_lock(db, row.organization_id)
    await db.refresh(row, with_for_update=True)
    if row.state == "cancelled":
        return _out(row, registry)
    if not _can_cancel(row):
        raise HTTPException(
            status_code=409,
            detail="The verification changed while cancellation was prepared; refresh its current status.",
        )
    approved_sms = row.purpose == "sms" and row.state in ("approved", "submitted")
    try:
        state_before = await cancel_locked(db, row, provider, mark_refused=True)
    except VerificationProviderError as exc:
        # An outage: the carrier still holds the filing and may delete it on
        # a retry. Keep the row and its ids, unchanged.
        await db.rollback()
        raise HTTPException(
            status_code=http_status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="carrier unavailable; try again later",
        ) from exc
    await db.commit()
    _notify_billing([row])
    if row.purpose == "number":
        # The answers went with the cancel (_wiped_refs); the files now.
        await _forget_kept_files(db, [row.id], loaded=(row,))
    if approved_sms:
        actor_user_id, actor_kind = actor_of(principal)
        await write_audit_log(
            row.organization_id,
            principal.api_key_id,
            "verification.cancel",
            "carrier_verification",
            row.id,
            {"purpose": row.purpose, "state_before": state_before},
            actor_user_id=actor_user_id,
            actor_kind=actor_kind,
        )
    return _out(row, registry)


async def cancel_locked(
    db: AsyncSession,
    row: CarrierVerification,
    provider: VerificationProvider | None,
    *,
    keep_brand: bool = True,
    mark_refused: bool = False,
    now: datetime | None = None,
) -> str:
    """Cancel ``row`` at the carrier and in Hail: numbers leave an approved
    SMS registration, the carrier draft or filing is discarded, the refs
    are emptied, ``cancelled_at`` is set and a number verification's hold
    goes back. The caller holds the org lock and the row lock, decides
    whether the row may be cancelled, commits, and rates, notifies and
    audits. ``keep_brand`` False discards a rejected filing whole, a brand
    ``discard_rejected`` would keep too (account close). ``now`` is the
    caller's clock (default: the current time). Returns the state before.

    Raises ``VerificationProviderError`` when the carrier delete or a
    number's unlink must be tried again (an outage; ``discard``): nothing
    is wiped, so the caller rolls back and keeps the row and its ids. A
    refusal of either (``DiscardRefused``) raises too, after the discard
    ran, unless ``mark_refused``: then the row is cancelled in Hail all the
    same, and the carrier ids and the refused unlinks are kept under
    ``DISCARD_REFUSED`` with the carrier's status."""
    now = now or datetime.now(timezone.utc)
    state_before = row.state
    if is_unpaid_draft(row):
        provider = None  # never sent: the carrier has nothing to discard
    unlinks: list[tuple[PhoneNumber, BaseException]] = []
    if row.purpose == "sms" and row.state in ("approved", "submitted"):
        unlinks = await _detach_registration(db, row, provider, now)
    kept: dict = {}
    refused: DiscardRefused | None = None
    try:
        # An error that escaped the plug-in's steps (a bug, a raw carrier
        # error) counts as discard would have raised it.
        if (
            keep_brand
            and isinstance(provider, SmsRegistrationProvider)
            and row.state == "rejected"
        ):
            kept = (
                await counted_discard(provider.discard_rejected(row.provider_refs))
                or {}
            )
        elif provider is not None:
            await counted_discard(provider.discard(row.provider_refs))
    except DiscardRefused as exc:
        if not mark_refused:
            raise
        refused = exc
    if unlinks and not mark_refused:
        raise DiscardRefused("number unlink refused") from unlinks[0][1]
    if refused is not None or unlinks:
        kept = {**kept, **_refusal_mark(row, refused, now, unlinks)}
    row.state, row.provider_refs = "cancelled", {**_wiped_refs(row), **kept}
    row.updated_at = row.cancelled_at = now
    await _release_number_hold(db, row)
    return state_before


async def _detach_registration(
    db: AsyncSession,
    row: CarrierVerification,
    provider: VerificationProvider | None,
    now: datetime,
) -> list[tuple[PhoneNumber, BaseException]]:
    """Take every number off an approved SMS registration that is being
    cancelled. A number that left the registration's own messaging service
    (a person's Twilio campaign) goes back to the organization's service,
    unless the organization is closed: its numbers are being released.
    Returns the numbers whose unlink the carrier refused, with the error;
    an outage raises (``detach_org_numbers``)."""
    refused: list[tuple[PhoneNumber, BaseException]] = []
    if isinstance(provider, SmsRegistrationProvider):
        moved, refused = await detach_org_numbers(db, row, provider)
        if moved and await org_is_closed(db, row.organization_id, now):
            moved = []
        for number in moved:
            try:
                await sms_setup.ensure_sms(db, number)
            except sms_setup.SmsSetupError:
                logger.warning(
                    "number %s: SMS setup failed after leaving its registration; "
                    "POST /numbers/{id}/enable-sms repairs it",
                    number.id,
                )
    await db.execute(
        update(PhoneNumber)
        .where(PhoneNumber.sms_registration_id == row.id)
        .values(sms_registration_id=None)
    )
    return refused


class ConfirmRequest(BaseModel):
    code: str = Field(
        min_length=4,
        max_length=10,
        description="The code the carrier texted to the person's mobile.",
    )


@router.post(
    "/{verification_id}/confirm",
    response_model=VerificationResponse,
    operation_id="confirm_verification",
)
async def confirm_verification(
    verification_id: UUID,
    body: ConfirmRequest,
    principal: Annotated[Principal, Depends(get_current_principal)],
    db: Annotated[AsyncSession, Depends(get_session)],
    registry: Annotated[Registry, Depends(get_verification_registry)],
) -> VerificationResponse:
    """Enter the code the carrier texted to confirm a person's US texting
    registration. Use it when the verification shows `confirmation: "code"`.

    On success the campaign is usually filed at once. It waits when your
    credit does not cover its fee (`waiting_for_credit` is true until you
    add credit; `credit_needed_cents` says how much). It also waits while
    another check of it is running or recently failed, or another process
    holds it; a later check files it.
    Poll GET /verifications/{id} until `approved`. A wrong or expired code is
    422 on `code`; after five wrong codes, 429 until the carrier sends a
    new code (once a day). 409 when there is nothing to confirm."""
    row = await _org_row_or_404(db, principal, verification_id)
    # Wait for a poll in flight (it holds the same lock), then re-read.
    row = (
        await db.execute(
            select(CarrierVerification)
            .where(CarrierVerification.id == row.id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
    ).scalar_one()
    provider = registry(row.provider, row.purpose)
    if (
        row.purpose != "sms"
        or row.state != "submitted"
        or not isinstance(provider, SmsRegistrationProvider)
        or provider.confirmation(row.provider_refs or {}) != "code"
    ):
        await db.rollback()
        raise _nothing_to_confirm()
    attempts = int(row.provider_refs.get("confirm_attempts") or 0)
    if attempts >= _MAX_CONFIRM_ATTEMPTS:
        await db.rollback()
        raise HTTPException(
            status_code=http_status.HTTP_429_TOO_MANY_REQUESTS,
            detail="Too many wrong codes. Wait for a new code.",
        )
    try:
        problems = await provider.confirm(row.provider_refs, body.code)
    except NotImplementedError as exc:
        await db.rollback()
        raise _nothing_to_confirm() from exc
    except VerificationProviderError as exc:
        await db.rollback()
        raise HTTPException(
            status_code=http_status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="carrier unavailable; try again later",
        ) from exc
    attempts += 1
    if problems:
        row.provider_refs["confirm_attempts"] = attempts
    else:
        row.provider_refs["identity_verified"] = True
    row.updated_at = datetime.now(timezone.utc)
    flag_modified(row, "provider_refs")
    await db.commit()  # also ends the row lock
    actor_user_id, actor_kind = actor_of(principal)
    await write_audit_log(
        row.organization_id,
        principal.api_key_id,
        "verification.confirm",
        "carrier_verification",
        row.id,
        {"ok": not problems, "attempts": attempts},  # never the code
        actor_user_id=actor_user_id,
        actor_kind=actor_kind,
    )
    if problems:
        raise _problems_422(problems, row.organization_id, row.provider, row.id)
    # File the campaign now rather than on the next poll.
    await _refresh(db, row, registry, wait_for_org_lock=True)
    return await _out_checked(db, row, registry)


def _nothing_to_confirm() -> HTTPException:
    return HTTPException(
        status_code=http_status.HTTP_409_CONFLICT, detail="nothing to confirm"
    )


# -- superadmin routes ----------------------------------------------------


class AdminVerification(VerificationResponse):
    # Superadmin only (not in the public spec): names the carrier.
    provider: str
    organization_id: UUID
    # Only while staff settle it (``address_check``).
    address: Address | None = None


class RejectRequest(BaseModel):
    reason: str = Field(min_length=1, max_length=500)


class AddressRequest(BaseModel):
    """The address as the carrier knows it. The name stays as filed."""

    # Spaces alone are no part: filed, they would send the papers back.
    model_config = ConfigDict(str_strip_whitespace=True)

    street: str = Field(min_length=1, max_length=200)
    city: str = Field(min_length=1, max_length=200)
    # Blank only where the country's mail shows none (`Address` fills them).
    region: str = Field(default="", max_length=200)
    postal_code: str = Field(default="", max_length=40)
    # As typed when left out. A wrong one ("UK" for "GB") is refused with
    # every street, so staff must be able to correct it too.
    country_code: str | None = Field(default=None, pattern="^[A-Z]{2}$")


def _admin_out(
    row: CarrierVerification, registry: Registry, **kwargs
) -> AdminVerification:
    out = _out(row, registry, AdminVerification, **kwargs)
    if not _address_with_staff(row):
        return out
    # One bad row must not take the whole review list down.
    saved = _unseal(row.provider_refs.get("application") or {}) or {}
    return out.model_copy(
        update={
            "address": Address(**saved["address"]) if saved.get("address") else None
        }
    )


@admin_router.get("", response_model=list[AdminVerification])
async def admin_list(
    db: Annotated[AsyncSession, Depends(get_session)],
    registry: Annotated[Registry, Depends(get_verification_registry)],
    state: str = "awaiting_review",
) -> list[AdminVerification]:
    rows = (
        (
            await db.execute(
                select(CarrierVerification)
                .where(
                    or_(
                        CarrierVerification.state == state,
                        and_(
                            state == "awaiting_review",
                            _unpaid_draft_sql(),
                            CarrierVerification.provider_refs[DRAFT_REF].has_key(
                                ADDRESS_CHECK
                            ),
                        ),
                    )
                )
                .order_by(CarrierVerification.created_at)
            )
        )
        .scalars()
        .all()
    )
    credit = await _credit_state(db, rows, registry)
    kept = await registrations_kept_for_trial(db, rows)
    return [
        _admin_out(
            r,
            registry,
            credit=credit.get(r.id, _Credit()),
            kept_for_trial=r.id in kept,
        )
        for r in rows
    ]


@admin_router.post("/{verification_id}/address", response_model=AdminVerification)
async def admin_correct_address(
    verification_id: UUID,
    body: AddressRequest,
    admin: Annotated[Principal, Depends(require_superadmin)],
    db: Annotated[AsyncSession, Depends(get_session)],
    registry: Annotated[Registry, Depends(get_verification_registry)],
    s3: Annotated[S3MailClient | None, Depends(get_s3_mail_optional)],
) -> AdminVerification:
    """Settle the address of papers saved with ``address_check``: checked with
    the carrier (422 when it refuses this one too), saved in their answers,
    then filed at once when they are paid, else as soon as they are."""
    gone = HTTPException(
        status_code=http_status.HTTP_409_CONFLICT,
        detail="the address of this verification is not waiting for a check",
    )
    row = await _lock_draft(db, verification_id)
    if row is None or not _address_with_staff(row):
        await db.rollback()
        raise gone
    saved = _unseal(row.provider_refs.get("application") or {})
    if saved is None or not saved.get("address"):
        await db.rollback()
        raise gone
    org = row.organization_id
    address = Address(**{**saved["address"], **body.model_dump(exclude_none=True)})
    for part in ("region", "postal_code"):
        if not getattr(address, part):
            await db.rollback()
            raise unprocessable("Fill in this part.", loc=["body", part])
    provider = _provider_or_404(registry, row.provider)
    country, number_type, subject = row.country_code, row.number_type, row.subject_type
    await db.commit()  # no transaction is held through the carrier calls
    requirements = await _requirements(provider, country, number_type, subject)
    problems = provider.place_problems(
        requirements, address
    ) or await _address_problems(provider, requirements, address)
    if problems:
        raise _problems_422(problems, org, provider.name, verification_id)
    row = await _lock_draft(db, verification_id)
    if row is None or not _address_with_staff(row):
        await db.rollback()
        raise gone
    record = _seal({**saved, "address": address.model_dump(mode="json")})
    if record is None:
        await db.rollback()
        raise _storage_unavailable()
    marker = dict(row.provider_refs[DRAFT_REF])
    del marker[ADDRESS_CHECK]
    row.provider_refs = {
        **row.provider_refs,
        "application": record,
        DRAFT_REF: marker,
    }
    row.updated_at = datetime.now(timezone.utc)
    await db.commit()
    actor_user_id, actor_kind = actor_of(admin)
    await write_audit_log(
        org,
        None,
        "verification.correct_address",
        "carrier_verification",
        verification_id,
        {},  # never the address
        actor_user_id=actor_user_id,
        actor_kind=actor_kind,
    )
    await _file_draft(db, verification_id, registry, s3, actor=actor_of(admin))
    await db.refresh(row)
    credit = await _credit_state(db, [row], registry)
    return _admin_out(row, registry, credit=credit.get(row.id, _Credit()))


async def _admin_row(db: AsyncSession, verification_id: UUID) -> CarrierVerification:
    # Locked until the request commits, so two admins cannot both act on it.
    row = (
        await db.execute(
            select(CarrierVerification)
            .where(CarrierVerification.id == verification_id)
            .with_for_update()
        )
    ).scalar_one_or_none()
    if row is None:
        raise HTTPException(
            status_code=http_status.HTTP_404_NOT_FOUND, detail="not found"
        )
    if row.state != "awaiting_review":
        raise HTTPException(
            status_code=http_status.HTTP_409_CONFLICT,
            detail=f"verification is {row.state}, not awaiting review",
        )
    return row


def _carrier_unavailable() -> HTTPException:
    return HTTPException(
        status_code=http_status.HTTP_502_BAD_GATEWAY,
        detail="the carrier request failed; try again",
    )


@admin_router.post("/{verification_id}/approve", response_model=AdminVerification)
async def admin_approve(
    verification_id: UUID,
    admin: Annotated[Principal, Depends(require_superadmin)],
    db: Annotated[AsyncSession, Depends(get_session)],
    registry: Annotated[Registry, Depends(get_verification_registry)],
) -> AdminVerification:
    """Submit the draft to the carrier for its review. A US texting draft
    is submitted whatever the credit; its campaign is filed only once the
    credit covers it (`waiting_for_credit` until then)."""
    row = await _admin_row(db, verification_id)
    provider = _provider_or_404(registry, row.provider, row.purpose)
    before = _billing_view(row)
    try:
        async with _plugin_call(row, provider):
            problems = await provider.check(row.provider_refs)
    except Exception as exc:
        logger.exception("verification check failed")
        await _commit_and_notify(db, row, before)
        raise _carrier_unavailable() from exc
    if problems:
        await _commit_and_notify(db, row, before)
        raise HTTPException(
            status_code=http_status.HTTP_409_CONFLICT,
            # Superadmin only: the carrier's own words help the review.
            detail="the carrier no longer accepts this draft: "
            + "; ".join((p.raw or p.message).replace("\n", "; ") for p in problems),
        )
    try:
        submitted = await _submit_row(
            db,
            row,
            provider,
            before=before,
            actor=actor_of(admin),
            action="verification.approve",
            raise_refused=True,
        )
    except SubmitRefused as exc:
        raise HTTPException(
            status_code=http_status.HTTP_409_CONFLICT,
            # Superadmin only: the carrier's own words help the review.
            detail="the carrier refused the submission: "
            + "; ".join((p.raw or p.message).replace("\n", "; ") for p in exc.problems),
        ) from exc
    if not submitted and row.state == "awaiting_review":
        raise _carrier_unavailable()
    if submitted and _keeps_files(row):
        await _touch_row_files(db, row)  # as in _retry_submit
    return await _out_checked(db, row, registry, AdminVerification)


@admin_router.post("/{verification_id}/reject", response_model=AdminVerification)
async def admin_reject(
    verification_id: UUID,
    body: RejectRequest,
    admin: Annotated[Principal, Depends(require_superadmin)],
    db: Annotated[AsyncSession, Depends(get_session)],
    registry: Annotated[Registry, Depends(get_verification_registry)],
) -> AdminVerification:
    draft = await _lock_draft(db, verification_id)
    if draft is not None and _address_with_staff(draft):
        # The carrier holds nothing: no draft to discard there.
        await _reject_draft(db, draft, body.reason, actor=actor_of(admin))
        return _admin_out(draft, registry)
    row = await _admin_row(db, verification_id)
    provider = registry(row.provider, row.purpose)
    state, changed_at = row.state, row.updated_at
    # Rating commits, which ends the row lock: lock it again, and leave a
    # row that changed meanwhile (the background pass submitted it, say).
    rated = await _rate_before_wipe(db, row, provider)
    if rated and not await _relock(db, row, state, changed_at):
        await db.rollback()
        raise HTTPException(
            status_code=http_status.HTTP_409_CONFLICT,
            detail="this verification changed meanwhile; reload and try again",
        )
    refused: dict = {}
    if provider is not None:
        before = _billing_view(row)
        try:
            async with _plugin_call(row, provider):
                await counted_discard(provider.discard(row.provider_refs))
        except DiscardRefused as exc:
            # The carrier keeps the draft: rejected in Hail all the same.
            refused = _refusal_mark(row, exc, datetime.now(timezone.utc))
        except Exception as exc:
            # The row keeps its state and its refs; reject again later.
            # Touched, so the background pass waits before it retries a
            # submit the admin meant to stop.
            logger.exception("verification discard failed for %s", row.id)
            row.updated_at = datetime.now(timezone.utc)
            await _commit_and_notify(db, row, before)
            raise _carrier_unavailable() from exc
    # Wiped before the state moves (see _reject_row). The customer's answers
    # stay, to fix and resubmit.
    row.provider_refs = {**_wiped_refs(row, rejected=True), **refused}
    row.state, row.rejection_reason = "rejected", body.reason
    row.updated_at = datetime.now(timezone.utc)
    await _release_number_hold(db, row)
    await db.commit()
    await _touch_restarted(db, row)
    _notify_billing([row])
    actor_user_id, actor_kind = actor_of(admin)
    await write_audit_log(
        row.organization_id,
        None,
        "verification.reject",
        "carrier_verification",
        row.id,
        {"rejected_by": str(admin.user_id) if admin.user_id else None},
        actor_user_id=actor_user_id,
        actor_kind=actor_kind,
    )
    return _out(row, registry, AdminVerification)
