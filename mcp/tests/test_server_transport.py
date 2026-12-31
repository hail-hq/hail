"""Smoke tests for the server's boot wiring.

In oauth-rs mode: unauth requests get 401 with the protected-resource
hint, and MCPServer auto-mounts /.well-known/oauth-protected-resource.
In static-key mode: no auth, no protected-resource route. SSE is gone
in both modes.
"""

from __future__ import annotations

import importlib
import json
import logging
from pathlib import Path

import httpx
import pytest
import respx
from hailhq.core.access_log import AccessLogFilter
from hailhq.mcp import discovery_auth
from hailhq.mcp.metadata import DESCRIPTION, INSTRUCTIONS, TITLE, server_version


def _boot(
    monkeypatch, *, oauth: bool, mcp_resource_url: str = "https://mcp.hail.so"
) -> object:
    """Reload server.py under a specific mode env."""
    monkeypatch.setattr(
        "hailhq.core.config.settings.mcp_resource_url", mcp_resource_url
    )
    monkeypatch.setattr(
        "hailhq.core.config.settings.hail_base_url", "https://brand.test/site/"
    )
    if oauth:
        monkeypatch.setattr(
            "hailhq.core.config.settings.hail_auth_url", "https://hail.so/api/auth"
        )
        monkeypatch.setattr("hailhq.core.config.settings.hail_api_key", "")
    else:
        monkeypatch.setattr("hailhq.core.config.settings.hail_auth_url", "")
        monkeypatch.setattr("hailhq.core.config.settings.hail_api_key", "hl_live_test")

    import hailhq.mcp.server as srv

    return importlib.reload(srv)


def test_access_log_filter_is_installed_once_on_reload(monkeypatch):
    logger = logging.getLogger("uvicorn.access")
    monkeypatch.setattr(logger, "filters", [])
    _boot(monkeypatch, oauth=True)
    _boot(monkeypatch, oauth=False)
    assert sum(isinstance(f, AccessLogFilter) for f in logger.filters) == 1


@pytest.mark.asyncio
async def test_oauth_rs_unauth_returns_401_with_resource_metadata(monkeypatch):
    srv = _boot(monkeypatch, oauth=True)
    transport = httpx.ASGITransport(app=srv.app)
    async with httpx.AsyncClient(transport=transport, base_url="http://t") as c:
        resp = await c.post("/", json={"jsonrpc": "2.0", "id": 1, "method": "ping"})
    assert resp.status_code == 401
    www = resp.headers.get("www-authenticate", "")
    assert "Bearer" in www
    assert "resource_metadata=" in www
    assert "https://mcp.hail.so/.well-known/oauth-protected-resource" in www


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "accept",
    [
        "text/html,application/xhtml+xml,*/*;q=0.8",
        "text/html, text/event-stream;q=0",
        "*/*;q=0.5",
        "*/*",
    ],
)
async def test_oauth_rs_root_offers_browser_setup(monkeypatch, accept):
    srv = _boot(monkeypatch, oauth=True)
    transport = httpx.ASGITransport(app=srv.app)
    async with httpx.AsyncClient(transport=transport, base_url="http://t") as c:
        response = await c.get("/", headers={"Accept": accept})
        head = await c.head("/", headers={"Accept": accept})

    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/html")
    assert response.headers["cache-control"] == "no-store"
    assert "Accept" in response.headers["vary"].split(", ")
    assert "<h1>Connect to Hail MCP</h1>" in response.text
    assert "https://mcp.hail.so/" in response.text
    assert 'href="https://brand.test/site/mcp"' in response.text
    assert head.status_code == 200
    assert head.headers["content-length"] == response.headers["content-length"]
    assert head.content == b""


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("path", "headers"),
    [
        ("/", {"Accept": "text/event-stream"}),
        ("/", {"Accept": "application/json"}),
        ("/", {"Accept": "application/json, */*"}),
        ("/", {"Accept": "text/html;q=0, */*;q=1"}),
        ("/", {"Accept": "*/*;q=0"}),
        ("/", {"Accept": "text/html;q=broken"}),
        ("/", {"Accept": "text/html, text/event-stream"}),
        ("/", {"Mcp-Session-Id": "test-session"}),
        ("/", {"MCP-Protocol-Version": "2025-11-25"}),
        ("/mcp", {"Accept": "text/html"}),
    ],
)
async def test_oauth_rs_mcp_get_still_requires_auth(monkeypatch, path, headers):
    srv = _boot(monkeypatch, oauth=True)
    transport = httpx.ASGITransport(app=srv.app)
    async with httpx.AsyncClient(transport=transport, base_url="http://t") as c:
        response = await c.get(path, headers=headers)

    assert response.status_code == 401
    assert "resource_metadata=" in response.headers["www-authenticate"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("method", "headers"), [("GET", {"Accept": "text/html"}), ("HEAD", {})]
)
async def test_custom_oauth_host_keeps_root_authorization_challenge(
    monkeypatch, method, headers
):
    srv = _boot(monkeypatch, oauth=True, mcp_resource_url="https://self-host.test")
    transport = httpx.ASGITransport(app=srv.app)
    async with httpx.AsyncClient(transport=transport, base_url="http://t") as c:
        response = await c.request(method, "/", headers=headers)

    assert response.status_code == 401
    assert "https://self-host.test/.well-known/oauth-protected-resource" in (
        response.headers["www-authenticate"]
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("resource", ["https://mcp.hail.so", "https://mcp.hail.so/"])
async def test_public_mcp_manifest_matches_registry(monkeypatch, resource):
    srv = _boot(monkeypatch, oauth=True, mcp_resource_url=resource)
    transport = httpx.ASGITransport(app=srv.app)
    async with httpx.AsyncClient(transport=transport, base_url="http://t") as c:
        response = await c.get("/.well-known/mcp.json")
        head = await c.head("/.well-known/mcp.json")
        options = await c.options("/.well-known/mcp.json")

    registry = Path(__file__).resolve().parents[1] / "server.json"
    assert response.status_code == 200
    assert response.headers["content-type"] == "application/json"
    assert response.content == registry.read_bytes()
    assert head.status_code == 200
    assert head.headers["content-length"] == response.headers["content-length"]
    assert options.status_code == 405
    assert set(options.headers["allow"].split(", ")) == {"GET", "HEAD"}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("oauth", "resource"),
    [(False, ""), (False, "https://mcp.hail.so"), (True, "https://self-host.test/")],
)
async def test_mcp_manifest_is_only_served_for_the_registered_oauth_endpoint(
    monkeypatch, oauth, resource
):
    srv = _boot(monkeypatch, oauth=oauth, mcp_resource_url=resource)
    transport = httpx.ASGITransport(app=srv.app)
    async with httpx.AsyncClient(transport=transport, base_url="http://t") as c:
        response = await c.get("/.well-known/mcp.json")

    assert response.status_code == 404


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "invalid_manifest",
    [b'{"remotes":', b'{"remotes":' + b"[" * 10_000 + b"]" * 10_000 + b"}"],
    ids=["truncated", "too-deep"],
)
async def test_registry_recovers_without_restarting_mcp(monkeypatch, invalid_manifest):
    read_bytes = Path.read_bytes

    def read_invalid_manifest(path):
        if path.name == "server.json":
            return invalid_manifest
        return read_bytes(path)

    monkeypatch.setattr(Path, "read_bytes", read_invalid_manifest)
    srv = _boot(monkeypatch, oauth=True)
    transport = httpx.ASGITransport(app=srv.app)
    async with httpx.AsyncClient(transport=transport, base_url="http://t") as c:
        assert (await c.get("/healthz")).status_code == 200
        unavailable = await c.get("/.well-known/mcp.json")
        assert unavailable.status_code == 404
        assert unavailable.headers["cache-control"] == "no-store"
        assert (await c.get("/", headers={"Accept": "text/html"})).status_code == 200
        monkeypatch.setattr(Path, "read_bytes", read_bytes)
        assert (await c.get("/.well-known/mcp.json")).status_code == 200


