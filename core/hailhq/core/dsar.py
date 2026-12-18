"""DSAR (Data Subject Access Request) tooling.

Lookup, export, and delete a recipient's data across channels, keyed by
their recipient identifier — an E.164 phone number or an email address.
Callable directly (e.g. from a REPL or a maintenance script), and exposed
as a small internal-only API surface at
``api/hailhq/api/routes/internal/dsar.py`` so it's usable in production
without shelling into one.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from typing import Any
from uuid import UUID

from hailhq.core.call_flows import (
    numbers_targeting,
    recheck_numbers,
    registered_numbers,
)
from hailhq.core.compliance_gate import normalize_recipient
from hailhq.core.livekit import LiveKitClient
from hailhq.core.models import (
    AuditLog,
    Call,
    CallFlowTarget,
    Contact,
    Email,
    PhoneCheck,
    Sms,
    Suppression,
    User,
    WelcomeCall,
)
from hailhq.core.recordings import delete_recording
from hailhq.core.retention import delete_call_words, delete_sms_words
from hailhq.core.schemas import TERMINAL_CALL_STATUSES
from sqlalchemy import (
    and_,
    case,
    cast,
    delete,
    exists,
    func,
    or_,
    select,
    update,
)
from sqlalchemy import (
    inspect as sa_inspect,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.ext.asyncio import AsyncSession

__all__ = [
    "DSARRecord",
    "DeletionSummary",
    "delete_recipient_data",
    "export_recipient_data",
    "lookup_recipient",
]


def _array_contains_ci(column, norm: str):
    """Case-insensitive membership test against a Postgres text[] column.

    ``to_addresses``/``cc_addresses``/``bcc_addresses`` aren't lowercased
    at write time beyond the domain (see ``schemas.py``'s
    ``_normalize_domain``), so an exact-match ``.any(norm)`` misses a
    stored mixed-case local part. ``norm`` is already fully lowercased by
    the caller (``normalize_recipient``).
    """
    unnested = func.unnest(column).table_valued("addr").render_derived()
    return exists(select(unnested.c.addr).where(func.lower(unnested.c.addr) == norm))


def _jsonb_array_contains_ci(payload, key: str, norm: str):
    """Case-insensitive membership test against a JSONB column's array-shaped
    value at ``key`` (``payload["to"]``/``["cc"]``/``["bcc"]`` on email audit
    rows, which preserve the stored local-part casing the same way
    ``Email.to_addresses``/etc. do — see ``_array_contains_ci`` above).

    Safe against non-array values (a missing key, JSON null, or a scalar
    string — call-channel audit rows have a scalar ``"to"``, not an array)
    via a CASE guard that normalizes anything non-array to an empty JSON
    array before unnesting: ``jsonb_array_elements_text`` raises
    ``cannot extract elements from a scalar`` on non-array input otherwise.
    """
    value = payload[key]
    safe_array = case(
        (func.jsonb_typeof(value) == "array", value), else_=cast([], JSONB)
    )
    elements = (
        func.jsonb_array_elements_text(safe_array).table_valued("elem").render_derived()
    )
    return exists(select(elements.c.elem).where(func.lower(elements.c.elem) == norm))


@dataclass
class DSARRecord:
    identifier: str
    calls: list[Call] = field(default_factory=list)
    sms: list[Sms] = field(default_factory=list)
    emails: list[Email] = field(default_factory=list)
    contacts: list[Contact] = field(default_factory=list)
    suppressions: list[Suppression] = field(default_factory=list)
    audit_logs: list[AuditLog] = field(default_factory=list)
    phone_checks: list[PhoneCheck] = field(default_factory=list)
    welcome_calls: list[WelcomeCall] = field(default_factory=list)
    # Users whose own phone (``users.phone_number``) is the identifier.
    members: list[User] = field(default_factory=list)


@dataclass
class DeletionSummary:
    identifier: str
    calls_scrubbed: int = 0
    # Not ended yet: run the request again once they are.
    calls_in_progress: int = 0
    sms_scrubbed: int = 0
    emails_scrubbed: int = 0
    contacts_deleted: int = 0
    phone_checks_deleted: int = 0
    welcome_calls_deleted: int = 0
    welcome_calls_blocked: int = 0
    member_phones_cleared: int = 0
    suppressions_preserved: int = 0


async def lookup_recipient(session: AsyncSession, identifier: str) -> DSARRecord:
    """Find every row referencing ``identifier`` across calls, sms, emails,
    contacts, suppressions, audit_log, phone checks, welcome calls and
    members' own phones."""
    norm = normalize_recipient(identifier)

    # The person is the callee on outbound rows and the caller on inbound rows
    # (calls answered by an agent, texts received). Matching either column
    # regardless of direction would also pull in every outbound row sent *from*
    # a number that happens to be ``norm`` (a Hail number), which are other
    # people's conversations.
    calls = list(
        (
            await session.execute(
                select(Call).where(
                    or_(
                        and_(Call.direction == "outbound", Call.to_e164 == norm),
                        and_(Call.direction == "inbound", Call.from_e164 == norm),
                    )
                )
            )
        )
        .scalars()
        .all()
    )

    sms = list(
        (
            await session.execute(
                select(Sms).where(
                    or_(
                        and_(Sms.direction == "outbound", Sms.to_e164 == norm),
                        and_(Sms.direction == "inbound", Sms.from_e164 == norm),
                    )
                )
            )
        )
        .scalars()
        .all()
    )

    # Case-insensitive match against stored addresses: to_addresses/cc/bcc
    # aren't lowercased at write time (see api/hailhq/api/routes/emails.py),
    # unlike suppressions.recipient.
    emails = list(
        (
            await session.execute(
                select(Email).where(
                    or_(
                        _array_contains_ci(Email.to_addresses, norm),
                        _array_contains_ci(Email.cc_addresses, norm),
                        _array_contains_ci(Email.bcc_addresses, norm),
                    )
                )
            )
        )
        .scalars()
        .all()
    )

    # contacts.phone_e164 is stored E.164-exact (same convention as
    # Call/Sms.to_e164). contacts.email only has its domain lowercased at
    # write time (see schemas.py's _email_or_error/_normalize_domain), so
    # match it case-insensitively, mirroring the Email-table match above.
    contacts = list(
        (
            await session.execute(
                select(Contact).where(
                    or_(
                        Contact.phone_e164 == norm,
                        func.lower(Contact.email) == norm,
                    )
                )
            )
        )
        .scalars()
        .all()
    )

    suppressions = list(
        (
            await session.execute(
                select(Suppression).where(Suppression.recipient == norm)
            )
        )
        .scalars()
        .all()
    )

    # audit_log payloads carry "to" as either a bare string (call.create /
    # call.blocked) or a list of addresses (email.create / email.blocked) —
    # see api/hailhq/api/routes/{calls,emails}.py. ``.astext`` covers the
    # scalar shape (E.164 phone numbers, no case-insensitivity needed).
    # The array shape matches case-insensitively via
    # ``_jsonb_array_contains_ci``, mirroring the Email-table match above —
    # otherwise a mixed-case stored local part (e.g. "Alice@example.com")
    # would be found in ``emails`` but missed here. "cc"/"bcc" are
    # email-only, list-shaped, and absent entirely from call payloads — a
    # missing key evaluates to SQL NULL, which the CASE guard inside
    # ``_jsonb_array_contains_ci`` treats as non-array and safely doesn't
    # match rather than erroring.
    audit_logs = list(
        (
            await session.execute(
                select(AuditLog).where(
                    or_(
                        AuditLog.payload["to"].astext == norm,
                        _jsonb_array_contains_ci(AuditLog.payload, "to", norm),
                        _jsonb_array_contains_ci(AuditLog.payload, "cc", norm),
                        _jsonb_array_contains_ci(AuditLog.payload, "bcc", norm),
                    )
                )
            )
        )
        .scalars()
        .all()
    )

    # Phone checks of every workspace: the phone, its code send times and
    # its verify and stop times.
    phone_checks = list(
        (await session.execute(select(PhoneCheck).where(PhoneCheck.phone_e164 == norm)))
        .scalars()
        .all()
    )

    # Hail's welcome call: the person's phone, or their signup email.
    welcome_calls = list(
        (
            await session.execute(
                select(WelcomeCall).where(
                    or_(
                        WelcomeCall.phone_e164 == norm,
                        func.lower(WelcomeCall.email) == norm,
                    )
                )
            )
        )
        .scalars()
        .all()
    )

    members = list(
        (await session.execute(select(User).where(User.phone_number == norm)))
        .scalars()
        .all()
    )

    return DSARRecord(
        identifier=norm,
        calls=calls,
        sms=sms,
        emails=emails,
        contacts=contacts,
        suppressions=suppressions,
        audit_logs=audit_logs,
        phone_checks=phone_checks,
        welcome_calls=welcome_calls,
        members=members,
    )


