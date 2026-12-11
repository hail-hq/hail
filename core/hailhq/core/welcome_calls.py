"""Hail's signup welcome call: the rules shared by the API and the voicebot.

A new user who gives a phone number on the signup contact card gets one call
from Hail's AI voice agent, about 45 seconds later, from the shared pool
line. Hail pays for it: the voicebot writes no ``usage_events`` row for it,
so the website's rater never charges the workspace. The API places and
follows the call (``hailhq.api.welcome_calls``); hail-website asks for it
with ``POST /internal/welcome-calls``.

One welcome call per user and one per phone, ever (``welcome_calls`` unique
keys). At most :data:`MAX_ATTEMPTS` dials: a call that reaches no person is
tried once more after :data:`NO_ANSWER_RETRY`.
"""

from __future__ import annotations

from collections.abc import Mapping
from datetime import timedelta
from typing import Any

from hailhq.core.schemas import WELCOME_CALL_METADATA_PREFIX

__all__ = [
    "CALL_SOURCE",
    "CARRIER_RETRY",
    "DIAL_DELAY",
    "MAX_ATTEMPTS",
    "MAX_DURATION_SECONDS",
    "NO_ANSWER_RETRY",
    "POOL_BUSY_RETRY",
    "POOL_WAIT_LIMIT",
    "STATUSES",
    "WELCOME_CALL_META",
    "hail_pays",
]

# calls.metadata key holding the welcome_calls row id. Starts with the
# reserved prefix, so POST /calls refuses it and no customer call can be
# made free by setting it.
WELCOME_CALL_META = f"{WELCOME_CALL_METADATA_PREFIX}_id"
# calls.metadata ``source``, as on the website's own welcome call, so the
# console's activity views show it the same way.
CALL_SOURCE = "welcome"

# From the request to the first dial: the person is still on the signup
# screens when the phone rings.
DIAL_DELAY = timedelta(seconds=45)
# Dials per welcome call, first try included.
MAX_ATTEMPTS = 2
# After a call that rang out, was busy or reached voicemail.
NO_ANSWER_RETRY = timedelta(minutes=10)
# After a dial that failed before or while ringing (carrier, LiveKit).
CARRIER_RETRY = timedelta(minutes=1)
# No free pool line: no dial happened, so no attempt counts. Try again
# after this, until POOL_WAIT_LIMIT after the row was created.
POOL_BUSY_RETRY = timedelta(minutes=1)
POOL_WAIT_LIMIT = timedelta(minutes=30)
# The prompt asks for under 90 seconds. The rest covers ringing and a
# person who keeps talking; the voicebot ends the call at the limit.
MAX_DURATION_SECONDS = 240

# welcome_calls.status values (the table's CHECK holds the same list):
# scheduled  waits for due_at
# calling    a call is placed (last_call_id) and has not ended
# answered   a person picked up: the summary email follows
# unanswered no person after MAX_ATTEMPTS dials, or no pool line in time
# refused    the phone is not a destination Hail calls
STATUSES = ("scheduled", "calling", "answered", "unanswered", "refused")


def hail_pays(call_metadata: Mapping[str, Any] | None) -> bool:
    """True for a call Hail pays for: no usage is recorded for it."""
    return bool(call_metadata) and WELCOME_CALL_META in call_metadata
