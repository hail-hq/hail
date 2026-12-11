"""Hail's own Google Cloud access: one service account for every Google API
Hail calls with its own account (Gemini models on Vertex AI, the Gemini
voice list, Places API (New)).

``GOOGLE_CLOUD_PROJECT`` names the project and ``GOOGLE_APPLICATION_CREDENTIALS``
the service account's key file, which Google's Application Default
Credentials read. No project: no house Google API is used. A workspace's own
Gemini API key never goes through here.

A new Google API joins by turning it on in the project and, when it needs
one, granting the service account its role.
"""

from __future__ import annotations

import asyncio
import logging
import os
import re
import time
from functools import partial

import google.auth
from google.auth.exceptions import DefaultCredentialsError, GoogleAuthError
from google.auth.transport.requests import Request
from hailhq.core.config import settings
from hailhq.core.urls import join_url

# Google's own SDKs (the LiveKit Gemini plugins) read the key file from the
# environment, which a .env file alone does not set outside Docker.
if settings.google_application_credentials:
    os.environ.setdefault(
        "GOOGLE_APPLICATION_CREDENTIALS", settings.google_application_credentials
    )

log = logging.getLogger(__name__)

# cloud-platform covers Vertex AI and Places; the Gemini voice list is on the
# Gemini API, which wants its own scope.
SCOPES = (
    "https://www.googleapis.com/auth/cloud-platform",
    "https://www.googleapis.com/auth/generative-language",
)
# A token refresh is one HTTP request; a call or a typed search never waits
# longer for it.
AUTH_TIMEOUT = 4.0
# After a failed credential lookup, wait this long before trying again.
_RETRY_SECONDS = 60.0
# ``slow``: the last failed lookup timed out, not refused (no key file).
_auth: dict[str, object] = {"credentials": None, "failed_at": None, "slow": False}


class GoogleCloudUnavailable(RuntimeError):
    """No project is set, or its credentials could not be loaded in time."""


def configured() -> bool:
    return bool(settings.google_cloud_project)


def project() -> str:
    return settings.google_cloud_project


# Where a model runs: Google's global endpoint, the EU or US multi-region,
# or one region (europe-west3). Each path takes the location that answers it
# fastest from the server (docs/public/self-host/operations.md).
_MULTI_REGIONS = ("global", "eu", "us")
_REGION = re.compile(r"[a-z]+-[a-z]+[0-9]+")


def _location(key: str, value: str, *, regions: bool) -> str:
    if value in _MULTI_REGIONS or (regions and _REGION.fullmatch(value)):
        return value
    allowed = "global, eu, us" + (", or one region" if regions else "")
    raise ValueError(f"{key} must be {allowed}.")


def location() -> str:
    """Gemini speech, and every model with no location of its own. Google
    serves speech only on global, eu and us."""
    return _location(
        "GOOGLE_CLOUD_LOCATION",
        settings.google_cloud_location or "global",
        regions=False,
    )


def chat_location() -> str:
    """Gemini chat models (the backup model, the voicemail check)."""
    return _location(
        "GOOGLE_CLOUD_CHAT_LOCATION",
        settings.google_cloud_chat_location or location(),
        regions=False,
    )


def embedding_location() -> str:
    """Knowledge base embeddings, which Google also serves in single regions."""
    return _location(
        "GOOGLE_CLOUD_EMBEDDING_LOCATION",
        settings.google_cloud_embedding_location or location(),
        regions=True,
    )


def vertex_base_url(where: str) -> str:
    """The project's Vertex AI root in location ``where``."""
    if where == "global":
        host = "aiplatform.googleapis.com"
    elif where in _MULTI_REGIONS:
        host = f"aiplatform.{where}.rep.googleapis.com"
    else:
        host = f"{where}-aiplatform.googleapis.com"
    return f"https://{host}/v1/projects/{project()}/locations/{where}"


def vertex_model_url(model: str, method: str, where: str) -> str:
    """The Vertex AI URL of one of Google's models in location ``where``,
    such as ``generateContent`` or ``predict``."""
    return join_url(
        vertex_base_url(where), f"publishers/google/models/{model}:{method}"
    )


def _credentials():
    if _auth["credentials"] is not None:
        return _auth["credentials"]
    failed_at = _auth["failed_at"]
    if failed_at is not None and time.monotonic() - failed_at < _RETRY_SECONDS:
        raise DefaultCredentialsError("Google Cloud credentials were unavailable.")
    try:
        credentials, _ = google.auth.default(scopes=list(SCOPES))
    except (GoogleAuthError, OSError):
        _auth.update(failed_at=time.monotonic(), slow=False)
        raise
    _auth.update(credentials=credentials, failed_at=None, slow=False)
    return credentials


def _headers(url: str) -> dict[str, str]:
    headers = {"x-goog-user-project": project()}
    _credentials().before_request(
        partial(Request(), timeout=AUTH_TIMEOUT), "POST", url, headers
    )
    return headers


def warm() -> None:
    """Load the credentials and a token before the first request, so the
    first knowledge search of a call does not wait for them. Fails open: the
    first request loads them instead."""
    if not configured():
        return
    try:
        _credentials().refresh(partial(Request(), timeout=AUTH_TIMEOUT))
    except Exception as exc:
        log.warning(
            "Google Cloud credentials could not load ahead of a call: %s",
            type(exc).__name__,
        )


async def auth_headers(url: str) -> dict[str, str]:
    """Signed headers for one request to ``url`` (a fresh token when the
    last one expired). Raises ``GoogleCloudUnavailable``."""
    if not configured():
        raise GoogleCloudUnavailable("GOOGLE_CLOUD_PROJECT is not set.")
    try:
        async with asyncio.timeout(AUTH_TIMEOUT):
            return await asyncio.to_thread(_headers, url)
    except asyncio.CancelledError:
        # A caller's shorter deadline (a 3 s search) ended the wait: the
        # lookup thread keeps running, so do not start one per request.
        if _auth["credentials"] is None:
            _auth.update(failed_at=time.monotonic(), slow=True)
        raise
    except (GoogleAuthError, OSError, TimeoutError) as exc:
        if isinstance(exc, TimeoutError) and _auth["credentials"] is None:
            # The lookup thread keeps running; do not start one per request.
            _auth.update(failed_at=time.monotonic(), slow=True)
        if _auth["slow"] and not isinstance(exc, TimeoutError):
            # The wait after a slow lookup: still slow, not missing.
            exc = TimeoutError()
        raise GoogleCloudUnavailable(
            "Google Cloud credentials are unavailable."
        ) from exc


async def available() -> bool:
    """Whether a project is set and its credentials load."""
    if not configured():
        return False
    try:
        location()
        async with asyncio.timeout(AUTH_TIMEOUT):
            await asyncio.to_thread(_credentials)
    except TimeoutError:
        if _auth["credentials"] is None:
            _auth.update(failed_at=time.monotonic(), slow=True)
        return False
    except (GoogleAuthError, OSError, ValueError):
        return False
    return True


def reset() -> None:
    """Forget loaded credentials (tests)."""
    _auth.update(credentials=None, failed_at=None, slow=False)
