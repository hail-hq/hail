"""Trial texting: a workspace can send up to 10 free texts, once, to its own
verified phone, in any country the carrier reaches. Trial texts and codes
need no credits and are never billed, also for a workspace that paid: it can
test while its own number waits for its texting registration. The limit
counts carrier segments, so a long text uses more than one, and the text of
the signup test run counts too. What a workspace's trial texts cost has a
ceiling (``TRIAL_COST_LIMIT_MICROS``): a text abroad can cost many times
a US one, so an expensive country gets fewer texts. With no ``from`` the
trial is used only when the workspace has no sender of its own that can text
that phone; a ``from`` equal to a ready trial number uses a trial text
directly.

The sender (``trial_sender_for``): Hail's sender name where the country shows
one, else the trial number where it can text the country. Some countries take
neither. No trial number ready means no trial texts at all, so pausing the
numbers stops every trial text.

Trial numbers are pool numbers (``is_pool``, no organization) with
``pool_purpose = 'sms_trial'``; ``scripts/ops/sms_trial_numbers.py`` marks
them. A marked number is ready while ``provisioning_metadata`` holds
``APPROVED_AT_KEY``: ``refresh_trial_approvals`` (the verification worker's
pass) sets it when the carrier says its toll-free verification is approved
and removes it on a no. Requests read only the database."""

from __future__ import annotations

import hashlib
import hmac
import json
import logging
import secrets
from bisect import bisect_right
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from uuid import UUID

import phonenumbers
from hailhq.core.carrier_routing import sms_route, sms_route_configured
from hailhq.core.compliance_gate import is_shared_sms_stopped, is_suppressed
from hailhq.core.config import settings
from hailhq.core.db import key_lock, org_lock
from hailhq.core.free_codes import CODE_WAIT, bounded_lock, wait_words
from hailhq.core.models import (
    CarrierVerification,
    PhoneNumber,
    Sms,
    SmsTrialPhone,
    WelcomeCall,
)
from hailhq.core.phone_checks import is_hail_number
from hailhq.core.sender_id import resolve_sender
from hailhq.core.sms_prices import PRICE_MICROS
from hailhq.core.sms_reach import destination_label, number_can_text
from hailhq.core.sms_registration_gate import is_us
from sqlalchemy import DateTime, cast, func, literal_column, or_, select, text, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

logger = logging.getLogger(__name__)

# Carrier segments per workspace, ever. A short text is one segment.
SMS_TRIAL_LIMIT = 10
# What one workspace's trial texts may cost Hail, ever, in millionths of a US
# dollar at the carrier's highest price for each country.
TRIAL_COST_LIMIT_MICROS = 2_000_000
# The same for one person in all their workspaces, so new workspaces add no
# texts. Each text keeps the person who set up its trial phone.
PERSON_COST_LIMIT_MICROS = 2_000_000
# What trial and code texts outside the US and Canada may cost Hail in any 24
# hours, from every workspace together. Reaching it pauses those texts until
# earlier ones leave the window, and is logged at error level.
ABROAD_DAY_COST_LIMIT_MICROS = 20_000_000
_COST_WINDOW = timedelta(hours=24)
# Longer than the time limit on the carrier call for a code.
_CODE_IN_FLIGHT = timedelta(minutes=2)
_COST_LOCK_KEY = "sms_trial_cost"
# On a text whose send ended with no clear answer from the carrier: it is
# ``failed``, and may still have gone out.
SMS_OUTCOME_UNKNOWN_KEY = "sms_outcome_unknown"
SMS_TRIAL_META_KEY = "sms_trial"
# ``phone_numbers.pool_purpose`` of a trial texting number.
POOL_PURPOSE = "sms_trial"
# ``provisioning_metadata`` key: when the carrier last said the number's
# toll-free verification is approved. Absent = not ready.
APPROVED_AT_KEY = "sms_trial_approved_at"
# A yes older than this no longer counts: lookups that keep failing (no
# answer) must not keep a number ready forever.
APPROVAL_MAX_AGE = timedelta(hours=24)
# ``provisioning_metadata`` key: an operator paused trial sending from the
# number (``scripts/ops/sms_trial_numbers.py pause``). Not ready while set.
PAUSED_KEY = "sms_trial_paused_at"
# Carriers whose SMS adapter answers ``tollfree_approved``. Any other
# carrier's number never becomes ready, so it cannot be marked.
TOLLFREE_APPROVAL_CARRIERS = frozenset({"twilio"})
TRIAL_PREFIX = "[Hail trial] "
TRIAL_FOOTER = "\nHail does not read replies."
# The GSM 03.38 alphabet. A text with any other character is sent as UCS-2,
# which holds fewer characters per segment.
_GSM_BASIC = frozenset(
    "@£$¥èéùìòÇ\nØø\rÅåΔ_ΦΓΛΩΠΨΣΘΞÆæßÉ !\"#¤%&'()*+,-./0123456789:;<=>?"
    "¡ABCDEFGHIJKLMNOPQRSTUVWXYZÄÖÑÜ§¿abcdefghijklmnopqrstuvwxyzäöñüà"
)
_GSM_EXTENDED = frozenset("\f^{}\\[~]|€")  # two units each
TRIAL_HINT = (
    "To test now, verify your own mobile under Overview > Test a text, "
    "then send to it without from."
)
CODE_TTL = timedelta(minutes=10)
MAX_CODE_TRIES = 5
CODE_WINDOW = timedelta(hours=24)
# Codes one workspace may ask for: a few at once, then the next within
# ``CODE_WAIT``. The one per day stops a script.
CODE_SEND_LIMITS: tuple[tuple[timedelta, int], ...] = (
    (CODE_WAIT, 3),
    (CODE_WINDOW, 10),
)
# Codes one phone may get, from every workspace. Larger, so one workspace
# cannot use it up and stop the codes of the phone's owner.
PHONE_CODE_SEND_LIMITS: tuple[tuple[timedelta, int], ...] = (
    (CODE_WAIT, 5),
    (CODE_WINDOW, 15),
)
# Why a text from the trial number cannot go out (``trial_refusal_reason``).
TRIAL_NOT_AVAILABLE = "Trial texting is not available."
TRIAL_WRONG_PHONE = "Trial texts go only to your verified trial phone."
TRIAL_NONE_LEFT = "No trial texts left."
TRIAL_PAUSED = "Trial texts to this country are paused. Try again tomorrow."


