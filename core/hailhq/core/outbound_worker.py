"""Background sender for ingest-queued forward emails.

``enqueue_outbound_forward`` (api/) writes Email rows with
``status='queued'`` and ``metadata.forwarded_from`` set. This worker is
the only consumer: it claims those rows with ``FOR UPDATE SKIP LOCKED``,
re-attaches the inbound row's attachments from S3, sends via the
EmailProvider (headers ride the SESv2 Raw/Headers path), and marks each
row ``sent`` or ``failed``.

Scope guard: rows WITHOUT ``metadata.forwarded_from`` (or
``metadata.system_kind`` — Hail's own confirm/notice mail, see
``hailhq.core.system_email``) are direct ``POST /emails`` rows, sent
synchronously inline by the route between its own commit and status
update — the filter below must never claim them or mail double-sends.

Single attempt per row (no retry ladder, absent a crash between send
and commit — which re-queues at most the one in-flight row): a forward
is best-effort relay; the inbound row and raw MIME survive in S3 for
manual replay. Transient S3 fetch failures are the one exception — the
row stays queued (no send was attempted) and the next tick retries.

Funds: ingest checks the balance before it queues a forward, but the balance
can reach zero before this worker sends it. So a billed forward is checked
again here, with the same ``funds_check`` the ingest uses. Unfunded: the row
is failed with ``end_reason='insufficient_funds'``, nothing is sent or
metered, and ``insufficient_funds`` is added to the inbound row's
``metadata.suppressed_reasons`` (the key the ingest check writes), with one
``email.received.suppressed`` event. System mail is never billed and skips
the check.

Suspension: a workspace's forward is failed with
``end_reason='email_suspended'`` while its email is suspended
(``channel_suspensions``), as every other email it sends is refused by
``check_email_allowed``. Failed, not left queued: a suspension has no set
end, and a queued row would be sent the moment it is lifted. Like an
unfunded forward, ``email_suspended`` is added to the inbound row's
``suppressed_reasons`` with one ``email.received.suppressed`` event. Hail's
own system mail is not the workspace's send and goes out.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from typing import Any, Protocol
from uuid import UUID

from hailhq.core.agent_caps import agent_outbound_halted
from hailhq.core.billing import INSUFFICIENT_FUNDS, FundsCheck
from hailhq.core.compliance_gate import check_channel_suspended
from hailhq.core.email_delivery_events import record_sent_event
from hailhq.core.models import Email, EmailAttachment, EmailDomain
from hailhq.core.providers.email.base import EmailProvider, ProviderAttachment
from hailhq.core.s3_mail import S3MailClient
from hailhq.core.telemetry import operation, telemetry_enabled
from hailhq.core.telemetry_identity import (
    db_queue_poll,
    identity_scope,
    resolve_identity,
    tag_outbound_email,
)
from hailhq.core.webhook_fanout import (
    build_suppressed_event_data,
    fanout_email_event,
)
from sqlalchemy import Row, cast, func, literal_column, not_, or_, select, update
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.ext.asyncio import AsyncSession

logger = logging.getLogger(__name__)

POLL_BATCH = 20

SessionFactory = Callable[[], "asynccontextmanager[AsyncSession]"]


class UsageCallback(Protocol):
    """Called once per delivered forward so the API layer can meter it.

    Core stays billing-semantics-agnostic — channel, units, and ledger ref are
    the api wiring's business; core only reports "this row was sent" and which
    org/row it was. The keyword-only signature is the actual contract, so a
    mismatched callback is a type error here rather than a runtime AttributeError.
    """

    async def __call__(
        self, *, organization_id: UUID, forward_email_id: UUID
    ) -> None: ...


# The end reason of a forward failed while the workspace's email is suspended.
EMAIL_SUSPENDED = "email_suspended"


def _billable(row: Email) -> bool:
    """System mail is Hail's own, never billed to the tenant."""
    return (row.metadata_ or {}).get("system_kind") is None


def _is_missing_object_error(exc: Exception) -> bool:
    """True when S3 says the object is permanently gone (NoSuchKey/404)."""
    code = getattr(exc, "response", {}).get("Error", {}).get("Code", "")
    return code in {"NoSuchKey", "404", "NotFound"}


