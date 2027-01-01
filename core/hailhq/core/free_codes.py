"""Phone check codes and the rate limits on them.

Every phone check code is free: Hail pays for the text or the short call,
and no code needs credits or a plan. Rate limits stop abuse instead: SMS
toll fraud (codes to numbers that earn the sender money) and pumping codes
at one phone. Each code is a row in ``free_code_sends``.
:func:`reserve_code` counts every limit in :data:`CODE_LIMITS` from those
rows under one lock and adds the row; the caller commits before any
carrier call, so the lock is held only to count and add. ``undo_code``
drops the row of a send that never went out (:func:`forget_free_code`).
"""

from __future__ import annotations

import logging
import math
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Literal
from uuid import UUID

from hailhq.core.db import key_lock
from hailhq.core.models import FreeCodeSend
from sqlalchemy import delete, or_, select, text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

logger = logging.getLogger(__name__)

# ``trial``: a workspace trying Hail (its welcome code, the phone for its free
# trial calls): no number of its own and no plan. ``number``: every other one, and the operator's shared key.
CodeKind = Literal["trial", "number"]
# What a limit counts: codes to one phone, to one phone from one sender (the
# workspace, or the person in any workspace), from one workspace, from one
# person in all their workspaces, or from every workspace of the limit's kind.
CodeScope = Literal["phone", "sender_phone", "workspace", "person", "all"]

# How long a person who asks for a few codes in a row waits at most for the
# next one. Only the limits per day and for all workspaces wait longer.
CODE_WAIT = timedelta(seconds=30)
_HOUR = timedelta(hours=1)
_DAY = timedelta(days=1)


@dataclass(frozen=True)
class _Limit:
    scope: CodeScope
    # The codes it counts and limits; None: every code.
    kind: CodeKind | None
    window: timedelta
    size: int


# Every limit on codes. The first of each pair is the one a person can reach
# by asking again and again: it is over within ``CODE_WAIT``. The one per day
# is far above what a person who checks a phone needs: it stops a script, and
# keeps one sender from using up the limits for all below.
CODE_LIMITS: tuple[_Limit, ...] = (
    # One sender to one phone. Smaller than the phone's own limit below, so
    # one person, with any number of workspaces, cannot use it up and stop
    # the codes of the phone's owner.
    _Limit("sender_phone", None, CODE_WAIT, 3),
    _Limit("sender_phone", None, _DAY, 10),
    # One phone, from every workspace.
    _Limit("phone", None, CODE_WAIT, 5),
    _Limit("phone", None, _DAY, 15),
    # A workspace trying Hail checks its own phone or two. A person counts
    # the same in all their workspaces, so new workspaces add no codes.
    _Limit("workspace", "trial", CODE_WAIT, 5),
    _Limit("workspace", "trial", _DAY, 10),
    _Limit("person", "trial", CODE_WAIT, 5),
    _Limit("person", "trial", _DAY, 10),
    # A customer's workspace checks its team's phones.
    _Limit("workspace", "number", CODE_WAIT, 20),
    _Limit("workspace", "number", _DAY, 60),
    _Limit("person", "number", CODE_WAIT, 20),
    _Limit("person", "number", _DAY, 60),
    # Every workspace trying Hail together. A code text abroad can cost
    # Hail tens of cents, and many signups can each send codes to numbers
    # that earn a fraudster money: this bounds the worst hour and day, with
    # room for a busy launch day. An hour holds many times one sender's day,
    # so a few senders cannot use it up. Reaching it is logged at error level.
    _Limit("all", "trial", _HOUR, 200),
    _Limit("all", "trial", _DAY, 600),
    # Every customer workspace together, apart from the signups, so a wave of
    # signups never stops their codes. Far above normal use, and many times
    # one workspace's limit, so a few accounts cannot fill it: it bounds what
    # many accounts with a cheap number each can cost Hail.
    _Limit("all", "number", _HOUR, 1500),
    _Limit("all", "number", _DAY, 3000),
)
# Rows older than this count toward nothing.
_KEEP = max(limit.window for limit in CODE_LIMITS)


@dataclass(frozen=True)
class CodeLimit:
    """A limit that refuses one more code: its scope, and the seconds until
    a code fits again (the ``Retry-After``)."""

    scope: CodeScope
    retry_after: int


# The longest a code waits for the lock on codes. The lock is held only to
# count and add a row (never across a carrier call), so a longer wait means
# trouble: the caller answers "try again" instead of piling up.
_LOCK_TIMEOUT = "3s"
_LOCK_KEY = "phone_check_free_codes"
# Postgres's lock_not_available.
_LOCK_NOT_AVAILABLE = "55P03"


class FreeCodesBusy(Exception):
    """The lock on codes did not come within ``_LOCK_TIMEOUT``. The
    transaction is aborted: roll back."""


async def bounded_lock(db: AsyncSession, key: str) -> None:
    """``key_lock``, waited for at most ``_LOCK_TIMEOUT``. Raises
    :class:`FreeCodesBusy` when it does not come in time."""
    await db.execute(text(f"SET LOCAL lock_timeout = '{_LOCK_TIMEOUT}'"))
    try:
        await key_lock(db, key)
    except DBAPIError as exc:
        if getattr(exc.orig, "sqlstate", None) == _LOCK_NOT_AVAILABLE:
            raise FreeCodesBusy() from exc
        raise
    # Later locks in this transaction (a pool line, a row) wait as usual.
    await db.execute(text("SET LOCAL lock_timeout = DEFAULT"))


