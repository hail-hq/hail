"""Routes for the v1 outbound emails API.

POST /emails - send an outbound message through SES.
GET /emails/{id} - read a single email (org-scoped).
GET /emails - cursor-paginated list (org-scoped).
GET /emails/suppressions - the org's suppressed addresses.
DELETE /emails/suppressions/{address} - remove one suppressed address.

From-address resolution:
  explicit ``from`` → the org's one verified custom domain → its hail-mail
  address → freshly minted hail-mail address (if HAIL_MAIL_BASE_DOMAIN is set)

An org with several verified custom domains has no default: a ``from``-less
send returns 422 listing the choices. ``GET /email-domains`` exposes the
same decision up front as ``default_from``.

Unlike the phone-number pool, the hail-mail "pool" is not shared across
orgs — every org gets its own row under the operator's pre-verified
parent domain. Auto-mint happens on demand so the first POST /emails
from a tenant who hasn't registered a domain still goes out.
"""

from __future__ import annotations

import asyncio
import logging
from datetime import datetime, timedelta, timezone
from typing import Annotated, Literal
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response
from fastapi import status as http_status
from fastapi.responses import RedirectResponse
from hailhq.api.agent_gate import (
    RATE_LIMITED_RESPONSES,
    require_agent_send_allowed,
)
from hailhq.api.audit import actor_of, write_audit_log
from hailhq.api.consent import enforce_consent, isoformat_or_none
from hailhq.api.deps import Principal, get_current_principal, get_s3_mail
from hailhq.api.errors import unprocessable
from hailhq.api.funds import FUNDS_RESPONSES, require_funds
from hailhq.api.idempotency import (
    IdempotencyContext,
    cache_failure,
    idempotency_dep,
    replay_cached,
)
from hailhq.api.pagination import fetch_cursor_page
from hailhq.api.ratelimit import (
    GENERAL_RATE_LIMITED_RESPONSES,
    merge_rate_limited_responses,
)
from hailhq.api.route_prefixes import request_mount_prefix
from hailhq.api.routes.email_domains import (
    compose_hail_mail_address,
    first_pending_custom,
    get_email_provider,
    resolve_hail_mail_prefixes,
    taken_workspace_prefix_detail,
    verified_senders,
)
from hailhq.api.suppressions import (
    delete_channel_suppression,
    list_channel_suppressions,
)
from hailhq.api.usage import write_usage_event
from hailhq.core.compliance_gate import check_email_allowed, normalize_recipient
from hailhq.core.config import settings
from hailhq.core.db import get_session
from hailhq.core.email_attachment_limits import (
    ATTACHMENT_TOO_LARGE_DETAIL,
    MAX_EMAIL_ATTACHMENT_BYTES,
)
from hailhq.core.email_delivery_events import record_sent_event
from hailhq.core.email_mime import reference_ids
from hailhq.core.email_sender import from_address_for, inbox_address, inbox_ref
from hailhq.core.file_uploads import EMAIL_ATTACHMENTS_PREFIX, store_upload
from hailhq.core.models import (
    Email,
    EmailAttachment,
    EmailDomain,
    EmailEvent,
    EmailInbox,
    FileUpload,
)
from hailhq.core.providers.email import EmailProvider
from hailhq.core.providers.email.base import ProviderAttachment
from hailhq.core.providers.email.ses import SES_SEND_BUDGET_SECONDS
from hailhq.core.s3_mail import S3MailClient
from hailhq.core.schemas import (
    EmailAttachmentResponse,
    EmailCreate,
    EmailEventListResponse,
    EmailEventResponse,
    EmailInboxRef,
    EmailListResponse,
    EmailResponse,
    EmailStatsBucket,
    EmailStatsCounts,
    EmailStatsRates,
    EmailStatsResponse,
    EmailStatus,
    EmailSummary,
    SuppressionListResponse,
)
from hailhq.core.telemetry_identity import tag_outbound_email
from hailhq.core.unsubscribe import build_unsubscribe_url
from hailhq.core.urls import join_url
from hailhq.core.webhook_fanout import build_event_data, fanout_email_event
from sqlalchemy import and_, func, or_, select, update
from sqlalchemy import text as text_sql
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import defer

logger = logging.getLogger(__name__)

router = APIRouter(
    prefix="/emails", tags=["emails"], responses=GENERAL_RATE_LIMITED_RESPONSES
)

_DEFAULT_LIST_LIMIT = 50
_MAX_LIST_LIMIT = 200
_SEND_FAILED_DETAIL = "email send failed"


# --------------------------------------------------------------------------- #
# Sender resolution.
# --------------------------------------------------------------------------- #


