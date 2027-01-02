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

from hailhq.core.call_analysis import TURN_KINDS, call_transcript
from hailhq.core.call_flows import (
    numbers_targeting,
    numbers_using,
    recheck_numbers,
    registered_numbers,
)
from hailhq.core.call_summary_email import CALL_SUMMARY_META
from hailhq.core.compliance_gate import normalize_recipient
from hailhq.core.handover import HANDOVER_NOTICE_META
from hailhq.core.livekit import LiveKitClient
from hailhq.core.models import (
    AuditLog,
    Call,
    CallEvent,
    Contact,
    Email,
    FreeCodeSend,
    OnboardingSetup,
    PhoneCheck,
    Sms,
    Suppression,
    WelcomeCall,
)
from hailhq.core.recordings import delete_recording
from hailhq.core.transcripts import erase_call_content
from sqlalchemy import (
    and_,
    case,
    cast,
    delete,
    exists,
    false,
    func,
    literal,
    or_,
    select,
    tuple_,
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


# ``metadata`` keys Hail adds, next to ``call_id``, to a message written on or
# about a call: the agent's own sends, handover notices and call summaries.
_CALL_MESSAGE_KEYS = ("tool_invocation_id", HANDOVER_NOTICE_META, CALL_SUMMARY_META)


def _is_call_message(row: Sms | Email) -> bool:
    meta = row.metadata_ or {}
    return "call_id" in meta and any(k in meta for k in _CALL_MESSAGE_KEYS)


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
    free_code_sends: list[FreeCodeSend] = field(default_factory=list)
    onboarding_setups: list[OnboardingSetup] = field(default_factory=list)


@dataclass
class DeletionSummary:
    identifier: str
    calls_scrubbed: int = 0
    sms_scrubbed: int = 0
    emails_scrubbed: int = 0
    contacts_deleted: int = 0
    phone_checks_deleted: int = 0
    welcome_calls_deleted: int = 0
    free_code_sends_cleared: int = 0
    onboarding_setups_scrubbed: int = 0
    suppressions_preserved: int = 0


async def lookup_recipient(session: AsyncSession, identifier: str) -> DSARRecord:
    """Find every row referencing ``identifier`` across calls, sms, emails,
    contacts, suppressions, audit_log, phone checks, welcome calls and
    onboarding setups."""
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

    # A notice Hail wrote to the team about one of the person's calls (a
    # handover notice, a call summary) names them in its text, while the
    # address is a colleague's: matched by its call. Only rows with a marker
    # Hail sets, in the call's own workspace: a customer's own message can
    # carry any ``call_id``.
    def about_their_call(model: type[Sms | Email], *markers: str):
        if not calls:
            return false()
        return and_(
            tuple_(model.organization_id, model.metadata_["call_id"].astext).in_(
                [(c.organization_id, str(c.id)) for c in calls]
            ),
            or_(*(model.metadata_[m].astext.is_not(None) for m in _CALL_MESSAGE_KEYS)),
        )

    sms = list(
        (
            await session.execute(
                select(Sms).where(
                    or_(
                        about_their_call(Sms),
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
                        about_their_call(Email),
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

    # Codes Hail paid for, sent to the phone.
    free_code_sends = list(
        (
            await session.execute(
                select(FreeCodeSend).where(FreeCodeSend.phone_e164 == norm)
            )
        )
        .scalars()
        .all()
    )

    # The phone a person gave at onboarding (``choices.phone``).
    onboarding_setups = list(
        (
            await session.execute(
                select(OnboardingSetup).where(
                    OnboardingSetup.choices["phone"].astext == norm
                )
            )
        )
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
        free_code_sends=free_code_sends,
        onboarding_setups=onboarding_setups,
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


# Who a message about a call went to: it can be someone else than the person asking.
_NOTICE_PRIVATE = frozenset(
    {"to_e164", "to_addresses", "cc_addresses", "bcc_addresses", "metadata"}
)


def _message_to_dict(row: Sms | Email, identifier: str) -> dict[str, Any]:
    """A text or email for the export. One written about the
    person's call holds their data, but its recipient can be someone else:
    left out, unless it went to the person asking."""
    out = _model_to_dict(row)
    if not _is_call_message(row):
        return out
    sent_to = (
        [row.to_e164, row.from_e164]
        if isinstance(row, Sms)
        else [
            *(row.to_addresses or []),
            *(row.cc_addresses or []),
            *(row.bcc_addresses or []),
        ]
    )
    if identifier in {normalize_recipient(a) for a in sent_to if a}:
        return out
    return {k: v for k, v in out.items() if k not in _NOTICE_PRIVATE}


async def export_recipient_data(session: AsyncSession, identifier: str) -> dict:
    """Same lookup as ``lookup_recipient``, serialized to a plain dict
    suitable for handing to a recipient who requests their data."""
    record = await lookup_recipient(session, identifier)
    return {
        "identifier": record.identifier,
        "calls": [
            {**_model_to_dict(c), "turns": await call_transcript(session, c.id)}
            for c in record.calls
        ],
        "sms": [_message_to_dict(s, record.identifier) for s in record.sms],
        "emails": [_message_to_dict(e, record.identifier) for e in record.emails],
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
        "free_code_sends": [_model_to_dict(f) for f in record.free_code_sends],
        "onboarding_setups": [_model_to_dict(o) for o in record.onboarding_setups],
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
    for calls/sms/emails.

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

    Welcome call rows for the phone or email are deleted too. A pending call
    is then never placed. A row whose person opted out on the call is kept,
    with only its phone, for the same reason as a suppression: Hail must
    never call that phone again. Its name, email and workspace are cleared.

    A deleted contact or phone check leaves the call flows that rang that
    person: those numbers that are registered now are re-checked for
    inbound calls after the commit. The re-check never registers a number.
    ``lk`` may be None; the re-check then only logs.
    """
    record = await lookup_recipient(session, identifier)

    # The calls that still hold what was said: one event row per spoken turn.
    spoken = set(
        await session.scalars(
            select(CallEvent.call_id)
            .where(
                CallEvent.call_id.in_([c.id for c in record.calls]),
                CallEvent.kind.in_(TURN_KINDS),
                CallEvent.payload != {},
            )
            .distinct()
        )
    )

    calls_scrubbed = 0
    # Id order, as retention uses: each call's row is locked.
    for call in sorted(record.calls, key=lambda c: c.id):
        if call.transcript is not None or call.id in spoken:
            calls_scrubbed += 1
        # The same clear a workspace's transcript setting runs
        # (hailhq.core.transcripts): the words of each turn, what the agent
        # passed to its tools, the pickup words, the stored summary events
        # and summary emails, and the mark. The rows stay, so a call keeps
        # its turn count.
        await erase_call_content(session, call)
        # It wrote the call row itself: read it back before the row is
        # changed again below.
        await session.refresh(call)
        if call.recording_s3_key or (call.metadata_ or {}).get("recording_enabled"):
            await delete_recording(call)

    sms_scrubbed = 0
    for message in record.sms:
        if message.body:
            # sms.body is NOT NULL; "" clears the content while satisfying
            # the constraint (same convention as Email.body_text below).
            message.body = ""
            sms_scrubbed += 1

    emails_scrubbed = 0
    for email in record.emails:
        if _is_call_message(email):
            email.subject = ""  # it can name the person, such as by number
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
    # A flow can ring this phone (a contact or a member) only in a
    # workspace with a check row for it, so those workspaces are searched.
    number_ids = set(await numbers_targeting(session, is_recipient))
    for org_id in {p.organization_id for p in record.phone_checks}:
        number_ids.update(
            await numbers_using(
                session, organization_id=org_id, phone_e164=record.identifier
            )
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

    # The phone goes; the row stays until its windows pass, so the code
    # limits per workspace and per person still count the send.
    free_result = await session.execute(
        update(FreeCodeSend)
        .where(FreeCodeSend.phone_e164 == record.identifier)
        .values(phone_e164=None)
        .execution_options(synchronize_session=False)
    )
    free_code_sends_cleared = free_result.rowcount or 0

    welcome_ids = [w.id for w in record.welcome_calls]
    welcome_result = await session.execute(
        delete(WelcomeCall)
        .where(WelcomeCall.id.in_(welcome_ids), WelcomeCall.opted_out_at.is_(None))
        .execution_options(synchronize_session=False)
    )
    welcome_calls_deleted = welcome_result.rowcount or 0
    await session.execute(
        update(WelcomeCall)
        .where(WelcomeCall.id.in_(welcome_ids))
        .values(first_name="", email="", workspace_name="")
        .execution_options(synchronize_session=False)
    )

    # The setup itself stays (it is the workspace's); only the phone goes.
    setup_result = await session.execute(
        update(OnboardingSetup)
        .where(
            OnboardingSetup.organization_id.in_(
                [o.organization_id for o in record.onboarding_setups]
            )
        )
        .values(
            choices=OnboardingSetup.choices.op("||")(
                func.jsonb_build_object("phone", literal(""))
            )
        )
        .execution_options(synchronize_session=False)
    )
    onboarding_setups_scrubbed = setup_result.rowcount or 0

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
        sms_scrubbed=sms_scrubbed,
        emails_scrubbed=emails_scrubbed,
        contacts_deleted=contacts_deleted,
        phone_checks_deleted=phone_checks_deleted,
        welcome_calls_deleted=welcome_calls_deleted,
        free_code_sends_cleared=free_code_sends_cleared,
        onboarding_setups_scrubbed=onboarding_setups_scrubbed,
        suppressions_preserved=len(record.suppressions),
    )
