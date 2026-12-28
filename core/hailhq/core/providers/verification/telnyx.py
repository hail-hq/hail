"""Telnyx plug-in: verification through Telnyx requirement groups.

This is the only module that knows Telnyx's words for it: regulatory
requirements, requirement groups, documents, addresses. The carrier's own
rules (``GET /regulatory_requirements``) drive the form, so a new country
needs no code here.

A requirement group is created under ``customer_reference = hail-<org>``;
that is how ``telnyx_offers`` finds the approved group when it quotes, and
what ``place_number_order`` attaches to the order.
"""

from __future__ import annotations

import asyncio
import base64
import logging
import re
import unicodedata

import httpx
from hailhq.core.providers.places import google
from hailhq.core.providers.telnyx import (
    TelnyxClient,
    path_id,
    rule_applies_to,
    subject_types_for,
)
from hailhq.core.providers.verification.base import (
    NOT_ACCEPTED,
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
    address_words,
    display_name,
    pick_option,
    postal_form,
    validate_input,
)
from hailhq.core.providers.verification.rejections import customer_reason
from hailhq.core.telephony_catalog import business_only

logger = logging.getLogger(__name__)


# Requirement id -> name. Telnyx ids are fixed per requirement type.
_REQUIREMENT_NAMES: dict[str, str | None] = {}


def _capital(text: str) -> str:
    return text[:1].upper() + text[1:]


_EXTENSIONS = {"image/jpeg": "jpg", "image/png": "png", "application/pdf": "pdf"}
_UPLOAD_TIMEOUT_SECONDS = 60
# When the lookup and its checks at Telnyx must end, before the papers are
# saved, counted from the start of the whole address check. Shorter than the
# API's own limit on that check, which would lose the refusal.
_LOOKUP_SECONDS = 12.0
# Telnyx refuses to submit a group with any value missing, even a rule tagged
# for the other kind of end user. Such a text rule is sent as this; a file or
# address rule is asked of everyone who may buy (see subject_types_for).
_NOT_APPLICABLE = "N/A"


def _customer_reference(organization_id: str) -> str:
    return f"hail-{organization_id}"


def _field_kind(name: str) -> str:
    lowered = name.lower()
    if "email" in lowered:
        return "email"
    if "website" in lowered or lowered.endswith("url"):
        return "url"
    return "text"


def _pattern(criteria: dict) -> str | None:
    regex = criteria.get("regex")
    if not regex:
        return None
    try:
        re.compile(regex)
    except re.error:
        return None
    return regex


def _max_length(criteria: dict) -> int | None:
    value = criteria.get("max_length")
    # bool is an int in Python: a stray true must not become a limit of 1.
    if isinstance(value, bool) or not isinstance(value, int):
        return None
    return value if value > 0 else None


def _options(criteria: dict) -> tuple[FieldOption, ...] | None:
    values = criteria.get("acceptable_values") or []
    if not values:
        return None
    return tuple(FieldOption(key=str(v), label=str(v)) for v in values)


def _field_spec(req: dict) -> FieldSpec:
    """One textual requirement as a form field. The field name is the
    requirement id, so the draft can send it back as ``requirement_id``."""
    criteria = req.get("acceptance_criteria") or {}
    options = _options(criteria)
    help_text = req.get("description") or ""
    example = req.get("example")
    if example and not options:
        help_text = f"{help_text} Example: {example}".strip()
    return FieldSpec(
        name=req["id"],
        label=req.get("name") or req["id"],
        kind=_field_kind(req.get("name") or ""),  # type: ignore[arg-type]
        help=help_text,
        pattern=_pattern(criteria),
        options=options,
        required=True,
        max_length=_max_length(criteria),
    )


def _document_slot(req: dict) -> DocumentSlot:
    """One document requirement as a slot with a single file option."""
    return DocumentSlot(
        name=req["id"],
        label=req.get("name") or req["id"],
        help=req.get("description") or "",
        options=(
            DocumentOption(
                key="file", label=req.get("name") or "File", file_required=True
            ),
        ),
    )


def _rules_for(payload: dict, country_code: str, number_type: str) -> list[dict]:
    """The requirement list for exactly this country and type, or []."""
    for row in payload.get("data", []):
        if (
            row.get("country_code") == country_code
            and row.get("phone_number_type") == number_type
            and row.get("action") == "ordering"
        ):
            return list(row.get("regulatory_requirements") or [])
    return []


