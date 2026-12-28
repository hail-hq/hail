"""Twilio plug-in: verification through Twilio Regulatory Compliance.

This is the only module that knows Twilio's words for it: bundles, end users,
supporting documents, evaluations. The carrier's own rules (the Regulations
API) drive the form, so a new country needs no code here.
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
from datetime import datetime, timezone

import requests
from hailhq.core.config import settings
from hailhq.core.providers.verification.base import (
    DETAILS_REJECTED,
    NOT_ACCEPTED,
    SAME_DOCUMENT,
    VALUE_NOT_ACCEPTED,
    Address,
    DiscardFailures,
    DocumentInput,
    DocumentOption,
    DocumentSlot,
    DraftResult,
    FieldOption,
    FieldSpec,
    Problem,
    ProviderStatus,
    Requirements,
    SubjectType,
    SubmitRefused,
    UnsupportedSubjectType,
    VerificationProvider,
    VerificationProviderError,
)
from hailhq.core.providers.verification.forms import (
    address_complete,
    display_name,
    pick_option,
    validate_input,
)
from hailhq.core.providers.verification.rejections import twilio_reason
from twilio.base.exceptions import TwilioRestException
from twilio.rest import Client as TwilioClient

logger = logging.getLogger(__name__)

_EPOCH = datetime.min.replace(tzinfo=timezone.utc)


def _code(value: object) -> int | None:
    """A Twilio error code, or None when it is missing or not a number."""
    try:
        return int(value) if value else None
    except (TypeError, ValueError):
        return None


_UPLOAD_URL = (
    "https://numbers-upload.twilio.com/v2/RegulatoryCompliance/SupportingDocuments"
)
_UPLOAD_TIMEOUT_SECONDS = 60

_SUBJECT_TO_TWILIO = {"person": "individual", "business": "business"}
_TWILIO_TO_SUBJECT: dict[str, SubjectType] = {
    "individual": "person",
    "business": "business",
}
# Bundle statuses that mean Twilio already has it for review.
_SENT_STATUSES = (
    "pending-review",
    "in-review",
    "provisionally-approved",
    "twilio-approved",
)
# Document types that are just the address the customer gave; no file needed.
_ADDRESS_ONLY_TYPES = {"individual_address", "business_address"}
_EXTENSIONS = {"image/jpeg": "jpg", "image/png": "png", "application/pdf": "pdf"}


def _twilio_number_type(number_type: str) -> str:
    return number_type.replace("_", "-")


def _slug(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", "_", text.lower()).strip("_")


def _field_kind(name: str) -> str:
    if name == "email":
        return "email"
    if name == "phone_number":
        return "phone"
    if name.endswith("website"):
        return "url"
    return "text"


def _pattern(constraint: str) -> str | None:
    """A plain regex out of a constraint like ``x['email'] =~ '^\\S+@\\S+$'``."""
    m = re.search(r"=~\s*'(.+)'\s*$", constraint)
    if not m:
        return None
    try:
        re.compile(m.group(1))
    except re.error:
        return None
    return m.group(1)


# Labels for the choice values Twilio's regulations use. Anything else is
# humanized from its key.
_OPTION_LABELS = {
    "YES": "Yes",
    "NO": "No",
    "OTHER": "Other",
    "DIRECT_CUSTOMER": "We use the number ourselves",
    "INDEPENDENT_SOFTWARE_VENDOR": "The number is part of a product we sell",
    "UK:CRN": "UK company number (CRN)",
    "US:EIN": "US employer ID (EIN)",
    "CA:CBN": "Canada business number (CBN)",
    "AU:ACN": "Australian company number (ACN)",
}
_CHOICE = re.compile(r"^\^\(([^()]+)\)\$$")


def _option_label(key: str) -> str:
    return _OPTION_LABELS.get(key) or key.replace("_", " ").capitalize()


def _options(pattern: str | None) -> tuple[FieldOption, ...] | None:
    """A fixed set of answers out of a pattern like ``^(YES|NO)$``."""
    if not pattern:
        return None
    m = _CHOICE.match(pattern)
    if not m:
        return None
    keys = m.group(1).split("|")
    if any(re.search(r"[\\.*+?\[\]{}]", k) for k in keys):
        return None
    return tuple(FieldOption(key=k, label=_option_label(k)) for k in keys)


def _field_spec(f: dict) -> FieldSpec:
    name = f["machine_name"]
    constraint = (f.get("constraint") or "").strip()
    pattern = _pattern(constraint)
    options = _options(pattern)
    # A choice field explains itself through its option labels; the carrier's
    # description only lists the raw keys again.
    help_text = "" if options else (f.get("description") or "")
    return FieldSpec(
        name=name,
        label=f.get("friendly_name") or name,
        kind=_field_kind(name),  # type: ignore[arg-type]
        help=help_text,
        pattern=pattern,
        options=options,
        required=bool(constraint),
    )


def _name_from(values: dict, subject_type: SubjectType) -> str | None:
    """The name in one set of Twilio attributes: ``business_name`` for a
    business, ``first_name`` and ``last_name`` for a person."""
    if subject_type == "business":
        return display_name(values.get("business_name"))
    return display_name(values.get("first_name"), values.get("last_name"))


def _map_requirements(
    reg: dict,
) -> tuple[tuple[FieldSpec, ...], tuple[DocumentSlot, ...], bool]:
    """Twilio's requirement tree to the neutral form definition."""
    subject_fields: list[FieldSpec] = []
    for eu in reg.get("end_user", []):
        subject_fields.extend(_field_spec(f) for f in eu.get("detailed_fields", []))
    subject_names = {f.name for f in subject_fields}

    slots: list[DocumentSlot] = []
    address_required = False
    for group in reg.get("supporting_document", []):
        for doc in group:
            options: list[DocumentOption] = []
            for acc in doc.get("accepted_documents", []):
                detailed = acc.get("detailed_fields", [])
                names = {f["machine_name"] for f in detailed}
                needs_address = "address_sids" in names
                address_required = address_required or needs_address
                options.append(
                    DocumentOption(
                        key=acc["type"],
                        label=acc["name"],
                        file_required=acc["type"] not in _ADDRESS_ONLY_TYPES,
                        fields=tuple(
                            _field_spec(f)
                            for f in detailed
                            if f["machine_name"] not in subject_names
                            and f["machine_name"] != "address_sids"
                        ),
                        copies=tuple(sorted(n for n in names if n in subject_names)),
                        needs_address=needs_address,
                    )
                )
            slots.append(
                DocumentSlot(
                    name=doc.get("requirement_name") or _slug(doc["name"]),
                    label=doc["name"],
                    help=doc.get("description") or "",
                    options=tuple(options),
                )
            )
    return tuple(subject_fields), _one_slot_per_type(slots), address_required


