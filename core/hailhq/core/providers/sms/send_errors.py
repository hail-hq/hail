"""Which ``SmsProvider.send_sms`` errors prove the text never left.

The adapters let transport errors pass through: ``requests`` errors from
the Twilio SDK, ``httpx`` errors from the Telnyx client. A caller that
must not bill or count a text that was never sent asks here.
"""

from __future__ import annotations

import httpx
import requests
from twilio.base.exceptions import TwilioRestException
from urllib3.exceptions import ConnectTimeoutError

__all__ = ["send_never_left", "send_refused_for_recipient"]


# Answers that mean the carrier read the request and created no message:
# a bad request, bad credentials, no access, no such resource, a rejected
# body, a rate limit. Any other status (a 408 timeout, a 409 conflict, a
# 5xx) may come after it did.
_REFUSED_STATUSES = frozenset({400, 401, 403, 404, 422, 429})
# Of those, the answers about the request itself (its recipient or body):
# a bad request or a rejected body. Bad credentials, no access, no such
# resource and a rate limit are about Hail's own account and setup.
_RECIPIENT_REFUSED_STATUSES = frozenset({400, 422})


def _status_refused(status: int | None) -> bool:
    return status in _REFUSED_STATUSES


def _status(exc: BaseException) -> int | None:
    if isinstance(exc, TwilioRestException):
        return exc.status
    if isinstance(exc, httpx.HTTPStatusError):
        return exc.response.status_code
    return None


def send_refused_for_recipient(exc: BaseException) -> bool:
    """True when ``exc`` from ``send_sms`` is the carrier refusing this
    request (for example a number it cannot text), not a failure of Hail's
    own account, setup or connection. Such a send never left
    (:func:`send_never_left`)."""
    return _status(exc) in _RECIPIENT_REFUSED_STATUSES


def send_never_left(exc: BaseException) -> bool:
    """True when ``exc`` from ``send_sms`` proves the carrier never created
    the message: the connection was never made (refused, DNS, connect
    timeout, no free connection), or the carrier answered with a refusal
    (400, 401, 403, 404, 422, 429).

    False for every error with an unknown outcome: a read timeout or a
    connection dropped after the request was written may come after the
    carrier sent the text."""
    if isinstance(exc, (TwilioRestException, httpx.HTTPStatusError)):
        return _status_refused(_status(exc))
    if isinstance(exc, (httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout)):
        return True
    if isinstance(exc, requests.exceptions.ConnectTimeout):
        return True
    if isinstance(exc, requests.exceptions.ConnectionError):
        # A failed connect arrives wrapped: the retry error's reason is the
        # connect error (NewConnectionError, NameResolutionError and the
        # connect timeout all derive from ConnectTimeoutError). A dropped
        # connection after the write is a ProtocolError: unknown.
        cause = exc.args[0] if exc.args else None
        return isinstance(cause, ConnectTimeoutError) or isinstance(
            getattr(cause, "reason", None), ConnectTimeoutError
        )
    return False