async def resolve_sender(
    db: AsyncSession,
    organization_id: UUID,
    explicit_from: str | None,
    *,
    allow_ambiguous: bool = False,
) -> EmailDomain:
    """Find the EmailDomain row to send through, in priority order.

    1. Explicit ``from``: look up by full address (hail-mail row's
       ``domain`` is the full address; custom row's ``domain`` is the
       parent so we match by suffix). A row switched off
       (``sends_enabled = false``) matches but is refused with a
       targeted 422, not the generic "not a verified sender".
    2. No ``from``: a verified custom domain wins over the hail-mail
       address (``verified_senders``). Exactly one candidate: that one.
    3. No ``from``, several candidates: 422 listing them. Picking one for
       the caller means the sending identity changes silently when domains
       are added or deleted, so the caller names it.
    4. Mint a fresh hail-mail row on the fly if ``HAIL_MAIL_BASE_DOMAIN``
       is configured.

    ``allow_ambiguous`` restores the old "oldest verified wins" pick for
    callers that have no way to name a sender — the voicebot's internal
    send route, where the choice is made by a phone conversation.

    Raises ``HTTPException`` if nothing resolves.
    """
    if explicit_from is not None:
        _, _, dom = explicit_from.partition("@")
        if not dom:
            raise unprocessable(
                "from address must be a valid email (local@domain.tld)",
                loc=["body", "from"],
            )

        # Hail-mail stores the full address as ``domain``; custom stores just
        # the DNS suffix — match either shape in one query.
        stmt = (
            select(EmailDomain)
            .where(EmailDomain.organization_id == organization_id)
            .where(EmailDomain.verification_status == "verified")
            .where(
                or_(
                    and_(
                        EmailDomain.kind == "hail_mail",
                        EmailDomain.domain == explicit_from,
                    ),
                    and_(EmailDomain.kind == "custom", EmailDomain.domain == dom),
                )
            )
            .limit(1)
        )
        sd = (await db.execute(stmt)).scalar_one_or_none()
        if sd is None:
            sd = await _email_inbox_sender(db, organization_id, explicit_from)
        if sd is not None:
            if not sd.sends_enabled:
                raise unprocessable(
                    f"sender domain {dom!r} is blocked from sending "
                    "(sends_enabled=false); re-enable it with PATCH "
                    "/email-domains/{id} or pass another verified from address",
                    loc=["body", "from"],
                )
            return sd

        raise unprocessable(
            f"from address {explicit_from!r} is not a verified sender for "
            "this organization",
            loc=["body", "from"],
        )

    # No explicit `from`. One candidate is unambiguous; several
    # are not — see the docstring for why we refuse to guess.
    verified = await verified_senders(db, organization_id)
    if len(verified) == 1 or (verified and allow_ambiguous):
        return verified[0]
    if verified:
        choices = ", ".join(from_address_for(sd) for sd in verified)
        raise unprocessable(
            f"organization has {len(verified)} verified senders — pass an "
            f"explicit `from` to choose one of: {choices} (a custom domain "
            "accepts any local-part)",
            loc=["body", "from"],
        )

    # No verified row. If the org has *any* pending custom rows, return a
    # targeted 422 pointing at the verify endpoint rather than the generic
    # "set HAIL_MAIL_BASE_DOMAIN" message that would mislead the operator
    # into thinking hail-mail config was the problem.
    pending_domain = await first_pending_custom(db, organization_id)
    if pending_domain is not None:
        raise unprocessable(
            f"sender domain {pending_domain!r} is pending DKIM verification; "
            "publish the DNS records and call POST /email-domains/{id}/verify, "
            "or pass an explicit verified `from` address",
            loc=["body", "from"],
        )

    return await resolve_hail_mail_sender(db, organization_id)


async def _email_inbox_sender(
    db: AsyncSession, organization_id: UUID, address: str
) -> EmailDomain | None:
    """The verified hail-mail row an email inbox address
    ``<workspace>+<name>@<base>`` belongs to, when that email inbox exists.
    (A custom domain already sends from any local part.) A ``+name`` nobody
    created, or one with more after it, is not an email inbox."""
    address = address.strip().lower()
    local = address.rpartition("@")[0]
    head, plus, name = local.partition("+")
    if not plus or not name:
        return None
    stmt = (
        select(EmailDomain)
        .join(EmailInbox, EmailInbox.email_domain_id == EmailDomain.id)
        .where(
            EmailDomain.organization_id == organization_id,
            EmailDomain.kind == "hail_mail",
            EmailDomain.verification_status == "verified",
            EmailDomain.local_prefix_workspace == head,
            EmailInbox.local_part == name,
        )
        .limit(1)
    )
    sd = (await db.execute(stmt)).scalar_one_or_none()
    if sd is None or inbox_address(sd, name) != address:
        return None
    return sd


async def resolve_hail_mail_sender(
    db: AsyncSession, organization_id: UUID
) -> EmailDomain:
    """The generated workspace inbox, independent of custom sending domains."""
    existing = (
        await db.execute(
            select(EmailDomain).where(
                EmailDomain.organization_id == organization_id,
                EmailDomain.kind == "hail_mail",
            )
        )
    ).scalar_one_or_none()
    if existing is not None:
        if existing.verification_status != "verified":
            raise HTTPException(503, "Your generated workspace inbox is not ready.")
        return existing
    # Last resort: mint a hail-mail row. The default prefixes are derived
    # per-org from the organization id, so each tenant auto-mints its OWN
    # distinct address instead of colliding on one deployment-wide default. Either
    # helper still bubbles a 503 if the base domain / workspace prefix is
    # unconfigured — the right response for a tenant who hasn't set up mail.
    workspace_prefix, name_prefix = resolve_hail_mail_prefixes(
        None, None, organization_id
    )
    address = compose_hail_mail_address(workspace_prefix, name_prefix)
    sd = EmailDomain(
        organization_id=organization_id,
        kind="hail_mail",
        domain=address,
        local_prefix_workspace=workspace_prefix,
        local_prefix_name=name_prefix,
        verification_status="verified",
        dns_records=[],
        mail_from_domain=None,
        provider="ses",
        verified_at=datetime.now(timezone.utc),
    )
    db.add(sd)
    try:
        await db.flush()
    except IntegrityError:
        # A unique rule blocked the mint. Two cases:
        #
        # * This org holds a row — concurrent first-send race, or the website
        #   provisioned one. Benign: pick up the winner and send through it.
        # * It does not — another org holds or retired this workspace prefix.
        #   Surface an actionable 409; silently sending through env-var
        #   defaults another tenant owns would let them intercept our replies.
        await db.rollback()
        existing = (
            await db.execute(
                select(EmailDomain).where(
                    EmailDomain.kind == "hail_mail",
                    EmailDomain.organization_id == organization_id,
                )
            )
        ).scalar_one_or_none()
        if existing is None:
            raise HTTPException(
                status_code=http_status.HTTP_409_CONFLICT,
                detail=taken_workspace_prefix_detail(workspace_prefix),
            )
        return existing
    # Populate server-defaulted timestamps so any future read of this row
    # in the same request observes the materialized values.
    await db.refresh(sd)
    return sd


