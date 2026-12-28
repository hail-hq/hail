"""Unit tests for ``TwilioVerificationProvider``.

Twilio is mocked at the HTTP boundary (``responses``), and the requirement
data is Twilio's real Regulations response saved under ``fixtures/``.
"""

from __future__ import annotations

import json
from pathlib import Path
from urllib.parse import parse_qs

import pytest
import responses
from hailhq.core.providers.verification import (
    Address,
    DocumentInput,
    DocumentSlot,
    UnsupportedSubjectType,
    UploadedFile,
    get_verification_provider,
)
from hailhq.core.providers.verification import twilio as twilio_mod
from hailhq.core.providers.verification.base import (
    NOT_ACCEPTED,
    VALUE_NOT_ACCEPTED,
    DiscardRefused,
    Requirements,
    SubmitRefused,
    VerificationProviderError,
)
from hailhq.core.providers.verification.twilio import TwilioVerificationProvider
from twilio.base.exceptions import TwilioRestException

ACCOUNT_SID = "ACtest1234567890abcdef1234567890ab"
ORG = "11111111-2222-3333-4444-555555555555"
CONTACT = "ops@hail.test"
NUMBERS = "https://numbers.twilio.com/v2/RegulatoryCompliance"
UPLOAD = "https://numbers-upload.twilio.com/v2/RegulatoryCompliance/SupportingDocuments"
ADDRESSES = f"https://api.twilio.com/2010-04-01/Accounts/{ACCOUNT_SID}/Addresses.json"
FIXTURES = Path(__file__).parent / "fixtures"


def _regs(name: str) -> dict:
    return json.loads((FIXTURES / f"twilio-regulations-{name}.json").read_text())


def _empty_regs() -> dict:
    return {
        "results": [],
        "meta": {
            "page": 0,
            "page_size": 50,
            "first_page_url": NUMBERS + "/Regulations",
            "previous_page_url": None,
            "url": NUMBERS + "/Regulations",
            "next_page_url": None,
            "key": "results",
        },
    }


@pytest.fixture()
def provider() -> TwilioVerificationProvider:
    return TwilioVerificationProvider(account_sid=ACCOUNT_SID, auth_token="tok")


def _regs_response(name: str) -> None:
    responses.add(responses.GET, f"{NUMBERS}/Regulations", json=_regs(name), status=200)


PERSON_FIELDS = {
    "first_name": "Ada",
    "last_name": "Lovelace",
    "email": "ada@example.com",
    "phone_number": "+351911000000",
}
ADDRESS = Address(
    customer_name="Ada Lovelace",
    street="Rua Um 1",
    city="Lisboa",
    region="Lisboa",
    postal_code="1000-001",
    country_code="PT",
)


def _passport() -> dict[str, DocumentInput]:
    return {
        "proof_of_identity": DocumentInput(
            option="passport",
            file=UploadedFile(
                filename="ada-lovelace-passport.jpg",
                content_type="image/jpeg",
                data=b"\xff\xd8bytes",
            ),
        )
    }


# -- requirements ---------------------------------------------------------


@responses.activate
async def test_requirements_uk_mobile_person(provider) -> None:
    _regs_response("GB-mobile-individual")
    req = await provider.requirements("GB", "mobile", "person")

    assert req.required is True
    assert req.subject_type == "person"
    assert {f.name for f in req.fields} >= {
        "first_name",
        "last_name",
        "email",
        "phone_number",
    }
    email = next(f for f in req.fields if f.name == "email")
    assert email.kind == "email" and email.required
    assert next(f for f in req.fields if f.name == "comments").required is False

    identity, address_proof = req.documents
    assert identity.needs_input is True
    assert [o.key for o in identity.options] == [
        "government_issued_document",
        "passport",
    ]
    passport = identity.options[1]
    assert passport.file_required is True
    assert passport.fields == ()  # names are copied from the person, not asked again
    assert passport.copies == ("first_name", "last_name")
    assert address_proof.needs_input is False  # just the address the customer gave
    assert address_proof.options[0].file_required is False
    assert address_proof.options[0].needs_address is True
    assert req.address_required is True

    qs = parse_qs(responses.calls[0].request.url.split("?", 1)[1])
    assert qs["IsoCountry"] == ["GB"]
    assert qs["NumberType"] == ["mobile"]
    assert (
        req.version == (await provider.requirements("GB", "mobile", "person")).version
    )