def wait_words(seconds: float) -> str:
    """A wait in words, rounded up: "30 seconds", "a minute", "3 minutes",
    "an hour", "3 hours"."""
    if (whole := math.ceil(seconds)) < 60:
        return f"{whole} seconds" if whole > 1 else "a second"
    if seconds <= 60:
        return "a minute"
    if seconds < 3600:
        return f"{math.ceil(seconds / 60)} minutes"
    if seconds <= 3600:
        return "an hour"
    return f"{math.ceil(seconds / 3600)} hours"


async def code_limit(
    db: AsyncSession,
    kind: CodeKind,
    *,
    organization_id: UUID,
    user_id: UUID | None,
    phone: str,
    now: datetime | None = None,
) -> CodeLimit | None:
    """The limit in :data:`CODE_LIMITS` that refuses one more code of this
    ``kind``, or None when it fits. With several, the one with the longest
    wait. No person asking (the operator's shared key): no person limit.

    Read without the lock on codes, it lets a refused request answer at
    once, never waiting on that lock; :func:`reserve_code` reads it again
    under the lock."""
    now = (now or datetime.now(UTC)).astimezone(UTC)
    who = [
        FreeCodeSend.organization_id == organization_id,
        FreeCodeSend.phone_e164 == phone,
        # For the limits across every workspace of this kind.
        FreeCodeSend.kind == kind,
    ]
    if user_id is not None:
        who.append(FreeCodeSend.user_id == user_id)
    rows = (
        await db.execute(
            select(
                FreeCodeSend.kind,
                FreeCodeSend.organization_id,
                FreeCodeSend.user_id,
                FreeCodeSend.phone_e164,
                FreeCodeSend.sent_at,
            )
            .where(FreeCodeSend.sent_at > now - _KEEP, or_(*who))
            .order_by(FreeCodeSend.sent_at)
        )
    ).all()
    in_scope = {
        "phone": lambda r: r.phone_e164 == phone,
        "sender_phone": lambda r: (
            r.phone_e164 == phone
            and (
                r.organization_id == organization_id
                or (user_id is not None and r.user_id == user_id)
            )
        ),
        "workspace": lambda r: r.organization_id == organization_id,
        "person": lambda r: r.user_id == user_id,
        "all": lambda r: True,
    }
    worst: CodeLimit | None = None
    for limit in CODE_LIMITS:
        if limit.kind not in (None, kind):
            continue
        if limit.scope == "person" and user_id is None:
            continue
        times = [
            r.sent_at
            for r in rows
            if r.sent_at > now - limit.window
            and (limit.kind is None or r.kind == limit.kind)
            and in_scope[limit.scope](r)
        ]
        if len(times) < limit.size:
            continue
        # The code that must leave the window for one more to fit.
        until = times[len(times) - limit.size] + limit.window
        wait = max(math.ceil((until - now).total_seconds()), 1)
        if limit.scope == "all":
            logger.error(
                "code limit across every %s workspace reached: %d codes in the "
                "last %s",
                limit.kind,
                len(times),
                limit.window,
            )
        if worst is None or wait > worst.retry_after:
            worst = CodeLimit(limit.scope, wait)
    return worst


async def reserve_code(
    db: AsyncSession,
    kind: CodeKind,
    *,
    organization_id: UUID,
    user_id: UUID | None,
    phone: str,
    sent_at: datetime,
) -> CodeLimit | None:
    """Under the lock on codes, read :func:`code_limit` and, when this code
    fits, add its row and return None; else return the limit that refused
    it. Rows past every window are dropped here too.

    Raises :class:`FreeCodesBusy` when the lock does not come in time. The
    caller commits before any carrier call."""
    # Taken last, after the workspace and phone locks ``issue_code`` takes.
    await bounded_lock(db, _LOCK_KEY)
    sent_at = sent_at.astimezone(UTC)
    await db.execute(delete(FreeCodeSend).where(FreeCodeSend.sent_at < sent_at - _KEEP))
    if refused := await code_limit(
        db,
        kind,
        organization_id=organization_id,
        user_id=user_id,
        phone=phone,
        now=sent_at,
    ):
        return refused
    db.add(
        FreeCodeSend(
            kind=kind,
            organization_id=organization_id,
            user_id=user_id,
            phone_e164=phone,
            sent_at=sent_at,
        )
    )
    await db.flush()
    return None


async def forget_free_code(
    db: AsyncSession, organization_id: UUID, phone: str, sent_at: str
) -> None:
    """Drop the code row of a send that never went out (``sent_at``: the
    send's ``send_log`` time). Fewer rows only loosen the limits, so no lock
    on codes is needed."""
    await db.execute(
        delete(FreeCodeSend).where(
            FreeCodeSend.organization_id == organization_id,
            FreeCodeSend.phone_e164 == phone,
            FreeCodeSend.sent_at == datetime.fromisoformat(sent_at),
        )
    )


__all__ = [
    "CODE_LIMITS",
    "CODE_WAIT",
    "CodeKind",
    "CodeLimit",
    "CodeScope",
    "FreeCodesBusy",
    "bounded_lock",
    "code_limit",
    "forget_free_code",
    "reserve_code",
    "wait_words",
]
