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

__all__ = ["send_never_left"]


def _status_refused(status: int | None) -> bool:
    # A 4xx answer (bad credentials, rate limit) means the carrier read the
    # request and did not create a message. A 5xx may come after it did.
    return status is not None and 400 <= status < 500


def send_never_left(exc: BaseException) -> bool:
    """True when ``exc`` from ``send_sms`` proves the carrier never created
    the message: the connection was never made (refused, DNS, connect
    timeout, no free connection), or the carrier answered with a 4xx.

    False for every error with an unknown outcome: a read timeout or a
    connection dropped after the request was written may come after the
    carrier sent the text."""
    if isinstance(exc, TwilioRestException):
        return _status_refused(exc.status)
    if isinstance(exc, httpx.HTTPStatusError):
        return _status_refused(exc.response.status_code)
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