# --------------------------------------------------------------------------- #
# Usage events
# --------------------------------------------------------------------------- #


async def _write_usage_event(
    organization_id: UUID,
    units: int,
    ref: str,
) -> None:
    """Append one ``usage_events`` row for an outbound send.

    Thin wrapper over the shared ``write_usage_event`` helper, pinning the
    channel to ``email`` and preserving the positional call sites in this
    module.
    """
    await write_usage_event(
        organization_id=organization_id, channel="email", units=units, ref=ref
    )


# --------------------------------------------------------------------------- #
# Wire delivery
# --------------------------------------------------------------------------- #


def _send_headers(email: Email, extra: dict[str, str] | None) -> dict[str, str] | None:
    """Headers for the wire. An agent's mail threads in the sender's client and
    marks itself automatic, so another agent does not answer it."""
    headers = dict(extra or {})
    references = reference_ids(email)
    if email.in_reply_to in references:
        headers["In-Reply-To"] = email.in_reply_to
    if references:
        headers["References"] = " ".join(references)
    meta = email.metadata_ or {}
    if meta.get("reply_to_email_id"):
        headers["Auto-Submitted"] = "auto-replied"
    elif meta.get("inbound_email_id"):
        headers["Auto-Submitted"] = "auto-generated"
    return headers or None