class PhoneNotValid(Exception):
    code = "phone_not_valid"

    def __init__(self) -> None:
        super().__init__(
            "Enter a mobile number with its country code, for example +14155551234."
        )


class PhoneNotReachable(Exception):
    code = "phone_country_not_reachable"

    def __init__(self, phone: str) -> None:
        super().__init__(f"Test texts cannot reach {destination_label(phone)}.")


class PhoneIsHailNumber(Exception):
    code = "phone_is_hail_number"

    def __init__(self) -> None:
        super().__init__("Use your own mobile phone, not a Hail number.")


class PhoneStopped(Exception):
    code = "phone_replied_stop"

    def __init__(self) -> None:
        super().__init__("This phone replied STOP to Hail. Reply START first.")


class PhoneTaken(Exception):
    def __init__(self) -> None:
        super().__init__(
            "Another workspace uses this phone for trial texts. Use a different phone."
        )


class CodeBudgetExceeded(Exception):
    """The workspace asked for, or the phone got, the most codes one of
    its limits allows. ``per_phone`` picks which one the copy names."""

    def __init__(self, retry_after: timedelta, *, per_phone: bool) -> None:
        if per_phone:
            msg = "This phone got many codes in a short time."
        else:
            msg = "Your workspace asked for many codes in a short time."
        msg = f"{msg} Try again in {wait_words(retry_after.total_seconds())}."
        super().__init__(msg)
        self.retry_after = retry_after
        self.per_phone = per_phone


class NoPendingCode(Exception):
    code = "no_pending_code"

    def __init__(self) -> None:
        super().__init__("Send a code first.")


class CodeExpired(Exception):
    code = "code_expired"

    def __init__(self) -> None:
        super().__init__("The code expired. Send a new code.")


class WrongCode(Exception):
    code = "wrong_code"

    def __init__(self, tries_left: int) -> None:
        if tries_left > 0:
            super().__init__(f"The code is not correct. {tries_left} tries left.")
        else:
            super().__init__("The code is not correct. Send a new code.")
        self.tries_left = tries_left


class TrialBodyTooLong(Exception):
    """``max_chars``: how much of this text fits in the trial texts left."""

    def __init__(self, max_chars: int) -> None:
        self.max_chars = max_chars
        super().__init__(
            f"This trial text can have up to {max_chars} characters. "
            "Nothing was sent."
        )


@dataclass(frozen=True)
class SenderName:
    """Hail's sender name as the sender of a trial text. It has the fields of
    a ``PhoneNumber`` that a send reads, and is on no number: replies reach
    no one."""

    e164: str
    provider: str
    id: None = None
    sms_agent_id: None = None


TrialSender = PhoneNumber | SenderName


@dataclass(frozen=True)
class TrialSend:
    number: TrialSender
    body: str
    segments: int
    metadata: dict


@dataclass(frozen=True)
class IssuedCode:
    row: SmsTrialPhone
    code: str | None  # None: the phone is already verified, no text is sent
    phone: str  # canonical E.164: text the code here


def _code_phone(row: SmsTrialPhone) -> str:
    """The phone the open code was sent to."""
    return row.pending_phone_e164 or row.phone_e164


def code_text(code: str, *, opt_out: bool) -> str:
    text = f"Your Hail trial code is {code}. It expires in 10 minutes."
    return f"{text} Reply STOP to opt out, HELP for help." if opt_out else text


def _region(phone: str) -> str | None:
    """The phone's own ISO country, None when no country has the number. A US
    territory is its own country here: carriers price it apart."""
    try:
        return phonenumbers.region_code_for_number(phonenumbers.parse(phone))
    except phonenumbers.NumberParseException:
        return None


def takes_replies(phone: str) -> bool:
    """The phone can answer the trial number (STOP, HELP): US, its
    territories and Canada only. A text from another country never reaches a
    US toll-free number. Not a cost or fraud check: see ``in_us_or_canada``."""
    return is_us(phone) or _region(phone) == "CA"


def in_us_or_canada(phone: str) -> bool:
    """A number of the US itself or Canada, the two countries whose codes are
    cheap. US territories cost many times more and do not count."""
    return _region(phone) in ("US", "CA")


def listed_segment_cost_micros(to: str, provider: str) -> int | None:
    """The listed price of one segment to ``to``, None when there is none."""
    return PRICE_MICROS.get(provider, {}).get(_region(to) or "")


def segment_cost_micros(to: str, provider: str) -> int:
    """The most one segment to ``to`` costs, in millionths of a US dollar.
    A carrier or country with no listed price counts as the dearest one."""
    price = listed_segment_cost_micros(to, provider)
    if price is not None:
        return price
    return max(p for table in PRICE_MICROS.values() for p in table.values())


def free_text_can_reach(phone: str) -> bool:
    """Whether a text Hail pays for may go to ``phone``. Outside the US and
    Canada only to a mobile number of its country: other ranges get no texts,
    or can earn money for whoever asks for them."""
    return in_us_or_canada(phone) or phonenumbers.number_type(
        phonenumbers.parse(phone, None)
    ) in (
        phonenumbers.PhoneNumberType.MOBILE,
        phonenumbers.PhoneNumberType.FIXED_LINE_OR_MOBILE,
    )


