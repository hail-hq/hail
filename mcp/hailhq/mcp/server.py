"""Hail MCP server — Streamable HTTP only, mode-dispatched at boot.

The deployable artifact is ``app``. MCPServer serves Streamable HTTP at
``/`` on Hail's dedicated subdomain and at ``/mcp`` for hosts that expect
that path. The Starlette parent app also serves ``/healthz`` for Compose.
``/.well-known/openai-apps-challenge`` serves the OpenAI app ownership token.
``/favicon.ico`` and ``/icon.svg`` redirect to the website's current raster
and vector icons; the ``initialize`` result advertises both.

Two boot modes (see ``hailhq.mcp.auth.select_auth_mode``):

* **oauth-rs** — MCPServer receives ``AuthSettings`` + a pass-through
  ``TokenVerifier``. MCPServer auto-mounts
  ``/.well-known/oauth-protected-resource`` and rejects bearer-less
  requests with ``401 WWW-Authenticate: Bearer resource_metadata=...``.
* **static-key** — no MCPServer auth, no protected-resource route. Tools
  use the shared ``HAIL_API_KEY`` singleton (unchanged from pre-1c).

Streamable HTTP needs its session manager running for the lifetime of
the app. ``MCPServer.streamable_http_app()`` wires that into its own
Starlette lifespan, but here we own the combined parent app, so we drive
``session_manager.run()`` from the parent lifespan ourselves.
"""

from __future__ import annotations

import asyncio
import contextlib
from collections.abc import AsyncIterator
from pathlib import Path
from urllib.parse import urljoin, urlsplit

import httpx
import logfire
from hailhq.core import access_log
from hailhq.core.config import settings
from hailhq.core.telemetry import (
    configure_telemetry,
    flush_telemetry,
    instrument,
    request_span_attributes,
)
from hailhq.core.telemetry_identity import IdentityMiddleware
from hailhq.core.urls import join_url, url_variants
from hailhq.mcp.analytics import instrument_analytics
from hailhq.mcp.auth import AuthMode, PassThroughVerifier, select_auth_mode
from hailhq.mcp.discovery_auth import DiscoveryAuthMiddleware
from hailhq.mcp.hail_client import HailClient
from hailhq.mcp.metadata import registry_manifest_for, server_metadata, website_url
from hailhq.mcp.setup_page import SetupPageMiddleware
from hailhq.mcp.tools import TaggedMCPServer, register_tools
from pydantic import AnyHttpUrl
from starlette.applications import Starlette
from starlette.middleware import Middleware
from starlette.requests import Request
from starlette.responses import (
    JSONResponse,
    PlainTextResponse,
    RedirectResponse,
    Response,
)
from starlette.routing import Route
from starlette.staticfiles import StaticFiles

from mcp.server.auth.settings import AuthSettings
from mcp.server.mcpserver import MCPServer
from mcp.types import Icon

# mcp 2 emits its own OpenTelemetry span per request (named after the
# method, e.g. "tools/call place_call"), so there is no MCP instrumentation
# to install; logfire.instrument_mcp() is a no-op with it.
_telemetry = configure_telemetry("hail-mcp")
access_log.install()
_PUBLIC_MCP_URL = "https://mcp.hail.so"