async def deliver_email(
    db: AsyncSession,
    email_provider: EmailProvider,
    email: Email,
    attachment_rows: list[FileUpload | EmailAttachment] | None = None,
    *,
    billable: bool = True,
    message_type: Literal["marketing", "informational"] = "informational",
    claimed_at: datetime | None = None,
    at_most_once: bool = False,
) -> str | None:
    """Wire-send one queued Email row and reconcile its status.

    Shared by POST /emails and the internal agent-send route (spec:
    docs/superpowers/specs/2026-07-11-voicebot-agent-tools-design.md).
    Mints one-click unsubscribe headers for single-recipient marketing sends,
    sends the stored body exactly as authored (with ``attachment_rows``
    payloads when the caller resolved any), and writes sent/failed back. Bills the flat 1¢ usage
    event on success. Returns None on success or the exception class name
    on transport failure — the caller owns HTTP semantics (502 + audit
    for the public route, a spoken sentence for the agent route). Never
    raises for provider errors.

    ``claimed_at`` is the row's ``requested_at`` when this send claimed it. The
    outcome is written only while that claim holds and the row is queued. Agent
    sends default to the stored claim time and recheck it before calling SES.
    """
    if at_most_once and claimed_at is None:
        claimed_at = email.requested_at
    owned = (
        (Email.id == email.id,)
        + ((Email.requested_at == claimed_at,) if claimed_at is not None else ())
        + ((Email.status == "queued",) if at_most_once else ())
    )
    # Include storage preparation in the provider's budget. The claim's age
    # counts too, so a delayed request cannot start a fresh full-length send.
    budget = None
    if at_most_once:
        age = (
            (datetime.now(timezone.utc) - claimed_at).total_seconds()
            if claimed_at is not None
            else 0
        )
        budget = max(0, SES_SEND_BUDGET_SECONDS - age)
    attachment_rows = attachment_rows or []
    # List headers mark bulk mail to receiving agents, so informational mail
    # must not carry them. One-click unsubscribe (RFC 8058) also needs one
    # recipient (to + cc + bcc, deduped). The headers are the same for every
    # copy of the message and the token names one address, so with 2 or more
    # recipients a cc or bcc pressing the button would suppress someone else.
    recipients = {
        normalize_recipient(r)
        for r in [
            *email.to_addresses,
            *(email.cc_addresses or []),
            *(email.bcc_addresses or []),
        ]
    }
    unsubscribe_headers: dict[str, str] | None = None
    if message_type == "marketing" and len(recipients) == 1:
        unsubscribe_url = build_unsubscribe_url(
            email.to_addresses[0], email.organization_id
        )
        unsubscribe_headers = {
            "List-Unsubscribe": f"<{unsubscribe_url}>",
            "List-Unsubscribe-Post": "List-Unsubscribe=One-Click",
        }

    provider_attachments: list[ProviderAttachment] = []
    try:
        async with asyncio.timeout(budget):
            if attachment_rows:
                # Fetching payloads inside this try: a concurrently-deleted S3
                # object (e.g. a GC-worker race) fails the send cleanly via the
                # except block below rather than raising unhandled — which would
                # otherwise leave the Email row stuck at 'queued' and, with an
                # explicit Idempotency-Key, that key stuck at the in-flight
                # sentinel for its full TTL.
                s3 = get_s3_mail()
                # Independent objects — fetch concurrently so caller latency
                # is max(fetch) instead of sum(fetch) across attachments.
                payloads = await asyncio.gather(
                    *(
                        s3.fetch_raw(row.s3_key, max_bytes=MAX_EMAIL_ATTACHMENT_BYTES)
                        for row in attachment_rows
                    )
                )
                if (
                    sum(len(raw) for raw in payloads)
                    + len((email.body_text or "").encode())
                    + len((email.body_html or "").encode())
                    > MAX_EMAIL_ATTACHMENT_BYTES
                ):
                    raise ValueError("Email attachments exceed the message size limit")
                # Received objects expire under the inbound lifecycle. Track a
                # retained outbound copy using the existing upload/GC contract,
                # before sending. Failed or interrupted sends leave unused uploads
                # for the normal sweeper; successful sends mark them used below.

                retained = []
                for row, payload in zip(attachment_rows, payloads):
                    if isinstance(row, EmailAttachment) and not row.s3_key.startswith(
                        EMAIL_ATTACHMENTS_PREFIX
                    ):
                        upload = FileUpload(
                            organization_id=email.organization_id,
                            purpose="email_attachment",
                            filename=row.filename,
                            content_type=row.content_type,
                        )
                        await store_upload(db, s3, upload, payload)
                        retained.append(upload)
                    else:
                        retained.append(row)
                attachment_rows = retained
                provider_attachments = [
                    ProviderAttachment(
                        filename=row.filename,
                        content_type=row.content_type,
                        payload=payload,
                    )
                    for row, payload in zip(attachment_rows, payloads)
                ]
            if at_most_once and claimed_at is not None:
                # Preparation can outlive a claim. Check before the irreversible
                # provider call, not just when saving its result afterward.
                claim = await db.execute(
                    update(Email)
                    .where(*owned)
                    .values(status="queued")
                    .execution_options(synchronize_session=False)
                )
                await db.commit()
                if not claim.rowcount:
                    return "SendClaimLost"
            result = await email_provider.send_email(
                from_address=email.from_address,
                from_name=email.from_name,
                to_addresses=email.to_addresses,
                subject=email.subject,
                body_text=email.body_text,
                body_html=email.body_html,
                cc=email.cc_addresses,
                bcc=email.bcc_addresses,
                reply_to=email.reply_to,
                headers=_send_headers(email, unsubscribe_headers),
                attachments=provider_attachments or None,
                organization_id=email.organization_id,
                at_most_once=at_most_once,
            )
    except Exception as exc:
        if isinstance(exc, TimeoutError):
            # Cancellation may have interrupted a database operation during
            # preparation. Recover the session before recording the failure.
            await db.rollback()
            await db.refresh(email)
        logger.warning(
            "ses send_email failed for email_id=%s",
            email.id,
            exc_info=True,
        )
        now = datetime.now(timezone.utc)
        written = await db.execute(
            update(Email)
            .where(*owned)
            .values(
                status="failed",
                end_reason=type(exc).__name__,
                failed_at=now,
            )
        )
        if not written.rowcount:  # type: ignore[attr-defined]
            await db.commit()
            return type(exc).__name__
        await fanout_email_event(
            db,
            organization_id=email.organization_id,
            email_domain_id=email.email_domain_id,
            event_type="email.send_failed",
            event_id=email.id,
            data=build_event_data(
                email_id=str(email.id),
                direction="outbound",
                from_address=email.from_address,
                to_addresses=email.to_addresses,
                subject=email.subject,
                message_id=email.message_id,
                in_reply_to=None,
                spam_verdict=None,
                virus_verdict=None,
                spf_verdict=None,
                dkim_verdict=None,
                dmarc_verdict=None,
                raw_url=None,
                attachments=[],
            ),
        )
        await db.commit()
        return type(exc).__name__

    now = datetime.now(timezone.utc)
    written = await db.execute(
        update(Email)
        .where(*owned)
        .values(
            status="sent",
            provider_message_id=result.provider_message_id,
            sent_at=now,
        )
    )
    if not written.rowcount:  # type: ignore[attr-defined]
        await db.commit()
        logger.warning("email_id=%s lost its send claim", email.id)
        return None
    record_sent_event(
        db, email_id=email.id, organization_id=email.organization_id, occurred_at=now
    )
    # Attachment bookkeeping rides the same commit as the status update —
    # a crash between two separate commits here would leave an email marked
    # 'sent' with no EmailAttachment rows, which the GC worker would then
    # (incorrectly) reclaim as an unused upload.
    for row in attachment_rows:
        db.add(
            EmailAttachment(
                email_id=email.id,
                filename=row.filename,
                content_type=row.content_type,
                size_bytes=row.size_bytes,
                s3_key=row.s3_key,
            )
        )
        if isinstance(row, FileUpload) and row.first_used_at is None:
            # The database clock, like every other upload time.
            row.first_used_at = func.statement_timestamp()
    await db.commit()
    await db.refresh(email)

    if not billable:
        return None

    # Flat 1¢ per send regardless of recipient count.
    await _write_usage_event(
        organization_id=email.organization_id,
        units=1,
        ref=f"email:{email.id}",
    )
    return None


# --------------------------------------------------------------------------- #
# POST /emails
# --------------------------------------------------------------------------- #


