"""Phone checks: proof a workspace can answer a phone it forwards or hands
calls to. ``issue_code`` returns the plain code to the sender (text or call);
only its HMAC is stored. Routes that send the code live in the API."""

from __future__ import annotations

import hashlib
import hmac
import secrets
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Literal
from uuid import UUID

from hailhq.core.config import settings
from hailhq.core.db import key_lock, org_lock
from hailhq.core.free_codes import forget_free_code, mark_refused
from hailhq.core.models import Call, PhoneCheck, PhoneNumber
from hailhq.core.schemas import TERMINAL_CALL_STATUSES
from hailhq.core.secret_cipher import SecretKeyMissing
from sqlalchemy import func, literal_column, select, text
from sqlalchemy.ext.asyncio import AsyncSession

CODE_TTL = timedelta(minutes=10)
MAX_CODE_TRIES = 5
# How long a send stays in a row's ``send_log``. The rate limits on codes
# live in hailhq.core.free_codes.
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
# calls.metadata key on a code call of a workspace trying Hail, and how many
# shared pool lines those calls may hold at once, in every workspace, so
# signups never take the lines other calls need.
PHONE_CHECK_TRIAL_CALL_META = "phone_check_trial"
MAX_TRIAL_CODE_LINES = 2
# calls.metadata keys of Hail's own check calls (phone system ownership,
# phone code): no customer webhook, not a live call of the workspace.
CHECK_CALL_KEYS = (CHECK_CALL_META, PHONE_CHECK_CALL_META)

# Separates the phone check code key from every other use of the secret key.
_CODE_KEY_LABEL = b"hail phone check code v1"


class PhoneIsHailNumber(Exception):
    def __init__(self) -> None:
        super().__init__("Use a phone that is not a Hail number.")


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


def _open_code_call_filters(*where) -> tuple:
    return (
        *where,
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
        select(func.count())
        .select_from(Call)
        .where(*_open_code_call_filters(Call.organization_id == org_id))
    )


async def trial_code_line_free(db: AsyncSession) -> bool:
    """Whether one more code call of a workspace trying Hail may take a
    shared pool line. The lock makes this count and the caller's claim one
    step; the caller commits before the dial, which ends it."""
    await key_lock(db, "phone_check:trial_lines")
    held = await db.scalar(
        select(func.count())
        .select_from(Call)
        .where(
            *_open_code_call_filters(
                # The literal key, as in the partial index
                # ``calls_phone_check_trial_idx``: a bound key cannot match
                # its predicate in a generic plan.
                Call.metadata_.op("?")(
                    literal_column(f"'{PHONE_CHECK_TRIAL_CALL_META}'")
                )
            )
        )
    )
    return held < MAX_TRIAL_CODE_LINES


async def code_call_retry_after(
    db: AsyncSession, org_id: UUID, *, now: datetime | None = None
) -> int:
    """Seconds until the workspace's first open code call stops counting
    as open: the time left to the same bound :func:`open_code_calls` uses.
    At least 1. The call may end sooner."""
    now = (now or datetime.now(UTC)).astimezone(UTC)
    rows = await db.execute(
        select(Call.started_at, Call.requested_at, Call.max_duration_seconds).where(
            *_open_code_call_filters(Call.organization_id == org_id)
        )
    )
    grace = settings.hail_pool_release_grace_seconds
    ends = [
        (started or requested)
        + timedelta(seconds=(max_s or PHONE_CHECK_MAX_DURATION_SECONDS) + grace)
        for started, requested, max_s in rows.all()
    ]
    return _retry_after(min(ends), now) if ends else 1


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
    Each send's method is in its ``send_log`` entry, for the confirm.
    The caller counts the rate limits on codes under the locks taken here
    (``free_codes.reserve_code``)."""
    now = (now or datetime.now(UTC)).astimezone(UTC)
    cutoff = now - CODE_WINDOW
    await org_lock(db, org_id)
    if await is_hail_number(db, phone_e164):
        raise PhoneIsHailNumber()
    # Always after org_lock, as in mark_unconfirmed and undo_code: one
    # send log write per phone at a time.
    await key_lock(db, f"phone_check:{phone_e164}")

    row = (
        await db.execute(
            select(PhoneCheck).where(
                PhoneCheck.organization_id == org_id,
                PhoneCheck.phone_e164 == phone_e164,
            )
        )
    ).scalar_one_or_none()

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
    # Drop sends older than the window, so the log stays small.
    kept = [e for e in row.send_log if datetime.fromisoformat(e["at"]) > cutoff]
    row.send_log = [*kept, {"at": now.isoformat(), "method": method}]
    row.updated_at = now
    await db.flush()
    undo = CodeUndo(
        row.id, phone_e164, row.code_hash, now.isoformat(), *before, created=created
    )
    return row, code, undo


async def undo_code(
    db: AsyncSession,
    org_id: UUID,
    undo: CodeUndo,
    *,
    now: datetime | None = None,
    drop_new_row: bool = False,
    refused: bool = False,
) -> bool:
    """For a send that never went out: drop it from the send log and from
    the rows the rate limits on codes count (with ``refused``, the carrier's
    no, count it with the refused codes), and put the row's old code back. Only
    while the row still holds that send's code with no confirm try on it:
    after a try, a newer code, a confirm or a stop, the send stays counted
    and is only marked ``failed``. A row ``issue_code`` made for this
    send stays (its id may have been handed out), with no code and no send,
    unless ``drop_new_row`` says its id never was. The caller commits.

    True when the send was undone and any code before it still works. False
    also when that code expired, was used or ran out of tries, or when its
    own send failed while this one was at the carrier: it never reached the
    phone, so it is dropped, not put back."""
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
    if row is None:
        return False
    if row.code_hash != undo.issued_hash or row.code_attempts:
        # Marked, so the undo of a newer send never puts this code back.
        row.send_log = [
            {**e, "failed": True} if e["at"] == undo.sent_at else e
            for e in row.send_log
        ]
        await db.flush()
        return False
    row.send_log = [e for e in row.send_log if e["at"] != undo.sent_at]
    old_code_failed = (
        undo.code_hash is not None
        and bool(row.send_log)
        and bool(row.send_log[-1].get("failed"))
    )
    row.method = undo.method
    row.code_hash = None if old_code_failed else undo.code_hash
    row.code_expires_at = None if old_code_failed else undo.code_expires_at
    row.code_attempts = undo.code_attempts
    row.verified_at = undo.verified_at
    row.stopped_at = undo.stopped_at
    row.updated_at = now
    uncount = mark_refused if refused else forget_free_code
    await uncount(db, org_id, undo.phone_e164, undo.sent_at)
    if drop_new_row and undo.created and not row.send_log:
        await db.delete(row)
    await db.flush()
    old_code_expired = (
        undo.code_expires_at is not None and now > undo.code_expires_at.astimezone(UTC)
    )
    # Earlier sends, but no code to put back: used, or out of tries.
    old_code_gone = undo.code_hash is None and bool(row.send_log)
    return not (old_code_failed or old_code_expired or old_code_gone)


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
