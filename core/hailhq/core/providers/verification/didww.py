"""DIDWW plug-in: end-user registration through DIDWW API v3.

This is the only module that knows DIDWW's words for it: identities,
addresses, proofs, encrypted files, address requirements. DIDWW checks the
papers before purchase (``address_requirement_validations``) and approves
them after the DID is bought (``address_verifications``, filed by the
order reconciler in ``providers/voice/didww.py``).
"""

from __future__ import annotations

import asyncio
import logging

from didww.encrypt import Encrypt
from didww.exceptions import DidwwApiError
from hailhq.core.config import settings
from hailhq.core.providers.verification.base import (
    NOT_ACCEPTED,
    VALUE_NOT_ACCEPTED,
    Address,
    AddressScope,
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
    VerificationRequirements,
)
from hailhq.core.providers.verification.forms import (
    address_complete,
    display_name,
    pick_option,
)
from hailhq.core.providers.voice.base import CarrierNotConfigured
from hailhq.core.providers.voice.didww import (
    _by_id,
    approved_address_ref,
    carrier_status,
    country_names,
    didww_client,
    lookup_ids,
    set_address_ref,
)

logger = logging.getLogger(__name__)

_SUBJECT_TO_DIDWW = {"person": "personal", "business": "business"}
_EXTENSIONS = {"image/jpeg": "jpg", "image/png": "png", "application/pdf": "pdf"}

_BASE_FIELDS: dict[str, tuple[str, ...]] = {
    "person": ("first_name", "last_name"),
    "business": ("company_name",),
}
_LABELS = {
    "first_name": "First name",
    "last_name": "Last name",
    "birth_date": "Date of birth (YYYY-MM-DD)",
    "id_number": "ID document number",
    "personal_tax_id": "Personal tax number",
    "phone_number": "Phone number",
    "company_name": "Company name",
    "company_reg_number": "Company registration number",
    "vat_id": "VAT number",
    "birth_country": "Country of birth",
    "service_description": "What the number is used for",
}
_KINDS = {"phone_number": "phone"}
# Identity attributes DIDWW accepts, next to the mandatory fields the
# requirement itself names; everything else stays in Hail's form only.
_IDENTITY_ATTRS = frozenset(_LABELS) - {"service_description", "birth_country"}
# Mandatory fields Hail answers itself: the country is the identity's link to
# the number's country, and the contact email is the workspace's. Neither is an
# answer to type, and DIDWW refuses "country" as an attribute.
_ANSWERED_BY_HAIL = frozenset({"country", "contact_email"})


def _name_from(values: dict, subject_type: SubjectType) -> str | None:
    """``company_name`` for a business, ``first_name`` and ``last_name``
    for a person."""
    if subject_type == "business":
        return display_name(values.get("company_name"))
    return display_name(values.get("first_name"), values.get("last_name"))


def draft_address_ref(org: str, country: str, kind: str) -> str:
    return f"hail-draft:{org}:{country}:{kind}"


def _field(name: str) -> FieldSpec:
    if name == "birth_country":
        # A link to one of DIDWW's countries, so a choice.
        return FieldSpec(
            name=name,
            label=_LABELS[name],
            options=tuple(FieldOption(key=k, label=v) for k, v in country_names()),
        )
    return FieldSpec(name=name, label=_LABELS.get(name, name.replace("_", " ").capitalize()), kind=_KINDS.get(name, "text"))  # type: ignore[arg-type]


def _slots(
    prefix: str, qty: int, proof_types: list[dict], *, needs_address: bool
) -> list[DocumentSlot]:
    options = tuple(
        DocumentOption(
            key=p["id"], label=p["attributes"]["name"], needs_address=needs_address
        )
        for p in proof_types
    )
    if not options:
        return []
    return [
        DocumentSlot(
            name=f"{prefix}_{i + 1}",
            label=("Proof of address" if needs_address else "Proof of identity")
            + (f" {i + 1}" if qty > 1 else ""),
            options=options,
        )
        for i in range(qty)
    ]


def _problems(exc: DidwwApiError) -> list[Problem]:
    """One neutral problem; the carrier's own words go in ``raw``."""
    raw = "; ".join(
        str(e.get("detail") or e.get("title"))
        for e in exc.errors
        if e.get("detail") or e.get("title")
    )
    return [Problem(field="", message=NOT_ACCEPTED, raw=raw or None)]


