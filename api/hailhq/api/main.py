from __future__ import annotations

import asyncio
import logging
from collections.abc import AsyncIterator, Coroutine
from contextlib import asynccontextmanager
from functools import partial
from typing import Any

import logfire
from fastapi import FastAPI, Request
from fastapi.encoders import jsonable_encoder
from fastapi.exception_handlers import request_validation_exception_handler
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse, Response
from hailhq.api.connected_numbers import remove_stale_unverified_numbers
from hailhq.api.deprecation import DeprecationHeaderMiddleware
from hailhq.api.number_orders import (
    purge_expired_quotes,
    reconcile_pending_orders,
    remind_short_of_funds,
    retry_unreleased_numbers,
    sync_sms_setup,
)
from hailhq.api.number_setup import apply_waiting_setups
from hailhq.api.pending_purchases import buy_pending_purchases
from hailhq.api.public_verification import register_verification_files
from hailhq.api.ratelimit import GeneralRateLimitMiddleware
from hailhq.api.routes import agents as agents_routes
from hailhq.api.routes import call_flows as call_flows_routes
from hailhq.api.routes import call_settings as call_settings_routes
from hailhq.api.routes import calls as calls_routes
from hailhq.api.routes import contacts as contacts_routes
from hailhq.api.routes import email_attachments as email_attachments_routes
from hailhq.api.routes import email_domains as email_domains_routes
from hailhq.api.routes import email_inboxes as email_inboxes_routes
from hailhq.api.routes import emails as emails_routes
from hailhq.api.routes import events as events_routes
from hailhq.api.routes import forward_targets as forward_targets_routes
from hailhq.api.routes import integrations as integrations_routes
from hailhq.api.routes import knowledge as knowledge_routes
from hailhq.api.routes import knowledge_uploads as knowledge_uploads_routes
from hailhq.api.routes import number_holds as number_holds_routes
from hailhq.api.routes import numbers as numbers_routes
from hailhq.api.routes import oauth_callback as oauth_callback_routes
from hailhq.api.routes import pending_purchases as pending_purchases_routes
from hailhq.api.routes import phone_checks as phone_checks_routes
from hailhq.api.routes import providers as providers_routes
from hailhq.api.routes import recordings as recordings_routes
from hailhq.api.routes import sip_connections as sip_connections_routes
from hailhq.api.routes import sms as sms_routes
from hailhq.api.routes import sms_evidence as sms_evidence_routes
from hailhq.api.routes import sms_trial as sms_trial_routes
from hailhq.api.routes import sms_webhooks
from hailhq.api.routes import unsubscribe as unsubscribe_routes
from hailhq.api.routes import uploads as uploads_routes
from hailhq.api.routes import verifications as verifications_routes
from hailhq.api.routes import webhooks as webhooks_routes
from hailhq.api.routes import whoami as whoami_routes
from hailhq.api.routes.calls import get_livekit_optional
from hailhq.api.routes.internal import agent as internal_agent
from hailhq.api.routes.internal import browser_sessions
from hailhq.api.routes.internal import call_opt_out as internal_call_opt_out
from hailhq.api.routes.internal import call_settings as internal_call_settings
from hailhq.api.routes.internal import call_summaries as internal_call_summaries
from hailhq.api.routes.internal import call_time as internal_call_time
from hailhq.api.routes.internal import dsar as internal_dsar
from hailhq.api.routes.internal import numbers as internal_numbers
from hailhq.api.routes.internal import org_closures as internal_org_closures
from hailhq.api.routes.internal import provider_config as internal_provider_config
from hailhq.api.routes.internal import ses_events as internal_ses_events
from hailhq.api.routes.internal import voices as internal_voices
from hailhq.api.routes.internal import welcome_calls as internal_welcome_calls
from hailhq.api.sms_registration import drain_audits as drain_sms_audits
from hailhq.api.usage import write_usage_event
from hailhq.api.verification_worker import VerificationWorker
from hailhq.api.welcome_calls import welcome_call_loop
from hailhq.core import access_log, internal_webhook
from hailhq.core.abuse_monitor import AbuseMonitorWorker
from hailhq.core.billing import has_email_funds
from hailhq.core.call_legs import fetch_leg_costs
from hailhq.core.carrier_routing import CARRIERS
from hailhq.core.config import settings
from hailhq.core.db import background_context, dispose_engine, session_scope
from hailhq.core.db_size_alert import ses_sender
from hailhq.core.domain_verification_worker import DomainVerificationWorker
from hailhq.core.email_attachment_gc import EmailAttachmentGcWorker
from hailhq.core.http_post import httpx_post
from hailhq.core.integrations import catalog, nango
from hailhq.core.knowledge.ingest import KnowledgeIngestWorker
from hailhq.core.outbound_worker import OutboundForwardWorker
from hailhq.core.pool import sweep_pool_reservations
from hailhq.core.providers.email.ses import SesEmailProvider
from hailhq.core.providers.telnyx import close_http_client
from hailhq.core.reconcile import sweep_stale_calls
from hailhq.core.recordings import sweep_stale_recordings
from hailhq.core.s3_mail import S3MailClient
from hailhq.core.secret_cipher import SecretCipher, SecretKeyMissing
from hailhq.core.telemetry import (
    configure_telemetry,
    flush_telemetry,
    instrument,
    request_span_attributes,
)
from hailhq.core.telemetry_identity import IdentityMiddleware, tag_refusal
from hailhq.core.transcripts import sweep_expired_transcripts
from hailhq.core.webhook_worker import RESPONSE_BODY_CAP, WebhookWorker