@router.post(
    "",
    response_model=EmailResponse,
    status_code=http_status.HTTP_201_CREATED,
    responses={
        **merge_rate_limited_responses(
            RATE_LIMITED_RESPONSES, GENERAL_RATE_LIMITED_RESPONSES
        ),
        **FUNDS_RESPONSES,
        502: {
            "description": (
                "Email send failed: the provider rejected the send. The email "
                "is recorded with status 'failed'."
            )
        },
    },
)
async def create_email(
    body: EmailCreate,
    response: Response,
    request: Request,
    principal: Annotated[Principal, Depends(get_current_principal)],
    db: Annotated[AsyncSession, Depends(get_session)],
    email_provider: Annotated[EmailProvider, Depends(get_email_provider)],
    idem: Annotated[IdempotencyContext | None, Depends(idempotency_dep)] = None,
) -> EmailResponse:
    """Send an outbound email through SES.

    Sends synchronously. A 201 means SES accepted the message and the
    response status is 'sent'; no separate poll is needed for the happy path,
    though a bounce or complaint can still arrive later as a webhook or
    GET /v1/emails/{email_id}/events entry. If the send fails, the response is
    502 'email send failed' with no email body; the email is kept with status
    'failed' (GET /v1/emails?status=failed) and an email.send_failed event is
    emitted. Requires recipient_consent=true on the request body; Hail does
    not verify lawful basis to contact the recipient, the caller warrants it.
    """
    # Idempotency replay first — never re-send.
    if idem is not None and idem.is_replay:
        _, cached = replay_cached(idem, response, request, resource_prefix="/emails")
        return EmailResponse.model_validate(cached)

    # Consent attestation gate — reject before any Email row is created.
    try:
        enforce_consent(
            recipient_consent=body.recipient_consent,
            consent_source=body.consent_source,
            message_type=body.message_type,
        )
    except HTTPException as exc:
        raise await cache_failure(idem, exc) from None

    # Compliance gate — suppression list, velocity cap. Screens every
    # recipient (to/cc/bcc), not just `to`. Also before any Email row is
    # created, so a denial has no resource to clean up; the audit entry
    # below carries resource_id=None.
    all_recipients = list(body.to) + list(body.cc or []) + list(body.bcc or [])
    gate = await check_email_allowed(db, principal.organization_id, all_recipients)
    if not gate.allowed:
        actor_user_id, actor_kind = actor_of(principal)
        await write_audit_log(
            organization_id=principal.organization_id,
            api_key_id=principal.api_key_id,
            action="email.blocked",
            resource_type="email",
            resource_id=None,
            payload={
                "to": body.to,
                "cc": body.cc,
                "bcc": body.bcc,
                "reason": gate.reason,
                "checks": gate.checks,
            },
            actor_user_id=actor_user_id,
            actor_kind=actor_kind,
        )
        raise await cache_failure(
            idem,
            HTTPException(
                status_code=http_status.HTTP_403_FORBIDDEN,
                detail=gate.reason,
            ),
        )

    await require_funds(db, principal, idem, "email")
    # Same normalized set the compliance gate above screened (to+cc+bcc,
    # deduped) — every recipient counts toward the agent caps, not just
    # the first `to` address (a cc/bcc fan-out would otherwise defeat them).
    agent_recipients = list(
        dict.fromkeys(normalize_recipient(r) for r in all_recipients)
    )
    await require_agent_send_allowed(db, principal, "email", agent_recipients, idem)

    attachment_rows: list[FileUpload] = []
    if body.attachment_ids:
        # Only uploaded email attachments: a link not used yet, or a
        # verification document, is "not found" like any unknown id.
        stmt = select(FileUpload).where(
            FileUpload.id.in_(body.attachment_ids),
            FileUpload.organization_id == principal.organization_id,
            FileUpload.purpose == "email_attachment",
            FileUpload.uploaded_at.is_not(None),
        )
        attachment_rows = list((await db.execute(stmt)).scalars().all())
        found_ids = {row.id for row in attachment_rows}
        missing = [str(aid) for aid in body.attachment_ids if aid not in found_ids]
        if missing:
            raise await cache_failure(
                idem,
                HTTPException(
                    status_code=http_status.HTTP_404_NOT_FOUND,
                    detail=f"attachment(s) not found: {', '.join(missing)}",
                ),
            )
    # Aggregate per-send cap — body counts even with no attachments
    # (empty attachment_rows sums to 0), matching the documented
    # "body + all attachments combined, per send" behavior.
    total_bytes = sum(row.size_bytes for row in attachment_rows)
    total_bytes += len((body.body_text or "").encode("utf-8"))
    total_bytes += len((body.body_html or "").encode("utf-8"))
    if total_bytes > MAX_EMAIL_ATTACHMENT_BYTES:
        raise await cache_failure(
            idem,
            HTTPException(
                status_code=http_status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail=ATTACHMENT_TOO_LARGE_DETAIL,
            ),
        )

    try:
        sd = await resolve_sender(db, principal.organization_id, body.from_)
    except HTTPException as exc:
        raise await cache_failure(idem, exc) from None
    from_address = from_address_for(sd, body.from_)

    email = Email(
        organization_id=principal.organization_id,
        email_domain_id=sd.id,
        from_address=from_address,
        from_name=body.from_name,
        to_addresses=list(body.to),
        cc_addresses=list(body.cc) if body.cc else None,
        bcc_addresses=list(body.bcc) if body.bcc else None,
        reply_to=body.reply_to,
        subject=body.subject,
        body_text=body.body_text,
        body_html=body.body_html,
        status="queued",
        provider="ses",
        metadata_=dict(body.metadata),
    )
    db.add(email)
    await db.commit()
    await db.refresh(email)
    tag_outbound_email(email)

    actor_user_id, actor_kind = actor_of(principal)
    await write_audit_log(
        organization_id=principal.organization_id,
        api_key_id=principal.api_key_id,
        action="email.create",
        resource_type="email",
        resource_id=email.id,
        payload={
            "from": email.from_address,
            # What the recipient sees in the From header — audit must be
            # able to reconstruct it (display-name impersonation reviews).
            "from_name": email.from_name,
            "to": email.to_addresses,
            "cc": email.cc_addresses,
            "bcc": email.bcc_addresses,
            "subject": email.subject,
            "recipient_consent": body.recipient_consent,
            "consent_source": body.consent_source,
            "consent_obtained_at": isoformat_or_none(body.consent_obtained_at),
            "message_type": body.message_type,
            "compliance": gate.checks,
            "attachment_ids": [str(a) for a in (body.attachment_ids or [])],
        },
        actor_user_id=actor_user_id,
        actor_kind=actor_kind,
    )

    # Provider send — best-effort with status reconciliation. Synchronous
    # in v1: callers get back ``sent`` or ``failed`` on the response, no
    # background polling needed for the happy path.
    err = await deliver_email(
        db, email_provider, email, attachment_rows, message_type=body.message_type
    )
    if err is not None:
        actor_user_id, actor_kind = actor_of(principal)
        await write_audit_log(
            organization_id=principal.organization_id,
            api_key_id=principal.api_key_id,
            action="email.send_failed",
            resource_type="email",
            resource_id=email.id,
            payload={"end_reason": err},
            actor_user_id=actor_user_id,
            actor_kind=actor_kind,
        )
        if idem is not None:
            await idem.store(
                status_code=http_status.HTTP_502_BAD_GATEWAY,
                body={"detail": _SEND_FAILED_DETAIL},
            )
        raise HTTPException(
            status_code=http_status.HTTP_502_BAD_GATEWAY,
            detail=_SEND_FAILED_DETAIL,
        )

    response.headers["Location"] = f"{request_mount_prefix(request)}/emails/{email.id}"
    email_response = EmailResponse.model_validate(email)

    if idem is not None:
        await idem.store(
            status_code=http_status.HTTP_201_CREATED,
            body=email_response.model_dump(mode="json"),
        )

    return email_response