class OutboundForwardWorker:
    def __init__(
        self,
        *,
        session_factory: SessionFactory,
        provider_factory: Callable[[], EmailProvider],
        s3_factory: Callable[[], S3MailClient],
        usage_callback: UsageCallback | None = None,
        funds_check: FundsCheck | None = None,
        poll_interval: float = 1.0,
    ) -> None:
        self._session_factory = session_factory
        self._provider_factory = provider_factory
        self._s3_factory = s3_factory
        self._usage_callback = usage_callback
        self._funds_check = funds_check
        self._provider: EmailProvider | None = None
        self._s3: S3MailClient | None = None
        self._poll_interval = poll_interval
        self._stop = asyncio.Event()

    def _get_provider(self) -> EmailProvider:
        if self._provider is None:
            self._provider = self._provider_factory()
        return self._provider

    def _get_s3(self) -> S3MailClient:
        if self._s3 is None:
            self._s3 = self._s3_factory()
        return self._s3

    async def run_forever(self) -> None:
        """Drive ``tick()`` until ``stop()`` is called."""
        while not self._stop.is_set():
            try:
                processed = await self.tick()
            except Exception:  # pragma: no cover — defensive; logged + retried
                logger.exception("outbound forward worker tick failed")
                processed = 0
            if not processed:
                try:
                    await asyncio.wait_for(
                        self._stop.wait(), timeout=self._poll_interval
                    )
                except asyncio.TimeoutError:
                    pass

    async def stop(self) -> None:
        self._stop.set()

    async def tick(self) -> int:
        """Send queued forwards, one row per transaction.

        Claiming a single row per transaction keeps the duplicate-send
        crash window to one in-flight send (irreducible without provider
        idempotency) and stays safe under multiple API replicas — a batch
        claim would release sibling row locks on each commit.
        """
        processed = 0
        while processed < POLL_BATCH:
            async with self._session_factory() as session:
                stmt = (
                    select(Email)
                    .where(Email.status == "queued")
                    .where(Email.direction == "outbound")
                    # Forwards, plus Hail's own system mail (forward-target
                    # confirm links, complaint notices) which queues the same
                    # way — see hailhq.core.system_email.
                    .where(
                        or_(
                            Email.metadata_["forwarded_from"].astext.isnot(None),
                            Email.metadata_["system_kind"].astext.isnot(None),
                        )
                    )
                    .order_by(Email.created_at.asc())
                    .limit(1)
                    .with_for_update(skip_locked=True)
                )
                # Skip traces for the queue check and its connection checkout.
                with db_queue_poll():
                    row = (await session.execute(stmt)).scalar_one_or_none()
                if row is None:
                    return processed
                outcome = await self._send_one(session, row)
                # Read the ids we need to meter with before commit, so the meter
                # never depends on the row staying loaded post-commit (a session
                # factory with expire_on_commit would otherwise re-fetch them).
                forward_org_id = row.organization_id
                forward_email_id = row.id
                billable = _billable(row)
                await session.commit()
            if outcome == "deferred":
                # Transient infra failure (S3) — stop the tick; retry next poll.
                return processed
            if outcome == "sent" and billable:
                # Meter the delivered forward as a billable outbound send. Only
                # after commit, so we never bill mail that didn't durably send.
                await self._meter_forward(forward_org_id, forward_email_id)
            processed += 1
        return processed

    async def _meter_forward(
        self, organization_id: UUID, forward_email_id: UUID
    ) -> None:
        """Report one delivered forward to the usage callback, best-effort.

        Metering must never break delivery: the row is already committed
        ``sent`` here, so a callback failure just drops one meter (logged) — it
        cannot re-send the mail or roll anything back.
        """
        if self._usage_callback is None:
            return
        try:
            await self._usage_callback(
                organization_id=organization_id,
                forward_email_id=forward_email_id,
            )
        except (
            Exception
        ):  # metering is best-effort; a dropped meter must not break delivery
            logger.warning(
                "forward usage meter failed for email_id=%s",
                forward_email_id,
                exc_info=True,
            )

    async def _send_one(self, session: AsyncSession, row: Email) -> str:
        identity = {}
        if telemetry_enabled():
            identity = await resolve_identity(
                session, row.organization_id, actor_kind="system"
            )
        with identity_scope(identity), operation(
            "email.forward",
            email_id=str(row.id),
            organization_id=str(row.organization_id),
        ) as span:
            tag_outbound_email(row)
            outcome = await self._send_one_impl(session, row)
            if span is not None:
                span.set_attribute("outcome", outcome)
            return outcome

    async def _send_one_impl(self, session: AsyncSession, row: Email) -> str:
        """Attempt one forward. Returns ``"sent" | "failed" | "deferred"``.

        ``deferred`` means a transient infra failure before any send was
        attempted — the row is left ``queued`` for the next tick.
        """
        meta: dict[str, Any] = row.metadata_ or {}
        headers: dict[str, str] = meta.get("forward_headers") or {}
        now = datetime.now(timezone.utc)

        inbound_id = meta.get("forwarded_from")
        try:
            inbound_uuid = UUID(inbound_id) if inbound_id else None
        except (ValueError, TypeError) as exc:
            row.status = "failed"
            row.end_reason = type(exc).__name__
            row.failed_at = now
            return "failed"

        # Emergency kill switch covers forwarded mail too: an agent-origin org
        # whose outbound is disabled must not relay forwards on shared sender
        # domains. Defer (leave queued) rather than fail — forwards resume when
        # an operator clears the switch. (Per-workspace velocity caps do NOT
        # apply here: a forward is inbound-triggered, not agent-initiated.)
        if await agent_outbound_halted(session, row.organization_id):
            logger.info(
                "agent outbound kill switch on; deferring forward email_id=%s org=%s",
                row.id,
                row.organization_id,
            )
            return "deferred"

        # The workspace's email is suspended: its forwards stop like its
        # other email. System mail is Hail's own and still goes out.
        if _billable(row) and await check_channel_suspended(
            session, row.organization_id, "email"
        ):
            row.status = "failed"
            row.end_reason = EMAIL_SUSPENDED
            row.failed_at = now
            if inbound_uuid is not None:
                await _record_suppressed(
                    session, inbound_uuid, row.organization_id, EMAIL_SUSPENDED
                )
            return "failed"

        # Same rule as ingest: billed mail needs a positive balance. System
        # mail (no tenant charge) skips the check.
        if (
            _billable(row)
            and self._funds_check is not None
            and not await self._funds_check(session, row.organization_id)
        ):
            row.status = "failed"
            row.end_reason = INSUFFICIENT_FUNDS
            row.failed_at = now
            if inbound_uuid is not None:
                await _record_suppressed(
                    session, inbound_uuid, row.organization_id, INSUFFICIENT_FUNDS
                )
            return "failed"

        try:
            attachments = await self._load_attachments(session, inbound_uuid)
        except Exception as exc:
            if _is_missing_object_error(exc):
                # The attachment object is gone for good — fail the row.
                row.status = "failed"
                row.end_reason = type(exc).__name__
                row.failed_at = now
                return "failed"
            # Transient infra failure (S3 down): leave the row queued and
            # let the next tick retry — no send was attempted.
            logger.warning(
                "attachment fetch failed for email_id=%s; deferring",
                row.id,
                exc_info=True,
            )
            return "deferred"

        try:
            result = await self._get_provider().send_email(
                from_address=row.from_address,
                # NULL on every forward row today, but forward what the row
                # carries so a stored display name never silently drops off
                # the wire message.
                from_name=row.from_name,
                to_addresses=row.to_addresses,
                subject=row.subject,
                body_text=row.body_text,
                body_html=row.body_html,
                cc=row.cc_addresses,
                bcc=row.bcc_addresses,
                reply_to=row.reply_to,
                headers=headers,
                attachments=attachments or None,
                organization_id=row.organization_id,
            )
        except Exception as exc:
            logger.warning("forward send failed for email_id=%s", row.id, exc_info=True)
            row.status = "failed"
            row.end_reason = type(exc).__name__
            row.failed_at = now
            return "failed"
        row.status = "sent"
        row.provider_message_id = result.provider_message_id
        row.sent_at = now
        record_sent_event(
            session,
            email_id=row.id,
            organization_id=row.organization_id,
            occurred_at=now,
        )
        return "sent"

    async def _load_attachments(
        self, session: AsyncSession, inbound_uuid: UUID | None
    ) -> list[ProviderAttachment]:
        if inbound_uuid is None:
            return []
        atts = (
            (
                await session.execute(
                    select(EmailAttachment).where(
                        EmailAttachment.email_id == inbound_uuid
                    )
                )
            )
            .scalars()
            .all()
        )
        out: list[ProviderAttachment] = []
        for att in atts:
            payload = await self._get_s3().fetch_raw(att.s3_key)
            out.append(
                ProviderAttachment(
                    filename=att.filename,
                    content_type=att.content_type,
                    payload=payload,
                )
            )
        return out