def _one_slot_per_type(slots: list[DocumentSlot]) -> tuple[DocumentSlot, ...]:
    """Twilio takes one document of each type per check. Slots that accept
    only the same type (South Africa: name and ID number, both a
    government-issued document) become one slot, so the form asks once. It is
    labelled with the document's name and lists every requirement it stands
    for, as (name, label), in ``also``."""
    out: list[DocumentSlot] = []
    at: dict[str, int] = {}
    for slot in slots:
        key = slot.options[0].key if len(slot.options) == 1 else None
        if key is None or key not in at:
            if key is not None:
                at[key] = len(out)
            out.append(slot)
            continue
        first = out[at[key]]
        a, b = first.options[0], slot.options[0]
        # A value both slots ask for is required when either requires it.
        fields = {f.name: f for f in a.fields}
        for f in b.fields:
            if f.name not in fields or (f.required and not fields[f.name].required):
                fields[f.name] = f
        option = a.model_copy(
            update={
                "file_required": a.file_required or b.file_required,
                "fields": tuple(fields.values()),
                "copies": tuple(sorted(set(a.copies) | set(b.copies))),
                "needs_address": a.needs_address or b.needs_address,
            }
        )
        out[at[key]] = first.model_copy(
            update={
                "label": a.label,
                # The same carrier text twice is shown once.
                "help": (
                    first.help
                    if slot.help in first.help
                    else " ".join(h for h in (first.help, slot.help) if h)
                ),
                "options": (option,),
                # Every requirement the slot stands for, itself first.
                "also": (first.also or ((first.name, first.label),))
                + ((slot.name, slot.label),),
            }
        )
    # Say what one merged document proves when the carrier gave no help text.
    return tuple(
        (
            s.model_copy(
                update={
                    "help": "Used for: " + ", ".join(lbl for _, lbl in s.also) + "."
                }
            )
            if s.also and not s.help
            else s
        )
        for s in out
    )