_telemetry = configure_telemetry("hail-api")
logger = logging.getLogger(__name__)
access_log.install()


async def _meter_forward_send(*, organization_id, forward_email_id) -> None:
    """Meter one delivered forward as a billable outbound send.

    A forward is an outbound message and bills like one: flat 1 unit on the
    ``email`` channel, same as ``POST /emails`` and the inbound meter. The
    ``email-forward:`` ref prefix keeps it distinct from the inbound
    ``email:{id}`` event for the same conversation in the ledger.
    """
    await write_usage_event(
        organization_id=organization_id,
        channel="email",
        units=1,
        ref=f"email-forward:{forward_email_id}",
    )


# How often the backstop sweepers run. Both the call reconciler and the pool
# release first happen on the hot path (the voicebot's on_call_end, ~immediate);
# these sweeps are purely the backstop for stuck rows, so 60s is fine —
# worst-case extra delay after a missed hot-path write is `interval + sweep
# query time`.
SWEEP_INTERVAL_SECONDS = 60


async def _backstop_sweeper_loop() -> None:
    """Forever-loop running the call reconciler + pool-reservation sweeper.

    Order matters: :func:`sweep_stale_calls` first force-closes calls stuck in
    a non-terminal status, so :func:`sweep_pool_reservations` sees them as
    terminal and releases their numbers in the same tick. Both share one
    transaction.

    Survives transient DB blips by logging and continuing — a sweep that fails
    once retries on the next tick, and a missed sweep just delays backstop
    cleanup by ``SWEEP_INTERVAL_SECONDS``. CancelledError propagates so the
    lifespan shutdown can stop the loop cleanly.
    """
    grace = settings.hail_pool_release_grace_seconds
    while True:
        try:
            async with session_scope() as session:
                stale_calls = await sweep_stale_calls(session, grace_seconds=grace)
                released = await sweep_pool_reservations(session, grace_seconds=grace)
                await session.commit()
            # Own transaction: it deletes storage objects while it holds row
            # locks, and must not delay or roll back the two sweeps above.
            async with session_scope() as session:
                stale_recordings = await sweep_stale_recordings(session)
                await session.commit()
            # Own transaction too: a failure here never rolls back the
            # sweeps above, and theirs never keeps a transcript past its time.
            async with session_scope() as session:
                cleared = await sweep_expired_transcripts(session)
                await session.commit()
            if cleared:
                logger.info("transcript sweeper cleared %d call(s)", len(cleared))
            if stale_calls:
                logger.warning(
                    "call reconciler force-closed %d stale call(s): %s",
                    len(stale_calls),
                    stale_calls,
                )
            if stale_recordings:
                logger.warning(
                    "recording sweeper failed %d unfinished recording(s): %s",
                    len(stale_recordings),
                    stale_recordings,
                )
            if released:
                logger.warning(
                    "pool sweeper force-released %d reservation(s): %s",
                    len(released),
                    released,
                )
        except asyncio.CancelledError:
            raise
        except Exception:  # pragma: no cover — defensive; logged + retried
            logger.exception("backstop sweeper iteration failed; will retry")
        await asyncio.sleep(SWEEP_INTERVAL_SECONDS)


