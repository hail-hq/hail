"""Carrier-neutral verification: the shapes and interface every carrier
plug-in implements.

Some countries require the number holder to be verified with the carrier
before a number can be bought. A plug-in turns the carrier's own rules into
the neutral ``Requirements`` below, builds the carrier-side record from the
customer's input, and reports its status. Nothing here names a carrier
concept (bundle, end user, requirement group). Those stay inside a plug-in.
"""

from __future__ import annotations

import hashlib
import json
import logging
from abc import ABC, abstractmethod
from collections.abc import Awaitable, Mapping
from types import MappingProxyType
from typing import Literal, TypeVar

from hailhq.core.schemas import Address
from pydantic import BaseModel, ConfigDict, Field, computed_field

logger = logging.getLogger(__name__)

__all__ = [
    "BRAND_REJECTED",
    "CAMPAIGN_REJECTED",
    "DETAILS_REJECTED",
    "NOT_ACCEPTED",
    "SMS_REFUSED",
    "SMS_VALUE_REFUSED",
    "VALUE_NOT_ACCEPTED",
    "Address",
    "DiscardFailures",
    "DiscardRefused",
    "DocumentInput",
    "DocumentOption",
    "DocumentSlot",
    "DraftResult",
    "FieldSpec",
    "Problem",
    "ProviderStatus",
    "RegistrationHoldsAnotherNumber",
    "Requirements",
    "SmsRegistrationProvider",
    "SubjectType",
    "SubmitRefused",
    "UnsupportedSubjectType",
    "UploadedFile",
    "VerificationProvider",
    "VerificationProviderError",
    "VerificationRequirements",
    "counted_discard",
    "escaped_discard_error",
]

SubjectType = Literal["person", "business"]
FieldKind = Literal["text", "email", "phone", "url", "choices"]


class VerificationProviderError(Exception):
    """The carrier failed in a way the customer cannot fix (outage, auth)."""


class DiscardRefused(VerificationProviderError):
    """``discard`` left a record the carrier still holds, and a retry soon
    will not delete it: the carrier refused (a 403, a 409 or a final 4xx;
    ``carrier_routing.failure_kind``), or a step failed with no carrier
    answer and no network error (a bug). Raised from the first such error,
    so ``carrier_http_status`` reads its status (None for a bug)."""


class DiscardFailures:
    """The failed steps of one ``discard``, which runs every step and then
    calls ``raise_any``. Logs the carrier, step, error type and status only,
    never the carrier's text."""

    def __init__(self, carrier: str) -> None:
        self.carrier = carrier
        self.retry: BaseException | None = None
        self.refused: BaseException | None = None

    def add(self, exc: BaseException, step: str) -> None:
        # Imported here: carrier_routing imports the voice adapters, and the
        # Twilio and DIDWW ones import these verification plug-ins.
        from hailhq.core.carrier_routing import carrier_http_status, failure_kind

        kind = failure_kind(exc, unknown="refused")
        if kind == "gone":
            return
        logger.warning(
            "%s discard step %s failed (%s, %s, status=%s)",
            self.carrier,
            step,
            kind,
            type(exc).__name__,
            carrier_http_status(exc),
        )
        if kind == "outage":
            self.retry = self.retry or exc
        else:
            self.refused = self.refused or exc

    def raise_any(self, message: str) -> None:
        """Raise when a step failed: ``VerificationProviderError`` when one
        must be tried again (an outage wins: once it passes, a retry may
        get further), else ``DiscardRefused``."""
        if self.retry is not None:
            raise VerificationProviderError(message) from self.retry
        if self.refused is not None:
            raise DiscardRefused(message) from self.refused


def escaped_discard_error(exc: BaseException) -> VerificationProviderError | None:
    """``exc`` raised by a ``discard`` outside its steps (``DiscardFailures``
    only sees errors inside a step), as ``discard`` would have raised it:
    None when the carrier no longer holds the record (404, 410),
    ``VerificationProviderError`` for an outage, else ``DiscardRefused``
    (a refusal, or a bug). Raise the result ``from exc``."""
    # Imported here: see DiscardFailures.add.
    from hailhq.core.carrier_routing import failure_kind

    if isinstance(exc, VerificationProviderError):
        return exc
    kind = failure_kind(exc, unknown="refused")
    if kind == "gone":
        return None
    if kind == "outage":
        return VerificationProviderError("discard failed")
    return DiscardRefused("discard refused")


