"""GET /oauth/callback: the sign-in return address customers see.

A help desk's sign-in page (OAuth) shows and returns to this address on
Hail's own domain. It forwards the answer, query string unchanged, to the
sign-in service that finishes the sign-in (Nango), with a 308 so nothing is
changed on the way. No auth: the query carries the provider's one-time
code and the session state, which only the sign-in service can use.
"""

from __future__ import annotations

from fastapi import APIRouter, Request
from fastapi.responses import RedirectResponse
from hailhq.core.config import settings
from hailhq.core.urls import join_url

router = APIRouter(include_in_schema=False)


# GET, and POST for a provider that returns with a form (form_post): the
# 308 keeps the method and the body.
@router.api_route("/oauth/callback", methods=["GET", "POST"])
async def oauth_callback(request: Request) -> RedirectResponse:
    target = join_url(settings.nango_base_url, "/oauth/callback")
    query = request.url.query
    return RedirectResponse(f"{target}?{query}" if query else target, status_code=308)
