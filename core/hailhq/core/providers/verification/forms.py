"""Form checks shared by every carrier plug-in: everything a plug-in can
verify about the customer's input before it calls the carrier."""

from __future__ import annotations

import re
import unicodedata

from hailhq.core.providers.verification.base import (
    Address,
    DocumentInput,
    DocumentOption,
    DocumentSlot,
    FieldSpec,
    Problem,
    Requirements,
)

__all__ = [
    "address_complete",
    "address_words",
    "check_field",
    "cut_text",
    "display_name",
    "length_problem",
    "length_problems",
    "near_code",
    "number_words",
    "pick_option",
    "plain_code",
    "plain_text",
    "postal_form",
    "text_length",
    "validate_input",
]

# A stored name longer than this is cut. Names are for telling
# verifications apart, not a legal record.
_NAME_MAX = 200


def display_name(*parts: str | None) -> str | None:
    """The words of the parts joined by single spaces, or None when all are
    empty. "Ada  Lovelace" and "Ada Lovelace" give the same name, so the
    duplicate check and the unique index see them as one."""
    name = " ".join(" ".join(p for p in parts if p).split())
    return name[:_NAME_MAX].rstrip() or None


def text_length(value: str) -> int:
    """Length in UTF-16 code units, as the carriers and the browser's
    ``maxLength`` count it: a character outside the BMP (most emoji) counts
    as 2, so a value the form accepts is never too long for the carrier."""
    return len(value) + sum(ord(c) > 0xFFFF for c in value)


def cut_text(value: str, max_units: int) -> str:
    """``value`` cut to at most ``max_units`` UTF-16 code units, counted as
    ``text_length`` counts them. Cut between characters: never half an
    emoji."""
    units = 0
    for i, c in enumerate(value):
        units += 2 if ord(c) > 0xFFFF else 1
        if units > max_units:
            return value[:i]
    return value


def length_problem(spec: FieldSpec, value: str) -> str | None:
    """The message for a value over the field's ``max_length``, else None."""
    if spec.max_length and text_length(value) > spec.max_length:
        return f"Use at most {spec.max_length} characters."
    return None


def length_problems(
    requirements: Requirements,
    fields: dict[str, str],
    documents: dict[str, DocumentInput],
) -> list[Problem]:
    """Values over their field's ``max_length``: the form's fields and the
    fields of each document type chosen. The API runs this for every
    carrier before the plug-in sees the form; the plug-in reports anything
    else (a missing value, a document type not chosen)."""
    problems: list[Problem] = []

    def check(spec: FieldSpec, value: str | None, where: str) -> None:
        too_long = length_problem(spec, (value or "").strip())
        if too_long:
            problems.append(Problem(field=where, message=too_long))

    for spec in requirements.fields:
        check(spec, fields.get(spec.name), spec.name)
    for slot in requirements.documents:
        doc = documents.get(slot.name)
        option = pick_option(slot, doc) if doc is not None else None
        for spec in option.fields if option is not None else ():
            check(spec, doc.fields.get(spec.name), f"{slot.name}.{spec.name}")
    return problems


def check_field(spec: FieldSpec, value: str | None, where: str) -> list[Problem]:
    """A value's problems: missing when required; not one of the field's
    choices; else too long and not matching its pattern, both when both fail."""
    value = (value or "").strip()
    if not value:
        if spec.required:
            return [Problem(field=where, message=f"{spec.label} is required.")]
        return []
    if spec.options and value not in {o.key for o in spec.options}:
        message = f"{spec.label} is not one of the choices."
        return [Problem(field=where, message=message)]
    problems: list[Problem] = []
    too_long = length_problem(spec, value)
    if too_long:
        problems.append(Problem(field=where, message=too_long))
    if spec.pattern and not re.search(spec.pattern, value):
        problems.append(Problem(field=where, message=f"{spec.label} is not valid."))
    return problems


def pick_option(slot: DocumentSlot, doc: DocumentInput) -> DocumentOption | None:
    """The option the customer chose. A slot with one option needs no choice."""
    if not doc.option and len(slot.options) == 1:
        return slot.options[0]
    return next((o for o in slot.options if o.key == doc.option), None)


def address_complete(address: Address | None) -> bool:
    """True when every part of the address is filled in. A blank region is
    the city already where mail shows none (``Address``)."""
    return address is not None and all(
        v.strip()
        for v in (
            address.customer_name,
            address.street,
            address.city,
            address.region,
            address.postal_code,
            address.country_code,
        )
    )


