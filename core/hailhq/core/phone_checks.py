"""Phone checks: proof a workspace can answer a phone it forwards or hands
calls to. ``issue_code`` returns the plain code to the sender (text or call);
only its HMAC is stored. Routes that send the code live in the API."""

from __future__ import annotations

import hashlib
import hmac
import logging
import secrets
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Literal
from uuid import UUID

from hailhq.core.config import settings
from hailhq.core.db import key_lock, org_lock
from hailhq.core.models import Call, PhoneCheck, PhoneNumber
from hailhq.core.schemas import TERMINAL_CALL_STATUSES
from hailhq.core.secret_cipher import SecretKeyMissing
from sqlalchemy import func, select, text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

logger = logging.getLogger(__name__)

CODE_TTL = timedelta(minutes=10)
MAX_CODE_TRIES = 5
# Codes to one phone from one workspace, per CODE_WINDOW.
MAX_SENDS_PER_PHONE = 5
# Codes to one phone from all workspaces together, per CODE_WINDOW.
MAX_SENDS_PER_PHONE_ALL = 10
# Different phones one workspace sends codes to, per CODE_WINDOW.
MAX_PHONES_PER_DAY = 20
CODE_WINDOW = timedelta(hours=24)

# calls.metadata key on a phone system ownership check call
# (``hailhq.core.sip_connections``). Every check key starts with
# ``PBX_CHECK_METADATA_PREFIX``, which POST /calls rejects. Kept here so
# this module imports nothing that imports the handover module.
CHECK_CALL_META = "pbx_check_number_id"

# The code call. calls.metadata key holding the check id; every key starts
# with ``PHONE_CHECK_METADATA_PREFIX``, which POST /calls refuses.
PHONE_CHECK_CALL_META = "phone_check_call"
# How long the phone may ring.
PHONE_CHECK_RING_SECONDS = 30
# How long the line may take after the answer: the voicebot's limit for
# saying it and the API's wait before it ends the call.
PHONE_CHECK_LINE_SECONDS = 30
# Room, dispatch and dial set-up before the phone rings.
PHONE_CHECK_SETUP_SECONDS = 15
# The Call row's bound for the stale call sweeper: setup, ring, line.
PHONE_CHECK_MAX_DURATION_SECONDS = (
    PHONE_CHECK_SETUP_SECONDS + PHONE_CHECK_RING_SECONDS + PHONE_CHECK_LINE_SECONDS
)
# Code calls a workspace may have open at once. Each holds a shared pool
# line, and an unanswered one costs nothing.
MAX_OPEN_CODE_CALLS = 1
# calls.metadata keys of Hail's own check calls (phone system ownership,
# phone code): no customer webhook, not a live call of the workspace.
CHECK_CALL_KEYS = (CHECK_CALL_META, PHONE_CHECK_CALL_META)

# Separates the phone check code key from every other use of the secret key.
_CODE_KEY_LABEL = b"hail phone check code v1"


class PhoneIsHailNumber(Exception):
    def __init__(self) -> None:
        super().__init__("Use a phone that is not a Hail number.")


class TooManyCodes(Exception):
    def __init__(self, retry_after: int) -> None:
        self.retry_after = retry_after
        super().__init__("Too many codes sent. Try again later.")


class CodeWrong(Exception):
    def __init__(self, tries_left: int) -> None:
        self.tries_left = tries_left
        super().__init__("That code is wrong.")


class CodeExpired(Exception):
    def __init__(self) -> None:
        super().__init__("That code expired. Ask for a new code.")


class CheckNotFound(Exception):
    def __init__(self) -> None:
        super().__init__("Phone check not found.")


@dataclass(frozen=True)
class CodeUndo:
    """The row's code state before a send replaced it, to put back with
    :func:`undo_code` when the send never went out."""

    check_id: UUID
    phone_e164: str
    issued_hash: str
    sent_at: str  # the send's ``send_log`` entry ``at``
    method: str
    code_hash: str | None
    code_expires_at: datetime | None
    code_attempts: int
    verified_at: datetime | None
    stopped_at: datetime | None
    # issue_code made the row for this send.
    created: bool = False