# DIDWW's address_area_level: where the address may be. own_problems checks
# it. Another value leaves the place unknown.
_AREA_SCOPE: dict[str, AddressScope] = {
    "world_wide": "any",
    "country": "country",
    "area": "area",
    "city": "area",
}


def _address_scope(attrs: dict) -> AddressScope | None:
    """Where the buyer's address may be, or None when DIDWW does not say in
    a way this file knows (then nothing is promised)."""
    return _AREA_SCOPE.get(attrs.get("address_area_level") or "")


class DidwwVerificationProvider(VerificationProvider):
    name = "didww"

    def __init__(self) -> None:
        if not settings.didww_api_key:
            raise ValueError("DIDWW_API_KEY is not set")
        try:
            self._client = didww_client()
        except CarrierNotConfigured as exc:
            raise ValueError(str(exc)) from exc

    # -- requirements ----------------------------------------------------

    async def requirements(
        self, country_code: str, number_type: str, subject_type: SubjectType
    ) -> Requirements:
        return await asyncio.to_thread(
            self._requirements_sync, country_code, number_type, subject_type
        )

    def _requirement_rows(
        self, country_code: str, number_type: str
    ) -> tuple[list[dict], dict, str | None]:
        """(requirement rows, included resources by (type, id), DIDWW country
        id). DIDWW may list one requirement per DID group; the list is empty
        when it has none for this kind."""
        country_id, types = lookup_ids(country_code)
        type_id = types.get(number_type)
        if not country_id or not type_id:
            return [], {}, country_id
        body = self._client.get(
            "address_requirements",
            params={
                "filter[country.id]": country_id,
                "filter[did_group_type.id]": type_id,
                "include": "personal_proof_types,business_proof_types,address_proof_types",
                "page[size]": 100,
            },
        )
        return body.get("data", []), _by_id(body.get("included", [])), country_id

    def _requirement_row(
        self, country_code: str, number_type: str
    ) -> tuple[dict | None, dict, str | None]:
        """(first requirement row, included resources, DIDWW country id).
        The row is None when DIDWW has no requirement for this kind."""
        rows, index, country_id = self._requirement_rows(country_code, number_type)
        return (rows[0] if rows else None), index, country_id

    async def requirements_per_group(
        self, country_code: str, number_type: str, subject_type: SubjectType
    ) -> list[VerificationRequirements]:
        """One requirement set per DID group requirement of this country and
        type, mapped like :meth:`requirements`. A group that does not accept
        ``subject_type`` is left out; ``UnsupportedSubjectType`` when none
        accepts it. The catalog sync stores the union."""
        return await asyncio.to_thread(
            self._per_group_sync, country_code, number_type, subject_type
        )

    def _per_group_sync(
        self, country_code: str, number_type: str, subject_type: SubjectType
    ) -> list[VerificationRequirements]:
        rows, index, _ = self._requirement_rows(country_code, number_type)
        found: list[VerificationRequirements] = []
        refused: UnsupportedSubjectType | None = None
        for row in rows:
            try:
                found.append(
                    self._map(row, index, country_code, number_type, subject_type)
                )
            except UnsupportedSubjectType as exc:
                refused = exc
        if refused is not None and not found:
            raise refused
        return found

    def _requirements_sync(
        self, country_code: str, number_type: str, subject_type: SubjectType
    ) -> Requirements:
        row, index, _ = self._requirement_row(country_code, number_type)
        if row is None:
            return Requirements(
                provider=self.name,
                country_code=country_code,
                number_type=number_type,
                subject_type=subject_type,
                required=False,
            )
        return self._map(row, index, country_code, number_type, subject_type)

    def _map(
        self,
        row: dict,
        index: dict,
        country_code: str,
        number_type: str,
        subject_type: SubjectType,
    ) -> Requirements:
        attrs = row["attributes"]
        identity_type = attrs.get("identity_type", "any")
        offered: tuple[SubjectType, ...] = (
            ("business", "person")
            if identity_type == "any"
            else (("person",) if identity_type == "personal" else ("business",))
        )
        if subject_type not in offered:
            raise UnsupportedSubjectType(
                f"{subject_type} is not accepted for {number_type} numbers in {country_code}",
                allowed=offered,
            )
        side = _SUBJECT_TO_DIDWW[subject_type]
        names = list(_BASE_FIELDS[subject_type])
        for name in attrs.get(f"{side}_mandatory_fields") or []:
            if name not in names and name not in _ANSWERED_BY_HAIL:
                names.append(name)
        if attrs.get("service_description_required"):
            names.append("service_description")

        def proof_types(rel: str) -> list[dict]:
            return [
                index[("proof_types", r["id"])]
                for r in row["relationships"].get(rel, {}).get("data", [])
                if ("proof_types", r["id"]) in index
            ]

        documents = [
            *_slots(
                "identity_proof",
                attrs.get(f"{side}_proof_qty", 0),
                proof_types(f"{side}_proof_types"),
                needs_address=False,
            ),
            *_slots(
                "address_proof",
                attrs.get("address_proof_qty", 0),
                proof_types("address_proof_types"),
                needs_address=True,
            ),
        ]
        return Requirements(
            provider=self.name,
            country_code=country_code,
            number_type=number_type,
            subject_type=subject_type,
            required=True,
            fields=tuple(_field(n) for n in names),
            documents=tuple(documents),
            address_required=True,
            subject_types=offered,
            address_scope=_address_scope(attrs),
        )

    # -- draft -----------------------------------------------------------

    def own_problems(
        self,
        requirements: Requirements,
        address: Address | None,
        documents: dict[str, DocumentInput],
    ) -> list[Problem]:
        if address is None:
            return [Problem(field="address", message="An address is required.")]
        if not address_complete(address):
            return [Problem(field="address", message="A full address is required.")]
        return self.place_problems(requirements, address)

    def place_problems(
        self, requirements: Requirements, address: Address
    ) -> list[Problem]:
        if (
            requirements.address_scope != "any"
            and address.country_code != requirements.country_code
        ):
            return [
                Problem(
                    field="address",
                    message=f"The address must be in {requirements.country_code}.",
                )
            ]
        return []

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
        return await asyncio.to_thread(
            self._create_draft_sync,
            organization_id,
            contact_email,
            requirements,
            fields,
            address,
            documents,
        )

    def _find_identity(
        self,
        organization_id: str,
        links: dict[str, str],
        identity_type: str,
        identity_attrs: dict[str, str],
    ) -> str | None:
        """An existing identity for this org, matching its countries, identity
        type, and every identity attribute the customer typed. A different
        person in the same org/country gets their own identity, never one
        that already carries someone else's documents."""
        found = self._client.get(
            "identities",
            params={
                "filter[external_reference_id]": f"hail-{organization_id}",
                "page[size]": 50,
            },
        )["data"]
        for i in found:
            related = i.get("relationships", {})
            same_country = all(
                ((related.get(name) or {}).get("data") or {}).get("id") == link
                for name, link in links.items()
            )
            same_type = i["attributes"].get("identity_type") == identity_type
            same_details = all(
                i["attributes"].get(k) == v for k, v in identity_attrs.items()
            )
            if same_country and same_type and same_details:
                return i["id"]
        return None

    def _create_draft_sync(
        self,
        organization_id: str,
        contact_email: str,
        requirements: Requirements,
        fields: dict[str, str],
        address: Address | None,
        documents: dict[str, DocumentInput],
    ) -> DraftResult:
        problems = self.own_problems(requirements, address, documents)
        if problems:
            return DraftResult(refs={}, problems=problems)
        assert address is not None  # own_problems refuses None
        for slot in requirements.documents:
            doc = documents.get(slot.name)
            if doc is None or doc.file is None:
                continue
            if pick_option(slot, doc) is None:
                return DraftResult(
                    refs={},
                    problems=[
                        Problem(
                            field=slot.name,
                            message="Pick one of the offered document types.",
                        )
                    ],
                )
        row, _, country_id = self._requirement_row(
            requirements.country_code, requirements.number_type
        )
        if row is None:
            raise VerificationProviderError("DIDWW requirement not found")
        addr_country_id, _ = lookup_ids(address.country_code)
        if addr_country_id is None:
            return DraftResult(
                refs={},
                problems=[
                    Problem(
                        field="address",
                        message="This country is not known to the carrier.",
                    )
                ],
            )
        clean = {k: v.strip() for k, v in fields.items() if v and v.strip()}
        identity_type = _SUBJECT_TO_DIDWW[requirements.subject_type]
        # The requirement's own field names came from DIDWW, so they go to
        # DIDWW even when Hail has no label for them.
        asked = {f.name for f in requirements.fields} - {
            "service_description",
            "birth_country",
        }
        identity_attrs = {
            k: v for k, v in clean.items() if k in _IDENTITY_ATTRS | asked
        }
        links = {"country": country_id}
        if born := clean.get("birth_country"):
            born_id, _ = lookup_ids(born)
            if born_id is None:
                return DraftResult(
                    refs={},
                    problems=[
                        Problem(field="birth_country", message=VALUE_NOT_ACCEPTED)
                    ],
                )
            links["birth_country"] = born_id
        refs: dict = {
            "organization_id": organization_id,
            "country_code": requirements.country_code,
            "number_type": requirements.number_type,
            "requirement_id": row["id"],
            "proof_ids": [],
            "file_ids": [],
        }
        try:
            existing = self._find_identity(
                organization_id, links, identity_type, identity_attrs
            )
            if existing:
                refs["identity_id"], refs["identity_created"] = existing, False
            else:
                identity = self._client.post(
                    "identities",
                    {
                        "data": {
                            "type": "identities",
                            "attributes": {
                                **identity_attrs,
                                "identity_type": identity_type,
                                "external_reference_id": f"hail-{organization_id}",
                                "contact_email": contact_email,
                            },
                            "relationships": {
                                name: {"data": {"id": link, "type": "countries"}}
                                for name, link in links.items()
                            },
                        }
                    },
                )["data"]
                refs["identity_id"], refs["identity_created"] = identity["id"], True
            addr = self._client.post(
                "addresses",
                {
                    "data": {
                        "type": "addresses",
                        "attributes": {
                            "address": address.street,
                            "city_name": address.city,
                            "postal_code": address.postal_code,
                            "description": clean.get("service_description", ""),
                            "external_reference_id": draft_address_ref(
                                organization_id,
                                requirements.country_code,
                                requirements.number_type,
                            ),
                        },
                        "relationships": {
                            "country": {
                                "data": {"id": addr_country_id, "type": "countries"}
                            },
                            "identity": {
                                "data": {
                                    "id": refs["identity_id"],
                                    "type": "identities",
                                }
                            },
                        },
                    }
                },
            )["data"]
            refs["address_id"] = addr["id"]
            keys = [
                k["attributes"]["key"] for k in self._client.get("public_keys")["data"]
            ]
            fingerprint = Encrypt.calculate_fingerprint(keys)
            for slot in requirements.documents:
                doc = documents.get(slot.name)
                if doc is None or doc.file is None:
                    continue
                option = pick_option(slot, doc)
                assert option is not None  # checked above
                ext = _EXTENSIONS.get(doc.file.content_type, "bin")
                file_id = self._client.upload_encrypted_file(
                    fingerprint,
                    Encrypt.encrypt_with_keys(doc.file.data, keys),
                    filename=f"document.{ext}",
                )
                refs["file_ids"].append(file_id)
                entity = (
                    {"id": refs["address_id"], "type": "addresses"}
                    if option.needs_address
                    else {"id": refs["identity_id"], "type": "identities"}
                )
                proof = self._client.post(
                    "proofs",
                    {
                        "data": {
                            "type": "proofs",
                            "relationships": {
                                "proof_type": {
                                    "data": {"id": option.key, "type": "proof_types"}
                                },
                                "entity": {"data": entity},
                                "files": {
                                    "data": [{"id": file_id, "type": "encrypted_files"}]
                                },
                            },
                        }
                    },
                )["data"]
                refs["proof_ids"].append(proof["id"])
            problems = self._validate(refs)
        except DidwwApiError as exc:
            self._drop_draft_sync(refs)
            if carrier_status(exc) in (400, 422):
                return DraftResult(refs={}, problems=_problems(exc))
            raise VerificationProviderError("DIDWW request failed") from exc
        except Exception:
            self._drop_draft_sync(refs)
            raise
        if problems:
            self._drop_draft_sync(refs)
            return DraftResult(refs={}, problems=problems)
        return DraftResult(refs=refs)

    def _validate(self, refs: dict) -> list[Problem]:
        try:
            self._client.post(
                "address_requirement_validations",
                {
                    "data": {
                        "type": "address_requirement_validations",
                        "relationships": {
                            "address_requirement": {
                                "data": {
                                    "id": refs["requirement_id"],
                                    "type": "address_requirements",
                                }
                            },
                            "identity": {
                                "data": {
                                    "id": refs["identity_id"],
                                    "type": "identities",
                                }
                            },
                            "address": {
                                "data": {"id": refs["address_id"], "type": "addresses"}
                            },
                        },
                    }
                },
            )
        except DidwwApiError as exc:
            if carrier_status(exc) == 422:
                return _problems(exc)
            raise
        return []

    # -- lifecycle -------------------------------------------------------

    async def check(self, refs: dict) -> list[Problem]:
        try:
            return await asyncio.to_thread(self._validate, refs)
        except DidwwApiError as exc:
            raise VerificationProviderError("DIDWW request failed") from exc

    async def submit(self, refs: dict) -> None:
        """Approval is stamped on the address: discovery finds it by this
        reference and treats the organization as registered."""
        ref = approved_address_ref(
            refs["organization_id"], refs["country_code"], refs["number_type"]
        )

        try:
            await asyncio.to_thread(
                set_address_ref, self._client, refs["address_id"], ref
            )
        except DidwwApiError as exc:
            if carrier_status(exc) == 422:
                raise SubmitRefused(_problems(exc)) from exc
            raise VerificationProviderError("DIDWW request failed") from exc

    async def status(self, refs: dict) -> ProviderStatus:
        def run() -> ProviderStatus:
            addr = self._client.get(f"addresses/{refs['address_id']}")["data"]
            ref = addr["attributes"].get("external_reference_id") or ""
            if ref.startswith("hail-rejected:"):
                return ProviderStatus(state="rejected")
            return ProviderStatus(
                state="approved" if ref.startswith("hail:") else "draft"
            )

        try:
            return await asyncio.to_thread(run)
        except DidwwApiError as exc:
            raise VerificationProviderError("DIDWW request failed") from exc

    def subject_name(
        self,
        requirements: Requirements,
        fields: dict[str, str],
        address: Address | None,
        documents: dict[str, DocumentInput],
    ) -> str | None:
        """The identity fields (``company_name``, or ``first_name`` and
        ``last_name``), else the address's ``customer_name``."""
        return _name_from(fields, requirements.subject_type) or display_name(
            address.customer_name if address else None
        )

    async def fetch_subject_name(
        self, refs: dict, subject_type: SubjectType
    ) -> str | None:
        """The identity's own name fields."""
        if not refs.get("identity_id"):
            return None
        try:
            identity = await asyncio.to_thread(
                self._client.get, f"identities/{refs['identity_id']}"
            )
        except DidwwApiError as exc:
            raise VerificationProviderError("DIDWW request failed") from exc
        return _name_from(identity["data"]["attributes"], subject_type)

    async def purchase_handle(self, refs: dict) -> dict:
        # DIDWW registers the end user by the address: it is both ids.
        return {"verification_id": refs["address_id"], "address_id": refs["address_id"]}

    async def discard(self, refs: dict) -> None:
        await asyncio.to_thread(self._discard_sync, refs)

    def _drop_draft_sync(self, refs: dict) -> None:
        """``_discard_sync`` for a draft that failed while it was made: best
        effort, so the error that stopped the draft is the one reported."""
        try:
            self._discard_sync(refs)
        except VerificationProviderError:
            logger.warning("didww verification draft cleanup failed")

    def _discard_sync(self, refs: dict) -> None:
        failures = DiscardFailures("didww")
        paths = [f"proofs/{p}" for p in refs.get("proof_ids", [])]
        paths += [f"encrypted_files/{f}" for f in refs.get("file_ids", [])]
        if refs.get("address_id"):
            paths.append(f"addresses/{refs['address_id']}")
        for path in paths:
            self._delete(path, failures)
        if refs.get("identity_id") and refs.get("identity_created"):
            # A later registration may have reused the identity this draft
            # created. Delete it only when no address is left on it.
            try:
                in_use = self._client.get(
                    "addresses",
                    params={
                        "filter[identity.id]": refs["identity_id"],
                        "page[size]": 1,
                    },
                )["data"]
            except Exception as exc:
                failures.add(exc, "identities")
            else:
                if not in_use:
                    self._delete(f"identities/{refs['identity_id']}", failures)
        failures.raise_any("DIDWW discard failed")

    def _delete(self, path: str, failures: DiscardFailures) -> None:
        try:
            self._client.delete(path)
        except Exception as exc:
            failures.add(exc, path.split("/")[0])