@responses.activate
async def test_requirements_germany_business_needs_files_and_address(provider) -> None:
    _regs_response("DE-local-business")
    req = await provider.requirements("DE", "local", "business")

    assert len(req.documents) == 3
    assert all(o.file_required for s in req.documents for o in s.options)
    assert req.address_required is True
    # registration number is a subject field, so documents copy it
    proof = next(s for s in req.documents if "Registration" in s.label)
    assert "business_registration_number" in proof.options[0].copies


@responses.activate
async def test_requirements_none_needed(provider) -> None:
    responses.add(
        responses.GET, f"{NUMBERS}/Regulations", json=_empty_regs(), status=200
    )
    req = await provider.requirements("US", "local", "person")
    assert req.required is False
    assert req.fields == () and req.documents == ()


@responses.activate
async def test_requirements_unsupported_subject_type(provider) -> None:
    _regs_response("GB-mobile-business")  # only business is offered
    with pytest.raises(UnsupportedSubjectType) as excinfo:
        await provider.requirements("GB", "mobile", "person")
    assert excinfo.value.allowed == ("business",)


# -- create_draft ---------------------------------------------------------


def _register_draft_calls(evaluation: dict) -> None:
    responses.add(responses.POST, ADDRESSES, json={"sid": "AD" + "1" * 32}, status=201)
    responses.add(
        responses.POST, f"{NUMBERS}/EndUsers", json={"sid": "IT" + "1" * 32}, status=201
    )
    responses.add(
        responses.POST,
        f"{NUMBERS}/SupportingDocuments",
        json={"sid": "RD" + "1" * 32},
        status=201,
    )
    responses.add(responses.POST, UPLOAD, json={"sid": "RD" + "2" * 32}, status=201)
    responses.add(
        responses.POST, f"{NUMBERS}/Bundles", json={"sid": "BU" + "1" * 32}, status=201
    )
    responses.add(
        responses.POST,
        f"{NUMBERS}/Bundles/BU{'1' * 32}/ItemAssignments",
        json={"sid": "BV" + "1" * 32},
        status=201,
    )
    responses.add(
        responses.POST,
        f"{NUMBERS}/Bundles/BU{'1' * 32}/Evaluations",
        json=evaluation,
        status=201,
    )


async def _person_requirements(provider):
    _regs_response("GB-mobile-individual")
    req = await provider.requirements("GB", "mobile", "person")
    responses.reset()
    return req


@responses.activate
async def test_create_draft_reports_missing_input_without_calling_the_carrier(
    provider,
) -> None:
    req = await _person_requirements(provider)
    result = await provider.create_draft(
        organization_id=ORG,
        contact_email=CONTACT,
        requirements=req,
        fields={"first_name": "Ada"},
        address=None,
        documents={},
    )
    fields = {p.field for p in result.problems}
    assert {
        "last_name",
        "email",
        "phone_number",
        "proof_of_identity",
        "address",
    } <= fields
    assert result.refs == {}
    assert len(responses.calls) == 0


@responses.activate
async def test_create_draft_tolerates_a_slot_with_no_options(provider) -> None:
    req = await _person_requirements(provider)
    empty = DocumentSlot(name="extra", label="Extra", options=())
    req = req.model_copy(update={"documents": (*req.documents, empty)})
    result = await provider.create_draft(
        organization_id=ORG,
        contact_email=CONTACT,
        requirements=req,
        fields={},
        address=None,
        documents={},
    )
    assert result.problems
    assert "extra" not in {p.field for p in result.problems}


@responses.activate
async def test_create_draft_rejects_invalid_email_and_wrong_file_slot(provider) -> None:
    req = await _person_requirements(provider)
    result = await provider.create_draft(
        organization_id=ORG,
        contact_email=CONTACT,
        requirements=req,
        fields={**PERSON_FIELDS, "email": "not-an-email"},
        address=ADDRESS,
        documents={"proof_of_identity": DocumentInput(option="passport")},  # no file
    )
    fields = {p.field for p in result.problems}
    assert fields == {"email", "proof_of_identity"}
    assert len(responses.calls) == 0