# --------------------------------------------------------------------------- #
# GET /emails/{id}/events
# --------------------------------------------------------------------------- #


_DEFAULT_EVENTS_LIMIT = 100
_MAX_EVENTS_LIMIT = 1000


@router.get(
    "/{email_id}/events",
    response_model=EmailEventListResponse,
)
async def list_email_events(
    email_id: UUID,
    principal: Annotated[Principal, Depends(get_current_principal)],
    db: Annotated[AsyncSession, Depends(get_session)],
    cursor: str | None = Query(default=None),
    limit: int = Query(default=_DEFAULT_EVENTS_LIMIT, ge=1, le=_MAX_EVENTS_LIMIT),
) -> EmailEventListResponse:
    """Chronological lifecycle events for one email (org-scoped).

    Cursor-paginated with the same forward-walk shape as ``GET /events``:
    strictly-greater on ``(occurred_at, id)``, ascending.
    """
    exists = (
        await db.execute(
            select(Email.id).where(
                Email.id == email_id,
                Email.organization_id == principal.organization_id,
            )
        )
    ).scalar_one_or_none()
    if exists is None:
        raise HTTPException(
            status_code=http_status.HTTP_404_NOT_FOUND,
            detail="email not found",
        )
    rows, next_cursor = await fetch_cursor_page(
        db,
        select(EmailEvent).where(EmailEvent.email_id == email_id),
        EmailEvent.occurred_at,
        EmailEvent.id,
        cursor=cursor,
        limit=limit,
    )

    return EmailEventListResponse(
        items=[EmailEventResponse.model_validate(e) for e in rows],
        next_cursor=next_cursor,
    )


# --------------------------------------------------------------------------- #
# GET /emails/stats
#
# MUST be registered above GET /{email_id} — FastAPI matches routes in
# registration order, and "stats" would otherwise be swallowed by the UUID
# path param and 422 on parse.
# --------------------------------------------------------------------------- #

_STATS_MAX_RANGE_DAYS = 92
_STATS_MAX_HOURLY_DAYS = 8

# One pass over the (organization_id, occurred_at) range: the extra
# ``(kind)`` grouping set yields window-level rows (bucket_start IS NULL)
# whose distinct counts are correct across buckets — summing per-bucket
# uniques would over-count an email that opened/clicked in more than one.
_STATS_SQL = text_sql("""
    SELECT
      date_trunc(:bucket, occurred_at) AS bucket_start,
      kind,
      count(*) AS total,
      count(DISTINCT email_id) AS unique_emails,
      count(*) FILTER (WHERE payload->>'hard' = 'true') AS hard
    FROM email_events
    WHERE organization_id = :org
      AND occurred_at >= :from_ts
      AND occurred_at < :to_ts
    GROUP BY GROUPING SETS ((date_trunc(:bucket, occurred_at), kind), (kind))
    """)


def _truncate(ts: datetime, bucket: str) -> datetime:
    if bucket == "hour":
        return ts.replace(minute=0, second=0, microsecond=0)
    return ts.replace(hour=0, minute=0, second=0, microsecond=0)