_MCP_ACCEPT = "application/json, text/event-stream"


def _parse_mcp_body(resp: httpx.Response) -> dict:
    """A success response may be framed as bare JSON or as SSE, depending
    on MCPServer's json_response setting. Empirically confirmed against a
    locally booted oauth-rs server: with the
    default json_response=False, a 200 comes back as
    Content-Type: text/event-stream with the JSON-RPC payload on a
    ``data:`` line — this helper handles either framing."""
    content_type = resp.headers.get("content-type", "")
    if content_type.startswith("application/json"):
        return resp.json()
    data_line = next(
        line for line in resp.text.splitlines() if line.startswith("data:")
    )
    return json.loads(data_line[len("data:") :].strip())


@pytest.mark.asyncio
@pytest.mark.parametrize("oauth", [False, True])
@pytest.mark.parametrize("method", ["GET", "HEAD"])
@respx.mock
async def test_favicon_follows_website_brand_changes(monkeypatch, oauth, method):
    srv = _boot(monkeypatch, oauth=oauth)
    manifest = respx.get("https://brand.test/site/site.webmanifest")
    transport = httpx.ASGITransport(app=srv.app)
    async with httpx.AsyncClient(transport=transport, base_url="http://t") as c:
        for src, expected in [
            ("/brand/current.png", "https://brand.test/brand/current.png"),
            ("icons/new.jpg", "https://brand.test/site/icons/new.jpg"),
            ("https://cdn.test/logo.png", "https://cdn.test/logo.png"),
        ]:
            manifest.respond(
                json={
                    "icons": [
                        {"src": "icon.svg", "type": "image/svg+xml"},
                        {
                            "src": src,
                            "type": (
                                "image/jpeg" if src.endswith("jpg") else "image/png"
                            ),
                        },
                    ]
                }
            )
            response = await c.request(method, "/favicon.ico")
            assert response.status_code == 307
            assert response.headers["location"] == expected
            assert response.headers["cache-control"] == "public, max-age=3600"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "manifest",
    [
        None,
        {},
        [],
        {"icons": {}},
        {"icons": [None, {"type": "image/png"}]},
        {"icons": [{"src": "logo.svg", "type": "image/svg+xml"}]},
        {"icons": [{"src": "javascript:alert(1)", "type": "image/png"}]},
    ],
)
@respx.mock
async def test_favicon_returns_unavailable_for_broken_manifest(monkeypatch, manifest):
    srv = _boot(monkeypatch, oauth=True)
    route = respx.get("https://brand.test/site/site.webmanifest")
    if manifest is None:
        route.respond(status_code=503)
    else:
        route.respond(json=manifest)
    transport = httpx.ASGITransport(app=srv.app)
    async with httpx.AsyncClient(transport=transport, base_url="http://t") as c:
        response = await c.get("/favicon.ico")
    assert response.status_code == 503
    assert "location" not in response.headers


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["timeout", "invalid-json"])
@respx.mock
async def test_favicon_handles_manifest_fetch_failure(monkeypatch, failure):
    srv = _boot(monkeypatch, oauth=True)
    route = respx.get("https://brand.test/site/site.webmanifest")
    if failure == "timeout":
        route.mock(side_effect=httpx.ReadTimeout("Website unavailable"))
    else:
        route.respond(text="<!doctype html>not a manifest")
    transport = httpx.ASGITransport(app=srv.app)
    async with httpx.AsyncClient(transport=transport, base_url="http://t") as c:
        response = await c.get("/favicon.ico")
    assert response.status_code == 503