@responses.activate
async def test_create_draft_happy_path(provider) -> None:
    req = await _person_requirements(provider)
    _register_draft_calls(
        {"sid": "EL" + "1" * 32, "status": "compliant", "results": []}
    )

    result = await provider.create_draft(
        organization_id=ORG,
        contact_email=CONTACT,
        requirements=req,
        fields=PERSON_FIELDS,
        address=ADDRESS,
        documents=_passport(),
    )

    assert result.problems == []
    assert result.refs["bundle_sid"] == "BU" + "1" * 32
    assert result.refs["end_user_sid"] == "IT" + "1" * 32
    assert result.refs["address_sid"] == "AD" + "1" * 32
    assert len(result.refs["document_sids"]) == 2

    by_url = {}
    for call in responses.calls:
        by_url.setdefault(call.request.url, []).append(call.request)

    upload = by_url[UPLOAD][0]
    assert b"document.jpg" in upload.body  # fixed name, not the customer's file name
    assert b"ada-lovelace" not in upload.body.replace(b"Lovelace", b"")
    attrs = json.loads(_form_value(upload.body, b"Attributes"))
    assert attrs == {"first_name": "Ada", "last_name": "Lovelace"}
    assert _form_value(upload.body, b"Type") == b"passport"

    doc_bodies = [parse_qs(r.body) for r in by_url[f"{NUMBERS}/SupportingDocuments"]]
    assert doc_bodies[0]["Type"] == ["individual_address"]
    assert json.loads(doc_bodies[0]["Attributes"][0]) == {
        "address_sids": ["AD" + "1" * 32]
    }

    end_user = parse_qs(by_url[f"{NUMBERS}/EndUsers"][0].body)
    assert end_user["Type"] == ["individual"]
    # the customer's email is a field that describes them, so it stays here
    assert json.loads(end_user["Attributes"][0]) == PERSON_FIELDS

    bundle = parse_qs(by_url[f"{NUMBERS}/Bundles"][0].body)
    assert bundle["IsoCountry"] == ["GB"]
    assert bundle["NumberType"] == ["mobile"]
    assert bundle["EndUserType"] == ["individual"]
    assert bundle["FriendlyName"] == [f"hail-{ORG}"]
    # notices go to the operator's contact address, never to the customer
    assert bundle["Email"] == [CONTACT]
    assert "ada@example.com" not in json.dumps(bundle)
    assignments = by_url[f"{NUMBERS}/Bundles/BU{'1' * 32}/ItemAssignments"]
    assert len(assignments) == 3  # end user + two documents


def _form_value(body: bytes, name: bytes) -> bytes:
    marker = b'name="' + name + b'"\r\n\r\n'
    start = body.index(marker) + len(marker)
    return body[start : body.index(b"\r\n--", start)]


@responses.activate
async def test_create_draft_carrier_problems_are_returned_and_draft_is_deleted(
    provider,
) -> None:
    req = await _person_requirements(provider)
    _register_draft_calls(
        {
            "sid": "EL" + "1" * 32,
            "status": "noncompliant",
            "results": [
                {
                    "requirement_friendly_name": "Proof of Identity",
                    "passed": False,
                    "invalid": [
                        {
                            "friendly_name": "First Name",
                            "object_field": "first_name",
                            "failure_reason": "Name does not match.",
                        }
                    ],
                }
            ],
        }
    )
    for path in (
        f"Bundles/BU{'1' * 32}",
        f"SupportingDocuments/RD{'1' * 32}",
        f"SupportingDocuments/RD{'2' * 32}",
        f"EndUsers/IT{'1' * 32}",
    ):
        responses.add(responses.DELETE, f"{NUMBERS}/{path}", status=204)
    responses.add(
        responses.DELETE,
        f"https://api.twilio.com/2010-04-01/Accounts/{ACCOUNT_SID}/Addresses/AD{'1' * 32}.json",
        status=204,
    )

    result = await provider.create_draft(
        organization_id=ORG,
        contact_email=CONTACT,
        requirements=req,
        fields=PERSON_FIELDS,
        address=ADDRESS,
        documents=_passport(),
    )

    assert result.refs == {}
    # The field stays; the carrier's prose is only in ``raw``.
    assert [(p.field, p.message, p.raw) for p in result.problems] == [
        ("proof_of_identity.first_name", VALUE_NOT_ACCEPTED, "Name does not match.")
    ]
    deletes = [c.request.url for c in responses.calls if c.request.method == "DELETE"]
    assert len(deletes) == 5  # bundle, two documents, end user, address