_T = TypeVar("_T")


async def counted_discard(call: Awaitable[_T]) -> _T | None:
    """Await a ``discard`` (or ``discard_rejected``) call, counting an error
    that escapes its steps as ``escaped_discard_error`` does: None when the
    carrier no longer holds the record, else ``VerificationProviderError``
    (an outage) or ``DiscardRefused``."""
    try:
        return await call
    except Exception as exc:
        error = escaped_discard_error(exc)
        if error is exc:
            raise
        if error is not None:
            raise error from exc
        return None


class RegistrationHoldsAnotherNumber(VerificationProviderError):
    """A person's registration holds one number, and the carrier already has
    another one linked to it, the link done: ``e164``. The caller may record
    that number as the registration's own when it is one of the
    organization's. A number the carrier is still linking or unlinking is a
    plain ``VerificationProviderError``."""

    def __init__(self, message: str, e164: str) -> None:
        super().__init__(message)
        self.e164 = e164


class SubmitRefused(VerificationProviderError):
    """The carrier refused to take the draft for review. Retrying the same
    draft cannot help, so the customer must start again."""

    def __init__(self, problems: list[Problem]) -> None:
        super().__init__("the carrier refused the submission")
        self.problems = problems


class UnsupportedSubjectType(ValueError):
    """The carrier does not accept this subject type for the country/type.

    `allowed` lists the subject types it does accept."""

    def __init__(self, message: str, allowed: tuple[SubjectType, ...] = ()) -> None:
        super().__init__(message)
        self.allowed = allowed


class FieldOption(BaseModel):
    """One allowed value for a field with a fixed set of answers."""

    model_config = ConfigDict(frozen=True)

    key: str = Field(description="Value to send.")
    label: str = Field(description="Label to show the customer.")


class FieldSpec(BaseModel):
    """One value the customer types in."""

    model_config = ConfigDict(frozen=True)

    name: str = Field(description="Key to send this value under in `fields`.")
    label: str = Field(description="Label to show the customer.")
    kind: FieldKind = Field(
        default="text",
        description=(
            "Input kind: 'text', 'email', 'phone', 'url', or 'choices' (pick "
            "several of `options`; send their keys joined by commas)."
        ),
    )
    help: str = Field(default="", description="Help text from the carrier.")
    pattern: str | None = Field(
        default=None,
        description="Regular expression the value must match, when the carrier gives one.",
    )
    options: tuple[FieldOption, ...] | None = Field(
        default=None,
        description="Allowed values, when the field is a choice. Show a select, not a text box.",
    )
    required: bool = Field(
        default=True, description="False when the field is optional."
    )
    min_choices: int | None = Field(
        default=None, description="For kind 'choices': the fewest options to pick."
    )
    max_choices: int | None = Field(
        default=None, description="For kind 'choices': the most options to pick."
    )
    max_length: int | None = Field(
        default=None,
        description=(
            "The most characters the value may hold, when known, counted in "
            "UTF-16 code units (an emoji counts as 2). Enforced: a longer "
            "value gets 422. A form can show a field allowed more than about "
            "100 characters as a box that wraps."
        ),
    )


# The key of a type that only says "a file": what the paper is, the label
# says. Two slots with this key and other labels ask for other papers.
ANY_PAPER = "file"


class DocumentOption(BaseModel):
    """One accepted way to fill a document slot (e.g. passport or ID card)."""

    model_config = ConfigDict(frozen=True)

    key: str = Field(description="Value to send as `option` for this document type.")
    label: str = Field(description="Label to show the customer, e.g. 'Passport'.")
    file_required: bool = Field(
        default=True,
        description="True when the customer must upload a file for this option.",
    )
    fields: tuple[FieldSpec, ...] = Field(
        default=(),
        description="Extra values this document needs. Send them in the slot's `fields`.",
    )
    # Names of the subject's own fields the plug-in copies onto the document
    # (the carrier requires they match). The customer is not asked again.
    copies: tuple[str, ...] = Field(
        default=(),
        description="Names of the customer's own fields copied onto this document automatically.",
    )
    needs_address: bool = Field(
        default=False,
        description="True when this document refers to the address the customer gave.",
    )