def _canonical_phone(phone: str) -> str:
    """``phone`` in canonical E.164, so every check, lock and stored value
    uses one spelling. Raises ``PhoneNotValid`` when it does not parse, has
    an impossible length, or (outside the US and Canada) is not a mobile
    number of its country: codes are free, and other ranges can earn money
    for whoever asks for them. A number no country has is refused too."""
    try:
        parsed = phonenumbers.parse(phone, None)
    except phonenumbers.NumberParseException as exc:
        raise PhoneNotValid() from exc
    if not phonenumbers.is_possible_number(parsed):
        raise PhoneNotValid()
    canonical = phonenumbers.format_number(parsed, phonenumbers.PhoneNumberFormat.E164)
    if not free_text_can_reach(canonical):
        raise PhoneNotValid()
    return canonical


def _hash_code(organization_id: UUID, phone: str, code: str) -> str:
    return hashlib.sha256(f"{organization_id}:{phone}:{code}".encode()).hexdigest()


def text_segments(text: str) -> int:
    """Carrier segments ``text`` is split into (GSM 03.38 or UCS-2). A
    two-unit character never spans two segments: it moves to the next one."""
    if all(c in _GSM_BASIC or c in _GSM_EXTENDED for c in text):
        widths = [2 if c in _GSM_EXTENDED else 1 for c in text]
        single, multi = 160, 153
    else:
        widths = [2 if ord(c) > 0xFFFF else 1 for c in text]
        single, multi = 70, 67
    if sum(widths) <= single:
        return 1
    segments, used = 1, 0
    for width in widths:
        if used + width > multi:
            segments, used = segments + 1, 0
        used += width
    return segments


def trial_body(body: str, *, limit: int, segments: int, truncate: bool = False) -> str:
    """Prefix and footer around ``body``, in at most ``limit`` characters and
    ``segments`` segments. Raises ``TrialBodyTooLong`` when it does not fit;
    with ``truncate`` the body is cut so the footer stays."""

    def wrap(n: int) -> str:
        return TRIAL_PREFIX + body[:n] + TRIAL_FOOTER

    # A longer start of the body never needs fewer segments.
    fits = (
        bisect_right(
            range(len(body) + 1), segments, key=lambda n: text_segments(wrap(n))
        )
        - 1
    )
    room = max(min(fits, limit - len(wrap(0))), 0)
    if len(body) > room and not truncate:
        raise TrialBodyTooLong(room)
    return wrap(room)


def trial_unwrapped(text: str) -> str:
    """``text`` without the prefix and footer ``trial_body`` added, or as is
    when it has neither."""
    if text.startswith(TRIAL_PREFIX) and text.endswith(TRIAL_FOOTER):
        return text[len(TRIAL_PREFIX) : len(text) - len(TRIAL_FOOTER)]
    return text


def _trial_numbers():
    """Active marked trial numbers that can text, oldest first. Pool rows
    only: ``organization_id IS NULL`` too, so a workspace never trial-texts
    from a number it owns (the pool CHECKs hold that in the database)."""
    return (
        select(PhoneNumber)
        .where(
            PhoneNumber.is_pool.is_(True),
            PhoneNumber.organization_id.is_(None),
            PhoneNumber.pool_purpose == POOL_PURPOSE,
            PhoneNumber.provisioning_state == "active",
            PhoneNumber.capabilities.any("sms"),
        )
        .order_by(PhoneNumber.created_at, PhoneNumber.id)
    )


def confirms_tollfree_approval(provider: str) -> bool:
    return provider in TOLLFREE_APPROVAL_CARRIERS


def _ready(stmt):
    """Only numbers whose carrier approval is cached as approved, with a yes
    from the last ``APPROVAL_MAX_AGE``, and not paused."""
    approved_at = cast(
        PhoneNumber.provisioning_metadata[APPROVED_AT_KEY].astext,
        DateTime(timezone=True),
    )
    return stmt.where(
        PhoneNumber.provisioning_metadata.has_key(APPROVED_AT_KEY),
        approved_at > func.now() - APPROVAL_MAX_AGE,
        ~PhoneNumber.provisioning_metadata.has_key(PAUSED_KEY),
    )


async def trial_configured(db: AsyncSession) -> bool:
    """At least one number is marked for trial texts."""
    return (await db.execute(_trial_numbers().limit(1))).first() is not None


async def ready_trial_number_ids(db: AsyncSession) -> list[UUID]:
    """Ids of the ready trial numbers, the sender first."""
    stmt = _ready(_trial_numbers()).with_only_columns(PhoneNumber.id)
    return list((await db.execute(stmt)).scalars().all())


async def trial_sender(db: AsyncSession) -> PhoneNumber | None:
    """The trial number that sends codes and trial texts: the oldest ready one.
    Database only, no carrier call. Adding a newer number keeps the sender;
    it changes only when this number stops being ready or is unmarked."""
    return (await db.execute(_ready(_trial_numbers()).limit(1))).scalar_one_or_none()


async def trial_sender_for(db: AsyncSession, to: str) -> TrialSender | None:
    """What codes and trial texts to ``to`` go out from, or None when no
    trial number is ready or nothing Hail has can text that country."""
    number = await trial_sender(db)
    if number is None:
        return None
    carrier = settings.sender_id_sms_carrier
    name = resolve_sender(to, None, carrier=carrier)
    if name.sender_id is not None and sms_route_configured(carrier):
        return SenderName(e164=name.sender_id, provider=carrier)
    if number_can_text(number.provider, number.country_code, to):
        return number
    return None