def _one_document_per_type(
    requirements: Requirements, documents: dict[str, DocumentInput]
) -> list[Problem]:
    """Twilio takes one document of each type per check, so slots that pick
    the same type must carry the same file and agree on every value. A slot
    that differs gets a problem, before anything is sent."""
    files: dict[str, bytes] = {}
    values: dict[str, dict[str, str]] = {}
    problems: list[Problem] = []
    for slot in requirements.documents:
        doc = documents.get(slot.name)
        if doc is None:
            continue
        option = pick_option(slot, doc)
        if option is None:
            continue
        # Compare with every earlier slot of this type, not just the first.
        seen = values.setdefault(option.key, {})
        new = {k: v.strip() for k, v in doc.fields.items() if v.strip()}
        files_differ = doc.file is not None and (
            files.setdefault(option.key, doc.file.data) != doc.file.data
        )
        values_differ = any(seen.get(k, v) != v for k, v in new.items())
        if files_differ or values_differ:
            problems.append(Problem(field=slot.name, message=SAME_DOCUMENT))
            continue
        seen.update(new)
    return problems


class TwilioVerificationProvider(VerificationProvider):
    name = "twilio"

    def __init__(
        self,
        account_sid: str | None = None,
        auth_token: str | None = None,
        client: TwilioClient | None = None,
    ) -> None:
        self.account_sid = account_sid or settings.twilio_account_sid
        token = auth_token or settings.twilio_auth_token
        if client is None:
            if not self.account_sid or not token:
                raise ValueError("TwilioVerificationProvider needs Twilio credentials")
            client = TwilioClient(self.account_sid, token)
        self._token = token
        self._client = client

    @property
    def _rc(self):
        return self._client.numbers.v2.regulatory_compliance

    # -- requirements ------------------------------------------------------

    async def requirements(
        self, country_code: str, number_type: str, subject_type: SubjectType
    ) -> Requirements:
        def run() -> Requirements:
            try:
                regs = self._rc.regulations.list(
                    iso_country=country_code,
                    number_type=_twilio_number_type(number_type),
                    include_constraints=True,
                    limit=50,
                )
            except TwilioRestException as exc:
                if exc.status == 404:
                    regs = []
                else:
                    raise
            usable = [
                r
                for r in regs
                if isinstance(r.requirements, dict) and any(r.requirements.values())
            ]
            if not usable:
                return Requirements(
                    provider=self.name,
                    country_code=country_code,
                    number_type=number_type,
                    subject_type=subject_type,
                    required=False,
                )
            offered = tuple(
                sorted(
                    {
                        _TWILIO_TO_SUBJECT[r.end_user_type]
                        for r in usable
                        if r.end_user_type in _TWILIO_TO_SUBJECT
                    }
                )
            )
            match = next(
                (
                    r
                    for r in usable
                    if r.end_user_type == _SUBJECT_TO_TWILIO[subject_type]
                ),
                None,
            )
            if match is None:
                raise UnsupportedSubjectType(
                    f"{subject_type} is not accepted for {number_type} numbers in {country_code}",
                    allowed=offered,
                )
            fields, documents, address_required = _map_requirements(match.requirements)
            return Requirements(
                provider=self.name,
                country_code=country_code,
                number_type=number_type,
                subject_type=subject_type,
                required=True,
                fields=fields,
                documents=documents,
                address_required=address_required,
                subject_types=offered,
            )

        return await asyncio.to_thread(run)

    # -- draft -------------------------------------------------------------

    def own_problems(
        self,
        requirements: Requirements,
        address: Address | None,
        documents: dict[str, DocumentInput],
    ) -> list[Problem]:
        # The address is sent whenever one is given, whatever the documents.
        if (
            requirements.address_required
            and address is not None
            and not address_complete(address)
        ):
            return [Problem(field="address", message="A full address is required.")]
        return _one_document_per_type(requirements, documents)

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
        problems = validate_input(requirements, fields, address, documents)
        problems = problems or self.own_problems(requirements, address, documents)
        if problems:
            return DraftResult(refs={}, problems=problems)
        return await asyncio.to_thread(
            self._create_draft_sync,
            organization_id,
            contact_email,
            requirements,
            fields,
            address,
            documents,
        )

    def _create_draft_sync(
        self,
        organization_id: str,
        contact_email: str,
        requirements: Requirements,
        fields: dict[str, str],
        address: Address | None,
        documents: dict[str, DocumentInput],
    ) -> DraftResult:
        refs: dict = {
            "slots": {
                label: s.name
                for s in requirements.documents
                for label in (s.label, *(lbl for _, lbl in s.also))
            },
            "document_sids": [],
        }
        clean = {k: v.strip() for k, v in fields.items() if v and v.strip()}
        try:
            if requirements.address_required and address is not None:
                try:
                    addr = self._client.addresses.create(
                        customer_name=address.customer_name,
                        street=address.street,
                        city=address.city,
                        region=address.region,
                        postal_code=address.postal_code,
                        iso_country=address.country_code,
                    )
                except TwilioRestException as exc:
                    if exc.status != 400:
                        raise
                    # Nothing is made yet: no draft to drop.
                    return DraftResult(
                        refs={},
                        problems=[
                            Problem(
                                field="address",
                                message=(
                                    "This address was not confirmed. Check the "
                                    "street, city and postal code."
                                ),
                                raw=exc.msg,
                            )
                        ],
                    )
                refs["address_sid"] = addr.sid

            end_user = self._rc.end_users.create(
                friendly_name=f"hail-{organization_id}",
                type=_SUBJECT_TO_TWILIO[requirements.subject_type],
                attributes={
                    s.name: clean[s.name]
                    for s in requirements.fields
                    if s.name in clean
                },
            )
            refs["end_user_sid"] = end_user.sid

            # Twilio refuses to evaluate a bundle holding two documents of one
            # type (South Africa: name and ID number both take a
            # government-issued document). Slots that pick the same type
            # become one document carrying every slot's values.
            merged: dict[str, dict] = {}
            for slot in requirements.documents:
                doc = documents.get(slot.name)
                if doc is None and not slot.options:
                    continue
                option = pick_option(slot, doc) if doc else slot.options[0]
                assert option is not None  # validated in validate_input
                entry = merged.setdefault(
                    option.key,
                    {"slot": slot.name, "attrs": {}, "doc": None},
                )
                attrs = entry["attrs"]
                attrs.update({k: clean[k] for k in option.copies if k in clean})
                if option.needs_address and refs.get("address_sid"):
                    attrs["address_sids"] = [refs["address_sid"]]
                if doc:
                    attrs.update(
                        {k: v.strip() for k, v in doc.fields.items() if v.strip()}
                    )
                if option.file_required and doc and doc.file and not entry["doc"]:
                    entry["doc"] = doc
            for key, entry in merged.items():
                name = f"hail-{organization_id}-{entry['slot']}"
                if entry["doc"]:
                    sid = self._upload(name, key, entry["attrs"], entry["doc"])
                else:
                    sid = self._rc.supporting_documents.create(
                        friendly_name=name, type=key, attributes=entry["attrs"]
                    ).sid
                refs["document_sids"].append(sid)

            bundle = self._rc.bundles.create(
                friendly_name=f"hail-{organization_id}",
                email=contact_email,
                iso_country=requirements.country_code,
                number_type=_twilio_number_type(requirements.number_type),
                end_user_type=_SUBJECT_TO_TWILIO[requirements.subject_type],
            )
            refs["bundle_sid"] = bundle.sid
            for sid in [refs["end_user_sid"], *refs["document_sids"]]:
                self._rc.bundles(bundle.sid).item_assignments.create(object_sid=sid)
        except TwilioRestException as exc:
            self._drop_draft_sync(refs)
            if exc.status == 400:
                return DraftResult(
                    refs={},
                    problems=[Problem(field="", message=NOT_ACCEPTED, raw=exc.msg)],
                )
            raise VerificationProviderError("Twilio request failed") from exc
        except Exception:
            self._drop_draft_sync(refs)
            raise

        try:
            problems = self._evaluate(refs)
        except TwilioRestException as exc:
            self._drop_draft_sync(refs)
            raise VerificationProviderError("Twilio request failed") from exc
        except Exception:
            self._drop_draft_sync(refs)
            raise
        if problems:
            self._drop_draft_sync(refs)
            return DraftResult(refs={}, problems=problems)
        return DraftResult(refs=refs)

    def _upload(self, name: str, type_: str, attrs: dict, doc: DocumentInput) -> str:
        """Send file bytes to Twilio. A fixed file name is used so a customer's
        own file name (often their name) never leaves hail."""
        assert doc.file is not None
        ext = _EXTENSIONS.get(doc.file.content_type, "bin")
        resp = requests.post(
            _UPLOAD_URL,
            auth=(self.account_sid, self._token),
            data={"FriendlyName": name, "Type": type_, "Attributes": json.dumps(attrs)},
            files={"File": (f"document.{ext}", doc.file.data, doc.file.content_type)},
            timeout=_UPLOAD_TIMEOUT_SECONDS,
        )
        if resp.status_code == 400:
            raise TwilioRestException(400, _UPLOAD_URL, "Twilio rejected the document")
        if resp.status_code >= 400:
            raise VerificationProviderError(
                f"Twilio upload failed ({resp.status_code})"
            )
        return resp.json()["sid"]

    # -- check / submit / status ------------------------------------------

    def _evaluate(self, refs: dict) -> list[Problem]:
        bundle = self._rc.bundles(refs["bundle_sid"])
        try:
            ev = bundle.evaluations.create()
        except TwilioRestException as exc:
            if exc.status != 400:
                raise
            # A bundle already sent (a submit that timed out but went
            # through) is not a refusal: let submit() settle it.
            if bundle.fetch().status in _SENT_STATUSES:
                return []
            # Twilio refused to check the bundle: a refusal of the
            # details, not an outage. Say so, and keep its reason. The
            # log carries the code only: Twilio's text can quote the
            # customer's personal data.
            logger.warning("Twilio refused the bundle check (code %s)", exc.code)
            return [Problem(field="", message=NOT_ACCEPTED, raw=exc.msg)]
        if ev.status == "compliant":
            return []
        slots: dict[str, str] = refs.get("slots", {})
        problems: list[Problem] = []
        for result in ev.results or []:
            if result.get("passed"):
                continue
            slot = slots.get(result.get("requirement_friendly_name", ""), "")
            for bad in result.get("invalid") or []:
                target = (bad.get("object_field") or "").split(".")[-1]
                field = f"{slot}.{target}" if slot and target else (slot or target)
                problems.append(
                    Problem(
                        field=field,
                        message=VALUE_NOT_ACCEPTED if field else NOT_ACCEPTED,
                        raw=bad.get("failure_reason") or bad.get("friendly_name"),
                    )
                )
            if not result.get("invalid"):
                problems.append(
                    Problem(
                        field=slot,
                        message="This is missing." if slot else NOT_ACCEPTED,
                        raw=result.get("requirement_friendly_name"),
                    )
                )
        return problems or [Problem(field="", message=NOT_ACCEPTED)]

    async def check(self, refs: dict) -> list[Problem]:
        return await asyncio.to_thread(self._evaluate, refs)

    async def submit(self, refs: dict) -> None:
        bundle = self._rc.bundles(refs["bundle_sid"])
        try:
            await asyncio.to_thread(bundle.update, status="pending-review")
        except TwilioRestException as exc:
            # 400: Twilio will not take this bundle for review as it is. A
            # bundle already sent is a success, not a refusal.
            if exc.status != 400:
                raise
            sent = await asyncio.to_thread(bundle.fetch)
            if sent.status in _SENT_STATUSES:
                return
            raise SubmitRefused(
                [Problem(field="", message=NOT_ACCEPTED, raw=exc.msg)]
            ) from exc

    async def status(self, refs: dict) -> ProviderStatus:
        bundle = await asyncio.to_thread(self._rc.bundles(refs["bundle_sid"]).fetch)
        if bundle.status == "draft":
            return ProviderStatus(state="draft")
        if bundle.status == "twilio-approved":
            return ProviderStatus(state="approved")
        if bundle.status == "twilio-rejected":
            problems = await self._rejection_problems(refs)
            # One text can cover several codes: write it once, as
            # "18003, 18999: text".
            by_text: dict[str | None, list[str]] = {}
            for code, text in problems:
                by_text.setdefault(text, [])
                if code:
                    by_text[text].append(str(code))
            entries = []
            for text, codes in by_text.items():
                label = ", ".join(codes)
                entries.append(f"{label}: {text}" if label and text else label or text)
            raw = "; ".join(e for e in entries if e)
            return ProviderStatus(
                state="rejected",
                reason=twilio_reason(problems) if problems else DETAILS_REJECTED,
                raw_reason=raw or None,
            )
        return ProviderStatus(state="pending")

    async def _rejection_problems(
        self, refs: dict
    ) -> list[tuple[int | None, str | None]]:
        """Why Twilio rejected a bundle, as (error code, Twilio's text) pairs.
        The bundle itself holds no reason: each rejected document has
        ``failure_reason`` and ``errors[].code``, and the newest evaluation
        lists failed requirements. Never raises: each read that fails is
        logged and skipped, so the others still count."""
        reads = [
            asyncio.to_thread(self._document_problems, sid)
            for sid in refs.get("document_sids") or []
        ]
        reads.append(asyncio.to_thread(self._evaluation_problems, refs["bundle_sid"]))
        found: list[tuple[int | None, str | None]] = []
        for result in await asyncio.gather(*reads, return_exceptions=True):
            if isinstance(result, BaseException):
                logger.warning(
                    "could not read why Twilio rejected bundle %s: %s",
                    refs["bundle_sid"],
                    type(result).__name__,
                )
                continue
            found += result
        return list(dict.fromkeys(found))

    def _document_problems(self, sid: str) -> list[tuple[int | None, str | None]]:
        doc = self._rc.supporting_documents(sid).fetch()
        if doc.status not in (None, "rejected", "expired"):
            # A reused document keeps an old reason after it was fixed.
            return []
        codes = [
            code
            for e in doc.errors or []
            if isinstance(e, dict) and (code := _code(e.get("code")))
        ]
        if codes:
            return [(code, doc.failure_reason) for code in codes]
        return [(None, doc.failure_reason)] if doc.failure_reason else []

    def _evaluation_problems(
        self, bundle_sid: str
    ) -> list[tuple[int | None, str | None]]:
        """The failed requirements of the newest evaluation. Hail's own
        pre-submit evaluation passed (or Hail would not have submitted), so
        its results add nothing."""
        evaluations = self._rc.bundles(bundle_sid).evaluations.list(limit=50)
        # Twilio does not promise an order: take the newest by date.
        newest = max(evaluations, key=lambda e: e.date_created or _EPOCH, default=None)
        found: list[tuple[int | None, str | None]] = []
        for result in (newest.results or []) if newest else []:
            if result.get("passed"):
                continue
            before = len(found)
            # The failed fields say more than the requirement's summary.
            for item in result.get("invalid") or [result]:
                code, text = _code(item.get("error_code")), item.get("failure_reason")
                if code or text:
                    found.append((code, text))
            if len(found) == before and result.get("requirement_friendly_name"):
                # Failed with no reason: the item is missing.
                found.append(
                    (None, f"{result['requirement_friendly_name']} is missing.")
                )
        return found

    def subject_name(
        self,
        requirements: Requirements,
        fields: dict[str, str],
        address: Address | None,
        documents: dict[str, DocumentInput],
    ) -> str | None:
        """End-user fields first (``business_name``, or ``first_name`` and
        ``last_name``), then the same fields on a document, then the
        address's ``customer_name``."""
        kind = requirements.subject_type
        return (
            _name_from(fields, kind)
            or next(
                (n for d in documents.values() if (n := _name_from(d.fields, kind))),
                None,
            )
            or display_name(address.customer_name if address else None)
        )

    async def fetch_subject_name(
        self, refs: dict, subject_type: SubjectType
    ) -> str | None:
        """The end user's attributes, else the address's customer name."""

        def run() -> str | None:
            if refs.get("end_user_sid"):
                end_user = self._rc.end_users(refs["end_user_sid"]).fetch()
                name = _name_from(end_user.attributes or {}, subject_type)
                if name:
                    return name
            if refs.get("address_sid"):
                addr = self._client.addresses(refs["address_sid"]).fetch()
                return display_name(addr.customer_name)
            return None

        return await asyncio.to_thread(run)

    async def purchase_handle(self, refs: dict) -> dict:
        # The bundle is what the purchase passes; the address rides along.
        return {
            "verification_id": refs["bundle_sid"],
            "address_id": refs.get("address_sid"),
        }

    # -- discard -----------------------------------------------------------

    def _drop_draft_sync(self, refs: dict) -> None:
        """``_discard_sync`` for a draft that failed while it was made: best
        effort, so the error that stopped the draft is the one reported."""
        try:
            self._discard_sync(refs)
        except VerificationProviderError:
            logger.warning("twilio verification draft cleanup failed")

    def _discard_sync(self, refs: dict) -> None:
        steps = []
        if refs.get("bundle_sid"):
            steps.append(("bundle", self._rc.bundles(refs["bundle_sid"]).delete))
        steps.extend(
            ("document", self._rc.supporting_documents(s).delete)
            for s in refs.get("document_sids", [])
        )
        if refs.get("end_user_sid"):
            steps.append(("end_user", self._rc.end_users(refs["end_user_sid"]).delete))
        if refs.get("address_sid"):
            steps.append(
                ("address", self._client.addresses(refs["address_sid"]).delete)
            )
        failures = DiscardFailures("twilio")
        for key, step in steps:
            try:
                step()
            except Exception as exc:
                failures.add(exc, key)
        failures.raise_any("Twilio discard failed")

    async def discard(self, refs: dict) -> None:
        await asyncio.to_thread(self._discard_sync, refs)