@responses.activate
async def test_create_draft_evaluation_400_becomes_a_problem(provider) -> None:
    req = await _person_requirements(provider)
    _register_draft_calls({})
    responses.replace(
        responses.POST,
        f"{NUMBERS}/Bundles/BU{'1' * 32}/Evaluations",
        json={"code": 22215, "message": "Bundle is missing items", "status": 400},
        status=400,
    )
    responses.add(
        responses.GET,
        f"{NUMBERS}/Bundles/BU{'1' * 32}",
        json={"sid": f"BU{'1' * 32}", "status": "draft"},
        status=200,
    )
    for path in (
        f"Bundles/BU{'1' * 32}",
        f"SupportingDocuments/RD{'1' * 32}",
        f"SupportingDocuments/RD{'2' * 32}",
        f"EndUsers/IT{'1' * 32}",
    ):
        responses.add(responses.DELETE, f"{NUMBERS}/{path}", status=204)
    responses.add(
        responses.DELETE,
        f"https://api.twilio.com/2010-04-01/Accounts/{ACCOUNT_SID}/Addresses/AD{'1' * 32}.json",
        status=204,
    )

    result = await provider.create_draft(
        organization_id=ORG,
        contact_email=CONTACT,
        requirements=req,
        fields=PERSON_FIELDS,
        address=ADDRESS,
        documents=_passport(),
    )

    assert result.refs == {}
    assert [(p.field, p.message, p.raw) for p in result.problems] == [
        ("", NOT_ACCEPTED, "Unable to create record: Bundle is missing items")
    ]
    deletes = [c.request.url for c in responses.calls if c.request.method == "DELETE"]
    assert len(deletes) == 5  # bundle, two documents, end user, address


@responses.activate
async def test_check_evaluation_400_becomes_a_problem(provider) -> None:
    responses.add(
        responses.POST,
        f"{NUMBERS}/Bundles/BU{'1' * 32}/Evaluations",
        json={"code": 22215, "message": "Bundle is missing items", "status": 400},
        status=400,
    )
    responses.add(
        responses.GET,
        f"{NUMBERS}/Bundles/BU{'1' * 32}",
        json={"sid": f"BU{'1' * 32}", "status": "draft"},
        status=200,
    )

    problems = await provider.check({"bundle_sid": f"BU{'1' * 32}"})

    assert [(p.field, p.message, p.raw) for p in problems] == [
        ("", NOT_ACCEPTED, "Unable to create record: Bundle is missing items")
    ]


@responses.activate
@pytest.mark.parametrize("bundle_status", ["pending-review", "provisionally-approved"])
async def test_check_evaluation_400_of_a_sent_bundle_is_no_problem(
    provider, bundle_status
) -> None:
    responses.add(
        responses.POST,
        f"{NUMBERS}/Bundles/BU{'1' * 32}/Evaluations",
        json={"code": 22215, "message": "Bundle is not in draft", "status": 400},
        status=400,
    )
    responses.add(
        responses.GET,
        f"{NUMBERS}/Bundles/BU{'1' * 32}",
        json={"sid": f"BU{'1' * 32}", "status": bundle_status},
        status=200,
    )

    assert await provider.check({"bundle_sid": f"BU{'1' * 32}"}) == []


@responses.activate
async def test_check_evaluation_500_raises(provider) -> None:
    responses.add(
        responses.POST,
        f"{NUMBERS}/Bundles/BU{'1' * 32}/Evaluations",
        json={"code": 20500, "message": "Internal error", "status": 500},
        status=500,
    )

    with pytest.raises(TwilioRestException):
        await provider.check({"bundle_sid": f"BU{'1' * 32}"})


