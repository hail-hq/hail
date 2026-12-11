"""Which send errors prove a text never left (``send_never_left``)."""

from __future__ import annotations

import httpx
import pytest
import requests
from hailhq.core.providers.sms.send_errors import send_never_left
from twilio.base.exceptions import TwilioRestException
from urllib3.exceptions import (
    MaxRetryError,
    NameResolutionError,
    NewConnectionError,
    ProtocolError,
)

_REQUEST = httpx.Request("POST", "https://carrier.example/messages")


def _status(code: int) -> httpx.HTTPStatusError:
    return httpx.HTTPStatusError(
        "status", request=_REQUEST, response=httpx.Response(code, request=_REQUEST)
    )


def _wrapped(reason: Exception) -> requests.exceptions.ConnectionError:
    # How requests reports a failed connect: the retry error's reason.
    return requests.exceptions.ConnectionError(MaxRetryError(None, "/messages", reason))


@pytest.mark.parametrize(
    "exc",
    [
        httpx.ConnectError("refused", request=_REQUEST),
        httpx.ConnectTimeout("slow connect", request=_REQUEST),
        httpx.PoolTimeout("no connection", request=_REQUEST),
        _status(400),
        _status(401),
        _status(403),
        _status(404),
        _status(422),
        _status(429),
        requests.exceptions.ConnectTimeout("slow connect"),
        _wrapped(NewConnectionError(None, "refused")),
        _wrapped(NameResolutionError("carrier.example", None, "no such host")),
        TwilioRestException(401, "/Messages", "bad credentials", code=20003),
        TwilioRestException(429, "/Messages", "too many requests", code=20429),
    ],
)
def test_never_left(exc):
    assert send_never_left(exc) is True


@pytest.mark.parametrize(
    "exc",
    [
        httpx.ReadTimeout("slow answer", request=_REQUEST),
        httpx.ReadError("dropped", request=_REQUEST),
        httpx.RemoteProtocolError("dropped", request=_REQUEST),
        _status(408),
        _status(409),
        _status(410),
        _status(500),
        requests.exceptions.ReadTimeout("slow answer"),
        requests.exceptions.ConnectionError(ProtocolError("Connection aborted.")),
        _wrapped(ProtocolError("Connection aborted.")),
        TwilioRestException(500, "/Messages", "server error"),
        TwilioRestException(409, "/Messages", "conflict"),
        TimeoutError("slow"),
        RuntimeError("anything else"),
    ],
)
def test_unknown_outcome(exc):
    assert send_never_left(exc) is False