class DocumentSlot(BaseModel):
    """A required proof (identity, address, registration) with its options."""

    model_config = ConfigDict(frozen=True)

    name: str = Field(
        description="Key for this slot in `documents` and in the `file.<name>` part."
    )
    label: str = Field(
        description="Label to show the customer, e.g. 'Proof of identity'."
    )
    help: str = Field(default="", description="Help text from the carrier.")
    options: tuple[DocumentOption, ...] = Field(
        description="The accepted ways to fill this slot. The customer picks one."
    )
    # Every requirement this slot stands for, as (name, label), when a carrier
    # that takes one document of each type gets one slot for several of them.
    # Empty: the slot is its own requirement. Internal: not in the public form.
    also: tuple[tuple[str, str], ...] = Field(default=(), exclude=True)

    @computed_field  # type: ignore[prop-decorator]
    @property
    def needs_input(self) -> bool:
        """False when there is nothing to ask: one option, no file, no extra
        values. The UI hides such a slot; the plug-in still fills it."""
        return len(self.options) > 1 or any(
            o.file_required or o.fields for o in self.options
        )


class VerificationRequirements(BaseModel):
    """What the carrier needs for one (country, number type, subject type),
    as the public API shows it: without the carrier's name."""

    model_config = ConfigDict(frozen=True)

    country_code: str = Field(description="ISO alpha-2 country code.")
    number_type: str = Field(
        description="'local', 'mobile', 'toll_free', or 'national'."
    )
    subject_type: SubjectType = Field(description="'person' or 'business'.")
    required: bool = Field(
        description="False when the carrier needs no verification for this combination."
    )
    fields: tuple[FieldSpec, ...] = Field(
        default=(), description="Values to collect about the person or business."
    )
    documents: tuple[DocumentSlot, ...] = Field(
        default=(),
        description="Documents to collect. Skip slots with `needs_input` false.",
    )
    address_required: bool = Field(
        default=False, description="True when an address must be collected."
    )
    subject_types: tuple[SubjectType, ...] = Field(
        default=(),
        description="Subject types the carrier accepts here, so you can offer the choice.",
    )


AddressScope = Literal["any", "country", "area"]


class Requirements(VerificationRequirements):
    """Internal requirements: the public form plus the carrier it is for."""

    provider: str = Field(description="The carrier these requirements come from.")
    address_scope: AddressScope | None = Field(
        default=None,
        description=(
            "Where the address may be, when the carrier says: in any country, "
            "in the country, or in the number's area. None when unknown. "
            "Only DIDWW sets it, from address_area_level."
        ),
    )

    @property
    def version(self) -> str:
        """Stable hash of the form definition, stored with a verification so a
        later change to the carrier's rules is visible. Hashes the internal
        model (with ``provider``) and sorts keys, so the value is the same
        as before the public model was split off."""
        body = self.model_dump(mode="json", exclude={"subject_types"})
        # Fields added after hashes were stored count only when set, so
        # older forms keep their hash.
        if body.get("address_scope") is None:
            body.pop("address_scope", None)
        for field in body["fields"]:
            for key in ("min_choices", "max_choices", "max_length"):
                if field.get(key) is None:
                    field.pop(key, None)
        raw = json.dumps(body, sort_keys=True, separators=(",", ":"))
        return hashlib.sha256(raw.encode()).hexdigest()[:16]


class UploadedFile(BaseModel):
    """File bytes held in memory for the carrier call. Never written to disk
    or the database. A number registration also keeps an encrypted copy in
    the mail bucket for a resubmit (``hailhq.core.file_uploads``)."""

    model_config = ConfigDict(frozen=True, repr=False)

    filename: str
    content_type: str
    data: bytes

    def __repr__(self) -> str:  # never leak bytes or names into logs
        return f"UploadedFile({self.content_type}, {len(self.data)} bytes)"


class DocumentInput(BaseModel):
    option: str
    fields: dict[str, str] = Field(default_factory=dict)
    file: UploadedFile | None = None


# Hail's own wording for a carrier refusal. The carrier's full text goes in
# ``Problem.raw`` / ``ProviderStatus.raw_reason`` for the operator. For US
# texting, the customer's message quotes it after Hail's sentence
# (``with_carrier_text``), so never log ``Problem.message`` either.
NOT_ACCEPTED = (
    "The carrier did not accept the details. Check your entries and try again."
)
VALUE_NOT_ACCEPTED = "The carrier did not accept this value."
# The carrier takes one document of each type per check (Twilio).
SAME_DOCUMENT = (
    "Another item has the same document type with a different file. Pick the "
    "right document type for each."
)
DETAILS_REJECTED = "The carrier rejected the details. Start again."
# US texting (10DLC): the registry checks the business or person, then the
# US mobile networks review what will be sent.
BRAND_REJECTED = (
    "The 10DLC registry rejected the registration. Check the business or "
    "person details and start again."
)
CAMPAIGN_REJECTED = (
    "The registration was rejected in review. Check the use case, "
    "description, sample messages and links, and start again."
)
SMS_REFUSED = "The 10DLC registry refused a detail. Check your entries and try again."
SMS_VALUE_REFUSED = "The 10DLC registry did not accept this value."