async def _order_reconciler_loop() -> None:
    """Poll pending carrier number orders, retry failed carrier releases,
    drop expired quotes.

    Runs apart from the backstop sweeper: carrier calls can take 20s each and
    must not delay the stale-call and pool-reservation sweeps.
    """
    while True:
        try:
            await reconcile_pending_orders()
            await buy_pending_purchases()
            await apply_waiting_setups(await get_livekit_optional())
            await remind_short_of_funds()
            await retry_unreleased_numbers()
            await purge_expired_quotes()
            await remove_stale_unverified_numbers(await get_livekit_optional())
        except asyncio.CancelledError:
            raise
        except Exception:  # pragma: no cover — defensive; logged + retried
            logger.exception("number order reconciler iteration failed; will retry")
        await asyncio.sleep(SWEEP_INTERVAL_SECONDS)


async def _sms_setup_loop() -> None:
    """Finish SMS setup that failed and refresh messaging services. Its own
    loop: a failing step in the order reconciler must never keep it from
    running."""
    while True:
        try:
            await sync_sms_setup()
        except asyncio.CancelledError:
            raise
        except Exception:  # pragma: no cover — defensive; logged + retried
            logger.exception("SMS setup pass failed; will retry")
        await asyncio.sleep(SWEEP_INTERVAL_SECONDS)


LEG_COST_INTERVAL_SECONDS = 300


async def _leg_cost_loop() -> None:
    """Read what the carriers charged for finished call legs
    (``hailhq.core.call_legs``). Its own loop: a slow carrier export must
    not delay the other sweeps."""
    while True:
        try:
            await fetch_leg_costs()
        except asyncio.CancelledError:
            raise
        except Exception:  # pragma: no cover — defensive; logged + retried
            logger.exception("call leg cost pass failed; will retry")
        await asyncio.sleep(LEG_COST_INTERVAL_SECONDS)


async def _stop_worker(worker, task: asyncio.Task) -> None:
    """Graceful-stop a polling worker task, hard-cancelling after 5s."""
    await worker.stop()
    try:
        await asyncio.wait_for(task, timeout=5)
    except (asyncio.TimeoutError, asyncio.CancelledError, Exception):
        task.cancel()
    await asyncio.gather(task, return_exceptions=True)


def _check_sender_id_sms_carrier() -> None:
    """Refuse to start on a carrier that cannot send SMS: every sender-ID
    SMS would fail at send time."""
    allowed = [name for name, entry in CARRIERS.items() if entry.sms_route is not None]
    if settings.sender_id_sms_carrier not in allowed:
        raise RuntimeError(
            f"SENDER_ID_SMS_CARRIER must be one of: {', '.join(allowed)}; "
            f"got {settings.sender_id_sms_carrier!r}"
        )