@responses.activate
async def test_create_draft_carrier_400_becomes_a_problem(provider) -> None:
    req = await _person_requirements(provider)
    responses.add(responses.POST, ADDRESSES, json={"sid": "AD" + "1" * 32}, status=201)
    responses.add(
        responses.POST,
        f"{NUMBERS}/EndUsers",
        json={"code": 20001, "message": "Invalid attributes", "status": 400},
        status=400,
    )
    responses.add(
        responses.DELETE,
        f"https://api.twilio.com/2010-04-01/Accounts/{ACCOUNT_SID}/Addresses/AD{'1' * 32}.json",
        status=204,
    )
    result = await provider.create_draft(
        organization_id=ORG,
        contact_email=CONTACT,
        requirements=req,
        fields=PERSON_FIELDS,
        address=ADDRESS,
        documents=_passport(),
    )
    assert result.refs == {}
    assert len(result.problems) == 1 and result.problems[0].field == ""


# -- submit / status / handle / discard -----------------------------------

REFS = {
    "bundle_sid": "BU" + "1" * 32,
    "end_user_sid": "IT" + "1" * 32,
    "address_sid": "AD" + "1" * 32,
    "document_sids": ["RD" + "1" * 32],
}


@responses.activate
async def test_submit_sets_pending_review(provider) -> None:
    responses.add(
        responses.POST,
        f"{NUMBERS}/Bundles/{REFS['bundle_sid']}",
        json={"sid": REFS["bundle_sid"], "status": "pending-review"},
        status=200,
    )
    await provider.submit(REFS)
    assert parse_qs(responses.calls[0].request.body)["Status"] == ["pending-review"]


def _submit_400(bundle_status: str) -> None:
    url = f"{NUMBERS}/Bundles/{REFS['bundle_sid']}"
    responses.add(
        responses.POST, url, json={"message": "Bundle is not compliant"}, status=400
    )
    responses.add(
        responses.GET, url, json={"sid": REFS["bundle_sid"], "status": bundle_status}
    )


@responses.activate
async def test_submit_refused_by_twilio_is_final(provider) -> None:
    _submit_400("draft")
    with pytest.raises(SubmitRefused) as refused:
        await provider.submit(REFS)
    (problem,) = refused.value.problems
    assert problem.message == NOT_ACCEPTED
    assert "Bundle is not compliant" in (problem.raw or "")


@responses.activate
@pytest.mark.parametrize("bundle_status", ["pending-review", "twilio-approved"])
async def test_submit_of_a_bundle_already_sent_succeeds(provider, bundle_status):
    _submit_400(bundle_status)
    await provider.submit(REFS)


@responses.activate
@pytest.mark.parametrize(
    ("twilio_status", "state"),
    [
        ("draft", "draft"),
        ("pending-review", "pending"),
        ("in-review", "pending"),
        ("provisionally-approved", "pending"),
        ("twilio-approved", "approved"),
        ("twilio-rejected", "rejected"),
    ],
)
async def test_status_mapping(provider, twilio_status, state) -> None:
    responses.add(
        responses.GET,
        f"{NUMBERS}/Bundles/{REFS['bundle_sid']}",
        json={"sid": REFS["bundle_sid"], "status": twilio_status},
        status=200,
    )
    assert (await provider.status(REFS)).state == state


def _rejected_bundle(documents: dict, evaluation: list | None = None) -> None:
    responses.add(
        responses.GET,
        f"{NUMBERS}/Bundles/{REFS['bundle_sid']}",
        json={"sid": REFS["bundle_sid"], "status": "twilio-rejected"},
        status=200,
    )
    for sid, doc in documents.items():
        status = doc.pop("_status", 200)
        responses.add(
            responses.GET,
            f"{NUMBERS}/SupportingDocuments/{sid}",
            json={"sid": sid, **doc},
            status=status,
        )
    responses.add(
        responses.GET,
        f"{NUMBERS}/Bundles/{REFS['bundle_sid']}/Evaluations",
        json={
            "results": (
                [{"sid": "EL1", "status": "noncompliant", "results": evaluation}]
                if evaluation is not None
                else []
            ),
            "meta": {
                "page": 0,
                "page_size": 1,
                "first_page_url": "x",
                "previous_page_url": None,
                "url": "x",
                "next_page_url": None,
                "key": "results",
            },
        },
        status=200,
    )