class Problem(BaseModel):
    """A per-field problem the customer can fix. ``field`` is a neutral name
    (a field name, a slot name, or ``address``), or ``""`` for a general one.

    ``message`` is shown to the customer: Hail's own wording and, for US
    texting, the carrier's own words after it (``with_carrier_text`` in
    ``rejections.py``). ``raw`` is the carrier's own text, if any. It is never
    logged: a background refusal keeps it in the audit row, a superadmin
    approve shows it to the superadmin, and a refusal at creation drops it.

    ``suggested_address`` is the carrier's closest address, by the names of
    ``Address`` (no ``customer_name``), for the customer to accept."""

    field: str
    message: str
    raw: str | None = None
    suggested_address: dict[str, str] | None = None


class DraftResult(BaseModel):
    """Outcome of ``create_draft``. ``refs`` are opaque carrier IDs (no
    personal data). ``problems`` is empty when the draft is ready to submit."""

    refs: dict
    problems: list[Problem] = Field(default_factory=list)
    # With problems: carrier ids of what the carrier made and bills anyway
    # (a brand it registered, then refused). Empty when nothing was billed.
    billed_refs: dict = Field(default_factory=dict)
    # The kept brand does not fit this filing, and the credit cannot pay for a
    # new one. No brand was made or billed. A messaging profile may exist.
    needs_new_brand_credit: bool = False


class ProviderStatus(BaseModel):
    """``draft``: the carrier has the record but it was never submitted.
    ``pending``: submitted and under review."""

    state: Literal["draft", "pending", "approved", "rejected"]
    # Shown to the customer and emailed to the workspace owners. Hail's own
    # wording, which can quote the carrier's text (see rejections.py), so
    # never log it.
    reason: str | None = None
    # The carrier's own text for a rejection. Kept in the audit log; never
    # logged. For US texting ``reason`` always quotes it after Hail's fix
    # (``with_carrier_text``); for a number verification, when Hail has no
    # fix of its own (see rejections.py).
    raw_reason: str | None = None