def _code_key() -> bytes:
    secret = settings.hail_provider_secret_key
    if not secret:
        raise SecretKeyMissing("HAIL_PROVIDER_SECRET_KEY must be set to check a phone")
    return hmac.new(secret.encode(), _CODE_KEY_LABEL, hashlib.sha256).digest()


def hash_code(check_id: UUID, code: str) -> str:
    """HMAC-SHA256 hex of a code over the row id: a code from another row
    never matches, and a plain hash of 6 digits would be reversed."""
    return hmac.new(
        _code_key(), f"{check_id}:{code}".encode(), hashlib.sha256
    ).hexdigest()


async def is_hail_number(db: AsyncSession, e164: str) -> bool:
    """True when ``e164`` is a live number of any workspace. A released
    number goes back to the carrier and can become a person's mobile."""
    found = await db.execute(
        select(PhoneNumber.id)
        .where(
            PhoneNumber.e164 == e164,
            PhoneNumber.provisioning_state.not_in(("released", "failed")),
        )
        .limit(1)
    )
    return found.first() is not None


# A code call counts as open until it ends or outlives its bound, the same
# bound the live-call count uses: a stuck row never blocks for long.
_CODE_CALL_LIVE = text(
    "now() <= COALESCE(calls.started_at, calls.requested_at) "
    "+ make_interval(secs => (COALESCE(calls.max_duration_seconds, "
    ":max_s) + :grace_s)::int)"
)


def _open_code_call_filters(org_id: UUID) -> tuple:
    return (
        Call.organization_id == org_id,
        Call.metadata_.has_key(PHONE_CHECK_CALL_META),
        Call.status.not_in(TERMINAL_CALL_STATUSES),
        _CODE_CALL_LIVE.bindparams(
            max_s=PHONE_CHECK_MAX_DURATION_SECONDS,
            grace_s=settings.hail_pool_release_grace_seconds,
        ),
    )


async def open_code_calls(db: AsyncSession, org_id: UUID) -> int:
    """The workspace's code calls that have not ended."""
    return await db.scalar(
        select(func.count()).select_from(Call).where(*_open_code_call_filters(org_id))
    )


async def code_call_retry_after(
    db: AsyncSession, org_id: UUID, *, now: datetime | None = None
) -> int:
    """Seconds until the workspace's first open code call stops counting
    as open: the time left to the same bound :func:`open_code_calls` uses.
    At least 1. The call may end sooner."""
    now = (now or datetime.now(UTC)).astimezone(UTC)
    rows = await db.execute(
        select(Call.started_at, Call.requested_at, Call.max_duration_seconds).where(
            *_open_code_call_filters(org_id)
        )
    )
    grace = settings.hail_pool_release_grace_seconds
    ends = [
        (started or requested)
        + timedelta(seconds=(max_s or PHONE_CHECK_MAX_DURATION_SECONDS) + grace)
        for started, requested, max_s in rows.all()
    ]
    return _retry_after(min(ends), now) if ends else 1


def _times(log: list, cutoff: datetime) -> list[datetime]:
    out = [datetime.fromisoformat(e["at"]) for e in log]
    return [t for t in out if t > cutoff]


def _retry_after(until: datetime, now: datetime) -> int:
    return max(int((until - now).total_seconds()) + 1, 1)


