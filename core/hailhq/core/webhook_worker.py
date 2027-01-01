"""Background webhook delivery worker.

A single asyncio task in the API service polls pending deliveries,
claims them with ``SELECT ... FOR UPDATE SKIP LOCKED``, POSTs via the
injected ``http_post`` callable, and updates each row's status. After
the last retry slot, a delivery is marked ``dead`` and its owning
subscription's ``consecutive_failures`` counter ticks — at 50 the
subscription auto-disables.

The worker doesn't mint payloads — Phase 8's fan-out service writes
``webhook_deliveries`` rows with payload + target already chosen. The
worker only delivers.

Secrets aren't stored as plaintext in the DB. They're Fernet-encrypted
at rest (see ``hailhq.core.secret_cipher``); the worker reads the
ciphertext off the subscription/domain row and decrypts it via the
injected ``decrypt`` callable on each delivery. This survives restarts
and works across processes — no in-process cache to go cold.
"""

from __future__ import annotations

import asyncio
import base64
import binascii
import html
import json
import logging
from collections.abc import Awaitable, Callable
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from typing import Any
from uuid import UUID

from hailhq.core.http_post import describe_send_error
from hailhq.core.models import Call, WebhookDelivery, WebhookSubscription
from hailhq.core.schemas import TRANSCRIPT_ERASED_META
from hailhq.core.telemetry import operation, telemetry_enabled
from hailhq.core.telemetry_identity import (
    db_queue_poll,
    identity_scope,
    resolve_identity,
    set_identity,
)
from hailhq.core.webhook_events import WebhookEventType
from hailhq.core.webhooks import build_event_payload, next_attempt_delay, sign_payload
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

logger = logging.getLogger(__name__)

MAX_CONSECUTIVE_FAILURES = 50
RESPONSE_BODY_CAP = 4096
DEFAULT_CONCURRENCY = 32
POLL_BATCH = 100

HttpPostFn = Callable[[str, bytes, dict[str, str]], Awaitable[tuple[int, str]]]
SessionFactory = Callable[[], "asynccontextmanager[AsyncSession]"]


def _next_delivery_state(
    delivery: WebhookDelivery, *, ok: bool
) -> tuple[str, datetime | None, int]:
    """Compute the new (status, next_attempt_at, attempt) for a delivery row."""
    attempt = delivery.attempt + 1
    if ok:
        return "succeeded", None, attempt
    delay = next_attempt_delay(delivery.attempt + 1)
    if delay is None:
        return "dead", None, attempt
    return (
        "pending",
        datetime.now(timezone.utc) + timedelta(seconds=delay),
        attempt,
    )


# Shorter fragments match ordinary response text, so redacting them would
# corrupt the stored body without hiding a real secret.
_MIN_REDACTED_FRAGMENT = 8

# Characters JSON encoders write as \u escapes by default. Base64 credentials
# often hold "=" and "+", so the Gson and .NET forms matter.
_UNICODE_ESCAPES = (
    ("<>&", "\\u{:04x}"),  # Go encoding/json
    ("<>&='", "\\u{:04x}"),  # Gson
    ("<>&'+`\"", "\\u{:04X}"),  # .NET System.Text.Json
)


def _reflected_credentials(authorization: str) -> list[str]:
    """The full header plus its credential forms a receiver may echo back."""
    found = [authorization]
    parts = authorization.split(None, 1)
    if len(parts) == 2:
        found.append(parts[1])
        if parts[0].lower() == "basic":
            try:
                decoded = base64.b64decode(parts[1], validate=True).decode()
            except (binascii.Error, UnicodeDecodeError):
                decoded = ""
            found += [decoded, decoded.partition(":")[2]]
    # A receiver that echoes headers as JSON escapes quotes and backslashes,
    # and some encoders (PHP's json_encode) also write "/" as \/.
    for credential in list(found):
        escaped = json.dumps(credential)[1:-1]
        found += [escaped, escaped.replace("/", "\\/"), html.escape(credential)]
        # Other encoders write some characters as \u escapes (see table).
        for chars, form in _UNICODE_ESCAPES:
            found.append(
                "".join(
                    form.format(ord(c)) if c in chars else json.dumps(c)[1:-1]
                    for c in credential
                )
            )
    # Longest first, so a shorter fragment never splits a longer match.
    return sorted(
        {c for c in found if len(c) >= _MIN_REDACTED_FRAGMENT} | {authorization},
        key=len,
        reverse=True,
    )


