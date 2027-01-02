"""Nango's HTTP API: connect sessions, connections and the proxy.

Nango keeps each workspace's sign-in to a tool (OAuth tokens or an API
token), refreshes OAuth tokens, and forwards Hail's requests to the tool
with that sign-in (``proxy``). Hail never stores the tool's credentials.

Every connection carries the tag ``organization_id`` (set by Hail when it
opens the connect session), so Hail saves a connection only for the
workspace that made it.

API reference: https://nango.dev/docs/reference/backend/http-api
Settings: ``NANGO_SECRET_KEY`` (unset: integrations are off) and
``NANGO_BASE_URL`` (code default: Nango Cloud).
"""

from __future__ import annotations

import asyncio
import logging
import time
import weakref
from dataclasses import dataclass
from datetime import datetime
from http.cookiejar import DefaultCookiePolicy
from typing import Any, Final
from urllib.parse import quote
from uuid import UUID

import httpx
from hailhq.core.config import settings
from hailhq.core.urls import join_url

__all__ = [
    "ORG_TAG",
    "ConnectSession",
    "NangoConnection",
    "NangoError",
    "NangoNotConfigured",
    "configured",
    "create_connect_session",
    "delete_connection",
    "get_connection",
    "list_org_connections",
    "proxy",
    "refused_hail_key",
]

logger = logging.getLogger(__name__)

ORG_TAG: Final = "organization_id"
# Seconds for one Nango request (the proxy includes the tool's own answer).
TIMEOUT_SECONDS: Final = 8.0
KEEPALIVE_SECONDS: Final = 2.0
# Connections listed per page, and the most pages read for one workspace.
LIST_PAGE: Final = 100
LIST_MAX_PAGES: Final = 50


class NangoNotConfigured(RuntimeError):
    """``NANGO_SECRET_KEY`` is not set."""


class NangoError(RuntimeError):
    """Nango (or the tool behind its proxy) answered with an error, or could
    not be reached (``status`` 0). ``sent`` is False only when the request
    surely never left (no connection was made)."""

    def __init__(
        self, status: int, message: str, *, sent: bool = True, body: Any = None
    ) -> None:
        super().__init__(f"Nango answered {status}: {message}")
        self.status = status
        self.sent = sent
        # The parsed error answer (the tool's own, through the proxy).
        self.body = body


@dataclass(frozen=True)
class ConnectSession:
    token: str
    expires_at: datetime


@dataclass(frozen=True)
class NangoConnection:
    connection_id: str
    provider_config_key: str
    tags: dict[str, str]
    connection_config: dict[str, Any]


def configured() -> bool:
    return bool(settings.nango_secret_key)


# One client per event loop, kept open: a new connection (TLS) for every
# request made each one take about a second, and a tool run makes several.
_clients: weakref.WeakKeyDictionary[
    asyncio.AbstractEventLoop, tuple[str, httpx.AsyncClient]
] = weakref.WeakKeyDictionary()


def _client() -> httpx.AsyncClient:
    if not configured():
        raise NangoNotConfigured("NANGO_SECRET_KEY is not set")
    loop = asyncio.get_running_loop()
    secret = settings.nango_secret_key
    kept = _clients.get(loop)
    if kept is not None and kept[0] == secret and not kept[1].is_closed:
        return kept[1]
    if kept is not None:
        # Hail's key changed: the old client is not used again.
        loop.create_task(kept[1].aclose())
    client = httpx.AsyncClient(
        timeout=TIMEOUT_SECONDS,
        headers={"Authorization": f"Bearer {secret}"},
        follow_redirects=False,
        # Drop idle connections before Nango's server does (often 5 s), so
        # a request never goes out on a socket the server just closed.
        limits=httpx.Limits(keepalive_expiry=KEEPALIVE_SECONDS),
    )
    # The client is shared by every workspace: a cookie one customer's tool
    # answer sets must never go out with another's request.
    client.cookies.jar.set_policy(DefaultCookiePolicy(allowed_domains=[]))
    _clients[loop] = (secret, client)
    return client


async def _send(method: str, path: str, **kwargs: Any) -> httpx.Response:
    """One request to Nango. A network failure or timeout raises
    ``NangoError`` with status 0."""
    try:
        client = _client()
        try:
            return await client.request(method, _url(path), **kwargs)
        except (httpx.RemoteProtocolError, httpx.ReadError):
            # A kept connection the server closed as it was reused. A read
            # is safe to send again; a write may have arrived, so never.
            if method != "GET":
                raise
            return await client.request(method, _url(path), **kwargs)
    except (httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout) as exc:
        # Never left Hail: no connection, or none free in the pool.
        raise NangoError(0, type(exc).__name__, sent=False) from exc
    except httpx.HTTPError as exc:
        raise NangoError(0, type(exc).__name__) from exc


def _url(path: str) -> str:
    return join_url(settings.nango_base_url, path)


