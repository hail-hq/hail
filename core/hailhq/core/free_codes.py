"""Phone check codes and the rate limits on them.

Every phone check code is free: Hail pays for the text or the short call,
and no code needs credits or a plan. Rate limits stop abuse instead: SMS
toll fraud (codes to numbers that earn the sender money) and pumping codes
at one phone. Each code is a row in ``free_code_sends``.
:func:`reserve_code` counts every limit in :data:`CODE_LIMITS` from those
rows under one lock and adds the row; the caller commits before any
carrier call, so the lock is held only to count and add. ``undo_code``
drops the row of a send that never went out (:func:`forget_free_code`), or
marks it when the carrier refused it (:func:`mark_refused`): it uses up none
of the limits on sent codes, only limits of its own.
"""

from __future__ import annotations

import logging
import math
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Literal
from uuid import UUID

import phonenumbers
from hailhq.core.db import key_lock
from hailhq.core.models import FreeCodeSend, PlatformFlag
from sqlalchemy import delete, or_, select, text, update
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

logger = logging.getLogger(__name__)

# ``trial``: a workspace trying Hail (its welcome code, the phone for its free
# trial calls): no number of its own and no plan. ``number``: every other one, and the operator's shared key.
CodeKind = Literal["trial", "number"]
# How a code goes out.
CodeMethod = Literal["sms", "call"]
# What a limit counts: codes to one phone, to one phone from one sender (the
# workspace, or the person in any workspace), from one workspace, from one
# person in all their workspaces, or from every workspace of the limit's kind,
# to one country or in all. ``off``: staff stopped these codes.
CodeScope = Literal[
    "phone", "sender_phone", "workspace", "person", "country", "all", "off"
]

_HOUR = timedelta(hours=1)
_DAY = timedelta(days=1)


@dataclass(frozen=True)
class _Limit:
    scope: CodeScope
    # The codes it counts and limits; None: every code.
    kind: CodeKind | None
    window: timedelta
    size: int
    # Counts the codes the carrier refused instead of the sent ones.
    refused: bool = False


# Every limit on codes. Each leaves room for a real person to check a few
# phones and ask for a new code a few times.
CODE_LIMITS: tuple[_Limit, ...] = (
    # One sender to one phone: a code and a couple of new ones. Smaller than
    # the phone's own limit below, so one person, with any number of
    # workspaces, cannot use it up and stop the codes of the phone's owner.
    _Limit("sender_phone", None, _HOUR, 3),
    _Limit("sender_phone", None, _DAY, 6),
    # One phone, from every workspace.
    _Limit("phone", None, _HOUR, 5),
    _Limit("phone", None, _DAY, 12),
    # A workspace trying Hail checks its own phone or two. A person counts
    # the same in all their workspaces, so new workspaces add no codes.
    _Limit("workspace", "trial", _HOUR, 5),
    _Limit("workspace", "trial", _DAY, 10),
    _Limit("person", "trial", _HOUR, 5),
    _Limit("person", "trial", _DAY, 10),
    # A customer's workspace checks its team's phones.
    _Limit("workspace", "number", _HOUR, 20),
    _Limit("workspace", "number", _DAY, 60),
    _Limit("person", "number", _HOUR, 20),
    _Limit("person", "number", _DAY, 60),
    # Every workspace trying Hail together. A code text abroad can cost
    # Hail tens of cents, and many signups can each send codes to numbers
    # that earn a fraudster money: this bounds the worst hour and day, with
    # room for a busy launch day. Reaching it is logged at error level.
    _Limit("all", "trial", _HOUR, 100),
    _Limit("all", "trial", _DAY, 600),
    # Every customer workspace together, apart from the signups, so a wave of
    # signups never stops their codes. Far above normal use, and many times
    # one workspace's limit, so a few accounts cannot fill it: it bounds what
    # many accounts with a cheap number each can cost Hail.
    _Limit("all", "number", _HOUR, 500),
    _Limit("all", "number", _DAY, 3000),
    # Every workspace trying Hail, to one country: codes sent to earn money
    # go to one country's numbers, so its codes stop before every signup's.
    # Not for NO_COUNTRY_LIMIT.
    _Limit("country", "trial", _HOUR, 20),
    # Codes the carrier refused. They use up nothing above, so an honest
    # person keeps their codes, but each costs a carrier request. A failure
    # on Hail's side counts toward no limit here, and no limit covers every
    # workspace: an outage, or one country the carrier refuses, must not
    # lock everyone out.
    _Limit("workspace", "trial", _HOUR, 5, refused=True),
    _Limit("person", "trial", _HOUR, 5, refused=True),
    _Limit("workspace", "number", _HOUR, 20, refused=True),
    _Limit("person", "number", _HOUR, 20, refused=True),
)
# A code there costs Hail about a cent and its numbers earn their owner no
# money, and most signups are there: the limits for all are enough.
NO_COUNTRY_LIMIT = frozenset({"US", "CA"})
# platform_flags key: "true" stops every ``trial`` code at once (an abuse
# stop). Customers' codes keep going out.
TRIAL_CODES_DISABLED_FLAG = "trial_phone_codes_disabled"
# Rows older than this count toward nothing.
_KEEP = max(limit.window for limit in CODE_LIMITS)