def redact_credentials(text: str | None, authorization: str) -> str | None:
    """Replace every form of ``authorization`` a receiver may echo back."""
    if not authorization or not text:
        return text
    for credential in _reflected_credentials(authorization):
        text = text.replace(credential, "[redacted]")
    return text


class WebhookWorker:
    def __init__(
        self,
        *,
        session_factory: SessionFactory,
        http_post: HttpPostFn,
        decrypt: Callable[[str], str],
        concurrency: int = DEFAULT_CONCURRENCY,
        poll_interval: float = 1.0,
    ) -> None:
        self._session_factory = session_factory
        self._http_post = http_post
        self._decrypt = decrypt
        self._sem = asyncio.Semaphore(concurrency)
        self._poll_interval = poll_interval
        self._stop = asyncio.Event()

    async def run_forever(self) -> None:
        """Drive ``tick()`` until ``stop()`` is called."""
        while not self._stop.is_set():
            try:
                processed = await self.tick()
            except Exception:  # pragma: no cover
                logger.exception("webhook worker tick failed")
                processed = 0
            if not processed:
                try:
                    await asyncio.wait_for(
                        self._stop.wait(), timeout=self._poll_interval
                    )
                except asyncio.TimeoutError:
                    pass

    async def tick(self) -> int:
        """Claim and dispatch one batch. Returns the number claimed."""
        # Skip traces for the queue check, which runs every second when idle.
        with db_queue_poll():
            async with self._session_factory() as session:
                claimed = await self._claim_batch(session)
        if not claimed:
            return 0
        tasks: list[asyncio.Task] = []
        for delivery_id in claimed:
            await self._sem.acquire()
            tasks.append(asyncio.create_task(self._deliver(delivery_id)))
        await asyncio.gather(*tasks, return_exceptions=True)
        return len(claimed)

    async def stop(self) -> None:
        self._stop.set()

    async def _claim_batch(self, db: AsyncSession) -> list[UUID]:
        stmt = (
            select(WebhookDelivery)
            .join(
                WebhookSubscription,
                WebhookSubscription.id == WebhookDelivery.subscription_id,
            )
            .where(WebhookSubscription.status == "active")
            .where(WebhookDelivery.status == "pending")
            .where(WebhookDelivery.next_attempt_at <= datetime.now(timezone.utc))
            .order_by(WebhookDelivery.next_attempt_at.asc())
            .limit(POLL_BATCH)
            .with_for_update(skip_locked=True, of=WebhookDelivery)
        )
        rows = list((await db.execute(stmt)).scalars().all())
        if not rows:
            return []
        # Defer next_attempt_at so other workers don't re-claim while
        # we're POSTing. SKIP LOCKED handles within-tx contention; this
        # handles cross-tx.
        deferred = datetime.now(timezone.utc) + timedelta(minutes=10)
        ids = [r.id for r in rows]
        for rid in ids:
            await db.execute(
                update(WebhookDelivery)
                .where(WebhookDelivery.id == rid)
                .values(next_attempt_at=deferred)
            )
        await db.commit()
        return ids

    async def _deliver(self, delivery_id: UUID) -> None:
        with identity_scope({}), operation(
            "webhook.deliver", delivery_id=str(delivery_id)
        ):
            await self._deliver_one(delivery_id)

    async def _deliver_one(self, delivery_id: UUID) -> None:
        try:
            async with self._session_factory() as session:
                row = (
                    await session.execute(
                        select(WebhookDelivery).where(WebhookDelivery.id == delivery_id)
                    )
                ).scalar_one()
                if row.status != "pending":
                    # Ended since the claim (a call's summary delivery ends
                    # when the call's transcript is cleared): nothing to send.
                    return
                if await self._call_was_cleared(session, row):
                    # Its stored payload no longer holds the summary. The
                    # redeliver route refuses such a delivery; this is the
                    # second line: it is never posted with nothing in it.
                    await session.execute(
                        update(WebhookDelivery)
                        .where(WebhookDelivery.id == row.id)
                        .values(status="dead")
                    )
                    await session.commit()
                    return

                if telemetry_enabled():
                    org_id = row.payload.get("organization_id")
                    if org_id:
                        try:
                            org_uuid = UUID(str(org_id))
                        except (ValueError, TypeError):
                            org_uuid = None
                        if org_uuid is not None:
                            set_identity(
                                await resolve_identity(
                                    session, org_uuid, actor_kind="system"
                                )
                            )
                resolved = await self._resolve_target_url(session, row)
                if resolved is None:
                    # A subscription can be paused after we claim its delivery.
                    # No HTTP attempt happened: preserve the last response and
                    # retry budget so the pending event can resume later.
                    return
                target_url, secret_encrypted, authorization_encrypted = resolved

                try:
                    secret = self._decrypt(secret_encrypted)
                    authorization = (
                        self._decrypt(authorization_encrypted)
                        if authorization_encrypted
                        else ""
                    )
                except Exception:
                    await self._record_failure(
                        session, row, None, "secret decrypt failed"
                    )
                    return

                try:
                    org_id = row.payload["organization_id"]
                    event_data = row.payload["data"]
                except (KeyError, TypeError):
                    await self._record_failure(session, row, None, "malformed payload")
                    return
                body = build_event_payload(
                    delivery_id=row.id,
                    event_type=row.event_type,
                    organization_id=org_id,
                    data=event_data,
                    created_at=row.created_at,
                )
                sig = sign_payload(body, secret)
                headers = {
                    "Content-Type": "application/json",
                    "X-Hail-Signature": sig,
                    "X-Hail-Event": row.event_type,
                    "X-Hail-Delivery": str(row.id),
                    "X-Hail-Subscription": str(row.subscription_id),
                }
                if row.email_domain_id:
                    headers["X-Hail-Email-Domain"] = str(row.email_domain_id)
                if authorization:
                    headers["Authorization"] = authorization

            # The session above has ended, so a slow customer server holds no
            # pooled connection. The claim's deferral keeps the row ours.
            try:
                status, resp_body = await self._http_post(target_url, body, headers)
            except Exception as exc:
                # The type only: the message can hold the receiver key.
                logger.warning(
                    "webhook send failed: %s",
                    type(exc).__name__,
                    extra={"delivery_id": str(delivery_id)},
                )
                status, resp_body = None, describe_send_error(exc)

            # A receiver or HTTP exception can reflect its request credentials.
            # Keep those out of the delivery inspector and audit history.
            resp_body = redact_credentials(resp_body, authorization)

            async with self._session_factory() as session:
                if status is not None and 200 <= status < 300:
                    await self._record_success(session, row, status, resp_body)
                else:
                    await self._record_failure(
                        session, row, status, (resp_body or "")[:RESPONSE_BODY_CAP]
                    )
        finally:
            self._sem.release()

    async def _resolve_target_url(
        self, db: AsyncSession, row: WebhookDelivery
    ) -> tuple[str, str, str | None] | None:
        """Return target URL and encrypted signing/auth secrets, or None.

        Every delivery is owned by a subscription (DB CHECK
        ``webhook_deliveries_target_check``); a missing or inactive
        subscription is the only undeliverable case.
        """
        sub = (
            await db.execute(
                select(WebhookSubscription).where(
                    WebhookSubscription.id == row.subscription_id
                )
            )
        ).scalar_one_or_none()
        if sub is None or sub.status != "active":
            return None
        return sub.target_url, sub.secret_encrypted, sub.authorization_encrypted

    async def _call_was_cleared(self, db: AsyncSession, row: WebhookDelivery) -> bool:
        """Whether ``row`` is a ``call.summarized`` delivery of a call whose
        transcript was cleared (hailhq.core.transcripts) since the send
        started. Its answer is then not stored (an endpoint can answer with
        the payload it got) and it is not tried again (its stored payload no
        longer holds the summary).

        The call row is locked first, in its own statement. The sweep holds
        a stronger lock on the call while it clears it, so this waits for
        the sweep to commit and then reads the mark; a sweep that comes
        second skips the call and clears this answer on its next pass.
        Whether the subscription is still on makes no difference."""
        if row.event_type != WebhookEventType.CALL_SUMMARIZED.value:
            return False
        return bool(
            await db.scalar(
                select(Call.metadata_.has_key(TRANSCRIPT_ERASED_META))
                .where(Call.id == row.event_id)
                .with_for_update(read=True)
            )
        )

    async def _record_success(
        self,
        db: AsyncSession,
        row: WebhookDelivery,
        status_code: int,
        body: str,
    ) -> None:
        new_status, _, attempt = _next_delivery_state(row, ok=True)
        cleared = await self._call_was_cleared(db, row)
        await db.execute(
            update(WebhookDelivery)
            .where(WebhookDelivery.id == row.id)
            .values(
                status=new_status,
                attempt=attempt,
                response_status=status_code,
                response_body=None if cleared else (body or "")[:RESPONSE_BODY_CAP],
                succeeded_at=datetime.now(timezone.utc),
            )
        )
        await db.execute(
            update(WebhookSubscription)
            .where(WebhookSubscription.id == row.subscription_id)
            .values(
                consecutive_failures=0,
                last_success_at=datetime.now(timezone.utc),
            )
        )
        await db.commit()

    async def _record_failure(
        self,
        db: AsyncSession,
        row: WebhookDelivery,
        status_code: int | None,
        body: str,
    ) -> None:
        new_status, next_at, attempt = _next_delivery_state(row, ok=False)
        cleared = await self._call_was_cleared(db, row)
        # No retry for a cleared call: the next try would post the summary
        # event with nothing in it. It ends here and does not count against
        # the subscription, whose endpoint failed once like on any retry.
        ends_for_good = new_status == "dead" and not cleared
        if cleared:
            new_status, next_at = "dead", None
        values: dict[str, Any] = {
            "status": new_status,
            "attempt": attempt,
            "response_status": status_code,
            "response_body": None if cleared else body,
        }
        if next_at is not None:
            values["next_attempt_at"] = next_at
        await db.execute(
            update(WebhookDelivery).where(WebhookDelivery.id == row.id).values(**values)
        )
        await self._update_subscription_on_failure(
            db, row.subscription_id, terminal=ends_for_good
        )
        await db.commit()

    async def _update_subscription_on_failure(
        self, db: AsyncSession, sub_id: UUID, *, terminal: bool
    ) -> None:
        now = datetime.now(timezone.utc)
        if not terminal:
            await db.execute(
                update(WebhookSubscription)
                .where(WebhookSubscription.id == sub_id)
                .values(last_failure_at=now)
            )
            return
        sub = (
            await db.execute(
                select(WebhookSubscription).where(WebhookSubscription.id == sub_id)
            )
        ).scalar_one()
        new_failures = sub.consecutive_failures + 1
        values: dict[str, Any] = {
            "consecutive_failures": new_failures,
            "last_failure_at": now,
        }
        if new_failures >= MAX_CONSECUTIVE_FAILURES:
            values["status"] = "disabled"
        await db.execute(
            update(WebhookSubscription)
            .where(WebhookSubscription.id == sub_id)
            .values(**values)
        )


__all__ = ["WebhookWorker", "_next_delivery_state"]