async def issue_code(
    db: AsyncSession,
    org_id: UUID,
    phone_e164: str,
    method: Literal["sms", "call"],
    *,
    now: datetime | None = None,
) -> tuple[PhoneCheck, str, CodeUndo]:
    """Create or reuse the workspace's row for the phone and issue a code.
    The caller sends the returned plain code, then commits. The
    :class:`CodeUndo` puts the old code back if the send never goes out.

    A stopped row restarts unverified. A verified row stays verified while
    the new code is open (the phone stays usable, and a phone proved with a
    code stays proved). A row carried over from before checks keeps the
    method ``existing`` until a code is confirmed: no code proved it yet.
    Each send's method is in its ``send_log`` entry, for the confirm."""
    now = (now or datetime.now(UTC)).astimezone(UTC)
    cutoff = now - CODE_WINDOW
    await org_lock(db, org_id)
    if await is_hail_number(db, phone_e164):
        raise PhoneIsHailNumber()
    # Always after org_lock. Makes the cross-workspace count and the
    # send log write atomic per phone.
    await key_lock(db, f"phone_check:{phone_e164}")

    row = (
        await db.execute(
            select(PhoneCheck).where(
                PhoneCheck.organization_id == org_id,
                PhoneCheck.phone_e164 == phone_e164,
            )
        )
    ).scalar_one_or_none()

    own = _times(row.send_log, cutoff) if row is not None else []
    if len(own) >= MAX_SENDS_PER_PHONE:
        raise TooManyCodes(_retry_after(min(own) + CODE_WINDOW, now))

    all_rows = (
        await db.execute(
            text(
                "SELECT (e->>'at')::timestamptz AS at FROM phone_checks, "
                "jsonb_array_elements(send_log) e "
                "WHERE phone_e164 = :phone AND (e->>'at')::timestamptz > :cutoff"
            ),
            {"phone": phone_e164, "cutoff": cutoff},
        )
    ).all()
    if len(all_rows) >= MAX_SENDS_PER_PHONE_ALL:
        raise TooManyCodes(_retry_after(min(r.at for r in all_rows) + CODE_WINDOW, now))

    others = (
        await db.execute(
            select(PhoneCheck.send_log).where(
                PhoneCheck.organization_id == org_id,
                PhoneCheck.phone_e164 != phone_e164,
            )
        )
    ).scalars()
    # A phone stops counting when its newest send leaves the window.
    newest = [max(t) for t in (_times(log, cutoff) for log in others) if t]
    if len(newest) >= MAX_PHONES_PER_DAY:
        raise TooManyCodes(_retry_after(min(newest) + CODE_WINDOW, now))

    created = row is None
    if row is None:
        row = PhoneCheck(
            organization_id=org_id,
            phone_e164=phone_e164,
            method=method,
            send_log=[],
            code_attempts=0,
        )
        db.add(row)
        await db.flush()
    before = (
        row.method,
        row.code_hash,
        row.code_expires_at,
        row.code_attempts,
        row.verified_at,
        row.stopped_at,
    )
    if row.stopped_at is not None:
        row.stopped_at = None
        row.verified_at = None
    code = f"{secrets.randbelow(10**6):06d}"
    if not (row.method == "existing" and row.verified_at is not None):
        row.method = method
    row.code_hash = hash_code(row.id, code)
    row.code_expires_at = now + CODE_TTL
    row.code_attempts = 0
    # Sends older than the window count toward nothing: drop them, so the
    # log stays small.
    kept = [e for e in row.send_log if datetime.fromisoformat(e["at"]) > cutoff]
    row.send_log = [*kept, {"at": now.isoformat(), "method": method}]
    row.sends_total += 1
    row.updated_at = now
    await db.flush()
    undo = CodeUndo(
        row.id, phone_e164, row.code_hash, now.isoformat(), *before, created=created
    )
    return row, code, undo


# Free trial codes (to prove a phone for free trial calls) across every
# workspace. A code text abroad can cost Hail tens of cents, and many
# signups can each ask for free codes to numbers that earn the fraudster
# money (SMS toll fraud). Real signups need a few free codes each: these
# leave room for a busy launch day while bounding the worst hour and day.
# Past them, a code needs credits or a plan, and the log line below asks
# for a look. Welcome codes keep their own limits and are not counted here.
FREE_CODES_PER_HOUR = 60
FREE_CODES_PER_DAY = 400
# Why Hail paid for a send, as marked in ``send_log``.
FreeKind = Literal["welcome", "trial"]
# Sends marked free in ``send_log``: the window the caps read.
_FREE_WINDOW = timedelta(days=1)
# The longest a free code waits for the lock on free codes. The lock is
# held only to count and mark (never across a carrier call), so a longer
# wait means trouble: the caller answers "try again" instead of piling up.
_FREE_LOCK_TIMEOUT = "3s"
# Postgres's lock_not_available.
_LOCK_NOT_AVAILABLE = "55P03"