@dataclass(frozen=True)
class CodeLimit:
    """A limit that refuses one more code: its scope, the seconds until
    a code fits again (the ``Retry-After``), and whether it counts the code
    texts the carrier refused (then only texts stop)."""

    scope: CodeScope
    retry_after: int
    refused: bool = False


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


def _country(e164: str) -> str | None:
    return phonenumbers.region_code_for_number(phonenumbers.parse(e164))


async def _trial_codes_disabled(db: AsyncSession) -> bool:
    value = await db.scalar(
        select(PlatformFlag.value).where(PlatformFlag.key == TRIAL_CODES_DISABLED_FLAG)
    )
    return value == "true"


async def code_limit(
    db: AsyncSession,
    kind: CodeKind,
    *,
    organization_id: UUID,
    user_id: UUID | None,
    phone: str,
    method: CodeMethod = "sms",
    now: datetime | None = None,
) -> CodeLimit | None:
    """The limit in :data:`CODE_LIMITS` that refuses one more code of this
    ``kind``, or None when it fits. With several, the one with the longest
    wait. No person asking (the operator's shared key): no person limit. The
    limits on refused codes stop only texts: a carrier refuses texts, and a
    refused text tells the person to use a call.

    Read without the lock on codes, it lets a refused request answer at
    once, never waiting on that lock; :func:`reserve_code` reads it again
    under the lock."""
    now = (now or datetime.now(UTC)).astimezone(UTC)
    if kind == "trial" and await _trial_codes_disabled(db):
        return CodeLimit("off", int(_HOUR.total_seconds()))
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
                FreeCodeSend.refused,
            )
            .where(FreeCodeSend.sent_at > now - _KEEP, or_(*who))
            .order_by(FreeCodeSend.sent_at)
        )
    ).all()
    country = _country(phone)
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
        # An erased phone has no country left to count.
        "country": lambda r: (
            r.phone_e164 is not None and _country(r.phone_e164) == country
        ),
        "all": lambda r: True,
    }
    worst: CodeLimit | None = None
    for limit in CODE_LIMITS:
        if limit.kind not in (None, kind):
            continue
        if limit.refused and method != "sms":
            continue
        if limit.scope == "person" and user_id is None:
            continue
        if limit.scope == "country" and country in NO_COUNTRY_LIMIT:
            continue
        times = [
            r.sent_at
            for r in rows
            if r.sent_at > now - limit.window
            and r.refused == limit.refused
            and (limit.kind is None or r.kind == limit.kind)
            and in_scope[limit.scope](r)
        ]
        if len(times) < limit.size:
            continue
        # The code that must leave the window for one more to fit.
        until = times[len(times) - limit.size] + limit.window
        wait = max(math.ceil((until - now).total_seconds()), 1)
        if limit.scope in ("all", "country"):
            logger.error(
                "code limit across every %s workspace reached%s: %d codes in "
                "the last %s",
                limit.kind,
                f" for {country}" if limit.scope == "country" else "",
                len(times),
                limit.window,
            )
        if worst is None or wait > worst.retry_after:
            worst = CodeLimit(limit.scope, wait, limit.refused)
    return worst


async def reserve_code(
    db: AsyncSession,
    kind: CodeKind,
    *,
    organization_id: UUID,
    user_id: UUID | None,
    phone: str,
    sent_at: datetime,
    method: CodeMethod = "sms",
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
        method=method,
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


def _row_of(organization_id: UUID, phone: str, sent_at: str) -> tuple:
    """The code row of one send (``sent_at``: its ``send_log`` time)."""
    return (
        FreeCodeSend.organization_id == organization_id,
        FreeCodeSend.phone_e164 == phone,
        FreeCodeSend.sent_at == datetime.fromisoformat(sent_at),
    )


async def forget_free_code(
    db: AsyncSession, organization_id: UUID, phone: str, sent_at: str
) -> None:
    """Drop the code row of a send that never reached a carrier. Fewer rows
    only loosen the limits, so no lock on codes is needed."""
    await db.execute(
        delete(FreeCodeSend).where(*_row_of(organization_id, phone, sent_at))
    )


async def mark_refused(
    db: AsyncSession, organization_id: UUID, phone: str, sent_at: str
) -> None:
    """Mark the code row of a send the carrier refused: it moves from the
    limits on sent codes to the ones on refused codes. No lock on codes: the
    codes at a carrier at once are bounded by the limits on sent codes."""
    await db.execute(
        update(FreeCodeSend)
        .where(*_row_of(organization_id, phone, sent_at))
        .values(refused=True)
        .execution_options(synchronize_session=False)
    )


__all__ = [
    "CODE_LIMITS",
    "NO_COUNTRY_LIMIT",
    "TRIAL_CODES_DISABLED_FLAG",
    "CodeKind",
    "CodeLimit",
    "CodeMethod",
    "CodeScope",
    "FreeCodesBusy",
    "bounded_lock",
    "code_limit",
    "forget_free_code",
    "mark_refused",
    "reserve_code",
]