def _background_task(coro: Coroutine[object, object, None], name: str) -> asyncio.Task:
    """Start a background job on the background database pool, so its
    sessions never take the connections that requests need."""
    return asyncio.create_task(coro, name=name, context=background_context())


@asynccontextmanager
async def lifespan(_app: FastAPI) -> AsyncIterator[None]:
    """Start backstop sweepers + webhook worker on boot; tear them down on shutdown."""
    _check_sender_id_sms_carrier()
    sweeper_task = _background_task(_backstop_sweeper_loop(), name="backstop-sweeper")
    order_reconciler_task = _background_task(
        _order_reconciler_loop(), name="number-order-reconciler"
    )
    sms_setup_task = _background_task(_sms_setup_loop(), name="sms-setup")
    leg_cost_task = _background_task(_leg_cost_loop(), name="leg-costs")
    welcome_call_task = _background_task(welcome_call_loop(), name="welcome-calls")
    # So a search for a tool does not wait for the sign-in service.
    ready_task = _background_task(
        nango.keep_ready(
            [list(i.nango_integrations) for i in catalog.INTEGRATIONS.values()]
        ),
        name="integrations-ready",
    )

    webhook_worker: WebhookWorker | None = None
    webhook_task: asyncio.Task | None = None
    try:
        cipher = SecretCipher(settings.hail_webhook_secret_key)
    except SecretKeyMissing:
        logger.warning(
            "HAIL_WEBHOOK_SECRET_KEY is unset or invalid; webhook delivery "
            "worker disabled and webhook routes will return 503. Generate a "
            'key with: python -c "from hailhq.core.secret_cipher import '
            'generate_key; print(generate_key())"'
        )
    else:
        webhook_worker = WebhookWorker(
            session_factory=session_scope,
            http_post=partial(
                httpx_post,
                allow_private_networks=settings.hail_webhook_allow_private_networks,
                # Only the first RESPONSE_BODY_CAP characters are stored.
                # UTF-8 uses up to 4 bytes a character.
                max_body_bytes=RESPONSE_BODY_CAP * 4,
            ),
            decrypt=cipher.decrypt,
        )
        webhook_task = _background_task(
            webhook_worker.run_forever(), name="webhook-worker"
        )

    # Forward sender: drains the status='queued' + metadata.forwarded_from
    # rows that inbound ingest enqueues. Only useful (and only configured)
    # when inbound is on — direct POST /emails sends are inline in the route.
    forward_worker: OutboundForwardWorker | None = None
    forward_task: asyncio.Task | None = None
    if settings.hail_inbound_enabled and settings.hail_mail_bucket:
        forward_worker = OutboundForwardWorker(
            session_factory=session_scope,
            provider_factory=SesEmailProvider,
            s3_factory=lambda: S3MailClient(bucket=settings.hail_mail_bucket),
            usage_callback=_meter_forward_send,
            # Re-check credit at send: the balance can reach zero after ingest.
            funds_check=has_email_funds,
        )
        forward_task = _background_task(
            forward_worker.run_forever(), name="outbound-forward-worker"
        )

    attachment_gc_worker: EmailAttachmentGcWorker | None = None
    attachment_gc_task: asyncio.Task | None = None
    if settings.hail_mail_bucket:
        attachment_gc_worker = EmailAttachmentGcWorker(
            session_factory=session_scope,
            s3_factory=lambda: S3MailClient(bucket=settings.hail_mail_bucket),
        )
        attachment_gc_task = _background_task(
            attachment_gc_worker.run_forever(), name="email-attachment-gc-worker"
        )

    # Knowledge base: reads uploaded documents into searchable pieces. Needs
    # the bucket the files live in.
    knowledge_worker: KnowledgeIngestWorker | None = None
    knowledge_task: asyncio.Task | None = None
    if settings.hail_mail_bucket and settings.hail_knowledge_poll_seconds > 0:
        knowledge_worker = KnowledgeIngestWorker(
            session_factory=session_scope,
            s3_factory=lambda: S3MailClient(bucket=settings.hail_mail_bucket),
            poll_interval=settings.hail_knowledge_poll_seconds,
        )
        knowledge_task = _background_task(
            knowledge_worker.run_forever(), name="knowledge-ingest-worker"
        )

    verify_worker: DomainVerificationWorker | None = None
    verify_task: asyncio.Task | None = None
    if settings.hail_domain_verify_poll_seconds > 0:
        verify_worker = DomainVerificationWorker(
            session_factory=session_scope,
            provider_factory=SesEmailProvider,
            poll_interval=settings.hail_domain_verify_poll_seconds,
        )
        verify_task = _background_task(
            verify_worker.run_forever(), name="domain-verification-worker"
        )

    abuse_worker: AbuseMonitorWorker | None = None
    abuse_task: asyncio.Task | None = None
    if settings.hail_abuse_monitor_poll_seconds > 0:
        abuse_worker = AbuseMonitorWorker(
            session_factory=session_scope,
            poll_interval=settings.hail_abuse_monitor_poll_seconds,
            size_alert=ses_sender(),
        )
        abuse_task = _background_task(abuse_worker.run_forever(), name="abuse-monitor")

    verification_worker: VerificationWorker | None = None
    verification_task: asyncio.Task | None = None
    if settings.hail_verification_poll_seconds > 0:
        verification_worker = VerificationWorker(
            session_factory=session_scope,
            poll_interval=settings.hail_verification_poll_seconds,
        )
        verification_task = _background_task(
            verification_worker.run_forever(), name="verification-worker"
        )

    try:
        yield
    finally:
        sweeper_task.cancel()
        order_reconciler_task.cancel()
        sms_setup_task.cancel()
        leg_cost_task.cancel()
        welcome_call_task.cancel()
        ready_task.cancel()
        for task in (
            sweeper_task,
            order_reconciler_task,
            sms_setup_task,
            leg_cost_task,
            welcome_call_task,
            ready_task,
        ):
            try:
                await task
            except (asyncio.CancelledError, Exception):
                pass
        await close_http_client()
        if webhook_worker is not None and webhook_task is not None:
            await _stop_worker(webhook_worker, webhook_task)
        if forward_worker is not None and forward_task is not None:
            await _stop_worker(forward_worker, forward_task)
        if attachment_gc_worker is not None and attachment_gc_task is not None:
            await _stop_worker(attachment_gc_worker, attachment_gc_task)
        if knowledge_worker is not None and knowledge_task is not None:
            await _stop_worker(knowledge_worker, knowledge_task)
        if verify_worker is not None and verify_task is not None:
            await _stop_worker(verify_worker, verify_task)
        if abuse_worker is not None and abuse_task is not None:
            await _stop_worker(abuse_worker, abuse_task)
        if verification_worker is not None and verification_task is not None:
            await _stop_worker(verification_worker, verification_task)
        await internal_webhook.aclose()
        await calls_routes.close_livekit_singleton()
        # Refusal audits run after the request commits. Let them finish while
        # the database engine is still open.
        await drain_sms_audits()
        await dispose_engine()
        await asyncio.to_thread(flush_telemetry)