async def trial_number_by_e164(
    db: AsyncSession, e164: str, *, ready: bool = False
) -> PhoneNumber | None:
    """The marked trial number ``e164`` (ready only, with ``ready``)."""
    stmt = _trial_numbers().where(PhoneNumber.e164 == e164).limit(1)
    if ready:
        stmt = _ready(stmt)
    return (await db.execute(stmt)).scalar_one_or_none()


async def registration_trial_number(
    db: AsyncSession, registration: CarrierVerification
) -> UUID | None:
    """The live trial number a workspace's toll-free registration still
    covers (the number was moved into the trial pool with it). Its cancel
    would delete the number's toll-free verification at the carrier, so
    cancel and account close keep such a registration."""
    if registration.purpose != "sms" or registration.number_id is None:
        return None
    return (
        await db.execute(
            select(PhoneNumber.id).where(
                PhoneNumber.id == registration.number_id,
                PhoneNumber.pool_purpose == POOL_PURPOSE,
                PhoneNumber.provisioning_state.not_in(("released", "failed")),
            )
        )
    ).scalar_one_or_none()


async def registrations_kept_for_trial(
    db: AsyncSession, registrations: list[CarrierVerification]
) -> set[UUID]:
    """Ids of ``registrations`` that ``registration_trial_number`` keeps,
    in one query (for a list response's ``cancellable``)."""
    by_number = {
        r.number_id: r.id
        for r in registrations
        if r.purpose == "sms" and r.number_id is not None
    }
    if not by_number:
        return set()
    found = await db.execute(
        select(PhoneNumber.id).where(
            PhoneNumber.id.in_(by_number),
            PhoneNumber.pool_purpose == POOL_PURPOSE,
            PhoneNumber.provisioning_state.not_in(("released", "failed")),
        )
    )
    return {by_number[number_id] for number_id in found.scalars()}


async def get_trial_phone(
    db: AsyncSession, organization_id: UUID
) -> SmsTrialPhone | None:
    return (
        await db.execute(
            select(SmsTrialPhone).where(
                SmsTrialPhone.organization_id == organization_id
            )
        )
    ).scalar_one_or_none()


async def is_verified_trial_phone(
    db: AsyncSession, organization_id: UUID, to: str
) -> bool:
    """Reads the database, never a row already loaded in this session, so a
    check under ``org_lock`` sees a switch another transaction committed."""
    found = await db.execute(
        select(SmsTrialPhone.id)
        .where(
            SmsTrialPhone.organization_id == organization_id,
            SmsTrialPhone.status == "verified",
            SmsTrialPhone.phone_e164 == to,
        )
        .limit(1)
    )
    return found.first() is not None


def _code_wait(
    sent: list[datetime], limits: tuple[tuple[timedelta, int], ...], now: datetime
) -> timedelta | None:
    """How long until one more code fits every one of ``limits`` after the
    codes in ``sent``. None: it fits now."""
    waits = []
    for window, size in limits:
        times = sorted(at for at in sent if at > now - window)
        if len(times) >= size:
            # The code that must leave the window for one more to fit.
            waits.append(times[-size] + window - now)
    return max(waits, default=None)


async def start_phone_proof(
    db: AsyncSession,
    organization_id: UUID,
    *,
    phone: str,
    consent_version: str,
    user_id: UUID | None,
    now: datetime | None = None,
) -> IssuedCode:
    """Issue a code for ``phone``. The caller texts it to ``IssuedCode.phone``
    (the canonical form), then commits. With no code (the phone is already
    the verified one) the caller commits too: a waiting new phone is dropped.

    A verified row keeps its phone verified: the new phone waits in
    ``pending_phone_e164`` until ``confirm_phone``, so a typo never stops
    the trial texts."""
    now = (now or datetime.now(UTC)).astimezone(UTC)
    phone = _canonical_phone(phone)
    await org_lock(db, organization_id)
    if await is_suppressed(
        db, organization_id, phone, "sms"
    ) or await is_shared_sms_stopped(db, phone):
        # STOP to a trial number opted it out for this workspace, or to
        # Hail's shared number (the code comes from it) for every workspace.
        raise PhoneStopped()
    if await is_hail_number(db, phone):
        raise PhoneIsHailNumber()
    taken = await db.execute(
        select(SmsTrialPhone.id)
        .where(
            SmsTrialPhone.phone_e164 == phone,
            SmsTrialPhone.status == "verified",
            SmsTrialPhone.organization_id != organization_id,
        )
        .limit(1)
    )
    if taken.first() is not None:
        raise PhoneTaken()

    row = await get_trial_phone(db, organization_id)
    if row is not None and row.status == "verified" and row.phone_e164 == phone:
        if row.pending_phone_e164 is not None:
            # Asked again for the verified phone: drop the new phone that
            # waits and its code, so no stale pending phone shows.
            row.pending_phone_e164 = None
            row.code_hash = None
            row.code_expires_at = None
            row.code_attempts = 0
            row.updated_at = now
            await db.flush()
        return IssuedCode(row=row, code=None, phone=phone)

    cutoff = now - CODE_WINDOW
    log = [
        e
        for e in (row.code_send_log if row is not None else [])
        if datetime.fromisoformat(e["at"]) > cutoff
    ]
    wait = _code_wait(
        [datetime.fromisoformat(e["at"]) for e in log], CODE_SEND_LIMITS, now
    )
    if wait is not None:
        raise CodeBudgetExceeded(wait, per_phone=False)

    # Per-phone cap across all workspaces, counting entries left by a
    # workspace that later switched phone. The lock makes the count and the
    # send log write atomic per phone (always after org_lock).
    await key_lock(db, f"sms_trial_phone:{phone}")
    # The containment test uses the GIN index to find the rows that hold
    # this phone; only their entries are unpacked and filtered.
    at_rows = (
        await db.execute(
            text(
                "SELECT (e->>'at')::timestamptz AS at FROM sms_trial_phones, "
                "jsonb_array_elements(code_send_log) e "
                "WHERE code_send_log @> CAST(:probe AS jsonb) "
                "AND e->>'phone' = :phone AND (e->>'at')::timestamptz > :cutoff"
            ),
            {
                "probe": json.dumps([{"phone": phone}]),
                "phone": phone,
                "cutoff": cutoff,
            },
        )
    ).all()
    wait = _code_wait([r.at for r in at_rows], PHONE_CODE_SEND_LIMITS, now)
    if wait is not None:
        raise CodeBudgetExceeded(wait, per_phone=True)

    code = f"{secrets.randbelow(10**6):06d}"
    sent = {"phone": phone, "at": now.isoformat()}
    if row is not None and row.status == "verified":
        # Keep the verified phone, its status and its consent until the new
        # one confirms: its texts count for the person who set it up. The new
        # phone's consent waits with its code.
        target = {"pending_phone_e164": phone}
        sent["consent"] = {
            "version": consent_version,
            "user_id": str(user_id) if user_id is not None else None,
        }
    else:
        target = {
            "phone_e164": phone,
            "pending_phone_e164": None,
            "status": "pending",
            "verified_at": None,
            "consent_version": consent_version,
            "consent_at": now,
            "consent_user_id": user_id,
        }
    fields = {
        **target,
        "code_hash": _hash_code(organization_id, phone, code),
        "code_expires_at": now + CODE_TTL,
        "code_attempts": 0,
        "code_send_log": [*log, sent],
        "updated_at": now,
    }
    if row is None:
        row = SmsTrialPhone(organization_id=organization_id, **fields)
        db.add(row)
    else:
        for key, value in fields.items():
            setattr(row, key, value)
    await db.flush()
    return IssuedCode(row=row, code=code, phone=phone)


