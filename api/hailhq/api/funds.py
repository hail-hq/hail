"""Shared funds rules: the 402 balance gate of the create routes (/calls,
/emails, /sms), and which calls' own texts and emails need funds."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from typing import Any

from fastapi import HTTPException
from fastapi import status as http_status
from hailhq.api.deps import Principal
from hailhq.api.idempotency import IdempotencyContext, cache_failure
from hailhq.core.billing import CALL_META_BILLED, has_funds
from hailhq.core.handover import country_of
from hailhq.core.models import Call
from hailhq.core.plans import PlanUse
from hailhq.core.schemas import CALL_TRIAL_META, is_free_talk
from sqlalchemy.ext.asyncio import AsyncSession

__all__ = [
    "BILLING_URL",
    "FUNDS_RESPONSES",
    "call_sends_need_funds",
    "require_funds",
]

BILLING_URL = "https://hail.so/console/billing"
_NO_FUNDS_DETAIL = f"insufficient credits; top up at {BILLING_URL}"

# OpenAPI doc for the 402 `require_funds` can raise. FastAPI does not infer
# statuses from a plain `raise HTTPException` any more than it does from a
# middleware short-circuit, so every route decorator that calls
# `require_funds` must declare this (`responses=FUNDS_RESPONSES`, merged with
# any route-specific responses) for the generated spec — and the CLI codegen
# from it — to reflect the 402. Regenerate openapi/openapi.yaml after
# touching this (see docs/public/contributing.md).
FUNDS_RESPONSES: dict[int | str, dict[str, Any]] = {
    402: {"description": _NO_FUNDS_DETAIL},
}


def call_sends_need_funds(call: Call) -> bool:
    """Whether a text or email sent on or about ``call`` needs funds. A free
    trial call, or a free talk from the browser, is not billed, but what its
    agent sends is. Exempt: calls of the self-hosted shared key and the calls
    Hail places itself."""
    meta = call.metadata_ or {}
    return bool(
        meta.get(CALL_META_BILLED)
        or meta.get(CALL_TRIAL_META)
        or is_free_talk(call.transport, meta)
    )


async def require_funds(
    db: AsyncSession,
    principal: Principal,
    idem: IdempotencyContext | None,
    use: PlanUse,
    *,
    to: str | None = None,
    explain: Callable[[str], Awaitable[str]] | None = None,
) -> None:
    """Raise 402 when the org has no credits. Cloud-only: only shared-key auth
    (``auth_kind == "shared"`` ⇒ HAIL_API_KEY path) lands on the unbilled
    "Self-hosted" org and skips the gate. Both real API keys and console/website
    session JWTs are billed principals and get the balance check — note
    ``api_key_id`` is None on the JWT path too, so it must NOT be used here.
    The 402 is cached under the idempotency key when one was supplied.
    ``use`` (and a text's destination ``to``) let the workspace's plan count
    (hailhq.core.plans). ``explain`` may add a next step to the message."""
    if principal.auth_kind == "shared":
        return
    country = country_of(to) if to else None
    if not await has_funds(db, principal.organization_id, use, country=country):
        detail = await explain(_NO_FUNDS_DETAIL) if explain else _NO_FUNDS_DETAIL
        raise await cache_failure(
            idem,
            HTTPException(
                status_code=http_status.HTTP_402_PAYMENT_REQUIRED,
                detail=detail,
            ),
        )