async def _record_suppressed(
    session: AsyncSession, inbound_id: UUID, organization_id: UUID, reason: str
) -> None:
    """Stamp and announce a send-time ``reason`` (``insufficient_funds``,
    ``email_suspended``), best effort.

    The stamp and the webhook each run in their own savepoint: if one fails,
    only it rolls back (logged), and the forward row is still failed, so one
    bad row never blocks the queue behind it.
    """
    try:
        async with session.begin_nested():
            stamped = await _stamp_suppressed(
                session, inbound_id, organization_id, reason
            )
    except Exception:
        logger.warning(
            "%s stamp failed for inbound email_id=%s",
            reason,
            inbound_id,
            exc_info=True,
        )
        return
    if stamped is None:
        # Already stamped by another forward row of this mail (or no row).
        return
    try:
        async with session.begin_nested():
            await _fanout_suppressed(
                session, inbound_id, organization_id, stamped, reason
            )
    except Exception:
        logger.warning(
            "%s webhook failed for inbound email_id=%s",
            reason,
            inbound_id,
            exc_info=True,
        )


async def _stamp_suppressed(
    session: AsyncSession, inbound_id: UUID, organization_id: UUID, reason: str
) -> Row[Any] | None:
    """Add ``reason`` to the inbound row's ``suppressed_reasons``.

    Appends in SQL, so reasons the ingest already wrote stay. Returns the
    inbound row's event fields, or None when nothing changed: two forward
    rows of one mail list the reason once and fire one event.
    """
    # A JSON null in the key reads as "no reasons yet".
    current = func.nullif(
        Email.metadata_["suppressed_reasons"], literal_column("'null'::jsonb")
    )
    reasons = func.coalesce(current, cast([], JSONB))
    return (
        await session.execute(
            update(Email)
            .where(Email.id == inbound_id)
            .where(Email.organization_id == organization_id)
            .where(not_(reasons.bool_op("?")(reason)))
            .values(
                metadata_=func.coalesce(Email.metadata_, cast({}, JSONB)).op("||")(
                    func.jsonb_build_object(
                        "suppressed_reasons",
                        reasons.op("||")(cast([reason], JSONB)),
                    )
                )
            )
            .returning(
                Email.email_domain_id,
                Email.from_address,
                Email.to_addresses,
                Email.subject,
                Email.message_id,
            )
        )
    ).first()


async def _fanout_suppressed(
    session: AsyncSession,
    inbound_id: UUID,
    organization_id: UUID,
    stamped: Row[Any],
    reason: str,
) -> None:
    """Fire the ``email.received.suppressed`` event the ingest check fires."""
    domain_name = (
        await session.scalar(
            select(EmailDomain.domain).where(EmailDomain.id == stamped.email_domain_id)
        )
        if stamped.email_domain_id
        else None
    )
    await fanout_email_event(
        session,
        organization_id=organization_id,
        email_domain_id=stamped.email_domain_id,
        event_type="email.received.suppressed",
        event_id=inbound_id,
        data=build_suppressed_event_data(
            email_id=str(inbound_id),
            email_domain=domain_name,
            from_address=stamped.from_address,
            to_addresses=list(stamped.to_addresses or []),
            subject=stamped.subject or "",
            message_id=stamped.message_id,
            reason=reason,
        ),
    )


__all__ = ["OutboundForwardWorker"]