# Never exported: a hash of a live code.
_PHONE_CHECK_PRIVATE = frozenset({"code_hash"})


def _serialize(value: Any) -> Any:
    if isinstance(value, UUID):
        return str(value)
    if isinstance(value, datetime):
        return value.isoformat()
    return value


def _model_to_dict(obj: Any) -> dict[str, Any]:
    """Serialize a mapped row to a plain, JSON-able dict.

    Iterates ``column_attrs`` (not ``obj.__table__.columns``) so the
    python-side attribute name is used for ``getattr`` — needed for
    columns like ``Call.metadata_``, whose
    python attribute differs from the DB column name (``metadata``).
    The DB column name is used as the output dict key.
    """
    mapper = sa_inspect(obj).mapper
    return {
        attr.columns[0].name: _serialize(getattr(obj, attr.key))
        for attr in mapper.column_attrs
    }


async def export_recipient_data(session: AsyncSession, identifier: str) -> dict:
    """Same lookup as ``lookup_recipient``, serialized to a plain dict
    suitable for handing to a recipient who requests their data."""
    record = await lookup_recipient(session, identifier)
    return {
        "identifier": record.identifier,
        "calls": [_model_to_dict(c) for c in record.calls],
        "sms": [_model_to_dict(s) for s in record.sms],
        "emails": [_model_to_dict(e) for e in record.emails],
        "contacts": [_model_to_dict(c) for c in record.contacts],
        "suppressions": [_model_to_dict(s) for s in record.suppressions],
        "audit_logs": [_model_to_dict(a) for a in record.audit_logs],
        "phone_checks": [
            {
                k: v
                for k, v in _model_to_dict(p).items()
                if k not in _PHONE_CHECK_PRIVATE
            }
            for p in record.phone_checks
        ],
        "welcome_calls": [_model_to_dict(w) for w in record.welcome_calls],
        # The phone only: the account's name and email can be another
        # person's, not the requester's.
        "member_phones": [
            {"user_id": str(m.id), "phone_number": m.phone_number}
            for m in record.members
        ],
    }