async def confirm_phone(
    db: AsyncSession,
    organization_id: UUID,
    code: str,
    *,
    now: datetime | None = None,
) -> SmsTrialPhone:
    """Check ``code``. A wrong try is counted with a flush: the caller must
    commit that count before it reports the error."""
    now = now or datetime.now(UTC)
    await org_lock(db, organization_id)
    row = await get_trial_phone(db, organization_id)
    if row is None or row.code_hash is None or row.code_expires_at is None:
        raise NoPendingCode()
    if now > row.code_expires_at:
        raise CodeExpired()
    expected = _hash_code(organization_id, _code_phone(row), code.strip())
    if not hmac.compare_digest(expected, row.code_hash):
        row.code_attempts += 1
        row.updated_at = now
        tries_left = max(MAX_CODE_TRIES - row.code_attempts, 0)
        if tries_left == 0:
            row.code_hash = None
            row.code_expires_at = None
            row.pending_phone_e164 = None
        await db.flush()
        raise WrongCode(tries_left)
    try:
        async with db.begin_nested():
            # The unique index on verified phones maps a phone another
            # workspace verified meanwhile to PhoneTaken.
            row.phone_e164 = _code_phone(row)
            row.pending_phone_e164 = None
            # The open code is the newest entry. Without "consent" the row
            # already holds it.
            sent = row.code_send_log[-1] if row.code_send_log else {}
            if (consent := sent.get("consent")) is not None:
                user_id = consent["user_id"]
                row.consent_version = consent["version"]
                row.consent_at = datetime.fromisoformat(sent["at"])
                row.consent_user_id = UUID(user_id) if user_id else None
            row.status = "verified"
            row.verified_at = now
            row.code_hash = None
            row.code_expires_at = None
            row.code_attempts = 0
            row.updated_at = now
            await db.flush()
    except IntegrityError as exc:
        raise PhoneTaken() from exc
    return row


_IS_TRIAL_TEXT = (
    Sms.direction == "outbound",
    # The literal key, as in the partial index ``sms_trial_org_idx``:
    # a bound key cannot match its predicate in a generic plan.
    Sms.metadata_.op("?")(literal_column(f"'{SMS_TRIAL_META_KEY}'")),
)
# Texts that use up the count. A send with an unknown outcome may have reached
# the phone: it counts.
_USED = or_(
    Sms.status != "failed",
    Sms.metadata_.op("?")(literal_column(f"'{SMS_OUTCOME_UNKNOWN_KEY}'")),
)
# Texts Hail pays for: also one the carrier took (``sent_at``) and then could
# not deliver.
_PAID = or_(_USED, Sms.sent_at.is_not(None))
# The person a trial text counts for (``trial_metadata``).
_TEXT_PERSON = Sms.metadata_[SMS_TRIAL_META_KEY]["person"].astext


def trial_metadata(row: SmsTrialPhone | None) -> dict:
    """The mark of a trial text, with the person who set up the phone."""
    person = row.consent_user_id if row is not None else None
    return {SMS_TRIAL_META_KEY: {"person": str(person)} if person else True}


async def trial_texts_used(db: AsyncSession, organization_id: UUID) -> int:
    """Trial texts this workspace used: the segments of every trial text and
    of every test run text it sent. A failed text never reached the phone, so
    it does not count; one whose send broke off with no answer may have, so it
    does."""
    sent = (
        await db.execute(
            select(func.coalesce(func.sum(func.greatest(Sms.segment_count, 1)), 0))
            .select_from(Sms)
            .where(Sms.organization_id == organization_id, *_IS_TRIAL_TEXT, _USED)
        )
    ).scalar_one()
    runs = await _run_texts(db, WelcomeCall.organization_id == organization_id)
    return sent + sum(segments for _, _, segments in runs)