@pytest.mark.asyncio
async def test_self_host_without_website_has_no_external_branding(monkeypatch):
    srv = _boot(monkeypatch, oauth=False, mcp_resource_url="")
    monkeypatch.setattr("hailhq.core.config.settings.hail_base_url", "")
    _, _, app = srv._build_app()
    transport = httpx.ASGITransport(app=app)
    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(transport=transport, base_url="http://t") as c,
    ):
        favicon = await c.get("/favicon.ico")
        response = await c.post(
            "/",
            headers={"Accept": _MCP_ACCEPT},
            json={
                "jsonrpc": "2.0",
                "id": 1,
                "method": "initialize",
                "params": {
                    "protocolVersion": "2025-06-18",
                    "capabilities": {},
                    "clientInfo": {"name": "brand-check", "version": "1.0"},
                },
            },
        )
    assert favicon.status_code == 404
    info = _parse_mcp_body(response)["result"]["serverInfo"]
    assert "icons" not in info
    assert "websiteUrl" not in info


@pytest.mark.asyncio
@pytest.mark.parametrize("oauth", [False, True])
@pytest.mark.parametrize("path", ["/", "/mcp"])
async def test_initialize_advertises_icons_website_and_instructions(
    monkeypatch, oauth, path
):
    srv = _boot(monkeypatch, oauth=oauth, mcp_resource_url="https://mcp.brand.test/")
    async with srv.app.router.lifespan_context(srv.app):
        transport = httpx.ASGITransport(app=srv.app)
        async with httpx.AsyncClient(transport=transport, base_url="http://t") as c:
            response = await c.post(
                path,
                headers={"Accept": _MCP_ACCEPT},
                json={
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "initialize",
                    "params": {
                        "protocolVersion": "2025-06-18",
                        "capabilities": {},
                        "clientInfo": {"name": "brand-check", "version": "1.0"},
                    },
                },
            )

    assert response.status_code == 200
    result = _parse_mcp_body(response)["result"]
    info = result["serverInfo"]
    assert info["icons"] == [
        {"src": "https://mcp.brand.test/favicon.ico"},
        {
            "src": "https://mcp.brand.test/icon.svg",
            "mimeType": "image/svg+xml",
            "sizes": ["any"],
        },
    ]
    assert info["websiteUrl"] == "https://brand.test/site/mcp"
    assert info["name"] == "hail"
    assert info["title"] == TITLE
    assert info["description"] == DESCRIPTION
    assert info["version"] == server_version()
    assert result["instructions"] == INSTRUCTIONS


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("icons", "status", "location"),
    [
        (
            [
                {"src": "icon-512.png", "type": "image/png"},
                {"src": "/brand/hail.svg", "type": "image/svg+xml"},
            ],
            307,
            "https://brand.test/brand/hail.svg",
        ),
        ([{"src": "icon-512.png", "type": "image/png"}], 503, None),
    ],
)
@respx.mock
async def test_vector_icon_redirects_only_to_an_svg(
    monkeypatch, icons, status, location
):
    srv = _boot(monkeypatch, oauth=True)
    respx.get("https://brand.test/site/site.webmanifest").respond(json={"icons": icons})
    transport = httpx.ASGITransport(app=srv.app)
    async with httpx.AsyncClient(transport=transport, base_url="http://t") as c:
        response = await c.get("/icon.svg")
    assert response.status_code == status
    assert response.headers.get("location") == location


@pytest.mark.asyncio
async def test_oauth_rs_unauth_initialize_succeeds(monkeypatch):
    """Capability discovery must not require a bearer.

    Reaching MCPServer's streamable handler needs the parent app's lifespan
    running (it starts mcp_app.session_manager) — same requirement as
    test_static_key_no_auth_no_protected_resource_route above. httpx's
    ASGITransport does not run lifespan on its own, so drive it explicitly.
    """
    srv = _boot(monkeypatch, oauth=True)
    async with srv.app.router.lifespan_context(srv.app):
        transport = httpx.ASGITransport(app=srv.app)
        async with httpx.AsyncClient(transport=transport, base_url="http://t") as c:
            resp = await c.post(
                "/",
                headers={"Accept": _MCP_ACCEPT},
                json={
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "initialize",
                    "params": {
                        "protocolVersion": "2025-06-18",
                        "capabilities": {},
                        "clientInfo": {"name": "test", "version": "0.0.0"},
                    },
                },
            )
    assert resp.status_code == 200
    body = _parse_mcp_body(resp)
    assert body["result"]["protocolVersion"] == "2025-06-18"