def _raise_for(resp: httpx.Response) -> None:
    if resp.is_success:
        return
    body: Any = None
    try:
        body = resp.json()
        error = body.get("error") if isinstance(body, dict) else None
        message = (
            error.get("message") if isinstance(error, dict) else str(error or body)
        )
    except ValueError:
        message = resp.text
    raise NangoError(resp.status_code, str(message)[:300], body=body)


async def create_connect_session(
    organization_id: UUID,
    integration_keys: list[str],
    sign_in_params: dict[str, str] | None = None,
) -> ConnectSession:
    """A short-lived token for Nango's Connect UI, limited to
    ``integration_keys``. The connection it makes carries the workspace's
    tag. ``sign_in_params`` join the address of the tool's OAuth page."""
    body: dict[str, Any] = {
        "tags": {ORG_TAG: str(organization_id)},
        "allowed_integrations": integration_keys,
    }
    if sign_in_params:
        body["integrations_config_defaults"] = {
            key: {"authorization_params": sign_in_params} for key in integration_keys
        }
    resp = await _send("POST", "/connect/sessions", json=body)
    _raise_for(resp)
    data = resp.json()["data"]
    return ConnectSession(
        token=data["token"],
        expires_at=datetime.fromisoformat(data["expires_at"].replace("Z", "+00:00")),
    )


def integration_missing(exc: NangoError) -> bool:
    """Nango refused a connect session because one of its integrations is
    not set up in Nango (``Integration does not exist``)."""
    if exc.status != 400 or not isinstance(exc.body, dict):
        return False
    error = exc.body.get("error")
    errors = error.get("errors") if isinstance(error, dict) else None
    return isinstance(errors, list) and any(
        isinstance(e, dict)
        and e.get("message") == "Integration does not exist"
        and isinstance(e.get("path"), list)
        and e["path"][:1] == ["allowed_integrations"]
        for e in errors
    )


# How long a ready check holds before Hail asks again. A set-up integration
# stays set up, so its answer holds longer; a missing one is asked again soon,
# so it shows up shortly after staff add it in Nango. While the new check runs
# or fails, the old answer is used for as long again, then no more.
READY_SECONDS: Final = 600.0
NOT_READY_SECONDS: Final = 60.0
# How often ``keep_ready`` looks for answers to ask again.
KEEP_READY_SECONDS: Final = 30.0
# A search with no answer to use waits at most this long: a slow Nango shows
# the tool as not ready instead of holding the search (TIMEOUT_SECONDS).
READY_CHECK_SECONDS: Final = 3.0
# The tag of a ready check's connect session, which nobody opens.
_NO_ORGANIZATION: Final = UUID(int=0)
# Key set: when it was checked, and the answer.
_ready: dict[tuple[str, ...], tuple[float, bool]] = {}
# One running check per key set, so searches share it.
_checks: dict[tuple[str, ...], asyncio.Task[bool]] = {}


async def integration_ready(integration_keys: list[str]) -> bool:
    """True when Nango has every one of ``integration_keys`` set up, so the
    sign-in window would open. Answers at once from the last check
    (``keep_ready`` runs them ahead), and waits for a check only when there is
    none or it is too old. Not configured, or no answer from Nango: False, so
    no Connect button shows that would fail."""
    if not configured():
        return False
    keys = tuple(sorted(integration_keys))
    held = _ready.get(keys)
    if held is not None:
        checked, ready = held
        age = time.monotonic() - checked
        hold = READY_SECONDS if ready else NOT_READY_SECONDS
        if age < hold:
            return ready
        if age < 2 * hold:
            _start_check(keys)
            return ready
    # Shielded: a search that goes away does not stop the check others wait for.
    return await asyncio.shield(_start_check(keys))


def _start_check(keys: tuple[str, ...]) -> asyncio.Task[bool]:
    """The running check of ``keys``, or a new one."""
    check = _checks.get(keys)
    if check is None:
        check = asyncio.create_task(_check_ready(keys), name="nango-ready-check")
        _checks[keys] = check
        check.add_done_callback(lambda _done: _checks.pop(keys, None))
    return check


async def keep_ready(key_sets: list[list[str]]) -> None:
    """Check every key set now and again when its answer gets old, so a search
    does not wait for Nango. Runs until cancelled."""
    while configured():
        await asyncio.gather(*(integration_ready(keys) for keys in key_sets))
        await asyncio.sleep(KEEP_READY_SECONDS)


async def _check_ready(keys: tuple[str, ...]) -> bool:
    """Ask Nango with a connect session: the only check the secret key's
    scopes allow. The session is never used. A failed check is not held, and
    leaves an earlier answer (and its age) as it is."""
    try:
        async with asyncio.timeout(READY_CHECK_SECONDS):
            await create_connect_session(_NO_ORGANIZATION, list(keys))
        ready = True
    except NangoError as exc:
        if not integration_missing(exc):
            logger.warning("nango: ready check failed (%s)", exc)
            return False
        ready = False
    except Exception as exc:
        # Only a label for the catalog: a slow or odd answer (no JSON, no
        # token) never fails the search.
        logger.warning("nango: ready check failed (%r)", exc)
        return False
    _ready[keys] = (time.monotonic(), ready)
    return ready