def _build_app() -> tuple[MCPServer, HailClient | None, Starlette]:
    mode = select_auth_mode()

    if mode is AuthMode.OAUTH_RS and not settings.mcp_resource_url:
        raise RuntimeError("oauth-rs mode requires MCP_RESOURCE_URL to be set")

    # The website owns branding. Advertise stable endpoints and resolve the
    # current icons from the web manifest when a client requests them. Raster
    # first: some clients cannot draw SVG. The vector entry's type and size
    # are safe to state because its route only redirects to an SVG.
    manifest_url = (
        join_url(settings.hail_base_url, "site.webmanifest")
        if settings.hail_base_url
        else None
    )
    icons = (
        [
            Icon(src=join_url(settings.mcp_resource_url, "favicon.ico")),
            Icon(
                src=join_url(settings.mcp_resource_url, "icon.svg"),
                mime_type="image/svg+xml",
                sizes=["any"],
            ),
        ]
        if manifest_url and settings.mcp_resource_url
        else None
    )
    metadata = {
        **server_metadata(),
        "icons": icons,
    }

    if mode is AuthMode.OAUTH_RS:
        # mcp 1.x parsed this as a plain AnyHttpUrl, which adds "/" to a bare
        # host, so clients have always seen "resource": "https://mcp.hail.so/".
        # mcp 2 keeps the string as given; parse it the old way to publish the
        # same value. The API and the website accept both forms.
        resource_url = str(AnyHttpUrl(settings.mcp_resource_url))
        verifier = PassThroughVerifier(resource_server_url=resource_url)
        auth_settings = AuthSettings(
            issuer_url=settings.hail_auth_url,
            resource_server_url=resource_url,
            required_scopes=None,  # the API checks the token
            # The API checks the JWT audience; PassThroughVerifier decodes nothing.
            validate_token_resource=False,
        )
        mcp_app: MCPServer = TaggedMCPServer(
            name="hail",
            **metadata,
            token_verifier=verifier,
            auth=auth_settings,
        )
        # Tools build per-call HailClient from ctx.request_context bearer;
        # no module-level singleton in oauth-rs mode.
        singleton: HailClient | None = None
    else:
        # static-key: pre-1c shape.
        mcp_app = TaggedMCPServer(name="hail", **metadata)
        singleton = HailClient()

    register_tools(mcp_app, mode=mode, singleton=singleton)

    # "/" (root). host="0.0.0.0" marks a public bind, so the SDK does not
    # turn on its localhost-only Host check (see tests/test_server.py).
    # The SDK default caps open sessions at 10 000 (as mcp 1.30 did). A caller
    # with any bearer can open sessions, so the cap keeps a flood from using
    # all memory; past it, new sessions get 503. Idle sessions close after the
    # SDK's 30-minute timeout.
    http_app = mcp_app.streamable_http_app(streamable_http_path="/", host="0.0.0.0")
    # Both paths use the SDK's same auth wrapper and session manager.
    transport_route = next(
        route
        for route in http_app.routes
        if isinstance(route, Route) and route.path == "/"
    )
    http_app.add_route(
        "/mcp", transport_route.endpoint, methods=transport_route.methods
    )
    # After streamable_http_app() on purpose: instrument() would otherwise add
    # PostHog's session-minting middleware, which buffers request bodies and
    # sets Mcp-Session-Id on initialize responses the transport left without
    # one. This server keeps its own sessions; tool calls are still captured.
    analytics = instrument_analytics(mcp_app, mode)

    async def healthz(_request: Request) -> Response:
        return JSONResponse({"status": "ok"})

    registry_routes = []
    if mode is AuthMode.OAUTH_RS:

        def mcp_manifest(request: Request) -> Response:
            # This synchronous handler runs off the event loop. Read the file
            # here so optional discovery can recover without a service restart.
            manifest = registry_manifest_for(resource_url)
            if manifest is None:
                return Response(status_code=404, headers={"Cache-Control": "no-store"})
            response = Response(manifest, media_type="application/json")
            if request.method == "HEAD":
                return Response(headers=response.headers)
            return response

        registry_routes.append(
            Route("/.well-known/mcp.json", mcp_manifest, methods=["GET"])
        )

    async def manifest_icon(types: set[str]) -> Response:
        """Redirect to the first manifest icon of one of ``types``."""
        if not manifest_url:
            return Response(status_code=404)
        try:
            async with httpx.AsyncClient(timeout=5, follow_redirects=True) as client:
                response = await client.get(manifest_url)
                response.raise_for_status()
            manifest = response.json()
            entries = manifest.get("icons", []) if isinstance(manifest, dict) else []
            for icon in entries if isinstance(entries, list) else []:
                if not isinstance(icon, dict) or icon.get("type") not in types:
                    continue
                src = icon.get("src")
                if not isinstance(src, str) or not src:
                    continue
                icon_url = urljoin(str(response.url), src)
                if urlsplit(icon_url).scheme not in {"http", "https"}:
                    continue
                return RedirectResponse(
                    icon_url, headers={"Cache-Control": "public, max-age=3600"}
                )
        except (httpx.HTTPError, ValueError):
            pass
        return Response(status_code=503)

    async def favicon(_request: Request) -> Response:
        return await manifest_icon({"image/png", "image/jpeg"})

    async def vector_icon(_request: Request) -> Response:
        return await manifest_icon({"image/svg+xml"})

    async def openai_apps_challenge(_request: Request) -> Response:
        return PlainTextResponse("POAuiIrWlgcsgNoQiGI4OhKFQLOqtQoDpweSKl4fGkY")

    @contextlib.asynccontextmanager
    async def lifespan(_app: Starlette) -> AsyncIterator[None]:
        try:
            async with mcp_app.session_manager.run():
                yield
        finally:
            # After the session manager stops, so tool calls that end while
            # sessions close are flushed too.
            flushes = [asyncio.to_thread(flush_telemetry)]
            if analytics:
                flushes.append(analytics.flush())
            await asyncio.gather(*flushes)

    # Splatting sub_app.routes drops sub_app.user_middleware. MCPServer
    # adds AuthenticationMiddleware + AuthContextMiddleware *inside*
    # streamable_http_app() when auth is configured — those land on
    # http_app.user_middleware, NOT on its routes. Fold them into the
    # parent app's middleware stack so 401-with-WWW-Authenticate fires
    # before any route resolution.
    #
    # DiscoveryAuthMiddleware runs ahead of MCPServer's auth middleware, so it
    # can inject a synthetic bearer for the capability-discovery
    # methods before AuthenticationMiddleware reads the headers.
    middleware = [Middleware(DiscoveryAuthMiddleware), *http_app.user_middleware]
    is_hail_cloud = mode is AuthMode.OAUTH_RS and resource_url in url_variants(
        _PUBLIC_MCP_URL
    )
    guide_url = website_url()
    if is_hail_cloud and guide_url:
        middleware.insert(
            0,
            Middleware(
                SetupPageMiddleware,
                endpoint_url=resource_url,
                guide_url=guide_url,
            ),
        )

    app = Starlette(
        routes=[
            Route("/healthz", healthz, methods=["GET"]),
            *registry_routes,
            Route("/favicon.ico", favicon, methods=["GET"]),
            Route("/icon.svg", vector_icon, methods=["GET"]),
            Route(
                "/.well-known/openai-apps-challenge",
                openai_apps_challenge,
                methods=["GET"],
            ),
            *http_app.routes,
        ],
        middleware=middleware,
        lifespan=lifespan,
    )
    if is_hail_cloud:
        public = Path(__file__).parent / "public"
        static_files = StaticFiles(directory=public, check_dir=False)
        # Match existing files so discovery routes keep their own method handling.
        for path in sorted((public / ".well-known").glob("*")):
            if path.is_file():
                app.add_route(
                    f"/.well-known/{path.name}",
                    static_files,
                    methods=["GET"],
                )
    if _telemetry:
        app.add_middleware(IdentityMiddleware)
        instrument(
            "Starlette",
            logfire.instrument_starlette,
            app,
            server_request_hook=request_span_attributes,
        )
    return mcp_app, singleton, app


mcp_app, hail_client, app = _build_app()

__all__ = ["app", "hail_client", "mcp_app"]