async def _run_texts(db: AsyncSession, *where) -> list[tuple[UUID, str, int]]:
    """The test run texts that match ``where``: workspace, phone and the
    segments each reserved (``hailhq.api.welcome_calls``)."""
    rows = await db.execute(
        select(
            WelcomeCall.organization_id,
            WelcomeCall.phone_e164,
            WelcomeCall.text_segments,
        ).where(WelcomeCall.text_segments > 0, or_(*where))
    )
    return [(org, phone, segments) for org, phone, segments in rows]


async def _trial_spend(db: AsyncSession, *where) -> list[tuple[UUID, str, int, int]]:
    """The trial texts Hail pays for that match ``where``: workspace, phone,
    segments used and cost, one row per workspace, phone and carrier."""
    segments = func.greatest(Sms.segment_count, 1)
    rows = await db.execute(
        select(
            Sms.organization_id,
            Sms.to_e164,
            Sms.provider,
            func.coalesce(func.sum(segments).filter(_USED), 0),
            func.sum(segments),
        )
        .where(*_IS_TRIAL_TEXT, _PAID, *where)
        .group_by(Sms.organization_id, Sms.to_e164, Sms.provider)
    )
    return [
        (org, phone, used, paid * segment_cost_micros(phone, carrier))
        for org, phone, carrier, used, paid in rows
    ]


async def trial_texts_left(
    db: AsyncSession,
    organization_id: UUID,
    to: str,
    sender: TrialSender,
    *,
    person: UUID | None = None,
) -> int:
    """Trial texts (segments) the workspace can still send to ``to``, ever:
    what its count, its cost limit and the cost limit of the person who set
    up its phone (``person`` when given) all leave. Test run texts count too.
    ``trial_texts_sendable`` adds the pause."""
    row = await get_trial_phone(db, organization_id)
    if person is None and row is not None:
        person = row.consent_user_id
    mine = [Sms.organization_id == organization_id]
    runs = [WelcomeCall.organization_id == organization_id]
    if person is not None:
        # Read from the texts, never from the phones: a phone's person changes.
        mine.append(_TEXT_PERSON == str(person))
        runs.append(WelcomeCall.user_id == person)
    spend = await _trial_spend(db, or_(*mine))
    spend += [
        (org, phone, n, n * segment_cost_micros(phone, sender.provider))
        for org, phone, n in await _run_texts(db, *runs)
    ]
    own = [(n, cost) for org, _, n, cost in spend if org == organization_id]
    room = min(
        TRIAL_COST_LIMIT_MICROS - sum(cost for _, cost in own),
        PERSON_COST_LIMIT_MICROS - sum(cost for *_, cost in spend),
    )
    affordable = room // segment_cost_micros(to, sender.provider)
    return max(min(SMS_TRIAL_LIMIT - sum(n for n, _ in own), affordable), 0)


async def _code_phones(db: AsyncSession) -> list[str]:
    """The phone of each code text in ``_COST_WINDOW``: trial codes, phone
    checks and the sample texts of new users' setups (once per segment it
    reserved). Code calls do not count.

    A trial code's log entry shows to others only once its carrier call ends.
    Until then its ``free_code_sends`` row, committed before that call, stands
    for it: every row of the last ``_CODE_IN_FLIGHT`` counts, unless it is a
    phone check's, whose own log entry is committed with it."""
    rows = await db.execute(
        text(
            "SELECT e->>'phone' FROM sms_trial_phones, "
            "jsonb_array_elements(code_send_log) e "
            "WHERE updated_at > now() - CAST(:window AS interval) "
            "AND (e->>'at')::timestamptz > now() - CAST(:window AS interval) "
            "UNION ALL "
            "SELECT p.phone_e164 FROM phone_checks p, "
            "jsonb_array_elements(p.send_log) e "
            "WHERE p.updated_at > now() - CAST(:window AS interval) "
            "AND e->>'method' = 'sms' "
            "AND (e->>'at')::timestamptz > now() - CAST(:window AS interval) "
            "UNION ALL "
            "SELECT f.phone_e164 FROM free_code_sends f "
            "WHERE f.phone_e164 IS NOT NULL "
            "AND f.sent_at > now() - CAST(:in_flight AS interval) "
            "AND NOT EXISTS (SELECT 1 FROM phone_checks p, "
            "jsonb_array_elements(p.send_log) e "
            "WHERE p.organization_id = f.organization_id "
            "AND p.phone_e164 = f.phone_e164 "
            "AND (e->>'at')::timestamptz = f.sent_at) "
            # The sample text of a new user's setup (hailhq.api.welcome_calls).
            "UNION ALL "
            "SELECT w.phone_e164 FROM welcome_calls w, "
            "generate_series(1, w.text_segments) "
            "WHERE w.text_sent_at > now() - CAST(:window AS interval)"
        ),
        {"window": _COST_WINDOW, "in_flight": _CODE_IN_FLIGHT},
    )
    return list(rows.scalars())