app = FastAPI(
    title="Hail",
    version="0.1.0",
    description=(
        "Give your AI agent a voice, a real phone number, and an inbox.\n\n"
        "This file is the source of truth for the Go CLI. Regenerate it after\n"
        "changing API routes — see docs/public/contributing.md.\n"
    ),
    # Baked into openapi.yaml as `servers`, which the docs-site API reference
    # uses as the base URL in generated code samples (otherwise they show
    # example.com). Self-hosters substitute their own host.
    servers=[{"url": "https://api.hail.so", "description": "Hail Cloud"}],
    lifespan=lifespan,
)
_WEBHOOK_PATHS = ("/webhooks", "/v1/webhooks")


def _without_rejected_input(errors: list[dict]) -> list[dict]:
    """Validation errors echo the rejected value in ``input`` and ``ctx``.
    On webhook routes that value can be a write-only receiver credential."""
    return [
        {key: value for key, value in error.items() if key not in {"input", "ctx"}}
        for error in errors
    ]


def _request_span_arguments(
    request: Request, attributes: dict[str, Any]
) -> dict[str, Any]:
    """Logfire records 422 errors as ``fastapi.arguments.errors``. Its scrubber
    misses a credential sent as an object or number, so drop the input."""
    if request.url.path.startswith(_WEBHOOK_PATHS) and attributes.get("errors"):
        return {**attributes, "errors": _without_rejected_input(attributes["errors"])}
    return attributes


