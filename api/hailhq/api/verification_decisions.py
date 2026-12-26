"""Ping the website once a verification is approved or rejected, so it
emails the org's owners (``notify_verification_decided``), and once a number
registration saved before payment is with the carrier
(``notify_verification_started``).

Every path that moves a verification (carrier poll, a draft the carrier
refuses, superadmin reject, a bought number's refused registration, a late
filing or its retry) sets ``state`` on the ORM row. These session listeners
collect such rows at flush and ping after the commit, so no path has to
remember the call, and a change that is rolled back sends nothing. A Core
``update()`` of the state column would bypass them; none exists."""

from __future__ import annotations

from hailhq.core.internal_webhook import (
    notify_verification_decided,
    notify_verification_started,
)
from hailhq.core.models import CarrierVerification
from sqlalchemy import event, inspect
from sqlalchemy.orm import Session

_DECIDED = ("approved", "rejected")
# In ``provider_refs`` of a number registration that was saved before payment
# and filed later (hailhq.api.routes.verifications.KEPT_FROM). A row becomes
# 'submitted' once, so its start is told once. One paid at once has no mark:
# the person who sent it saw it go.
_FILED_LATE = "kept_from"
_KEY = "verifications_decided"
_STARTED = "verifications_started"


@event.listens_for(Session, "after_flush")
def _collect(session: Session, _flush_context) -> None:
    for obj in (*session.new, *session.dirty):
        if (
            not isinstance(obj, CarrierVerification)
            or not inspect(obj).attrs.state.history.added
        ):
            continue
        if obj.state in _DECIDED:
            session.info.setdefault(_KEY, set()).add(obj.id)
        elif obj.state == "submitted" and _FILED_LATE in (obj.provider_refs or {}):
            session.info.setdefault(_STARTED, set()).add(obj.id)


@event.listens_for(Session, "after_commit")
def _ping(session: Session) -> None:
    for verification_id in session.info.pop(_KEY, ()):
        notify_verification_decided(str(verification_id))
    for verification_id in session.info.pop(_STARTED, ()):
        notify_verification_started(str(verification_id))


@event.listens_for(Session, "after_rollback")
def _drop(session: Session) -> None:
    session.info.pop(_KEY, None)
    session.info.pop(_STARTED, None)