def _address_payload(address: Address, subject_type: SubjectType) -> dict:
    """Telnyx wants either a business name or a first and last name."""
    payload = {
        "street_address": address.street,
        "locality": address.city,
        "administrative_area": address.region,
        "postal_code": postal_form(address.postal_code, address.country_code),
        "country_code": address.country_code,
        "address_book": False,
        # Telnyx approves a group with an address it never validated, then
        # refuses every order that uses it.
        "validate_address": True,
    }
    name = address.customer_name.strip()
    if subject_type == "business":
        payload["business_name"] = name
    else:
        first, _, last = name.rpartition(" ")
        # A single word is both names: Telnyx requires the pair.
        payload["first_name"] = first or last
        payload["last_name"] = last
    return payload


# The address parts a Telnyx check reads, and the box of Hail's address form
# to look at for each. The form has no neighborhood: the city stands for it.
_ADDRESS_PARTS = {
    "street_address": "street and house number",
    "extended_address": "street and house number",
    "neighborhood": "city",
    "borough": "city",
    "locality": "city",
    "administrative_area": "state or region",
    "postal_code": "postal code",
    "country_code": "country",
}
# "The street address must contain a house number": sent with no pointer.
_NO_HOUSE_NUMBER = "20208"
ADDRESS_NOT_CONFIRMED = (
    "The carrier could not confirm the address. Check it and register again."
)


def _plain(value: object) -> str:
    """A text without case and accents, which Telnyx does not read."""
    text = unicodedata.normalize("NFKD", str(value or "")).casefold()
    return "".join(c for c in text if not unicodedata.combining(c)).strip()


def _code(value: object) -> str:
    """A postal or country code without case, spaces and hyphens. Its zeros
    count: "01310" is not "1310"."""
    return re.sub(r"[\W_]", "", _plain(value))


def _same_street(typed: object, suggested: dict) -> bool:
    """Telnyx's street is the typed one, word for word: it only moved a floor
    or unit into ``extended_address``. A shortened word can be another street
    ("Oak", "Oakland"), so the customer decides on it."""
    return address_words(typed) == address_words(
        suggested.get("street_address")
    ) + address_words(suggested.get("extended_address"))


def _moved_parts(typed: dict, suggested: dict) -> list[str]:
    """Which of street, postal code and country Telnyx suggests changing. A
    part it leaves out stays as typed, and the second check, sent with the
    typed value, confirms it."""
    moved = (
        [] if _same_street(typed["street_address"], suggested) else ["street_address"]
    )
    # A postal code is often written with or without its space.
    for key in ("postal_code", "country_code"):
        code = _code(suggested.get(key))
        if code and code != _code(typed[key]):
            moved.append(key)
    return moved