if _telemetry:
    app.add_middleware(IdentityMiddleware)
    instrument(
        "FastAPI",
        logfire.instrument_fastapi,
        app,
        excluded_urls=r"/healthz$",
        extra_spans=False,
        server_request_hook=request_span_attributes,
        request_attributes_mapper=_request_span_arguments,
    )

app.add_middleware(DeprecationHeaderMiddleware)
# Starlette's add_middleware prepends, so the most-recently-added middleware
# runs outermost/first. Rate limiting first means a 429 short-circuits
# before the deprecation-header pass does any work on the same response.
app.add_middleware(GeneralRateLimitMiddleware)


_default_openapi = app.openapi


_VALIDATION_ERROR_FIELD_DESCRIPTIONS = {
    "loc": (
        "Path to the invalid field within the request, as a list of "
        "keys/indices (e.g. ['body', 'to'])."
    ),
    "msg": "Human-readable description of the validation failure.",
    "type": "Machine-readable error type code (e.g. 'missing', 'string_type').",
    "input": "The value that was actually provided and failed validation.",
    "ctx": "Additional machine-readable context for the error, when the error type provides one.",
}


def _openapi_with_validation_error_description() -> dict:
    """Add field descriptions to ``HTTPValidationError.detail`` and to its
    nested ``ValidationError`` item schema — FastAPI generates both itself
    (hardcoded dicts in ``fastapi.openapi.utils``, not models we own), so
    they can't get a ``Field(description=...)`` the normal way. Every route
    with a request body or query params gets a 422 response built from
    these shared schemas.
    """
    schema = _default_openapi()
    schemas = schema.get("components", {}).get("schemas", {})

    detail = schemas.get("HTTPValidationError", {}).get("properties", {}).get("detail")
    if detail is not None:
        detail["description"] = (
            "List of validation errors: each entry gives the field "
            "location (loc), the problem (msg), and the error type (type)."
        )

    validation_error_properties = schemas.get("ValidationError", {}).get(
        "properties", {}
    )
    for field_name, description in _VALIDATION_ERROR_FIELD_DESCRIPTIONS.items():
        field_schema = validation_error_properties.get(field_name)
        if field_schema is not None:
            field_schema["description"] = description

    return schema


app.openapi = _openapi_with_validation_error_description  # type: ignore[method-assign]
# FastAPI's own documented pattern for customizing OpenAPI generation
# (https://fastapi.tiangolo.com/how-to/extending-openapi/): `openapi` is an
# instance attribute FastAPI expects apps to overwrite, not a method the
# type checker should treat as fixed. Safe and intentional; mypy just can't
# model an instance attribute overriding a bound method.


@app.exception_handler(SecretKeyMissing)
async def _secret_key_missing(_request: Request, exc: SecretKeyMissing) -> JSONResponse:
    """A Fernet secret key (webhooks or provider keys) is unset/invalid; 503, not 500."""
    return JSONResponse(status_code=503, content={"detail": str(exc)})