@responses.activate
async def test_rejection_reads_the_documents_reason(provider) -> None:
    from hailhq.core.providers.verification.rejections import TWILIO_FIXES

    twilio_text = "The name on the document does not match."
    _rejected_bundle(
        {
            REFS["document_sids"][0]: {
                "status": "rejected",
                "failure_reason": twilio_text,
                "errors": [{"code": 18008}],
            }
        },
        evaluation=[],
    )
    status = await provider.status(REFS)
    assert status.state == "rejected"
    assert status.reason.startswith(TWILIO_FIXES[18008])
    assert status.raw_reason == f"18008: {twilio_text}"


@responses.activate
async def test_rejection_reads_the_evaluation(provider) -> None:
    _rejected_bundle(
        {REFS["document_sids"][0]: {"status": "approved"}},
        evaluation=[
            {
                "requirement_name": "individual_info",
                "passed": False,
                "error_code": None,
                "failure_reason": None,
                "invalid": [
                    {
                        "object_field": "first_name",
                        "error_code": 18999,
                        "failure_reason": "A brand new rule.",
                    }
                ],
            }
        ],
    )
    status = await provider.status(REFS)
    assert "The carrier said: A brand new rule." in status.reason
    assert status.raw_reason == "18999: A brand new rule."


@responses.activate
async def test_one_lost_document_keeps_the_others_reasons(provider) -> None:
    from hailhq.core.providers.verification.rejections import TWILIO_FIXES

    refs = {**REFS, "document_sids": ["RD" + "2" * 32, REFS["document_sids"][0]]}
    _rejected_bundle(
        {
            refs["document_sids"][0]: {"_status": 404},
            refs["document_sids"][1]: {
                "status": "rejected",
                "failure_reason": None,
                "errors": [{"code": 18003}],
            },
        },
        evaluation=[
            {"passed": True, "error_code": None, "failure_reason": "stale note"}
        ],
    )
    status = await provider.status(refs)
    assert status.reason.startswith(TWILIO_FIXES[18003])
    # A passed requirement is not a problem; a missing text is not "None".
    assert status.raw_reason == "18003"


@responses.activate
async def test_fixed_document_and_missing_item(provider) -> None:
    _rejected_bundle(
        {
            REFS["document_sids"][0]: {
                "status": "approved",
                "failure_reason": "Old reason from an earlier bundle.",
                "errors": [{"code": 18002}],
            }
        },
        evaluation=[
            {
                "passed": False,
                "requirement_friendly_name": "Proof of Address",
                "error_code": None,
                "failure_reason": None,
                "invalid": [],
            }
        ],
    )
    status = await provider.status(REFS)
    assert "Old reason" not in status.reason
    assert "The carrier said: Proof of Address is missing." in status.reason


@responses.activate
async def test_unknown_code_keeps_the_documents_text(provider) -> None:
    from hailhq.core.providers.verification.rejections import TWILIO_FIXES

    _rejected_bundle(
        {
            REFS["document_sids"][0]: {
                "status": "expired",
                "failure_reason": "Expired, and a new rule.",
                "errors": [{"code": 18003}, {"code": 18999}],
            }
        },
        evaluation=[],
    )
    status = await provider.status(REFS)
    assert status.reason.startswith(TWILIO_FIXES[18003])
    # Hail has no fix for 18999, so its text is shown, once.
    assert status.reason.count("Expired, and a new rule.") == 1
    assert status.raw_reason == "18003, 18999: Expired, and a new rule."


@responses.activate
async def test_rejection_without_a_reason_stays_generic(provider) -> None:
    from hailhq.core.providers.verification.base import DETAILS_REJECTED

    _rejected_bundle({REFS["document_sids"][0]: {"_status": 500}})
    status = await provider.status(REFS)
    assert status.state == "rejected"
    assert status.reason == DETAILS_REJECTED
    assert status.raw_reason is None


async def test_purchase_handle(provider) -> None:
    assert await provider.purchase_handle(REFS) == {
        "verification_id": REFS["bundle_sid"],
        "address_id": REFS["address_sid"],
    }
    assert await provider.purchase_handle({"bundle_sid": "BUx"}) == {
        "verification_id": "BUx",
        "address_id": None,
    }