class VerificationProvider(ABC):
    """Carrier-side verification. One implementation per carrier."""

    name: str

    @abstractmethod
    async def requirements(
        self, country_code: str, number_type: str, subject_type: SubjectType
    ) -> Requirements:
        """The form the customer must fill for this combination."""

    @abstractmethod
    async def create_draft(
        self,
        *,
        organization_id: str,
        contact_email: str,
        requirements: Requirements,
        fields: dict[str, str],
        address: Address | None,
        documents: dict[str, DocumentInput],
    ) -> DraftResult:
        """Create the carrier-side record as a draft and check it. Leaves
        nothing behind if it raises.

        ``contact_email`` is the operator's address for the carrier's notices
        about this record. It is never the customer's; the customer's own
        details go only in ``fields``."""

    def own_problems(
        self,
        requirements: Requirements,
        address: Address | None,
        documents: dict[str, DocumentInput],
    ) -> list[Problem]:
        """This carrier's rules for a filled form that ``validate_input``
        does not know. No carrier call. ``create_draft`` applies them too;
        a form saved before it is filed is checked with them first."""
        return []

    def place_problems(
        self, requirements: Requirements, address: Address
    ) -> list[Problem]:
        """The address is where this carrier does not take one for the number.
        No carrier call. Part of ``own_problems``, and asked alone while the
        rest of the form is still open."""
        return []

    # True when ``address_problems`` asks the carrier. Else a doubt about the
    # address is only a question to the customer (``address_doubt``).
    checks_address = False

    async def address_problems(
        self, requirements: Requirements, address: Address | None
    ) -> list[Problem]:
        """What the carrier refuses in the address, asked with a check that
        stores nothing. ``create_draft`` asks too; a form saved before it is
        filed is checked first, so nobody pays and is refused after. Raises
        ``VerificationProviderError`` when the carrier does not answer."""
        return []

    def recheck_approved(self, refs: dict) -> bool:
        """True when an approved record must be read again (``status``)
        before a number is offered with it: the carrier approved it, and may
        still refuse to sell with it."""
        return False

    @abstractmethod
    async def check(self, refs: dict) -> list[Problem]:
        """Re-check a draft. Empty list when ready to submit."""

    @abstractmethod
    async def submit(self, refs: dict) -> None:
        """Send the draft to the carrier for review."""

    @abstractmethod
    async def status(self, refs: dict) -> ProviderStatus:
        """The carrier's current view of a submitted record."""

    @abstractmethod
    async def purchase_handle(self, refs: dict) -> dict:
        """The carrier ids the purchase call needs for this record:
        ``{"verification_id": str, "address_id": str | None}``."""

    @abstractmethod
    async def discard(self, refs: dict) -> None:
        """Delete the draft or filing at the carrier. Runs every step, then
        raises (``DiscardFailures``): ``VerificationProviderError`` when a
        step must be tried again (an outage), ``DiscardRefused`` when the
        carrier refused or a step failed with no carrier answer. Either way
        the carrier still holds a record: the caller keeps its ids. A record
        the carrier no longer holds (404) counts as done."""

    async def discard_draft(self, refs: dict) -> None:
        """``discard`` for a draft that failed while it was made: best
        effort, never raises, so the error that stopped the draft is the
        one reported."""
        try:
            await self.discard(refs)
        except Exception as exc:
            logger.warning(
                "verification draft cleanup failed: %s (%s)",
                type(self).__name__,
                type(exc).__name__,
            )

    def subject_name(
        self,
        requirements: Requirements,
        fields: dict[str, str],
        address: Address | None,
        documents: dict[str, DocumentInput],
    ) -> str | None:
        """The name of the person or company this verification is for, taken
        from what the customer typed in the form. No carrier call. None when
        the form holds no name. Hail stores it and shows it to the customer;
        it is never logged."""
        return None

    async def fetch_subject_name(
        self, refs: dict, subject_type: SubjectType
    ) -> str | None:
        """The same name, read back from the carrier's record (``refs``).
        Used once, by the operator backfill for rows made before Hail kept
        the name. None when the carrier record holds no name."""
        return None