class FreeCodesBusy(Exception):
    """The lock on free codes did not come within ``_FREE_LOCK_TIMEOUT``.
    The transaction is aborted: roll back."""


async def free_code_room(db: AsyncSession, *, now: datetime | None = None) -> bool:
    """Whether one more free trial code fits under the caps on free trial
    codes across every workspace (an hour, a day). Takes the lock on free
    codes, after the locks ``issue_code`` took: call it under them, then
    :func:`mark_free` and commit before any carrier call, so the lock is
    held only to count and mark. Raises :class:`FreeCodesBusy` when the
    lock does not come in time."""
    now = (now or datetime.now(UTC)).astimezone(UTC)
    await db.execute(text(f"SET LOCAL lock_timeout = '{_FREE_LOCK_TIMEOUT}'"))
    try:
        await key_lock(db, "phone_check_free_codes")
    except DBAPIError as exc:
        if getattr(exc.orig, "sqlstate", None) == _LOCK_NOT_AVAILABLE:
            raise FreeCodesBusy() from exc
        raise
    day = now - _FREE_WINDOW
    hour = now - timedelta(hours=1)
    sends = (
        await db.execute(
            text(
                "SELECT (e->>'at')::timestamptz AS at "
                "FROM phone_checks, jsonb_array_elements(send_log) e "
                "WHERE updated_at > :day AND e->>'free' = 'trial' "
                "AND (e->>'at')::timestamptz > :day"
            ),
            {"day": day},
        )
    ).all()
    in_hour = sum(1 for s in sends if s.at > hour)
    if in_hour >= FREE_CODES_PER_HOUR or len(sends) >= FREE_CODES_PER_DAY:
        logger.error(
            "free code cap reached: %d free codes in the last hour, %d in the "
            "last day; codes now need credits or a plan",
            in_hour,
            len(sends),
        )
        return False
    return True


def mark_free(row: PhoneCheck, kind: FreeKind, user_id: UUID | None) -> None:
    """Mark the send ``issue_code`` just logged as free (and why), by
    ``user_id``."""
    last = {**row.send_log[-1], "free": kind}
    if user_id is not None:
        last["user"] = str(user_id)
    row.send_log = [*row.send_log[:-1], last]


async def undo_code(
    db: AsyncSession,
    org_id: UUID,
    undo: CodeUndo,
    *,
    now: datetime | None = None,
    drop_new_row: bool = False,
) -> None:
    """For a send that never went out: drop it from the send log and put
    the row's old code back. ``drop_new_row``: the row's id was never handed
    out, so a row ``issue_code`` made for this send goes too. Only while the row still holds that send's
    code with no confirm try on it: after a try, a newer code, a confirm or
    a stop, nothing changes and the send stays counted. A row
    ``issue_code`` made for this send stays (its id was handed out), with
    no code and no send. The caller commits."""
    now = (now or datetime.now(UTC)).astimezone(UTC)
    # The same locks, in the same order, as issue_code.
    await org_lock(db, org_id)
    await key_lock(db, f"phone_check:{undo.phone_e164}")
    row = (
        await db.execute(
            select(PhoneCheck)
            .where(PhoneCheck.id == undo.check_id)
            .execution_options(populate_existing=True)
        )
    ).scalar_one_or_none()
    # A try on the code means someone may be guessing it: the send must
    # keep counting toward the limits.
    if row is None or row.code_hash != undo.issued_hash or row.code_attempts:
        return
    kept = [e for e in row.send_log if e["at"] != undo.sent_at]
    row.sends_total = max(row.sends_total - (len(row.send_log) - len(kept)), 0)
    row.send_log = kept
    row.method = undo.method
    row.code_hash = undo.code_hash
    row.code_expires_at = undo.code_expires_at
    row.code_attempts = undo.code_attempts
    row.verified_at = undo.verified_at
    row.stopped_at = undo.stopped_at
    row.updated_at = now
    if drop_new_row and undo.created and not row.send_log:
        await db.delete(row)
    await db.flush()