@pytest.mark.asyncio
async def test_oauth_rs_unauth_tools_list_succeeds(monkeypatch):
    """tools/list is session-oriented: a bare tools/list with no
    Mcp-Session-Id is not safelisted (it 401s, see
    test_oauth_rs_unauth_session_less_tools_list_creates_no_session). So this
    test does the real handshake — initialize (also unauthenticated, via the
    same safelist) first, captures the returned Mcp-Session-Id, then sends
    tools/list with that header.
    """
    srv = _boot(monkeypatch, oauth=True)
    async with srv.app.router.lifespan_context(srv.app):
        transport = httpx.ASGITransport(app=srv.app)
        async with httpx.AsyncClient(transport=transport, base_url="http://t") as c:
            init_resp = await c.post(
                "/",
                headers={"Accept": _MCP_ACCEPT},
                json={
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "initialize",
                    "params": {
                        "protocolVersion": "2025-06-18",
                        "capabilities": {},
                        "clientInfo": {"name": "test", "version": "0.0.0"},
                    },
                },
            )
            assert init_resp.status_code == 200
            session_id = init_resp.headers["mcp-session-id"]

            resp = await c.post(
                "/",
                headers={"Accept": _MCP_ACCEPT, "Mcp-Session-Id": session_id},
                json={"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}},
            )
    assert resp.status_code == 200
    body = _parse_mcp_body(resp)
    tools = {tool["name"]: tool for tool in body["result"]["tools"]}
    assert "place_call" in tools
    identity = tools["whoami"]["outputSchema"]["anyOf"][0]["properties"]
    assert identity["organization_id"]["type"] == "string"


@pytest.mark.asyncio
@pytest.mark.parametrize("path", ["/", "/mcp"])
async def test_oauth_rs_unauth_tools_call_still_401s(monkeypatch, path):
    """tools/call is not in the discovery safelist and must still require
    auth. No lifespan needed here: like the pre-existing ping/401 test,
    auth is rejected before the request ever reaches MCPServer's
    session-manager-dependent streamable handler."""
    srv = _boot(monkeypatch, oauth=True)
    transport = httpx.ASGITransport(app=srv.app)
    async with httpx.AsyncClient(transport=transport, base_url="http://t") as c:
        resp = await c.post(
            path,
            headers={"Accept": _MCP_ACCEPT},
            json={
                "jsonrpc": "2.0",
                "id": 3,
                "method": "tools/call",
                "params": {"name": "whoami", "arguments": {}},
            },
        )
    assert resp.status_code == 401
    www = resp.headers.get("www-authenticate", "")
    assert "Bearer" in www
    assert "resource_metadata=" in www


@pytest.mark.asyncio
async def test_oauth_rs_oversized_body_not_buffered_unbounded(monkeypatch):
    """DiscoveryAuthMiddleware's pre-auth body peek is capped
    (_MAX_PEEK_BYTES). A body past the cap must not get the synthetic
    bearer injected, even if its (unparsed, because unread past the cap)
    method name is "initialize" — it falls through to MCPServer's real auth
    middleware unmodified and 401s exactly like any other unauthenticated,
    non-safelisted request. This exercises the cap without sending a truly
    huge body: 200 KiB is comfortably past the 64 KiB ceiling."""
    srv = _boot(monkeypatch, oauth=True)
    transport = httpx.ASGITransport(app=srv.app)
    oversized_padding = "x" * (200 * 1024)
    async with httpx.AsyncClient(transport=transport, base_url="http://t") as c:
        resp = await c.post(
            "/",
            headers={"Accept": _MCP_ACCEPT},
            json={
                "jsonrpc": "2.0",
                "id": 4,
                "method": "initialize",
                "params": {"padding": oversized_padding},
            },
        )
    assert resp.status_code == 401
    www = resp.headers.get("www-authenticate", "")
    assert "Bearer" in www
    assert "resource_metadata=" in www


@pytest.mark.asyncio
async def test_oauth_rs_anon_initialize_capped_per_ip(monkeypatch):
    """Fix: an unauthenticated caller looping "initialize" must not
    accumulate unbounded MCP sessions (server.py turns the SDK's session
    count limit off, and each successful anonymous initialize holds a
    session for at least 30 idle minutes). Once the per-IP cap
    (discovery_auth._ANON_INIT_MAX_PER_WINDOW) is exceeded, further
    anonymous initialize calls fall through to MCPServer's real auth
    middleware unmodified (no synthetic bearer injected) — same
    established pattern as test_oauth_rs_oversized_body_not_buffered_unbounded
    above: a plain 401, not a bespoke response shape.
    """
    monkeypatch.setattr(discovery_auth, "_ANON_INIT_MAX_PER_WINDOW", 2)

    def _init_payload(i: int) -> dict:
        return {
            "jsonrpc": "2.0",
            "id": i,
            "method": "initialize",
            "params": {
                "protocolVersion": "2025-06-18",
                "capabilities": {},
                "clientInfo": {"name": "test", "version": "0.0.0"},
            },
        }

    srv = _boot(monkeypatch, oauth=True)
    async with srv.app.router.lifespan_context(srv.app):
        transport = httpx.ASGITransport(app=srv.app)
        async with httpx.AsyncClient(transport=transport, base_url="http://t") as c:
            for i in range(2):
                resp = await c.post(
                    "/", headers={"Accept": _MCP_ACCEPT}, json=_init_payload(i)
                )
                assert resp.status_code == 200

            # Cap now exceeded (httpx's ASGITransport uses the same
            # synthetic client address, 127.0.0.1:123, for every request in
            # this client — see httpx.ASGITransport.__init__).
            resp = await c.post(
                "/", headers={"Accept": _MCP_ACCEPT}, json=_init_payload(99)
            )
    assert resp.status_code == 401
    www = resp.headers.get("www-authenticate", "")
    assert "Bearer" in www
    assert "resource_metadata=" in www


@pytest.mark.asyncio
async def test_oauth_rs_publishes_protected_resource_metadata(monkeypatch):
    srv = _boot(monkeypatch, oauth=True)
    transport = httpx.ASGITransport(app=srv.app)
    async with httpx.AsyncClient(transport=transport, base_url="http://t") as c:
        resp = await c.get("/.well-known/oauth-protected-resource")
    assert resp.status_code == 200
    body = resp.json()
    # The value clients have always seen: a bare host gets a trailing slash,
    # as mcp 1.x's AnyHttpUrl parsing gave it.
    assert body["resource"] == "https://mcp.hail.so/"
    assert "https://hail.so/api/auth" in body["authorization_servers"]


@pytest.mark.asyncio
async def test_static_key_no_auth_no_protected_resource_route(monkeypatch):
    srv = _boot(monkeypatch, oauth=False)
    # The POST to "/" reaches MCPServer's streamable handler in static-key
    # mode (no auth middleware to short-circuit it), and that handler
    # requires the session manager — which only starts under the parent
    # app's lifespan. httpx.ASGITransport does not run lifespan, so drive
    # it explicitly via Starlette's lifespan_context.
    async with srv.app.router.lifespan_context(srv.app):
        transport = httpx.ASGITransport(app=srv.app)
        async with httpx.AsyncClient(transport=transport, base_url="http://t") as c:
            # Missing bearer is fine in static-key mode (the route does not require auth).
            # We expect SOMETHING other than 401-with-WWW-Authenticate. A 4xx without
            # the discovery hint is the contract.
            resp = await c.post("/", json={"jsonrpc": "2.0", "id": 1, "method": "ping"})
            if resp.status_code == 401:
                assert "resource_metadata=" not in resp.headers.get(
                    "www-authenticate", ""
                )
            # And the protected-resource route is not mounted.
            wk = await c.get("/.well-known/oauth-protected-resource")
    assert wk.status_code == 404


@pytest.mark.asyncio
async def test_no_sse_routes_in_either_mode(monkeypatch):
    """SSE is gone — neither /sse nor /messages/ is mounted."""
    for oauth in (True, False):
        srv = _boot(monkeypatch, oauth=oauth)
        paths = {getattr(r, "path", None) for r in srv.app.routes} | {
            getattr(r, "path_format", None) for r in srv.app.routes
        }
        assert "/sse" not in paths, f"oauth={oauth}: /sse should be removed"
        assert "/messages/" not in paths, f"oauth={oauth}: /messages/ should be removed"


@pytest.mark.asyncio
@pytest.mark.parametrize("oauth", [False, True])
async def test_openai_apps_challenge_is_public(monkeypatch, oauth):
    srv = _boot(monkeypatch, oauth=oauth)
    transport = httpx.ASGITransport(app=srv.app)
    async with httpx.AsyncClient(
        transport=transport, base_url="https://mcp.hail.so"
    ) as c:
        resp = await c.get("/.well-known/openai-apps-challenge")
    assert resp.status_code == 200
    assert resp.headers["content-type"] == "text/plain; charset=utf-8"
    assert resp.text == "POAuiIrWlgcsgNoQiGI4OhKFQLOqtQoDpweSKl4fGkY"


@pytest.mark.asyncio
@pytest.mark.parametrize("resource", ["https://mcp.hail.so", "https://mcp.hail.so/"])
async def test_hail_cloud_serves_manufact_verification(monkeypatch, resource):
    srv = _boot(monkeypatch, oauth=True, mcp_resource_url=resource)
    transport = httpx.ASGITransport(app=srv.app)
    path = "/.well-known/manufact-verification.txt"
    async with httpx.AsyncClient(
        transport=transport, base_url="https://mcp.hail.so"
    ) as c:
        resp = await c.get(path)
        cached = await c.get(path, headers={"If-None-Match": resp.headers["etag"]})
    assert resp.status_code == 200
    assert resp.headers["content-type"] == "text/plain; charset=utf-8"
    assert (
        resp.content
        == b"manufact-verification=a8f73c64f2f46eb3c4756629eb809038f44fa4b2"
    )
    assert cached.status_code == 304


@pytest.mark.asyncio
@pytest.mark.parametrize("oauth", [False, True])
async def test_self_host_does_not_serve_manufact_verification(monkeypatch, oauth):
    resource = "https://self-host.test"
    srv = _boot(monkeypatch, oauth=oauth, mcp_resource_url=resource)
    transport = httpx.ASGITransport(app=srv.app)
    async with httpx.AsyncClient(transport=transport, base_url=resource) as c:
        resp = await c.get("/.well-known/manufact-verification.txt")
    assert resp.status_code == 404


@pytest.mark.asyncio
@pytest.mark.parametrize("oauth", [False, True])
@pytest.mark.parametrize("method", ["GET", "HEAD", "POST"])
async def test_glama_file_claim_is_not_served(monkeypatch, oauth, method):
    srv = _boot(monkeypatch, oauth=oauth)
    transport = httpx.ASGITransport(app=srv.app)
    async with httpx.AsyncClient(
        transport=transport, base_url="https://mcp.hail.so"
    ) as c:
        resp = await c.request(method, "/.well-known/glama.json")
    assert resp.status_code == 404


def test_open_sessions_are_capped(monkeypatch):
    """A caller with any bearer can open sessions, so the count stays capped."""
    from mcp.server.streamable_http_manager import DEFAULT_MAX_SESSIONS

    srv = _boot(monkeypatch, oauth=True)
    assert srv.mcp_app.session_manager.max_sessions == DEFAULT_MAX_SESSIONS == 10_000


@pytest.mark.asyncio
async def test_healthz_works_in_both_modes(monkeypatch):
    for oauth in (True, False):
        srv = _boot(monkeypatch, oauth=oauth)
        transport = httpx.ASGITransport(app=srv.app)
        async with httpx.AsyncClient(transport=transport, base_url="http://t") as c:
            resp = await c.get("/healthz")
        assert resp.status_code == 200
        assert resp.json() == {"status": "ok"}


@pytest.mark.asyncio
async def test_oauth_rs_requires_mcp_resource_url(monkeypatch):
    """Empty MCP_RESOURCE_URL in oauth-rs mode is a boot-time error,
    not a deferred pydantic-validation surprise at MCPServer construction."""
    with pytest.raises(RuntimeError, match="MCP_RESOURCE_URL"):
        _boot(monkeypatch, oauth=True, mcp_resource_url="")


@pytest.mark.asyncio
async def test_oauth_rs_unauth_session_less_tools_list_creates_no_session(monkeypatch):
    """tools/list only gets the synthetic bearer when it carries an
    Mcp-Session-Id. Without one, MCPServer's session manager would mint a new
    permanent session (then answer 400), bypassing the per-IP initialize cap.
    It must 401 and leave the session table alone.
    """
    srv = _boot(monkeypatch, oauth=True)
    async with srv.app.router.lifespan_context(srv.app):
        sessions = srv.mcp_app.session_manager._server_instances
        transport = httpx.ASGITransport(app=srv.app)
        async with httpx.AsyncClient(transport=transport, base_url="http://t") as c:
            for i in range(5):
                resp = await c.post(
                    "/",
                    headers={"Accept": _MCP_ACCEPT},
                    json={"jsonrpc": "2.0", "id": i, "method": "tools/list"},
                )
                assert resp.status_code == 401
                assert "resource_metadata=" in resp.headers.get("www-authenticate", "")
        assert len(sessions) == 0


_MODERN = "2026-07-28"


def _modern_request(method: str, request_id: int = 1, **params) -> dict:
    """A 2026-07-28 request: no handshake, the client's identity in _meta."""
    return {
        "jsonrpc": "2.0",
        "id": request_id,
        "method": method,
        "params": {
            **params,
            "_meta": {
                "io.modelcontextprotocol/protocolVersion": _MODERN,
                "io.modelcontextprotocol/clientInfo": {"name": "t", "version": "1"},
                "io.modelcontextprotocol/clientCapabilities": {},
            },
        },
    }


def _modern_headers(method: str, **extra: str) -> dict[str, str]:
    return {
        "Accept": _MCP_ACCEPT,
        "MCP-Protocol-Version": _MODERN,
        "Mcp-Method": method,
        **extra,
    }


@pytest.mark.asyncio
@pytest.mark.parametrize("oauth", [False, True])
async def test_server_discover_carries_identity_without_a_session(monkeypatch, oauth):
    """A 2026-07-28 client learns the server's title, description, website,
    icons and instructions from server/discover, with no bearer in oauth-rs
    and without opening a session."""
    srv = _boot(monkeypatch, oauth=oauth, mcp_resource_url="https://mcp.brand.test/")
    async with srv.app.router.lifespan_context(srv.app):
        sessions = srv.mcp_app.session_manager._server_instances
        transport = httpx.ASGITransport(app=srv.app)
        async with httpx.AsyncClient(transport=transport, base_url="http://t") as c:
            resp = await c.post(
                "/",
                headers=_modern_headers("server/discover"),
                json=_modern_request("server/discover"),
            )
        assert len(sessions) == 0

    assert resp.status_code == 200
    result = _parse_mcp_body(resp)["result"]
    info = result["_meta"]["io.modelcontextprotocol/serverInfo"]
    assert info["name"] == "hail"
    assert info["title"] == TITLE
    assert info["description"] == DESCRIPTION
    assert info["websiteUrl"] == "https://brand.test/site/mcp"
    assert info["icons"][1]["mimeType"] == "image/svg+xml"
    assert result["instructions"] == INSTRUCTIONS
    assert _MODERN in result["supportedVersions"]
    # Nothing pushes list changes, on either protocol.
    assert result["capabilities"]["tools"] == {"listChanged": False}


@pytest.mark.asyncio
async def test_oauth_rs_modern_tools_list_is_public_but_tools_call_is_not(
    monkeypatch,
):
    srv = _boot(monkeypatch, oauth=True)
    async with srv.app.router.lifespan_context(srv.app):
        sessions = srv.mcp_app.session_manager._server_instances
        transport = httpx.ASGITransport(app=srv.app)
        async with httpx.AsyncClient(transport=transport, base_url="http://t") as c:
            listed = await c.post(
                "/",
                headers=_modern_headers("tools/list"),
                json=_modern_request("tools/list"),
            )
            called = await c.post(
                "/",
                headers=_modern_headers("tools/call", **{"Mcp-Name": "whoami"}),
                json=_modern_request("tools/call", 2, name="whoami", arguments={}),
            )
        assert len(sessions) == 0

    assert listed.status_code == 200
    names = {t["name"] for t in _parse_mcp_body(listed)["result"]["tools"]}
    assert {"place_call", "whoami"} <= names
    assert called.status_code == 401
    assert "resource_metadata=" in called.headers.get("www-authenticate", "")


_EMPTY_LISTS = {
    "resources/list": "resources",
    "resources/templates/list": "resourceTemplates",
    "prompts/list": "prompts",
}


@pytest.mark.asyncio
@pytest.mark.parametrize("method", list(_EMPTY_LISTS))
async def test_oauth_rs_empty_lists_are_public(monkeypatch, method):
    """The SDK advertises resources and prompts, so a client checking them
    with no bearer gets the empty lists, on either protocol, and no session."""
    srv = _boot(monkeypatch, oauth=True)
    async with srv.app.router.lifespan_context(srv.app):
        sessions = srv.mcp_app.session_manager._server_instances
        transport = httpx.ASGITransport(app=srv.app)
        async with httpx.AsyncClient(transport=transport, base_url="http://t") as c:
            modern = await c.post(
                "/", headers=_modern_headers(method), json=_modern_request(method)
            )
            assert len(sessions) == 0
            init = await c.post(
                "/",
                headers={"Accept": _MCP_ACCEPT},
                json={
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "initialize",
                    "params": {
                        "protocolVersion": "2025-06-18",
                        "capabilities": {},
                        "clientInfo": {"name": "test", "version": "0.0.0"},
                    },
                },
            )
            legacy = await c.post(
                "/",
                headers={
                    "Accept": _MCP_ACCEPT,
                    "Mcp-Session-Id": init.headers["mcp-session-id"],
                },
                json={"jsonrpc": "2.0", "id": 2, "method": method, "params": {}},
            )
            session_less = await c.post(
                "/",
                headers={"Accept": _MCP_ACCEPT},
                json={"jsonrpc": "2.0", "id": 3, "method": method},
            )
        assert len(sessions) == 1

    key = _EMPTY_LISTS[method]
    assert modern.status_code == 200
    assert _parse_mcp_body(modern)["result"][key] == []
    assert legacy.status_code == 200
    assert _parse_mcp_body(legacy)["result"][key] == []
    assert session_less.status_code == 401


@pytest.mark.asyncio
async def test_oauth_rs_unauth_resources_read_still_401s(monkeypatch):
    srv = _boot(monkeypatch, oauth=True)
    async with srv.app.router.lifespan_context(srv.app):
        transport = httpx.ASGITransport(app=srv.app)
        async with httpx.AsyncClient(transport=transport, base_url="http://t") as c:
            resp = await c.post(
                "/",
                headers=_modern_headers("resources/read"),
                json=_modern_request("resources/read", uri="file:///x"),
            )
    assert resp.status_code == 401


@pytest.mark.asyncio
@pytest.mark.parametrize("version", [None, "2025-06-18"])
async def test_oauth_rs_session_less_legacy_discover_creates_no_session(
    monkeypatch, version
):
    """On an older protocol a session-less POST would open a session, so an
    anonymous server/discover there 401s like a session-less tools/list."""
    srv = _boot(monkeypatch, oauth=True)
    headers = {"Accept": _MCP_ACCEPT}
    if version:
        headers["MCP-Protocol-Version"] = version
    async with srv.app.router.lifespan_context(srv.app):
        sessions = srv.mcp_app.session_manager._server_instances
        transport = httpx.ASGITransport(app=srv.app)
        async with httpx.AsyncClient(transport=transport, base_url="http://t") as c:
            resp = await c.post(
                "/",
                headers=headers,
                json={"jsonrpc": "2.0", "id": 1, "method": "server/discover"},
            )
        assert len(sessions) == 0
    assert resp.status_code == 401


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "body",
    [
        b'{"jsonrpc":"2.0","id":1,"method":["initialize"]}',
        b'{"jsonrpc":"2.0","id":1,"method":{}}',
        b"[" * 60000,
        b'{"id":' + b"1" * 5000 + b"}",
    ],
    ids=["list-method", "dict-method", "deeply-nested", "huge-int"],
)
async def test_oauth_rs_unauth_odd_json_bodies_401_not_500(monkeypatch, body):
    """The pre-auth body peek must never turn an unauthenticated request into
    a 500: unhashable "method" values, deeply nested JSON and over-long
    integer literals all fall through to MCPServer's auth and 401."""
    srv = _boot(monkeypatch, oauth=True)
    transport = httpx.ASGITransport(app=srv.app, raise_app_exceptions=False)
    async with httpx.AsyncClient(transport=transport, base_url="http://t") as c:
        resp = await c.post(
            "/",
            headers={"Accept": _MCP_ACCEPT, "Content-Type": "application/json"},
            content=body,
        )
    assert resp.status_code == 401
    assert "resource_metadata=" in resp.headers.get("www-authenticate", "")