@responses.activate
async def test_discard_raises_when_twilio_is_unreachable(provider) -> None:
    # Nothing is registered, so every call fails to connect: the caller
    # keeps the ids and tries again.
    with pytest.raises(VerificationProviderError) as raised:
        await provider.discard(REFS)
    assert not isinstance(raised.value, DiscardRefused)


@responses.activate
async def test_discard_counts_gone_as_done(provider) -> None:
    responses.add(
        responses.DELETE,
        f"{NUMBERS}/Bundles/{REFS['bundle_sid']}",
        status=404,
        json={"code": 20404, "message": "x", "status": 404},
    )
    await provider.discard({"bundle_sid": REFS["bundle_sid"]})


@pytest.mark.parametrize("status", [400, 403, 409])
@responses.activate
async def test_discard_raises_refused_on_a_refusal(provider, status) -> None:
    responses.add(
        responses.DELETE,
        f"{NUMBERS}/Bundles/{REFS['bundle_sid']}",
        status=status,
        json={"code": 20001, "message": "x", "status": status},
    )
    with pytest.raises(DiscardRefused):
        await provider.discard({"bundle_sid": REFS["bundle_sid"]})


def test_registry_returns_plugin_when_configured(monkeypatch) -> None:
    from hailhq.core.config import settings
    from hailhq.core.providers import verification as registry

    monkeypatch.setattr(registry, "_INSTANCES", {})
    monkeypatch.setattr(settings, "twilio_account_sid", ACCOUNT_SID)
    monkeypatch.setattr(settings, "twilio_auth_token", "tok")
    first = get_verification_provider("twilio")
    assert isinstance(first, TwilioVerificationProvider)
    assert get_verification_provider("twilio") is first  # built once
    assert get_verification_provider("nope") is None


def test_registry_none_without_credentials(monkeypatch) -> None:
    from hailhq.core.config import settings
    from hailhq.core.providers import verification as registry

    monkeypatch.setattr(registry, "_INSTANCES", {})
    monkeypatch.setattr(settings, "twilio_account_sid", "")
    monkeypatch.setattr(settings, "twilio_auth_token", "")
    assert get_verification_provider("twilio") is None


@responses.activate
async def test_choice_fields_become_options(provider) -> None:
    # GB business: fields whose constraint is a fixed alternation become a
    # select with our own labels and no carrier help text.
    _regs_response("GB-mobile-business")
    req = await provider.requirements("GB", "mobile", "business")
    by_name = {f.name: f for f in req.fields}
    identity = by_name["business_identity"]
    assert [o.key for o in identity.options] == [
        "DIRECT_CUSTOMER",
        "INDEPENDENT_SOFTWARE_VENDOR",
    ]
    assert identity.options[0].label == "We use the number ourselves"
    assert identity.help == ""
    assert [o.key for o in by_name["is_subassigned"].options] == ["YES", "NO"]
    assert by_name["business_registration_identifier"].options[-1].label == "Other"
    # A real regex stays a pattern with no options.
    assert by_name["email"].options is None and by_name["email"].pattern
    assert by_name["phone_number"].options is None
    assert by_name["phone_number"].kind == "phone"


@responses.activate
async def test_create_draft_merges_slots_of_one_document_type(provider) -> None:
    """South Africa: name and ID number both take a government-issued
    document. Twilio refuses to evaluate a bundle with two documents of one
    type, so the form asks once and one document carries both values."""
    _regs_response("ZA-mobile-individual")
    req = await provider.requirements("ZA", "mobile", "person")
    responses.reset()
    _register_draft_calls({"status": "compliant", "results": []})

    def file() -> UploadedFile:
        return UploadedFile(
            filename="passport.pdf", content_type="application/pdf", data=b"%PDF"
        )

    result = await provider.create_draft(
        organization_id=ORG,
        contact_email=CONTACT,
        requirements=req,
        fields={"first_name": "Ada", "last_name": "Lovelace", "nationality": "ZA"},
        address=ADDRESS,
        documents={
            "address_proof_info": DocumentInput(option="bank_statement", file=file()),
            "name_info": DocumentInput(
                option="government_issued_document",
                fields={"document_number": "9001015009087"},
                file=file(),
            ),
        },
    )

    assert result.problems == []
    uploads = [c.request.body for c in responses.calls if c.request.url == UPLOAD]
    types = sorted(_form_value(b, b"Type").decode() for b in uploads)
    assert types == ["bank_statement", "government_issued_document"]
    gov = next(b for b in uploads if b"government_issued_document" in b)
    assert json.loads(_form_value(gov, b"Attributes")) == {
        "first_name": "Ada",
        "last_name": "Lovelace",
        "document_number": "9001015009087",
    }
    assigned = [c for c in responses.calls if c.request.url.endswith("ItemAssignments")]
    assert len(assigned) == 3  # end user and the two documents