@router.get(
    "/stats",
    response_model=EmailStatsResponse,
)
async def get_email_stats(
    principal: Annotated[Principal, Depends(get_current_principal)],
    db: Annotated[AsyncSession, Depends(get_session)],
    from_: Annotated[datetime | None, Query(alias="from")] = None,
    to: Annotated[datetime | None, Query()] = None,
    bucket: Literal["hour", "day"] = Query(default="day"),
) -> EmailStatsResponse:
    """Aggregate send/delivery/open/click/bounce counts and rates over a range.

    Defaults to the last 7 days, bucketed by day. bucket=hour is limited to
    an 8-day range; any bucket size is limited to a 92-day range. Registered
    above GET /v1/emails/{email_id} so "stats" is not swallowed by the id path param.
    """
    to_ts = to or datetime.now(timezone.utc)
    from_ts = from_ or to_ts - timedelta(days=7)
    if from_ts.tzinfo is None or to_ts.tzinfo is None:
        raise unprocessable(
            "from/to must be timezone-aware ISO 8601", loc=["query", "from"]
        )
    # Normalize to UTC before any bucket math: Postgres date_trunc below runs
    # in session UTC, so Python-side truncation/stepping must match it. A
    # request expressed in another offset (spec-legal, e.g. +02:00) would
    # otherwise produce bucket keys shifted from the SQL rows, silently
    # zeroing every totals/series lookup.
    from_ts = from_ts.astimezone(timezone.utc)
    to_ts = to_ts.astimezone(timezone.utc)
    if from_ts >= to_ts:
        raise unprocessable("'from' must be before 'to'", loc=["query", "from"])
    span = to_ts - from_ts
    if span > timedelta(days=_STATS_MAX_RANGE_DAYS):
        raise unprocessable(
            f"range exceeds {_STATS_MAX_RANGE_DAYS} days", loc=["query", "to"]
        )
    if bucket == "hour" and span > timedelta(days=_STATS_MAX_HOURLY_DAYS):
        raise unprocessable(
            f"bucket=hour limited to {_STATS_MAX_HOURLY_DAYS} days",
            loc=["query", "bucket"],
        )

    rows = (
        await db.execute(
            _STATS_SQL,
            {
                "bucket": bucket,
                "org": principal.organization_id,
                "from_ts": from_ts,
                "to_ts": to_ts,
            },
        )
    ).all()

    step = timedelta(hours=1) if bucket == "hour" else timedelta(days=1)
    start = _truncate(from_ts, bucket)
    buckets: dict[datetime, EmailStatsBucket] = {}
    cur = start
    while cur < to_ts:
        buckets[cur] = EmailStatsBucket(bucket_start=cur)
        cur += step

    totals = EmailStatsCounts()
    for bucket_start, kind, total, unique_emails, hard in rows:
        # NULL bucket_start marks the window-level grouping set → totals.
        b = totals if bucket_start is None else buckets.get(bucket_start)
        if b is None:  # bucket before the truncated start edge
            continue
        setattr(b, kind, getattr(b, kind) + total)
        if kind == "opened":
            b.unique_opened += unique_emails
        elif kind == "clicked":
            b.unique_clicked += unique_emails
        elif kind == "bounced":
            b.bounced_hard += hard

    rates = EmailStatsRates()
    if totals.sent:
        rates.delivery = totals.delivered / totals.sent
        rates.bounce = totals.bounced_hard / totals.sent
        rates.complaint = totals.complained / totals.sent
        rates.open = totals.unique_opened / totals.sent
        rates.click = totals.unique_clicked / totals.sent

    return EmailStatsResponse(
        from_ts=from_ts,
        to_ts=to_ts,
        bucket=bucket,
        totals=totals,
        rates=rates,
        series=list(buckets.values()),  # inserted in ascending bucket order
    )


# --------------------------------------------------------------------------- #
# GET /emails/suppressions, DELETE /emails/suppressions/{address}
#
# MUST be registered above GET /{email_id}, for the same reason as /stats.
# --------------------------------------------------------------------------- #


@router.get(
    "/suppressions",
    response_model=SuppressionListResponse,
)
async def list_email_suppressions(
    principal: Annotated[Principal, Depends(get_current_principal)],
    db: Annotated[AsyncSession, Depends(get_session)],
    cursor: str | None = Query(default=None),
    limit: int = Query(default=_DEFAULT_LIST_LIMIT, ge=1, le=_MAX_LIST_LIMIT),
) -> SuppressionListResponse:
    """List email addresses suppressed from receiving mail, newest first.

    Cursor-paginated. A suppressed address blocks POST /v1/emails sends to it
    with a 403 until removed via DELETE /v1/emails/suppressions/{address}.
    """
    return await list_channel_suppressions(
        db,
        organization_id=principal.organization_id,
        channel="email",
        cursor=cursor,
        limit=limit,
    )


@router.delete(
    "/suppressions/{address}",
    status_code=http_status.HTTP_204_NO_CONTENT,
)
async def delete_email_suppression(
    address: str,
    principal: Annotated[Principal, Depends(get_current_principal)],
    db: Annotated[AsyncSession, Depends(get_session)],
) -> None:
    """Remove one address from the email suppression list, re-allowing sends to it.

    The address match ignores case. Does not itself constitute renewed
    consent: the caller is responsible for having a lawful basis (e.g. a
    fresh opt-in) before sending again. Returns 404 if the address was not
    suppressed.
    """
    await delete_channel_suppression(
        db,
        organization_id=principal.organization_id,
        recipient=address,
        channel="email",
    )


# --------------------------------------------------------------------------- #
# GET /emails/{id}
# --------------------------------------------------------------------------- #