def _near_code(typed: object, found: object) -> bool:
    """Two postal codes of one area: the first half, and at least three
    characters, are the same ("60699" and "60611", "SW1A 1AA" and "SW1A
    2AA"). A big city can have one street name in several areas, and those
    codes start differently ("1211" and "1221"). Codes of two
    lengths are near only when one starts with the other ("12345-6789" and
    "12345"): "E1 6AN" and "E16 1AA" are two districts."""
    a, b = sorted((_code(typed), _code(found)), key=len)
    if len(a) != len(b):
        return bool(a) and b.startswith(a)
    half = max(3, (len(a) + 1) // 2)
    return bool(a) and a[:half] == b[:half]


def _street_parts(value: object) -> tuple[list[str], list[str]]:
    """The names and the numbers of a street, each in its order: "Main Street
    2" is "2 Main Street", but "Calle 8 15" is not "Calle 15 8"."""
    numbers = _numbers(value)
    return [w for w in address_words(value) if w not in numbers], numbers


def _wrong_code_only(payload: dict, suggested: dict) -> bool:
    """The typed address with only its postal code wrong: the same street,
    house number, city and country, and a code of the same area. There is
    nothing for the customer to decide."""
    city = address_words(suggested.get("locality") or payload["locality"])
    return (
        _moved_parts(payload, suggested) == ["postal_code"]
        and city == address_words(payload["locality"])
        and _near_code(payload["postal_code"], suggested.get("postal_code"))
    )


def _corrections(payload: dict, suggested: dict) -> list[dict]:
    """The address in the forms Telnyx suggested, to check again. Only for
    the same place: the rest is how the carrier writes it, or a wrong postal
    code (``_wrong_code_only``). Another street or area is the customer's to
    decide."""
    wrong_code = _wrong_code_only(payload, suggested)
    if _moved_parts(payload, suggested) and not wrong_code:
        return []
    keys = ["neighborhood", "borough", "locality", "administrative_area"]
    keys += ["postal_code"]
    # Telnyx refuses its own street written another way: a zero before the
    # number ("05"), a comma after it ("5, Main St"), a unit in the same line.
    if _plain(payload["street_address"]) != _plain(suggested.get("street_address")):
        keys += ["street_address", "extended_address"]
    form = {
        **payload,
        **{
            key: value
            for key in keys
            if isinstance(value := suggested.get(key), str) and value.strip()
        },
    }
    forms = [form]
    # Telnyx can refuse the borough it suggested itself. The city is the
    # borough where a country has no other.
    if form.get("borough") and form["borough"] != form["locality"]:
        forms.append({**form, "borough": form["locality"]})
    # Nor is its way to write the postal code always one it accepts: then
    # the code as its country writes it.
    code = payload["postal_code"]
    if wrong_code:
        code = postal_form(form["postal_code"], payload["country_code"])
    if form["postal_code"] != code:
        forms += [{**f, "postal_code": code} for f in forms]
    return forms


def _answer(response: httpx.Response) -> dict:
    """The JSON object in an answer; empty when there is none."""
    try:
        answer = response.json()
    except ValueError:
        return {}
    return answer if isinstance(answer, dict) else {}


def _refused_parts(answer: dict) -> list[str]:
    """The parts of the address form the errors in an answer point at."""
    parts: list[str] = []
    for error in _errors(answer):
        source = error.get("source")
        pointer = source.get("pointer") if isinstance(source, dict) else None
        part = _ADDRESS_PARTS.get(str(pointer or "").rpartition("/")[2])
        if str(error.get("code")) == _NO_HOUSE_NUMBER:
            part = _ADDRESS_PARTS["street_address"]
        if part and part not in parts:
            parts.append(part)
    return parts


def _errors(answer: dict) -> list[dict]:
    errors = answer.get("errors")
    return (
        [e for e in errors if isinstance(e, dict)] if isinstance(errors, list) else []
    )


def _numbers(value: object) -> list[str]:
    """The words of an address part that hold a number."""
    return [w for w in address_words(value) if re.search(r"\d", w)]


def _lost_house_number(typed: object, street: str, unit: str) -> bool:
    """Telnyx left out the house number: no number is left in the street, or
    the one gone may be it. Where the number comes first ("12 5th Ave") that
    is the first one; where the street's name does ("Calle 8 15"), any."""
    before, after = _numbers(typed), _numbers(f"{street} {unit}")
    if not before:
        return False
    if not _numbers(street):
        return True
    name_first = address_words(typed)[0] != before[0]
    return len(after) < len(before) and (name_first or before[0] not in after)


def _offered(typed: dict, suggested: dict) -> dict[str, str] | None:
    """The suggested address in the boxes of Hail's form, to fill in for the
    customer. None without a street, or when Telnyx lost the house number."""
    street = str(suggested.get("street_address") or "").strip()
    unit = str(suggested.get("extended_address") or "").strip()
    if not street or _lost_house_number(typed.get("street_address"), street, unit):
        return None
    boxes = {"street": f"{street} {unit}".strip()}
    # A part Telnyx leaves out stays as typed. Not in another country: the
    # typed region is not one there, so its box is empty for the customer.
    country = _code(suggested.get("country_code"))
    moved = bool(country) and country != _code(typed.get("country_code"))
    for box, key in (
        ("city", "locality"),
        ("region", "administrative_area"),
        ("postal_code", "postal_code"),
        ("country_code", "country_code"),
    ):
        kept = "" if moved else typed.get(key)
        boxes[box] = str(suggested.get(key) or kept or "").strip()
    return boxes


def _address_problem(
    answer: dict, typed: dict, suggested: dict | None = None
) -> Problem:
    """What to fix in the ``typed`` address, from an answer that refused it.
    ``suggested`` is an address to offer the customer."""
    offered = _offered(typed, suggested or {})
    moved = _moved_parts(typed, suggested) if offered and suggested else []
    parts = _refused_parts(answer)
    parts += [p for key in moved if (p := _ADDRESS_PARTS[key]) not in parts]
    parts = parts or ["street and house number", "city", "postal code"]
    listed = ", ".join(parts[:-1]) + " and " + parts[-1] if parts[1:] else parts[0]
    message = f"This address was not confirmed. Check the {listed}."
    if offered and suggested:
        closest = ", ".join(
            str(suggested[key])
            for key in (
                "street_address",
                "extended_address",
                "neighborhood",
                "locality",
                "administrative_area",
                "postal_code",
                *(["country_code"] if "country_code" in moved else []),
            )
            if suggested.get(key)
        )
        message += (
            f" The closest address we found: {closest}. If it is yours, use it "
            "exactly like that."
        )
    texts = [e.get("detail") or e.get("title") for e in _errors(answer)]
    return Problem(
        field="address",
        message=message,
        raw="; ".join(filter(None, texts)) or None,
        suggested_address=offered,
    )


class TelnyxVerificationProvider(VerificationProvider):
    name = "telnyx"

    def __init__(
        self, api_key: str | None = None, client: httpx.AsyncClient | None = None
    ) -> None:
        # TelnyxClient raises ValueError without a key, which the registry
        # reads as "not configured".
        self._api = TelnyxClient(api_key, client)

    # -- requirements ------------------------------------------------------

    async def _rules(self, country_code: str, number_type: str) -> list[dict]:
        payload = await self._api.request(
            "GET",
            "/regulatory_requirements",
            params={
                "filter[country_code]": country_code,
                "filter[phone_number_type]": number_type,
                "filter[action]": "ordering",
            },
        )
        return _rules_for(payload, country_code, number_type)

    async def rules(self, country_code: str, number_type: str) -> list[dict]:
        """The raw rules for one country and type. A carrier outage is a
        ``VerificationProviderError``. Not cached."""
        try:
            return await self._rules(country_code, number_type)
        except httpx.HTTPError as exc:
            raise VerificationProviderError("Telnyx request failed") from exc

    async def _not_for(
        self, country_code: str, number_type: str, subject_type: SubjectType
    ) -> set[str]:
        """Ids of the text rules Telnyx tags for the other kind of end user."""
        rules = await self.rules(country_code, number_type)
        return {
            r["id"]
            for r in rules
            if r.get("field_type") == "textual" and not rule_applies_to(r, subject_type)
        }

    async def requirements(
        self,
        country_code: str,
        number_type: str,
        subject_type: SubjectType,
    ) -> Requirements:
        rules = await self.rules(country_code, number_type)
        return self.requirements_from_rules(
            country_code, number_type, subject_type, rules
        )

    def requirements_from_rules(
        self,
        country_code: str,
        number_type: str,
        subject_type: SubjectType,
        rules: list[dict],
    ) -> Requirements:
        """``requirements`` for rules already fetched with :meth:`rules`."""
        allowed: tuple[SubjectType, ...] = subject_types_for(rules)  # type: ignore[assignment]
        # Telnyx declines a person here (telephony_catalog._BUSINESS_ONLY).
        if business_only(self.name, country_code, number_type):
            allowed = tuple(s for s in allowed if s == "business")
        if subject_type not in allowed:
            raise UnsupportedSubjectType(
                f"{subject_type} is not accepted for {number_type} numbers in "
                f"{country_code}",
                allowed=allowed,
            )
        base = {
            "provider": self.name,
            "country_code": country_code,
            "number_type": number_type,
            "subject_type": subject_type,
            "subject_types": allowed,
        }
        if not rules:
            return Requirements(required=False, **base)
        return Requirements(
            required=True,
            # Text rules tagged for the other kind are filled in by
            # create_draft, not asked.
            fields=tuple(
                _field_spec(r)
                for r in rules
                if r.get("field_type") == "textual" and rule_applies_to(r, subject_type)
            ),
            documents=tuple(
                _document_slot(r) for r in rules if r.get("field_type") == "document"
            ),
            address_required=any(r.get("field_type") == "address" for r in rules),
            **base,
        )

    # -- draft -------------------------------------------------------------

    async def _check_address(self, payload: dict) -> dict:
        """Telnyx's answer for one address. It stores nothing. A refused
        address is an answer too; an outage or an auth error raises."""
        keys = {"street_address", "locality", "administrative_area", "postal_code"}
        keys |= {"country_code", "neighborhood", "borough", "extended_address"}
        try:
            return await self._api.request(
                "POST",
                "/addresses/actions/validate",
                json={k: v for k, v in payload.items() if k in keys},
            )
        except httpx.HTTPStatusError as exc:
            if exc.response.status_code not in (400, 422):
                raise
            return _answer(exc.response)

    async def _validated_address(self, payload: dict) -> dict | Problem:
        """``_known_address``, and for a refused address with no closest one
        to offer, the one ``_looked_up`` finds: filed when it is the same
        place, else offered. Telnyx often names none, and the customer
        cannot guess which part is wrong."""
        known = await self._known_address(payload)
        return await self._found_instead(payload, known)

    async def _found_instead(
        self, payload: dict, known: dict | Problem
    ) -> dict | Problem:
        """The second half of ``_validated_address``: ``known``, or what the
        lookup finds in its place."""
        if not isinstance(known, Problem) or known.suggested_address:
            return known
        found, same = await self._looked_up(payload)
        if found is None:
            return known
        return found if same else _address_problem({}, payload, found)

    async def _looked_up(self, payload: dict) -> tuple[dict | None, bool]:
        """The typed address as Google finds it, only when Telnyx accepts it:
        first with Google's postal code alone, then as Google writes it.
        None for another city or house number. And whether it is surely the
        same place: the same street (``_street_parts``), the same city, a
        postal code of the same area."""
        typed = payload["street_address"]
        found = await google.google_address(
            typed, payload["locality"], payload["postal_code"], payload["country_code"]
        )
        if found is None or _lost_house_number(typed, found["street"], ""):
            return None, False
        # "New York City" is New York. Google can also name a city in English
        # ("Munich"): the same street and a code of the same area then say it
        # is the place, but the customer confirms it.
        here, there = address_words(payload["locality"]), address_words(found["city"])
        one_city = bool(here and there) and (
            set(here) <= set(there) or set(there) <= set(here)
        )
        near = _street_parts(typed) == _street_parts(found["street"]) and _near_code(
            payload["postal_code"], found["postal_code"]
        )
        if not one_city and not near:
            return None, False
        same = near and here == there
        code = {
            **payload,
            "postal_code": postal_form(found["postal_code"], payload["country_code"]),
        }
        written = {
            **code,
            "street_address": found["street"],
            "locality": found["city"] if one_city else payload["locality"],
            "administrative_area": found["region"] or payload["administrative_area"],
        }
        forms = [code]
        # Never a number the customer did not type, nor without one they did:
        # Google leaves out the unit of "5 Main Street Apt 12".
        if sorted(_numbers(found["street"])) == sorted(_numbers(typed)):
            forms.append(written)
        for form in forms:
            known = await self._known_address(form)
            if not isinstance(known, Problem):
                return known, same
        return None, False

    async def _known_address(self, payload: dict) -> dict | Problem:
        """``payload`` as Telnyx accepts it: as typed, or with the names
        Telnyx uses for the same place (``_corrections``). Else the problem
        for the customer to fix."""
        first = await self._check_address(payload)
        data = first.get("data")
        if not isinstance(data, dict):
            return _address_problem(first, payload)
        if data.get("result") == "valid":
            return payload
        suggested = data.get("suggested")
        suggested = suggested if isinstance(suggested, dict) else {}
        forms = _corrections(payload, suggested)
        for form in forms:
            again = (await self._check_address(form)).get("data")
            if isinstance(again, dict) and again.get("result") == "valid":
                return form
        # Never offer an address Telnyx just refused.
        return _address_problem(first, payload, None if forms else suggested)

    async def address_problems(
        self, requirements: Requirements, address: Address | None
    ) -> list[Problem]:
        if not requirements.address_required or address is None:
            return []
        payload = _address_payload(address, requirements.subject_type)
        lookup_ends = asyncio.get_running_loop().time() + _LOOKUP_SECONDS
        try:
            checked = await self._known_address(payload)
        except httpx.HTTPError as exc:
            raise VerificationProviderError("Telnyx request failed") from exc
        # A refusal is an answer: a lookup that fails or takes long must not
        # lose it, or the customer pays for papers with a refused address.
        try:
            async with asyncio.timeout_at(lookup_ends):
                checked = await self._found_instead(payload, checked)
        except Exception as exc:  # an answer that cannot be read, too
            logger.warning("address lookup skipped (%s)", type(exc).__name__)
        return [checked] if isinstance(checked, Problem) else []

    def own_problems(
        self,
        requirements: Requirements,
        address: Address | None,
        documents: dict[str, DocumentInput],
    ) -> list[Problem]:
        # Telnyx lists the address as its own requirement, not as part of a
        # document, so validate_input never asks for it.
        if requirements.address_required and not address_complete(address):
            return [Problem(field="address", message="A full address is required.")]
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
        problems = validate_input(requirements, fields, address, documents)
        problems += self.own_problems(requirements, address, documents)
        if problems:
            return DraftResult(refs={}, problems=problems)
        refs: dict = {"document_ids": []}
        reference = _customer_reference(organization_id)
        filed_address: dict | None = None
        if requirements.address_required:
            assert address is not None  # address_complete, above
            typed = _address_payload(address, requirements.subject_type)
            # Before anything is made at Telnyx: nothing to delete after.
            try:
                checked = await self._validated_address(typed)
            except httpx.HTTPError as exc:
                raise VerificationProviderError("Telnyx request failed") from exc
            if isinstance(checked, Problem):
                return DraftResult(refs={}, problems=[checked])
            filed_address = checked
            corrected = sorted(k for k, v in checked.items() if v != typed.get(k))
            if corrected:
                # The names of the parts only: the address is personal data.
                # Telnyx holds the values (``address_id``).
                refs["address_corrected"] = corrected
        try:
            group = (
                await self._api.request(
                    "POST",
                    "/requirement_groups",
                    json={
                        "country_code": requirements.country_code,
                        "phone_number_type": requirements.number_type,
                        "action": "ordering",
                        "customer_reference": reference,
                    },
                )
            )["data"]
            refs["group_id"] = group["id"]
            # Read the group back: it lists every requirement with its id and
            # type, including the address ones the form only reported as
            # address_required. The create response is not relied on for that.
            group = await self._group(refs)
            not_applicable = await self._not_for(
                requirements.country_code,
                requirements.number_type,
                requirements.subject_type,
            )
            values: list[dict] = []
            address_id: str | None = None
            for req in group.get("regulatory_requirements") or []:
                req_id, kind = req["requirement_id"], req.get("field_type")
                if req_id in not_applicable:
                    values.append(
                        {"requirement_id": req_id, "field_value": _NOT_APPLICABLE}
                    )
                elif kind == "textual":
                    value = (fields.get(req_id) or "").strip()
                    if value:
                        values.append({"requirement_id": req_id, "field_value": value})
                elif kind == "address":
                    if filed_address is None:
                        continue
                    if address_id is None:
                        created = (
                            await self._api.request(
                                "POST",
                                "/addresses",
                                json={
                                    **filed_address,
                                    "customer_reference": reference,
                                },
                            )
                        )["data"]
                        address_id = refs["address_id"] = created["id"]
                        refs["address_validated"] = True
                    values.append({"requirement_id": req_id, "field_value": address_id})
                elif kind == "document":
                    slot = next(
                        (s for s in requirements.documents if s.name == req_id), None
                    )
                    doc = documents.get(req_id)
                    if slot is None or doc is None or doc.file is None:
                        continue
                    option = pick_option(slot, doc)
                    assert option is not None  # validated in validate_input
                    document_id = await self._upload(reference, doc)
                    refs["document_ids"].append(document_id)
                    values.append(
                        {"requirement_id": req_id, "field_value": document_id}
                    )
            await self._api.request(
                "PATCH",
                f"/requirement_groups/{path_id(refs['group_id'])}",
                json={"regulatory_requirements": values},
            )
        except httpx.HTTPStatusError as exc:
            # Imported here: carrier_routing imports the voice adapters, and
            # two of them import these plug-ins.
            from hailhq.core.carrier_routing import failure_kind

            await self.discard_draft(refs)
            answer = _answer(exc.response)
            if exc.request.url.path.endswith("/addresses") and _refused_parts(answer):
                return DraftResult(
                    refs={}, problems=[_address_problem(answer, filed_address or {})]
                )
            # Not a 401, 408, 425 or 429: they say nothing about the details,
            # and a saved registration would be rejected for good.
            if 400 <= exc.response.status_code < 500 and failure_kind(exc) != "outage":
                return DraftResult(
                    refs={},
                    problems=[
                        Problem(
                            field="",
                            message=NOT_ACCEPTED,
                            raw=_rejection(exc.response),
                        )
                    ],
                )
            raise VerificationProviderError("Telnyx request failed") from exc
        except httpx.HTTPError as exc:
            # Timeouts and transport failures: the carrier, not the customer.
            await self.discard_draft(refs)
            raise VerificationProviderError("Telnyx request failed") from exc
        except Exception:
            await self.discard_draft(refs)
            raise
        try:
            problems = await self._problems(refs)
        except httpx.HTTPError as exc:
            await self.discard_draft(refs)
            raise VerificationProviderError("Telnyx request failed") from exc
        if problems:
            await self.discard_draft(refs)
            return DraftResult(refs={}, problems=problems)
        return DraftResult(refs=refs)

    async def _upload(self, reference: str, doc: DocumentInput) -> str:
        """Send file bytes to Telnyx. A fixed file name is used so a customer's
        own file name (often their name) never leaves hail."""
        assert doc.file is not None
        ext = _EXTENSIONS.get(doc.file.content_type, "bin")
        created = (
            await self._api.request(
                "POST",
                "/documents",
                json={
                    "file": base64.b64encode(doc.file.data).decode(),
                    "filename": f"document.{ext}",
                    "customer_reference": reference,
                },
                # A 4 MB file is a 5 MB body; the default 20 s is too tight.
                timeout=_UPLOAD_TIMEOUT_SECONDS,
            )
        )["data"]
        return created["id"]

    # -- check / submit / status ------------------------------------------

    async def _group(self, refs: dict) -> dict:
        return (
            await self._api.request(
                "GET", f"/requirement_groups/{path_id(refs['group_id'])}"
            )
        )["data"]

    async def _requirement_name(self, requirement_id: str) -> str | None:
        """The requirement's name, like "Proof of Address", or None when
        Telnyx cannot say. Never raises: the name only words the reason.
        Names are cached for the life of the process."""
        if requirement_id in _REQUIREMENT_NAMES:
            return _REQUIREMENT_NAMES[requirement_id]
        try:
            data = (
                await self._api.request(
                    "GET", f"/requirement_types/{path_id(requirement_id)}"
                )
            )["data"]
        except Exception:
            # Not cached: a later poll may reach Telnyx again.
            logger.warning(
                "could not read Telnyx requirement type %s",
                requirement_id,
                exc_info=True,
            )
            return None
        name = data.get("name") if isinstance(data, dict) else None
        name = name.strip() if isinstance(name, str) and name.strip() else None
        _REQUIREMENT_NAMES[requirement_id] = name
        return name

    async def _problems(self, refs: dict) -> list[Problem]:
        """Telnyx has no evaluation call. A draft is complete when every
        requirement holds a value and no document was denied: Telnyx will
        not submit a group with any value missing."""
        group = await self._group(refs)
        problems: list[Problem] = []
        for req in group.get("regulatory_requirements") or []:
            req_id = req["requirement_id"]
            if not req.get("field_value"):
                problems.append(
                    Problem(field=req_id, message="This requirement is missing.")
                )
            elif req.get("status") == "declined":
                problems.append(Problem(field=req_id, message=VALUE_NOT_ACCEPTED))
        return problems

    async def check(self, refs: dict) -> list[Problem]:
        try:
            return await self._problems(refs)
        except httpx.HTTPError as exc:
            raise VerificationProviderError("Telnyx request failed") from exc

    async def submit(self, refs: dict) -> None:
        try:
            await self._api.request(
                "POST",
                f"/requirement_groups/{path_id(refs['group_id'])}/submit_for_approval",
            )
        except httpx.HTTPStatusError as exc:
            # 422: Telnyx will not take this group for review as it is. It
            # also answers 422 for a group already sent, which is a success.
            if exc.response.status_code == 422:
                try:
                    state = (await self._group(refs)).get("status")
                except httpx.HTTPError as read_exc:
                    raise VerificationProviderError(
                        "Telnyx request failed"
                    ) from read_exc
                if state in ("pending-approval", "approved"):
                    return
                raise SubmitRefused(
                    [
                        Problem(
                            field="",
                            message=NOT_ACCEPTED,
                            raw=_rejection(exc.response),
                        )
                    ]
                ) from exc
            raise VerificationProviderError("Telnyx request failed") from exc
        except httpx.HTTPError as exc:
            raise VerificationProviderError("Telnyx request failed") from exc

    def recheck_approved(self, refs: dict) -> bool:
        """True for an address filed before Hail had Telnyx validate it:
        Telnyx approves its group, then refuses every order with it."""
        return bool(refs.get("address_id")) and not refs.get("address_validated")

    async def _address_validated(self, refs: dict) -> bool:
        """Whether Telnyx validated the filed address. A yes is kept in
        ``refs``, so it is asked once."""
        try:
            held = await self._api.request(
                "GET", f"/addresses/{path_id(refs['address_id'])}"
            )
        except httpx.HTTPStatusError as exc:
            if exc.response.status_code == 404:
                return False
            raise VerificationProviderError("Telnyx request failed") from exc
        except httpx.HTTPError as exc:
            raise VerificationProviderError("Telnyx request failed") from exc
        if held["data"].get("validate_address") is not True:
            return False
        refs["address_validated"] = True
        return True

    async def status(self, refs: dict) -> ProviderStatus:
        try:
            group = await self._group(refs)
        except httpx.HTTPError as exc:
            raise VerificationProviderError("Telnyx request failed") from exc
        state = group.get("status")
        if state == "approved":
            if self.recheck_approved(refs) and not await self._address_validated(refs):
                return ProviderStatus(state="rejected", reason=ADDRESS_NOT_CONFIRMED)
            return ProviderStatus(state="approved")
        if state in ("declined", "expired"):
            failed = [
                r
                for r in group.get("regulatory_requirements") or []
                if r.get("status") in ("declined", "expired")
            ]
            names = await asyncio.gather(
                *(self._requirement_name(r["requirement_id"]) for r in failed)
            )
            fixes, raw = [], []
            for req, name in zip(failed, names, strict=True):
                req_status = req["status"]
                raw.append(f"{name or req['requirement_id']}: {req_status}")
                document = req.get("field_type") == "document"
                item = (
                    f'"{name}"' if name else ("a document" if document else "a detail")
                )
                if req_status == "expired" and document:
                    fixes.append(
                        f"{_capital(item)} has expired. Upload one that is still valid."
                    )
                elif req_status == "expired":
                    fixes.append(f"{_capital(item)} has expired. Enter it again.")
                else:
                    fixes.append(
                        f"The carrier did not accept {item}. Check it is correct "
                        "and matches your other details."
                    )
            if not fixes:
                fixes.append(
                    "The carrier declined the details."
                    if state == "declined"
                    else "The carrier's approval expired."
                )
            return ProviderStatus(
                state="rejected",
                reason=customer_reason(fixes, []),
                raw_reason="; ".join(raw) or None,
            )
        if state == "pending-approval":
            return ProviderStatus(state="pending")
        return ProviderStatus(state="draft")

    def subject_name(
        self,
        requirements: Requirements,
        fields: dict[str, str],
        address: Address | None,
        documents: dict[str, DocumentInput],
    ) -> str | None:
        """The address's ``customer_name`` (Telnyx files it as the business
        name, or the first and last name). Telnyx's text fields are keyed by
        requirement id and some are free text ("Name, Business Name, Phone
        Number"), so without an address only a business's field whose label
        starts with "Company name" or "Business name" is used."""
        name = display_name(address.customer_name if address else None)
        if name or requirements.subject_type != "business":
            return name
        return next(
            (
                n
                for f in requirements.fields
                if f.label.lower().startswith(("company name", "business name"))
                and (n := display_name(fields.get(f.name)))
            ),
            None,
        )

    async def fetch_subject_name(
        self, refs: dict, subject_type: SubjectType
    ) -> str | None:
        """The name on the address the group holds."""
        if not refs.get("address_id"):
            return None
        try:
            addr = (
                await self._api.request(
                    "GET", f"/addresses/{path_id(refs['address_id'])}"
                )
            )["data"]
        except httpx.HTTPError as exc:
            raise VerificationProviderError("Telnyx request failed") from exc
        if subject_type == "business":
            return display_name(addr.get("business_name")) or display_name(
                addr.get("first_name"), addr.get("last_name")
            )
        return display_name(addr.get("first_name"), addr.get("last_name")) or (
            display_name(addr.get("business_name"))
        )

    async def purchase_handle(self, refs: dict) -> dict:
        return {"verification_id": refs["group_id"], "address_id": None}

    # -- discard -----------------------------------------------------------

    async def discard(self, refs: dict) -> None:
        paths = []
        if refs.get("group_id"):
            paths.append(f"/requirement_groups/{path_id(refs['group_id'])}")
        paths.extend(f"/documents/{path_id(d)}" for d in refs.get("document_ids", []))
        if refs.get("address_id"):
            paths.append(f"/addresses/{path_id(refs['address_id'])}")
        failures = DiscardFailures("telnyx")
        for path in paths:
            try:
                await self._api.request("DELETE", path)
            except Exception as exc:
                failures.add(exc, path.split("/")[1])
        failures.raise_any("Telnyx discard failed")


def _rejection(response: httpx.Response) -> str | None:
    """Telnyx's own words for a 4xx, without the payload. Never logged or
    shown to the customer (see ``Problem.raw``)."""
    try:
        errors = response.json().get("errors") or []
    except ValueError:
        errors = []
    detail = next(
        (e.get("detail") or e.get("title") for e in errors if isinstance(e, dict)),
        None,
    )
    return detail