@responses.activate
async def test_create_draft_refuses_two_different_documents_of_one_type(
    provider, monkeypatch
) -> None:
    """Twilio takes one government-issued document per check: a second,
    different one is refused before anything is sent, not silently dropped.
    The form merges such slots; this covers a client that sends both."""
    monkeypatch.setattr(twilio_mod, "_one_slot_per_type", tuple)
    _regs_response("ZA-mobile-individual")
    req = await provider.requirements("ZA", "mobile", "person")
    responses.reset()

    def file(data: bytes) -> UploadedFile:
        return UploadedFile(
            filename="id.pdf", content_type="application/pdf", data=data
        )

    result = await provider.create_draft(
        organization_id=ORG,
        contact_email=CONTACT,
        requirements=req,
        fields={"first_name": "Ada", "last_name": "Lovelace", "nationality": "ZA"},
        address=ADDRESS,
        documents={
            "address_proof_info": DocumentInput(
                option="bank_statement", file=file(b"%PDF bank")
            ),
            "name_info": DocumentInput(
                option="government_issued_document", file=file(b"%PDF passport")
            ),
            "identity_doc_no_info": DocumentInput(
                option="government_issued_document",
                fields={"document_number": "9001015009087"},
                file=file(b"%PDF id card"),
            ),
        },
    )

    assert result.refs == {}
    assert [p.field for p in result.problems] == ["identity_doc_no_info"]
    assert len(responses.calls) == 0


@responses.activate
async def test_requirements_ask_once_for_slots_of_one_document_type(provider) -> None:
    _regs_response("ZA-mobile-individual")
    req = await provider.requirements("ZA", "mobile", "person")
    assert [s.name for s in req.documents] == ["address_proof_info", "name_info"]
    gov = req.documents[1]
    assert gov.label == "Government-issued photo ID"
    assert gov.help == (
        "Used for: Proof of Authorized Representative Name, Proof of Identity Number."
    )
    (option,) = gov.options
    assert [f.name for f in option.fields] == ["document_number"]
    assert option.copies == ("first_name", "last_name")
    assert [name for name, _ in gov.also] == ["name_info", "identity_doc_no_info"]
    # The public form has no trace of the merge.
    assert "also" not in json.dumps(req.model_dump(mode="json"))


@responses.activate
async def test_an_address_the_carrier_refuses_marks_the_address(provider) -> None:
    """A 400 on the address is a question about it. Nothing was made, so
    nothing is left to drop. Any other failure is the carrier being down."""
    req = await _person_requirements(provider)
    refused = {"status": 400, "code": 21628, "message": "carrier words"}
    responses.add(responses.POST, ADDRESSES, json=refused, status=400)
    result = await provider.create_draft(
        organization_id=ORG,
        contact_email=CONTACT,
        requirements=req,
        fields=PERSON_FIELDS,
        address=ADDRESS,
        documents=_passport(),
    )
    assert [p.field for p in result.problems] == ["address"]
    assert "carrier words" not in result.problems[0].message
    assert result.refs == {} and len(responses.calls) == 1


def test_a_blank_postal_code_is_refused_before_the_papers_are_paid() -> None:
    provider = TwilioVerificationProvider(client=object())
    req = Requirements(
        provider="twilio",
        country_code="PT",
        number_type="local",
        subject_type="person",
        required=True,
        address_required=True,
    )
    blank = ADDRESS.model_copy(update={"postal_code": ""})
    assert [p.field for p in provider.own_problems(req, blank, {})] == ["address"]
    # With a document that needs none, no address is fine.
    assert provider.own_problems(req, None, {}) == []
    assert provider.own_problems(req, ADDRESS, {}) == []