async def delete_recipient_data(
    session: AsyncSession, identifier: str, lk: LiveKitClient | None = None
) -> DeletionSummary:
    """Scrub call transcripts, SMS bodies, and email body content for one
    recipient, on request (GDPR Art. 17 "right to erasure"). Manual contact
    rows for this recipient are deleted outright, not scrubbed — unlike a
    call/sms/email row, a ``Contact`` row's entire content *is* the
    recipient's identifying data (name, phone, email); there is no separate
    "shell" left worth keeping once that's gone.

    Same content-only scrub semantics as
    ``hailhq.core.retention.purge_expired_data`` — row shells stay intact
    for calls/sms/emails. What was said or texted goes wherever it is kept,
    webhook deliveries included (``retention.delete_call_words`` and
    ``delete_sms_words``). A call that is still running writes more words
    after this: ``calls_in_progress`` counts those, and the request must run
    again once they end.

    Deliberately preserves two things, do not "fix" this to remove them:

    * Suppression rows are **kept**. Removing someone's do-not-contact
      entry because they asked to be forgotten would be perverse — it
      would re-expose them to being contacted again. A deletion request
      scrubs message *content*, not the fact that this recipient opted out.
    * ``audit_log`` rows are **kept**. Retained for legitimate security /
      legal-obligation purposes — a narrow exception GDPR Art. 17(3)
      itself carves out, not a loophole to skip deletion work elsewhere.

    Phone check rows for the phone are deleted in every workspace, in any
    state: every reader treats a missing row like an unconfirmed one, so a
    workspace needs a new code before Hail rings the phone again.

    A member's own phone is cleared on every user that has it. The account
    stays.

    A welcome call row for the phone is kept with only its phone, marked
    ``opted_out_at``, for the same reason as a suppression: Hail must never
    call that phone again. No dial or summary email follows. Its name, email
    and workspace are cleared. A row found by signup email only is deleted,
    unless it was already marked: then it too keeps only its phone.

    The call flows that rang the phone (a contact or a member) no longer
    can: those numbers that are registered now are re-checked for inbound
    calls after the commit. The re-check never registers a number.
    ``lk`` may be None; the re-check then only logs.
    """
    record = await lookup_recipient(session, identifier)

    # Id order, as retention uses: delete_recording locks each row.
    for call in sorted(record.calls, key=lambda c: c.id):
        if call.recording_s3_key or (call.metadata_ or {}).get("recording_enabled"):
            await delete_recording(call)
    calls_scrubbed = await delete_call_words(
        session, Call.id.in_([call.id for call in record.calls])
    )

    sms_scrubbed = await delete_sms_words(
        session, Sms.id.in_([message.id for message in record.sms])
    )

    emails_scrubbed = 0
    for email in record.emails:
        if email.body_text or email.body_html or email.raw_s3_key:
            # emails_body_required CHECK needs body_text or body_html
            # non-NULL; "" satisfies that while still clearing content.
            email.body_text = ""
            email.body_html = None
            email.raw_s3_key = None
            emails_scrubbed += 1

    # Bulk delete on the same predicate lookup_recipient used to find these
    # rows (phone_e164 exact / email case-insensitive), rather than a
    # per-row session.delete() loop over record.contacts — same bulk
    # pattern as hailhq.core.retention's purge sweep.
    is_recipient = or_(
        Contact.phone_e164 == record.identifier,
        func.lower(Contact.email) == record.identifier,
    )
    # Found before the deletes: the contacts' flow targets go with them.
    member_ids = [m.id for m in record.members]
    number_ids = await numbers_targeting(
        session, or_(is_recipient, CallFlowTarget.user_id.in_(member_ids))
    )
    contact_result = await session.execute(
        delete(Contact).where(is_recipient).execution_options(synchronize_session=False)
    )
    contacts_deleted = contact_result.rowcount or 0

    check_result = await session.execute(
        delete(PhoneCheck)
        .where(PhoneCheck.phone_e164 == record.identifier)
        .execution_options(synchronize_session=False)
    )
    phone_checks_deleted = check_result.rowcount or 0

    member_result = await session.execute(
        update(User)
        .where(User.phone_number == record.identifier)
        .values(phone_number=None)
        .execution_options(synchronize_session=False)
    )
    member_phones_cleared = member_result.rowcount or 0

    # Marked before the delete below, which skips marked rows.
    blocked_result = await session.execute(
        update(WelcomeCall)
        .where(WelcomeCall.phone_e164 == record.identifier)
        .values(
            opted_out_at=func.coalesce(WelcomeCall.opted_out_at, func.now()),
            # No summary email for an erased call.
            summary_sent_at=func.coalesce(WelcomeCall.summary_sent_at, func.now()),
        )
        .execution_options(synchronize_session=False)
    )
    welcome_calls_blocked = blocked_result.rowcount or 0
    welcome_ids = [w.id for w in record.welcome_calls]
    welcome_result = await session.execute(
        delete(WelcomeCall)
        .where(WelcomeCall.id.in_(welcome_ids), WelcomeCall.opted_out_at.is_(None))
        .execution_options(synchronize_session=False)
    )
    welcome_calls_deleted = welcome_result.rowcount or 0
    await session.execute(
        update(WelcomeCall)
        # By phone too: a signup made after the lookup was marked above.
        .where(
            or_(
                WelcomeCall.id.in_(welcome_ids),
                WelcomeCall.phone_e164 == record.identifier,
            )
        )
        .values(first_name="", email="", workspace_name="")
        .execution_options(synchronize_session=False)
    )

    # Read again here, not from ``record.calls``: a welcome call dial that
    # held its row while this waited above made a call row after the lookup.
    # Before the commit: the re-check's rollback must not matter.
    calls_in_progress = (
        await session.scalar(
            select(func.count())
            .select_from(Call)
            .where(
                or_(
                    and_(
                        Call.direction == "outbound",
                        Call.to_e164 == record.identifier,
                    ),
                    and_(
                        Call.direction == "inbound",
                        Call.from_e164 == record.identifier,
                    ),
                ),
                Call.status.not_in(TERMINAL_CALL_STATUSES),
            )
        )
        or 0
    )
    await session.commit()
    # An erasure only takes answering away: never register a number here.
    await recheck_numbers(
        session,
        lk,
        await registered_numbers(session, number_ids),
        allow_register=False,
    )

    return DeletionSummary(
        identifier=record.identifier,
        calls_scrubbed=calls_scrubbed,
        calls_in_progress=calls_in_progress,
        sms_scrubbed=sms_scrubbed,
        emails_scrubbed=emails_scrubbed,
        contacts_deleted=contacts_deleted,
        phone_checks_deleted=phone_checks_deleted,
        welcome_calls_deleted=welcome_calls_deleted,
        welcome_calls_blocked=welcome_calls_blocked,
        member_phones_cleared=member_phones_cleared,
        suppressions_preserved=len(record.suppressions),
    )