async def get_connection(connection_id: str, integration_key: str) -> NangoConnection:
    """One connection, without asking Nango to return its credentials'
    refresh token."""
    resp = await _send(
        "GET",
        f"/connections/{quote(connection_id, safe='')}",
        params={"provider_config_key": integration_key},
    )
    _raise_for(resp)
    data = resp.json()
    return NangoConnection(
        connection_id=str(data.get("connection_id", "")),
        provider_config_key=str(data.get("provider_config_key", "")),
        tags={str(k): str(v) for k, v in (data.get("tags") or {}).items()},
        connection_config=dict(data.get("connection_config") or {}),
    )


async def list_org_connections(organization_id: UUID) -> list[tuple[str, str]]:
    """Every connection Nango holds with the workspace's tag, saved by Hail
    or not (a sign-in whose save never happened): (connection id,
    integration key). Pages through the whole list."""
    org = str(organization_id)
    found: list[tuple[str, str]] = []
    for page in range(LIST_MAX_PAGES):
        resp = await _send(
            "GET",
            "/connections",
            params={
                f"tags[{ORG_TAG}]": org,
                "limit": str(LIST_PAGE),
                "page": str(page),
            },
        )
        _raise_for(resp)
        rows = resp.json().get("connections") or []
        found.extend(
            (str(c["connection_id"]), str(c["provider_config_key"]))
            for c in rows
            if c.get("connection_id") and c.get("provider_config_key")
            # Never trust the filter alone: a Nango that ignored it would
            # list every workspace's connections, and the caller deletes
            # them.
            and isinstance(c.get("tags"), dict)
            and str(c["tags"].get(ORG_TAG, "")) == org
        )
        if len(rows) < LIST_PAGE:
            break
    return found


async def delete_connection(connection_id: str, integration_key: str) -> None:
    """Delete the connection in Nango (its stored sign-in goes with it). A
    connection Nango no longer has counts as deleted."""
    resp = await _send(
        "DELETE",
        f"/connections/{quote(connection_id, safe='')}",
        params={"provider_config_key": integration_key},
    )
    if _gone(resp, connection_id, integration_key):
        return
    _raise_for(resp)


def _gone(resp: httpx.Response, connection_id: str, integration_key: str) -> bool:
    """Nango no longer has the connection. Its delete answers 400 with
    the code ``unknown_connection`` for that, not 404."""
    if resp.status_code == 404:
        return True
    if resp.status_code != 400:
        return False
    try:
        error = resp.json().get("error")
    except (ValueError, AttributeError):
        return False
    if isinstance(error, dict) and error.get("code") == "unknown_connection":
        # Also what a renamed integration key answers: say so, in case the
        # sign-in is still stored under the new key.
        logger.warning(
            "Nango has no connection %s under %s", connection_id, integration_key
        )
        return True
    return False


async def proxy(
    method: str,
    path: str,
    *,
    connection_id: str,
    integration_key: str,
    params: dict[str, str] | None = None,
    json: dict[str, Any] | None = None,
    form: dict[str, str] | None = None,
    headers: dict[str, str] | None = None,
) -> Any:
    """Send one request to the tool through Nango with the connection's
    sign-in. ``path`` is the tool's own API path (``/api/v2/...``);
    ``headers`` go to the tool too (Nango forwards only those with its
    prefix); an ``Authorization`` there replaces the connection's own
    sign-in. Returns the parsed JSON answer (None for an empty one)."""
    if form is not None:
        # Nango reads the form, then sends it on as JSON unless told so.
        headers = {
            "Content-Type": "application/x-www-form-urlencoded",
            **(headers or {}),
        }
    resp = await _send(
        method,
        "/proxy" + path,
        params=params,
        json=json,
        data=form,
        headers={
            "Connection-Id": connection_id,
            "Provider-Config-Key": integration_key,
            **{f"Nango-Proxy-{name}": v for name, v in (headers or {}).items()},
        },
    )
    _raise_for(resp)
    if not resp.content:
        return None
    return resp.json()


# Nango's own answers to Hail's key (not the workspace's sign-in).
NANGO_KEY_CODES: Final = frozenset(
    {
        "unknown_account",
        "invalid_secret_key",
        "invalid_secret_key_format",
        "missing_auth_header",
        "malformed_auth_header",
    }
)


def refused_hail_key(exc: NangoError) -> bool:
    """Nango itself refused Hail's own key, not the workspace's sign-in to
    the tool."""
    error = exc.body.get("error") if isinstance(exc.body, dict) else None
    return isinstance(error, dict) and error.get("code") in NANGO_KEY_CODES