def test_anon_init_counts_are_pruned_when_large(monkeypatch):
    """Expired per-IP windows are dropped so rotating source addresses do not
    grow the dict for the life of the process."""
    monkeypatch.setattr(discovery_auth, "_ANON_INIT_PRUNE_THRESHOLD", 10)
    discovery_auth._reset_anon_init_rate_state_for_tests()
    for i in range(50):
        discovery_auth._anon_init_counts[f"10.0.0.{i}"] = (1, -1_000_000.0)
    assert discovery_auth._anon_init_cap_exceeded("192.0.2.1") is False
    assert list(discovery_auth._anon_init_counts) == ["192.0.2.1"]


_INIT_BODY = {
    "jsonrpc": "2.0",
    "id": 1,
    "method": "initialize",
    "params": {
        "protocolVersion": "2025-06-18",
        "capabilities": {},
        "clientInfo": {"name": "test", "version": "0.0.0"},
    },
}
_INITIALIZED_BODY = {"jsonrpc": "2.0", "method": "notifications/initialized"}


@pytest.mark.asyncio
async def test_oauth_rs_unauth_initialized_notification_with_session_succeeds(
    monkeypatch,
):
    """Every MCP client sends notifications/initialized after initialize.
    With the session id from the anonymous initialize it must be accepted
    (SDK answers 202), not 401."""
    srv = _boot(monkeypatch, oauth=True)
    async with srv.app.router.lifespan_context(srv.app):
        transport = httpx.ASGITransport(app=srv.app)
        async with httpx.AsyncClient(transport=transport, base_url="http://t") as c:
            init_resp = await c.post(
                "/", headers={"Accept": _MCP_ACCEPT}, json=_INIT_BODY
            )
            assert init_resp.status_code == 200
            session_id = init_resp.headers["mcp-session-id"]
            resp = await c.post(
                "/",
                headers={"Accept": _MCP_ACCEPT, "Mcp-Session-Id": session_id},
                json=_INITIALIZED_BODY,
            )
    assert resp.status_code == 202