@router.get(
    "/{email_id}",
    response_model=EmailResponse,
)
async def get_email(
    email_id: UUID,
    principal: Annotated[Principal, Depends(get_current_principal)],
    db: Annotated[AsyncSession, Depends(get_session)],
) -> EmailResponse:
    """Fetch one email by id, including attachments and last event time.

    Org-scoped: returns 404 for an email belonging to a different
    organization. For an inbound email with a stored raw MIME, raw_url
    points at GET /v1/emails/{email_id}/raw.
    """
    last_event_at = (
        select(func.max(EmailEvent.occurred_at))
        .where(EmailEvent.email_id == Email.id)
        .scalar_subquery()
    )
    stmt = select(Email, last_event_at).where(
        Email.id == email_id,
        Email.organization_id == principal.organization_id,
    )
    row = (await db.execute(stmt)).one_or_none()
    if row is None:
        raise HTTPException(
            status_code=http_status.HTTP_404_NOT_FOUND,
            detail="email not found",
        )
    email, last_event = row
    resp = EmailResponse.model_validate(email)
    resp.last_event_at = last_event
    if email.email_inbox_id is not None:
        inbox = await db.get(EmailInbox, email.email_inbox_id)
        sd = await db.get(EmailDomain, email.email_domain_id)
        ref = inbox_ref(sd, inbox) if sd is not None else None
        resp.email_inbox = EmailInboxRef.model_validate(ref) if ref else None
    # Built from the public API URL, not request.base_url: the MCP server and
    # the voicebot reach the API at http://api:8080, and a URL on that host
    # is useless to their callers.
    base = join_url(settings.hail_api_url, "v1")
    if email.raw_s3_key:
        resp.raw_url = join_url(base, f"emails/{email.id}/raw")
    att_rows = (
        (
            await db.execute(
                select(EmailAttachment).where(EmailAttachment.email_id == email.id)
            )
        )
        .scalars()
        .all()
    )
    resp.attachments = [
        EmailAttachmentResponse(
            id=a.id,
            filename=a.filename,
            content_type=a.content_type,
            size_bytes=a.size_bytes,
            content_id=a.content_id,
            url=join_url(base, f"emails/{email.id}/attachments/{a.id}"),
        )
        for a in att_rows
    ]
    return resp


# --------------------------------------------------------------------------- #
# GET /emails
# --------------------------------------------------------------------------- #


@router.get("/{email_id}/raw")
async def get_email_raw(
    email_id: UUID,
    principal: Annotated[Principal, Depends(get_current_principal)],
    db: Annotated[AsyncSession, Depends(get_session)],
    s3: Annotated[S3MailClient, Depends(get_s3_mail)],
) -> Response:
    """302 → presigned S3 URL for the raw inbound MIME (404 for outbound)."""
    stmt = select(Email).where(
        Email.id == email_id,
        Email.organization_id == principal.organization_id,
    )
    email = (await db.execute(stmt)).scalar_one_or_none()
    if email is None or email.direction != "inbound" or not email.raw_s3_key:
        raise HTTPException(
            status_code=http_status.HTTP_404_NOT_FOUND,
            detail="raw MIME not available",
        )
    url = await s3.presign_get(email.raw_s3_key, ttl_seconds=300)
    return RedirectResponse(url=url, status_code=http_status.HTTP_302_FOUND)


@router.get(
    "/{email_id}/attachments/{attachment_id}",
)
async def get_email_attachment(
    email_id: UUID,
    attachment_id: UUID,
    principal: Annotated[Principal, Depends(get_current_principal)],
    db: Annotated[AsyncSession, Depends(get_session)],
    s3: Annotated[S3MailClient, Depends(get_s3_mail)],
) -> Response:
    """302 → presigned S3 URL for one attachment."""
    stmt = (
        select(EmailAttachment)
        .join(Email, Email.id == EmailAttachment.email_id)
        .where(EmailAttachment.id == attachment_id)
        .where(Email.id == email_id)
        .where(Email.organization_id == principal.organization_id)
    )
    att = (await db.execute(stmt)).scalar_one_or_none()
    if att is None:
        raise HTTPException(
            status_code=http_status.HTTP_404_NOT_FOUND,
            detail="attachment not found",
        )
    url = await s3.presign_get(att.s3_key, ttl_seconds=300)
    return RedirectResponse(url=url, status_code=http_status.HTTP_302_FOUND)


@router.get(
    "",
    response_model=EmailListResponse,
)
async def list_emails(
    principal: Annotated[Principal, Depends(get_current_principal)],
    db: Annotated[AsyncSession, Depends(get_session)],
    cursor: str | None = Query(default=None),
    limit: int = Query(default=_DEFAULT_LIST_LIMIT, ge=1, le=_MAX_LIST_LIMIT),
    status: EmailStatus | None = Query(default=None),
    direction: Literal["outbound", "inbound"] | None = Query(default=None),
) -> EmailListResponse:
    """List emails for the caller's organization, newest first.

    Cursor-paginated: pass the returned next_cursor to fetch the next page;
    a null next_cursor means there are no more results. Filter by status or
    direction (outbound/inbound). List entries omit body_text/body_html —
    fetch GET /v1/emails/{email_id} for the full body.
    """
    stmt = (
        select(Email)
        .options(defer(Email.body_text), defer(Email.body_html))
        .where(Email.organization_id == principal.organization_id)
    )
    if status is not None:
        stmt = stmt.where(Email.status == status)
    if direction is not None:
        stmt = stmt.where(Email.direction == direction)
    rows, next_cursor = await fetch_cursor_page(
        db,
        stmt,
        Email.created_at,
        Email.id,
        cursor=cursor,
        limit=limit,
        newest_first=True,
    )

    return EmailListResponse(
        items=[EmailSummary.model_validate(e) for e in rows],
        next_cursor=next_cursor,
    )


__all__ = ["deliver_email", "resolve_sender", "router"]