@app.exception_handler(RequestValidationError)
async def _cache_422_for_idempotent_retry(
    request: Request, exc: RequestValidationError
) -> Response:
    """Body-validation 422s raise after ``idempotency_dep`` has claimed the
    key's slot but before the route body runs, so the route can never cache
    them — without this, a same-key retry of the same invalid body 409s
    "still processing" until the row expires. Store the 422 so retries
    replay it, then defer to FastAPI's stock handler for the response."""
    for error in exc.errors()[:1]:
        tag_refusal(error["loc"], error["type"])
    if request.url.path.startswith(_WEBHOOK_PATHS):
        # A malformed write-only receiver credential must never be returned
        # or cached.
        exc = RequestValidationError(_without_rejected_input(exc.errors()))
    idem = getattr(request.state, "idempotency_ctx", None)
    if idem is not None:
        if idem.is_replay:
            # The same invalid body fails validation again before the route's
            # replay block can run — replay the cached 422 from here.
            return JSONResponse(
                status_code=idem.cached_status or 422,
                content=idem.cached_response,
                headers={"Idempotency-Replay": "true"},
            )
        await idem.store(
            status_code=422, body={"detail": jsonable_encoder(exc.errors())}
        )
    return await request_validation_exception_handler(request, exc)


# Customer-facing routers are dual-mounted: /v1/<resource> is canonical
# and the only mount that appears in the OpenAPI schema. The unprefixed
# path keeps working for existing integrations (routable, real handler)
# but is excluded from the schema (include_in_schema=False) so it does
# not create a second, colliding operationId per operation — FastAPI
# derives operationId from the function name, and a route mounted twice
# with schema inclusion on both would produce duplicate IDs and a spec
# with two paths per operation. The unprefixed path is marked
# Deprecation: true instead (see deprecation.py). No route handler is
# duplicated, both mounts point at the same router object.
_CUSTOMER_ROUTERS = [
    agents_routes.router,
    calls_routes.router,
    recordings_routes.router,
    email_attachments_routes.router,
    uploads_routes.router,
    emails_routes.router,
    events_routes.router,
    email_domains_routes.router,
    email_inboxes_routes.router,
    forward_targets_routes.router,
    # Before numbers_routes: GET /numbers/{number_id} would capture
    # /numbers/pending-purchases and /numbers/hold.
    pending_purchases_routes.router,
    number_holds_routes.router,
    numbers_routes.router,
    call_flows_routes.router,
    phone_checks_routes.router,
    webhooks_routes.router,
    unsubscribe_routes.router,
    # Before sms_routes: GET /sms/{sms_id} would capture /sms/trial.
    sms_trial_routes.router,
    sms_routes.router,
    *sms_webhooks.routers,
    contacts_routes.router,
    knowledge_routes.router,
    knowledge_uploads_routes.router,
    whoami_routes.router,
    providers_routes.router,
    call_settings_routes.router,
    sms_evidence_routes.router,
    verifications_routes.router,
    sip_connections_routes.router,
    integrations_routes.router,
]
for _router in _CUSTOMER_ROUTERS:
    app.include_router(_router, prefix="/v1")
    app.include_router(_router, include_in_schema=False)

app.include_router(internal_ses_events.router)
app.include_router(internal_org_closures.router)
app.include_router(internal_provider_config.router)
app.include_router(internal_call_settings.router)
app.include_router(internal_voices.router)
app.include_router(internal_dsar.router)
app.include_router(internal_agent.router)
app.include_router(internal_call_summaries.router)
app.include_router(internal_call_time.router)
app.include_router(internal_call_opt_out.router)
app.include_router(internal_numbers.router)
app.include_router(internal_welcome_calls.router)
app.include_router(verifications_routes.admin_router)


@app.get("/healthz")
def healthz() -> dict[str, str]:
    """Liveness check. Returns {"status": "ok"} with no auth required."""
    return {"status": "ok"}


app.include_router(browser_sessions.router)
app.include_router(oauth_callback_routes.router)
register_verification_files(app)