@pytest.mark.asyncio
async def test_oauth_rs_unauth_session_less_initialized_notification_401s(monkeypatch):
    """Without Mcp-Session-Id, notifications/initialized stays 401 and must
    not make the SDK mint a session."""
    srv = _boot(monkeypatch, oauth=True)
    async with srv.app.router.lifespan_context(srv.app):
        sessions = srv.mcp_app.session_manager._server_instances
        transport = httpx.ASGITransport(app=srv.app)
        async with httpx.AsyncClient(transport=transport, base_url="http://t") as c:
            for _ in range(5):
                resp = await c.post(
                    "/", headers={"Accept": _MCP_ACCEPT}, json=_INITIALIZED_BODY
                )
                assert resp.status_code == 401
                assert "resource_metadata=" in resp.headers.get("www-authenticate", "")
        assert len(sessions) == 0


@pytest.mark.asyncio
async def test_oauth_rs_unauth_initialized_notification_unknown_session_no_session(
    monkeypatch,
):
    """A garbage Mcp-Session-Id passes the safelist but the SDK answers 404
    and must not create a session."""
    srv = _boot(monkeypatch, oauth=True)
    async with srv.app.router.lifespan_context(srv.app):
        sessions = srv.mcp_app.session_manager._server_instances
        transport = httpx.ASGITransport(app=srv.app)
        async with httpx.AsyncClient(transport=transport, base_url="http://t") as c:
            for sid in ("garbage", "0" * 32, ""):
                resp = await c.post(
                    "/",
                    headers={"Accept": _MCP_ACCEPT, "Mcp-Session-Id": sid},
                    json=_INITIALIZED_BODY,
                )
                assert resp.status_code in (400, 401, 404)
        assert len(sessions) == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("url", ["http://t/", "http://t/mcp"])