async def _abroad_texts_left(db: AsyncSession, to: str, sender: TrialSender) -> int:
    """Segments to ``to`` that ``ABROAD_DAY_COST_LIMIT_MICROS`` still
    leaves, for every workspace together. Code texts abroad count too."""
    spend = await _trial_spend(db, Sms.requested_at > func.now() - _COST_WINDOW)
    cost = sum(c for _, phone, _, c in spend if not in_us_or_canada(phone))
    cost += sum(
        segment_cost_micros(phone, sender.provider)
        for phone in await _code_phones(db)
        if not in_us_or_canada(phone)
    )
    room = ABROAD_DAY_COST_LIMIT_MICROS - cost
    return max(room // segment_cost_micros(to, sender.provider), 0)


async def _day_texts_left(db: AsyncSession, to: str, sender: TrialSender) -> int | None:
    """Segments to ``to`` that the daily cost limit still leaves, or None
    when it does not count ``to`` (the US and Canada)."""
    if in_us_or_canada(to):
        return None
    left = await _abroad_texts_left(db, to, sender)
    if left <= 0:
        logger.error(
            "trial and code texts outside the US and Canada reached their "
            "daily cost limit"
        )
    return left


async def code_sender(db: AsyncSession, phone: str) -> TrialSender | None:
    """What a code text to ``phone`` goes out from: the HAIL sender name where
    the carrier shows it, else Hail's shared US number where it can text the
    country. None: no text can carry a code there."""
    carrier = settings.sender_id_sms_carrier
    name = resolve_sender(phone, None, carrier=carrier).sender_id
    if name is not None and sms_route_configured(carrier):
        return SenderName(e164=name, provider=carrier)
    shared = await trial_sender(db)
    if (
        shared is not None
        and sms_route_configured(shared.provider)
        and number_can_text(shared.provider, shared.country_code, phone)
    ):
        return shared
    return None


async def trial_code_fits(db: AsyncSession, to: str, sender: TrialSender) -> bool:
    """Whether the daily cost limit leaves room for one code text to ``to``.
    Under the lock trial claims take, held until the caller commits the
    code's row, so codes and texts sent at once cannot pass the limit.

    Raises ``FreeCodesBusy`` when the lock does not come in time. The caller
    holds an independent session, and a claim can need one of those few while
    it holds this lock (a cached refusal, an audit row): waiting without a
    limit here could leave both waiting for each other."""
    await bounded_lock(db, _COST_LOCK_KEY)
    return await _day_texts_left(db, to, sender) != 0


async def sample_text_fits(
    db: AsyncSession,
    organization_id: UUID,
    person: UUID,
    to: str,
    sender: TrialSender,
    segments: int,
) -> bool:
    """Whether the workspace's free texts and the daily cost limit leave room
    for a sample text of ``segments`` segments to ``to``
    (hailhq.api.welcome_calls). The caller holds ``org_lock``. Under the
    lock trial claims take, held until the caller commits the row that
    reserves them. Raises ``FreeCodesBusy`` as :func:`trial_code_fits`."""
    await bounded_lock(db, _COST_LOCK_KEY)
    if segments > await trial_texts_left(
        db, organization_id, to, sender, person=person
    ):
        return False
    left = await _day_texts_left(db, to, sender)
    return left is None or left >= segments


async def trial_paused(db: AsyncSession, to: str, sender: TrialSender) -> bool:
    """Trial texts to ``to`` wait: every workspace together reached the
    daily cost limit for texts outside the US and Canada."""
    return await _day_texts_left(db, to, sender) == 0


async def trial_texts_sendable(
    db: AsyncSession, organization_id: UUID, to: str, sender: TrialSender
) -> int:
    """Segments one text to ``to`` may use now: ``trial_texts_left``, and no
    more than the daily cost limit still leaves (0 while paused), so a long
    text never goes past that limit."""
    left = await trial_texts_left(db, organization_id, to, sender)
    if left <= 0:
        return 0
    today = await _day_texts_left(db, to, sender)
    return left if today is None else min(left, today)


async def trial_hint_applies(
    db: AsyncSession, organization_id: UUID, to: str, *, segments: int = 1
) -> bool:
    """True when the trial can still send to ``to`` for this workspace: Hail
    has a sender for that country and trial texts are left, enough for one
    text of ``segments``. Refusals add ``TRIAL_HINT`` only then."""
    sender = await trial_sender_for(db, to)
    if sender is None:
        return False
    return await trial_texts_sendable(db, organization_id, to, sender) >= segments


async def trial_wait_applies(db: AsyncSession, organization_id: UUID, to: str) -> bool:
    """True when only the daily pause keeps this workspace from sending its
    verified phone ``to`` a trial text: refusals add ``TRIAL_PAUSED`` then."""
    if not await is_verified_trial_phone(db, organization_id, to):
        return False
    sender = await trial_sender_for(db, to)
    if sender is None or await trial_texts_left(db, organization_id, to, sender) <= 0:
        return False
    return await trial_paused(db, to, sender)


async def _trial_number_for(
    db: AsyncSession, organization_id: UUID, *, to: str, explicit_from: str | None
) -> TrialSender | None:
    """The sender a trial text to ``to`` would go from, read without a
    lock, or None when the trial does not apply."""
    # Cheapest check first: one indexed lookup, then the sender.
    if not await is_verified_trial_phone(db, organization_id, to):
        return None
    if explicit_from is not None:
        number = await trial_number_by_e164(db, explicit_from, ready=True)
        if number is None or not number_can_text(
            number.provider, number.country_code, to
        ):
            return None
        return number
    return await trial_sender_for(db, to)


async def trial_send_possible(
    db: AsyncSession,
    organization_id: UUID,
    *,
    to: str,
    body: str,
    limit: int,
    explicit_from: str | None = None,
) -> bool:
    """Whether ``claim_trial_send`` with the same arguments would give a
    trial send, read without the workspace lock. A caller uses it to skip
    slow work for a text the claim will refuse; the claim still decides
    under the lock."""
    number = await _trial_number_for(
        db, organization_id, to=to, explicit_from=explicit_from
    )
    if number is None:
        return False
    left = await trial_texts_sendable(db, organization_id, to, number)
    if left <= 0:
        return False
    try:
        trial_body(body, limit=limit, segments=left)
    except TrialBodyTooLong:
        return False
    return True


async def claim_trial_send(
    db: AsyncSession,
    organization_id: UUID,
    *,
    to: str,
    body: str,
    limit: int,
    explicit_from: str | None = None,
    truncate: bool = False,
) -> TrialSend | None:
    """The trial send for this text, or None when the trial does not apply
    (the caller then answers as it does without the trial). It sends from
    ``trial_sender_for``, or from ``explicit_from`` when that is a ready trial
    number.

    Raises ``TrialBodyTooLong`` when the wrapped body exceeds ``limit``, or
    needs more segments than the workspace has left, and ``truncate`` is off.

    Caller contract: on a ``TrialSend``, this transaction holds the
    workspace's ``org_lock``. Insert the ``Sms`` row with
    ``TrialSend.metadata`` merged last (so no caller metadata can drop the
    trial key) and ``TrialSend.segments`` as its segment count, and commit in
    this same transaction, with no commit in between. The commit releases the
    lock, so the next claim counts this text and the caps of
    ``trial_texts_sendable`` hold under concurrent sends. It holds the lock on
    trial claims of every workspace too: keep the work before the commit short.
    The verified phone is checked under the lock too, so a text never goes
    to a phone the workspace switched away from.
    """
    number = await _trial_number_for(
        db, organization_id, to=to, explicit_from=explicit_from
    )
    if number is None:
        return None
    await org_lock(db, organization_id)
    # Again under the lock: start_phone_proof and confirm_phone take the same
    # lock, so the phone cannot change between this check and the commit.
    # The check before the lock keeps other sends from waiting on it.
    if not await is_verified_trial_phone(db, organization_id, to):
        return None
    # The limits of a person and of every workspace together count texts of
    # other workspaces, so claims run one at a time until each commits. Always
    # after org_lock.
    await key_lock(db, _COST_LOCK_KEY)
    left = await trial_texts_sendable(db, organization_id, to, number)
    if left <= 0:
        return None
    wrapped = trial_body(body, limit=limit, segments=left, truncate=truncate)
    return TrialSend(
        number=number,
        body=wrapped,
        segments=text_segments(wrapped),
        metadata=trial_metadata(await get_trial_phone(db, organization_id)),
    )


async def trial_refusal_reason(
    db: AsyncSession, organization_id: UUID, *, to: str, explicit_from: str
) -> str | None:
    """Why a text from the trial number ``explicit_from`` to ``to`` cannot
    go out, for a workspace whose ``claim_trial_send`` was refused."""
    number = await trial_number_by_e164(db, explicit_from, ready=True)
    if number is None:
        return TRIAL_NOT_AVAILABLE
    if not await is_verified_trial_phone(db, organization_id, to):
        return TRIAL_WRONG_PHONE
    if not number_can_text(number.provider, number.country_code, to):
        return (
            f"{explicit_from} cannot text {destination_label(to)}. "
            "Leave from out to send a trial text."
        )
    if await trial_texts_left(db, organization_id, to, number) <= 0:
        return TRIAL_NONE_LEFT
    if await trial_paused(db, to, number):
        return TRIAL_PAUSED
    return None


async def _carrier_approval(provider: str, resource_id: str | None, e164: str):
    """The carrier's answer for one number: True, False, or None when there
    is no answer (carrier not configured here, lookup failed)."""
    if resource_id is None:
        return False
    try:
        route = sms_route(provider)
        # ``fresh``: the cached answer is what this pass refreshes.
        return await route.tollfree_approved(
            provider_resource_id=resource_id, e164=e164, fresh=True
        )
    except Exception:
        logger.warning("trial number approval lookup failed: %s", e164, exc_info=True)
        return None


async def refresh_trial_approvals(
    db: AsyncSession, *, number_ids: list[UUID] | None = None
) -> dict[str, int]:
    """Ask the carrier whether each marked trial number's toll-free
    verification is approved, and cache the answer on the row: a yes stamps
    ``APPROVED_AT_KEY``, a no removes it, no answer keeps the last one, so a
    slow carrier never turns the trial off (for ``APPROVAL_MAX_AGE``). Runs in the verification
    worker's pass and in the ops script, never on a request. No row lock
    is held during the carrier calls."""
    stmt = select(
        PhoneNumber.id,
        PhoneNumber.provider,
        PhoneNumber.provider_resource_id,
        PhoneNumber.e164,
        PhoneNumber.provisioning_metadata.has_key(APPROVED_AT_KEY).label("was"),
    ).where(
        PhoneNumber.is_pool.is_(True),
        PhoneNumber.pool_purpose == POOL_PURPOSE,
        PhoneNumber.provisioning_state == "active",
    )
    if number_ids is not None:
        stmt = stmt.where(PhoneNumber.id.in_(number_ids))
    rows = (await db.execute(stmt)).all()
    # End the read transaction before the carrier calls. The caller has no
    # pending changes (each row's answer is committed on its own below).
    await db.commit()
    # ``changed``: numbers whose answer flipped (yes to no or no to yes).
    counts = {"approved": 0, "not_approved": 0, "no_answer": 0, "changed": 0}
    for row in rows:
        answer = await _carrier_approval(
            row.provider, row.provider_resource_id, row.e164
        )
        if answer is None:
            counts["no_answer"] += 1
            continue
        if bool(answer) != row.was:
            counts["changed"] += 1
        if answer:
            value = func.jsonb_build_object(
                APPROVED_AT_KEY, datetime.now(UTC).isoformat()
            )
            new = PhoneNumber.provisioning_metadata.op("||")(value)
            counts["approved"] += 1
        else:
            new = PhoneNumber.provisioning_metadata.op("-")(APPROVED_AT_KEY)
            counts["not_approved"] += 1
        await db.execute(
            update(PhoneNumber)
            .where(PhoneNumber.id == row.id, PhoneNumber.pool_purpose == POOL_PURPOSE)
            .values(provisioning_metadata=new)
        )
        await db.commit()
    return counts