def address_words(value: object) -> list[str]:
    """The words of an address part, without case, accents, punctuation and
    the zeros before a number: "05, Main St" and "5 MAIN ST" are one street. The
    marks of other scripts are letters there (Hindi and Thai vowels, the
    voiced sounds of Japanese), so they stay."""
    text = unicodedata.normalize("NFKD", str(value or "")).casefold()
    text = unicodedata.normalize("NFC", re.sub(r"[\u0300-\u036f]", "", text))
    text = "".join(
        c if c.isalnum() or unicodedata.category(c).startswith("M") else " "
        for c in text
    )
    return [re.sub(r"^0+(?=\d)", "", w) for w in text.split()]


def plain_text(value: object) -> str:
    """A text without case and accents, which Telnyx does not read."""
    text = unicodedata.normalize("NFKD", str(value or "")).casefold()
    return "".join(c for c in text if not unicodedata.combining(c)).strip()


def plain_code(value: object) -> str:
    """A postal or country code without case, spaces and hyphens. Its zeros
    count: "01310" is not "1310"."""
    return re.sub(r"[\W_]", "", plain_text(value))


def near_code(typed: object, found: object) -> bool:
    """Two postal codes of one area: the first half, and at least three
    characters, are the same ("60699" and "60611", "SW1A 1AA" and "SW1A
    2AA"). A big city can have one street name in several areas, and those
    codes start differently ("1211" and "1221"). Codes of two
    lengths are near only when one starts with the other ("12345-6789" and
    "12345"): "E1 6AN" and "E16 1AA" are two districts."""
    a, b = sorted((plain_code(typed), plain_code(found)), key=len)
    if len(a) != len(b):
        return bool(a) and b.startswith(a)
    half = max(3, (len(a) + 1) // 2)
    return bool(a) and a[:half] == b[:half]


def number_words(value: object) -> list[str]:
    """The words of an address part that hold a number."""
    return [w for w in address_words(value) if re.search(r"\d", w)]


# Countries whose post writes the code with a separator (Universal Postal
# Union, addressing systems by country): the length without it, how many
# characters stand after it, and the separator. GB codes have several lengths.
_POSTAL_FORMS: dict[str, tuple[range, int, str]] = {
    "BR": (range(8, 9), 3, "-"),
    "CA": (range(6, 7), 3, " "),
    "CZ": (range(5, 6), 2, " "),
    "GB": (range(5, 8), 3, " "),
    "GR": (range(5, 6), 2, " "),
    "IE": (range(7, 8), 4, " "),
    "JP": (range(7, 8), 4, "-"),
    "MT": (range(7, 8), 4, " "),
    "NL": (range(6, 7), 2, " "),
    "PL": (range(5, 6), 3, "-"),
    "PT": (range(7, 8), 3, "-"),
    "SE": (range(5, 6), 2, " "),
    "SK": (range(5, 6), 2, " "),
}


def postal_form(postal_code: str, country_code: str) -> str:
    """The code as its country's post writes it: "11122" is "111 22" in
    Sweden. Some carriers refuse it without the separator. A code of another
    length or country stays as typed."""
    typed = postal_code.strip()
    form = _POSTAL_FORMS.get(country_code.strip().upper())
    code = re.sub(r"[\s-]", "", typed)
    if form is None or len(code) not in form[0] or not code.isalnum():
        return typed
    _, tail, separator = form
    return f"{code[:-tail]}{separator}{code[-tail:]}"


def validate_input(
    requirements: Requirements,
    fields: dict[str, str],
    address: Address | None,
    documents: dict[str, DocumentInput],
) -> list[Problem]:
    """Everything we can check without calling the carrier."""
    problems: list[Problem] = []
    for spec in requirements.fields:
        problems += check_field(spec, fields.get(spec.name), spec.name)

    needs_address = False
    for slot in requirements.documents:
        doc = documents.get(slot.name)
        if doc is None:
            if slot.needs_input:
                problems.append(
                    Problem(field=slot.name, message=f"{slot.label} is required.")
                )
            elif slot.options:
                needs_address = needs_address or slot.options[0].needs_address
            continue
        option = pick_option(slot, doc)
        if option is None:
            problems.append(
                Problem(
                    field=slot.name, message=f"Choose a document type for {slot.label}."
                )
            )
            continue
        needs_address = needs_address or option.needs_address
        if option.file_required and doc.file is None:
            problems.append(
                Problem(field=slot.name, message=f"Upload a file for {slot.label}.")
            )
        for spec in option.fields:
            problems += check_field(
                spec, doc.fields.get(spec.name), f"{slot.name}.{spec.name}"
            )

    if needs_address and not address_complete(address):
        problems.append(Problem(field="address", message="A full address is required."))
    return problems