async def test_oauth_rs_sdk_client_connects_anonymously_and_lists_tools(
    monkeypatch, url
):
    """The real mcp SDK client (initialize + notifications/initialized +
    tools/list) works with no bearer token."""
    import httpx2
    from mcp.client.streamable_http import streamable_http_client

    from mcp import ClientSession

    srv = _boot(monkeypatch, oauth=True)
    client = httpx2.AsyncClient(transport=httpx2.ASGITransport(app=srv.app))

    async with (
        srv.app.router.lifespan_context(srv.app),
        client,
        streamable_http_client(url, http_client=client) as (read, write),
        ClientSession(read, write) as session,
    ):
        await session.initialize()
        tools = await session.list_tools()
    names = {t.name for t in tools.tools}
    assert "place_call" in names
    assert "whoami" in names


@pytest.mark.asyncio
async def test_oauth_rs_modern_sdk_client_discovers_anonymously(monkeypatch):
    """The SDK client in its default mode probes server/discover, adopts the
    2026-07-28 protocol, reads the server identity and lists tools, all with
    no bearer token."""
    import httpx2
    from mcp.client.streamable_http import streamable_http_client

    from mcp import Client

    srv = _boot(monkeypatch, oauth=True)
    http = httpx2.AsyncClient(transport=httpx2.ASGITransport(app=srv.app))
    async with (
        srv.app.router.lifespan_context(srv.app),
        http,
        Client(streamable_http_client("http://t/", http_client=http)) as client,
    ):
        assert client.protocol_version == _MODERN
        assert client.server_info.title == TITLE
        assert client.server_info.description == DESCRIPTION
        tools = await client.list_tools()
    assert "place_call" in {t.name for t in tools.tools}