class SmsRegistrationProvider(VerificationProvider):
    """A carrier's US A2P 10DLC registration, driven through the same
    lifecycle as number verification. ``purpose`` is 'sms'.

    ``create_draft`` takes one extra keyword: the organization's messaging
    service (Twilio) or messaging profile (Telnyx) id, when one exists. A
    plug-in whose ``discard_rejected`` returns ``kept_brand_id`` also takes
    that keyword, when the organization's last filing left a brand, and
    ``new_brand_funded``: False means the credit covers the filing only with
    that brand, so a plug-in that cannot reuse it files no brand and sets
    ``needs_new_brand_credit``. It defaults to False, so a caller that does
    not pass it never pays for a new brand.
    ``status`` creates the campaign once the brand is approved and reports
    'approved' only when the campaign is approved. ``attach_number`` puts
    one of the organization's US long codes on the approved campaign;
    ``detach_number`` takes it off."""

    purpose = "sms"

    @abstractmethod
    async def status(
        self, refs: dict, *, may_file_campaign: bool = True
    ) -> ProviderStatus:
        """``VerificationProvider.status``. With ``may_file_campaign`` False
        (the credit does not cover the campaign fee) every other step still
        runs: brand reads, rejections, code resends, adopting a campaign
        already filed. Only the paid campaign filing is skipped, and the
        row stays 'pending'. The API always passes it."""

    @abstractmethod
    async def attach_number(
        self, refs: dict, *, provider_resource_id: str, e164: str
    ) -> None:
        """Attach a number to the approved campaign. Idempotent. A plug-in
        that keeps the campaign on a messaging service stores its id in
        ``refs['messaging_service_sid']``; the number is then in it."""

    async def detach_number(
        self, refs: dict, *, provider_resource_id: str, e164: str
    ) -> bool:
        """Take a number off the campaign (before a release, or when the
        registration is cancelled). Not linked (a 404) counts as done. Raises
        the carrier's error when the link stays; a cancel counts it as a
        ``discard`` error (``escaped_discard_error``), a release logs it.
        True when the number also left its messaging service, so the caller
        clears ``messaging_service_sid`` and may set the number up again."""
        return False

    async def confirm(self, refs: dict, code: str) -> list[Problem]:
        """Submit the confirmation code the carrier texted to the person.
        Empty list on success. A wrong or expired code is a Problem on
        field 'code'. Carriers that confirm by reply (not by code) raise
        NotImplementedError."""
        raise NotImplementedError

    def confirmation(self, refs: dict) -> str | None:
        """How the person confirms identity while the brand waits:
        'code' (type a code into Hail), 'reply' (answer the carrier's
        text), or None (no confirmation pending)."""
        return None

    def keeps_brand(self, refs: dict) -> bool:
        """True when dismissing this rejected filing leaves its brand at the
        carrier for the next filing (``discard_rejected``)."""
        return False

    async def discard_rejected(self, refs: dict) -> dict:
        """``discard`` for a rejected filing the customer dismisses. Returns
        what the organization's next filing may reuse: refs to keep on the
        cancelled row. A plug-in may leave that part at the carrier."""
        await self.discard(refs)
        return {}

    # The refs key that holds the campaign once it is filed. Required, as a
    # class attribute: the API marks a filing as sent for review
    # (``campaign_filed_at``) by it, and a test checks every registered
    # SMS plug-in sets it.
    campaign_ref: str | None = None
    # Carrier maximums, in characters, for fields of the shared US form
    # (``sms_form``), by field name.
    field_limits: Mapping[str, int] = MappingProxyType({})
    # Some carriers require the actual subscription confirmation on every filing.
    opt_in_message_required: bool = False
    # True when the carrier can vet a low-volume company brand it could not
    # verify (the form's ``faster_lane_ok`` box). Only then does the form
    # ask for it; otherwise the API ignores the answer.
    faster_lane: bool = False

    def validate_application(
        self, fields: dict[str, str], address: Address | None, subject_type: SubjectType
    ) -> list[Problem]:
        """Local preflight shared by review previews and paid submissions."""
        from hailhq.core.providers.verification.forms import address_complete
        from hailhq.core.providers.verification.sms_form import field_problems
        from hailhq.core.providers.verification.sms_review import sender_problems

        problems = field_problems(self, fields, subject_type)
        problems.extend(sender_problems(fields, address, subject_type))
        if address is None:
            problems.append(Problem(field="address", message="An address is required."))
        elif not address_complete(address):
            problems.append(
                Problem(field="address", message="A full address is required.")
            )
        return problems

    async def application_identity(
        self, refs: dict, subject_type: SubjectType
    ) -> dict | None:
        """Read the original sender and address from the provider, never change it.

        None means support must restore authoritative details before amendment.
        """
        return None

    async def amend_filed_application(
        self, refs, fields, address, subject_type
    ) -> None:
        """Resubmit a free per-number verification when the carrier permits it."""
        raise VerificationProviderError(
            "This registration does not accept changes. Contact support."
        )

    async def recover_campaign(self, refs: dict) -> bool:
        """Read-only discovery of a previously filed campaign; never create one."""
        raise VerificationProviderError(
            "Campaign discovery is unavailable; contact support."
        )

    def extra_fields(self, subject_type: SubjectType) -> tuple[FieldSpec, ...]:
        """Fields this carrier asks for on top of the shared US form. They
        follow the campaign description."""
        return ()

    def campaign_filed(self, refs: dict | None) -> bool:
        """True when the refs hold a filed campaign: a non-empty string
        under ``campaign_ref``, or ``campaign_filed_at`` (which the API
        writes). The billing service reads the same rule."""
        refs = refs or {}
        return any(
            isinstance(refs.get(k), str) and refs[k] != ""
            for k in (self.campaign_ref, "campaign_filed_at")
            if k
        )

    def in_review(self, refs: dict) -> bool:
        """True while the carriers review the filing: the campaign is filed
        (``campaign_filed``). A plug-in can add other review steps."""
        return self.campaign_filed(refs)

    def step(self, refs: dict) -> str | None:
        """Where a filing still in progress is: 'confirm_identity' while the
        person must act on a text already sent, 'carrier_review' while the
        carriers review it, else 'filing'."""
        if refs.get("needs_information") and not self.campaign_filed(refs):
            return "needs_information"
        if self.confirmation(refs):
            return "confirm_identity"
        return "carrier_review" if self.in_review(refs) else "filing"