async def mark_unconfirmed(db: AsyncSession, org_id: UUID, undo: CodeUndo) -> None:
    """Mark the send ``undo`` names as unconfirmed (the carrier did not
    answer in time), in a transaction after the one that issued it: the
    same locks as :func:`issue_code`, then the row as it is now."""
    await org_lock(db, org_id)
    await key_lock(db, f"phone_check:{undo.phone_e164}")
    row = (
        await db.execute(
            select(PhoneCheck)
            .where(PhoneCheck.id == undo.check_id)
            .execution_options(populate_existing=True)
        )
    ).scalar_one_or_none()
    if row is None:
        return
    row.send_log = [
        {**e, "unconfirmed": True} if e["at"] == undo.sent_at else e
        for e in row.send_log
    ]
    await db.flush()


async def _get_row(db: AsyncSession, org_id: UUID, check_id: UUID) -> PhoneCheck:
    row = (
        await db.execute(
            select(PhoneCheck).where(
                PhoneCheck.id == check_id, PhoneCheck.organization_id == org_id
            )
        )
    ).scalar_one_or_none()
    if row is None:
        raise CheckNotFound()
    return row


async def confirm_code(
    db: AsyncSession,
    org_id: UUID,
    check_id: UUID,
    code: str,
    *,
    now: datetime | None = None,
) -> PhoneCheck:
    """Check ``code``. A wrong try is counted with a flush: the caller must
    commit that count before it reports the error. A right code makes the
    row's method the one its code came by, so a row carried over from
    before checks (``existing``) is now proved with a code."""
    now = (now or datetime.now(UTC)).astimezone(UTC)
    await org_lock(db, org_id)
    row = await _get_row(db, org_id, check_id)
    if row.code_hash is None or row.code_expires_at is None:
        raise CodeExpired()
    if now > row.code_expires_at.astimezone(UTC):
        raise CodeExpired()
    expected = hash_code(row.id, code.strip())
    if not hmac.compare_digest(expected, row.code_hash):
        row.code_attempts += 1
        row.updated_at = now
        tries_left = max(MAX_CODE_TRIES - row.code_attempts, 0)
        if tries_left == 0:
            row.code_hash = None
            row.code_expires_at = None
        await db.flush()
        raise CodeWrong(tries_left)
    row.verified_at = now
    if row.method == "existing":
        sent = row.send_log[-1] if row.send_log else {}
        row.method = sent.get("method", "sms")
    row.code_hash = None
    row.code_expires_at = None
    row.code_attempts = 0
    row.updated_at = now
    await db.flush()
    return row


async def stop_check(
    db: AsyncSession,
    org_id: UUID,
    check_id: UUID,
    *,
    now: datetime | None = None,
) -> PhoneCheck:
    """Stop the phone: call flows do not ring it until a new code is
    confirmed."""
    now = (now or datetime.now(UTC)).astimezone(UTC)
    await org_lock(db, org_id)
    row = await _get_row(db, org_id, check_id)
    row.stopped_at = now
    row.code_hash = None
    row.code_expires_at = None
    row.updated_at = now
    await db.flush()
    return row


async def verified_phones(
    db: AsyncSession, org_id: UUID, phones: Iterable[str]
) -> set[str]:
    """The phones among ``phones`` with a verified, not stopped check."""
    wanted = set(phones)
    if not wanted:
        return set()
    rows = await db.execute(
        select(PhoneCheck.phone_e164).where(
            PhoneCheck.organization_id == org_id,
            PhoneCheck.phone_e164.in_(wanted),
            PhoneCheck.verified_at.is_not(None),
            PhoneCheck.stopped_at.is_(None),
        )
    )
    return set(rows.scalars())