@pytest.mark.asyncio
@pytest.mark.parametrize("modern", [False, True])
@respx.mock
async def test_oauth_rs_tools_call_forwards_the_bearer(monkeypatch, modern):
    """A tool call with a bearer reaches the tool, which forwards that bearer
    to the API, on both protocol eras."""
    monkeypatch.setattr("hailhq.core.config.settings.hail_api_url", "http://api.test")
    whoami = respx.get("http://api.test/whoami").respond(
        json={
            "auth_kind": "jwt",
            "organization_id": "00000000-0000-0000-0000-000000000001",
            "user_id": None,
            "email": None,
            "name": None,
            "superadmin": False,
        }
    )
    srv = _boot(monkeypatch, oauth=True)
    auth = {"Authorization": "Bearer user.jwt.token"}
    async with srv.app.router.lifespan_context(srv.app):
        transport = httpx.ASGITransport(app=srv.app)
        async with httpx.AsyncClient(transport=transport, base_url="http://t") as c:
            if modern:
                resp = await c.post(
                    "/",
                    headers={
                        **_modern_headers("tools/call", **{"Mcp-Name": "whoami"}),
                        **auth,
                    },
                    json=_modern_request("tools/call", name="whoami", arguments={}),
                )
            else:
                init = await c.post(
                    "/",
                    headers={"Accept": _MCP_ACCEPT, **auth},
                    json={
                        "jsonrpc": "2.0",
                        "id": 1,
                        "method": "initialize",
                        "params": {
                            "protocolVersion": "2025-06-18",
                            "capabilities": {},
                            "clientInfo": {"name": "t", "version": "1"},
                        },
                    },
                )
                session = {
                    "Mcp-Session-Id": init.headers["mcp-session-id"],
                    "MCP-Protocol-Version": "2025-06-18",
                }
                await c.post(
                    "/",
                    headers={"Accept": _MCP_ACCEPT, **auth, **session},
                    json={"jsonrpc": "2.0", "method": "notifications/initialized"},
                )
                resp = await c.post(
                    "/",
                    headers={"Accept": _MCP_ACCEPT, **auth, **session},
                    json={
                        "jsonrpc": "2.0",
                        "id": 2,
                        "method": "tools/call",
                        "params": {"name": "whoami", "arguments": {}},
                    },
                )

    assert resp.status_code == 200
    result = _parse_mcp_body(resp)["result"]
    assert result.get("isError") is not True
    assert result["structuredContent"]["auth_kind"] == "jwt"
    assert whoami.calls.last.request.headers["authorization"] == "Bearer user.jwt.token"
