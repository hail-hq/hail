"""``DidwwVerificationProvider`` against DIDWW's JSON:API (``responses``)."""

from __future__ import annotations

import json

import pytest
import responses
from hailhq.core.config import settings
from hailhq.core.providers.verification import (
    Address,
    DocumentInput,
    UnsupportedSubjectType,
    UploadedFile,
    get_verification_provider,
)
from hailhq.core.providers.verification import didww as verification_mod
from hailhq.core.providers.verification.base import (
    NOT_ACCEPTED,
    DiscardRefused,
    SubmitRefused,
    VerificationProviderError,
)
from hailhq.core.providers.verification.didww import DidwwVerificationProvider
from hailhq.core.providers.verification.forms import check_field, validate_input
from hailhq.core.providers.voice import didww as voice_mod
from responses import matchers

BASE = "https://sandbox-api.didww.com/v3"
ORG = "11111111-2222-3333-4444-555555555555"
COUNTRY_ID = "c0000000-0000-0000-0000-000000000001"
NATIONAL_ID = "t0000000-0000-0000-0000-000000000002"
REQ_ID = "r0000000-0000-0000-0000-000000000005"
PEM = (
    "-----BEGIN PUBLIC KEY-----\n"
    "MIIBIjANBgkqhkiG9w0BAQEFAAOCAQ8AMIIBCgKCAQEAu1SU1LfVLPHCozMxH2Mo\n"
    "4lgOEePzNm0tRgeLezV6ffAt0gunVTLw7onLRnrq0/IzW7yWR7QkrmBL7jTKEn5u\n"
    "+qKhbwKfBstIs+bMY2Zkp18gnTxKLxoS2tFczGkPLPgizskuemMghRniWaoLcyeh\n"
    "kd3qqGElvW/VDL5AaWTg0nLVkjRo9z+40RQzuVaE8AkAFmxZzow3x+VJYKdjykkJ\n"
    "0iT9wCS0DRTXu269V264Vf/3jvredZiKRkgwlL9xNAwxXFg0x/XFw005UWVRIkdg\n"
    "cKWTjpBP2dPwVZ4WWC+9aGVd+Gyn1o0CLelf4rEjGoXbAAEgAqeGUxrcIlbjXfbc\n"
    "mwIDAQAB\n"
    "-----END PUBLIC KEY-----"
)


@pytest.fixture(autouse=True)
def _configured(monkeypatch):
    monkeypatch.setattr(settings, "didww_api_key", "test-key")
    monkeypatch.setattr(settings, "didww_environment", "sandbox")
    voice_mod.lookup_ids.cache_clear()


@pytest.fixture()
def provider() -> DidwwVerificationProvider:
    return DidwwVerificationProvider()


def _static():
    responses.add(
        responses.GET,
        f"{BASE}/countries",
        json={
            "data": [
                {"id": COUNTRY_ID, "type": "countries", "attributes": {"iso": "PT"}}
            ]
        },
    )
    responses.add(
        responses.GET,
        f"{BASE}/did_group_types",
        json={
            "data": [
                {
                    "id": NATIONAL_ID,
                    "type": "did_group_types",
                    "attributes": {"name": "National"},
                }
            ]
        },
    )


def _requirement(
    *,
    identity_type="any",
    personal_qty=1,
    address_qty=1,
    service_description=False,
    area="country",
    personal_fields=("birth_date", "id_number"),
):
    responses.add(
        responses.GET,
        f"{BASE}/address_requirements",
        json={
            "data": [
                {
                    "id": REQ_ID,
                    "type": "address_requirements",
                    "attributes": {
                        "identity_type": identity_type,
                        "personal_area_level": "world_wide",
                        "business_area_level": "world_wide",
                        "address_area_level": area,
                        "personal_proof_qty": personal_qty,
                        "business_proof_qty": 1,
                        "address_proof_qty": address_qty,
                        "personal_mandatory_fields": list(personal_fields),
                        "business_mandatory_fields": ["company_reg_number"],
                        "service_description_required": service_description,
                        "restriction_message": "Local presence required.",
                    },
                    "relationships": {
                        "personal_proof_types": {
                            "data": [{"id": "pt-passport", "type": "proof_types"}]
                        },
                        "business_proof_types": {
                            "data": [{"id": "pt-reg", "type": "proof_types"}]
                        },
                        "address_proof_types": {
                            "data": [{"id": "pt-bill", "type": "proof_types"}]
                        },
                    },
                }
            ],
            "included": [
                {
                    "id": "pt-passport",
                    "type": "proof_types",
                    "attributes": {"name": "Passport", "entity_type": "Personal"},
                },
                {
                    "id": "pt-reg",
                    "type": "proof_types",
                    "attributes": {
                        "name": "Company registration",
                        "entity_type": "Business",
                    },
                },
                {
                    "id": "pt-bill",
                    "type": "proof_types",
                    "attributes": {"name": "Utility bill", "entity_type": "Address"},
                },
            ],
        },
    )


@responses.activate
async def test_requirements_person(provider):
    _static()
    _requirement(service_description=True)
    req = await provider.requirements("PT", "national", "person")
    assert req.required is True and req.provider == "didww"
    assert [f.name for f in req.fields] == [
        "first_name",
        "last_name",
        "birth_date",
        "id_number",
        "service_description",
    ]
    assert [s.name for s in req.documents] == ["identity_proof_1", "address_proof_1"]
    assert req.documents[0].options[0].key == "pt-passport"
    assert req.documents[0].options[0].label == "Passport"
    assert req.documents[1].options[0].needs_address is True
    assert req.address_required is True
    assert req.subject_types == ("business", "person")
    url = responses.calls[2].request.url
    assert (
        f"filter%5Bcountry.id%5D={COUNTRY_ID}" in url
        and f"filter%5Bdid_group_type.id%5D={NATIONAL_ID}" in url
    )


@responses.activate
async def test_requirements_business(provider):
    _static()
    _requirement()
    req = await provider.requirements("PT", "national", "business")
    assert [f.name for f in req.fields] == ["company_name", "company_reg_number"]
    assert req.documents[0].options[0].key == "pt-reg"


@responses.activate
async def test_requirements_rejects_disallowed_subject(provider):
    _static()
    _requirement(identity_type="business")
    with pytest.raises(UnsupportedSubjectType) as exc:
        await provider.requirements("PT", "national", "person")
    assert exc.value.allowed == ("business",)


@responses.activate
async def test_requirements_none_needed(provider):
    _static()
    responses.add(
        responses.GET, f"{BASE}/address_requirements", json={"data": [], "included": []}
    )
    req = await provider.requirements("PT", "national", "person")
    assert req.required is False and req.fields == () and req.documents == ()


def _draft_endpoints(*, validation_status=201, validation_body=None):
    responses.add(responses.GET, f"{BASE}/identities", json={"data": []})
    responses.add(
        responses.POST,
        f"{BASE}/identities",
        status=201,
        json={"data": {"id": "id-1", "type": "identities"}},
    )
    responses.add(
        responses.POST,
        f"{BASE}/addresses",
        status=201,
        json={"data": {"id": "addr-1", "type": "addresses"}},
    )
    responses.add(
        responses.GET,
        f"{BASE}/public_keys",
        json={
            "data": [
                {"id": "k1", "type": "public_keys", "attributes": {"key": PEM}},
                {"id": "k2", "type": "public_keys", "attributes": {"key": PEM}},
            ]
        },
    )
    responses.add(
        responses.POST,
        f"{BASE}/encrypted_files",
        status=201,
        json={"data": {"id": "file-1", "type": "encrypted_files"}},
    )
    responses.add(
        responses.POST,
        f"{BASE}/encrypted_files",
        status=201,
        json={"data": {"id": "file-2", "type": "encrypted_files"}},
    )
    responses.add(
        responses.POST,
        f"{BASE}/proofs",
        status=201,
        json={"data": {"id": "proof-1", "type": "proofs"}},
    )
    responses.add(
        responses.POST,
        f"{BASE}/proofs",
        status=201,
        json={"data": {"id": "proof-2", "type": "proofs"}},
    )
    responses.add(
        responses.POST,
        f"{BASE}/address_requirement_validations",
        status=validation_status,
        json=validation_body
        or {"data": {"id": "val-1", "type": "address_requirement_validations"}},
    )


def _inputs():
    fields = {
        "first_name": "Ana",
        "last_name": "Silva",
        "birth_date": "1990-01-02",
        "id_number": "12345678",
        "service_description": "Support line",
    }
    address = Address(
        customer_name="Ana Silva",
        street="Rua A 1",
        city="Lisboa",
        region="Lisboa",
        postal_code="1000-001",
        country_code="PT",
    )
    pdf = UploadedFile(
        filename="passport.pdf", content_type="application/pdf", data=b"%PDF-1.4 test"
    )
    documents = {
        "identity_proof_1": DocumentInput(option="pt-passport", file=pdf),
        "address_proof_1": DocumentInput(option="pt-bill", file=pdf),
    }
    return fields, address, documents


@responses.activate
async def test_create_draft_happy_path(provider):
    _static()
    _requirement(service_description=True)
    req = await provider.requirements("PT", "national", "person")
    _draft_endpoints()
    fields, address, documents = _inputs()
    result = await provider.create_draft(
        organization_id=ORG,
        contact_email="ops@hail.test",
        requirements=req,
        fields=fields,
        address=address,
        documents=documents,
    )
    assert result.problems == []
    assert result.refs == {
        "organization_id": ORG,
        "identity_id": "id-1",
        "identity_created": True,
        "address_id": "addr-1",
        "proof_ids": ["proof-1", "proof-2"],
        "file_ids": ["file-1", "file-2"],
        "requirement_id": REQ_ID,
        "country_code": "PT",
        "number_type": "national",
    }
    bodies = {
        c.request.url.split("/v3/")[1].split("?")[0]: c.request for c in responses.calls
    }
    identity = json.loads(bodies["identities"].body)["data"]
    assert identity["attributes"]["identity_type"] == "personal"
    assert identity["attributes"]["first_name"] == "Ana"
    assert identity["attributes"]["external_reference_id"] == f"hail-{ORG}"
    assert identity["attributes"]["contact_email"] == "ops@hail.test"
    assert identity["relationships"]["country"]["data"] == {
        "id": COUNTRY_ID,
        "type": "countries",
    }
    addr = json.loads(bodies["addresses"].body)["data"]
    assert addr["attributes"] == {
        "address": "Rua A 1",
        "city_name": "Lisboa",
        "postal_code": "1000-001",
        "description": "Support line",
        "external_reference_id": f"hail-draft:{ORG}:PT:national",
    }
    assert addr["relationships"]["identity"]["data"] == {
        "id": "id-1",
        "type": "identities",
    }
    upload = next(
        c.request for c in responses.calls if c.request.url.endswith("/encrypted_files")
    )
    assert b"document.pdf" in upload.body and b"%PDF-1.4 test" not in upload.body
    proofs = [
        json.loads(c.request.body)["data"]
        for c in responses.calls
        if c.request.url.endswith("/proofs")
    ]
    assert proofs[0]["relationships"]["entity"]["data"] == {
        "id": "id-1",
        "type": "identities",
    }
    assert proofs[0]["relationships"]["proof_type"]["data"] == {
        "id": "pt-passport",
        "type": "proof_types",
    }
    assert proofs[1]["relationships"]["entity"]["data"] == {
        "id": "addr-1",
        "type": "addresses",
    }
    validation = json.loads(bodies["address_requirement_validations"].body)["data"][
        "relationships"
    ]
    assert validation["address_requirement"]["data"]["id"] == REQ_ID


@responses.activate
async def test_create_draft_sends_mandatory_field_hail_has_no_label_for(provider):
    """DIDWW names a mandatory field Hail does not list. The form shows it,
    so the identity must carry it. A field DIDWW did not ask for is dropped."""
    _static()
    _requirement(personal_fields=("birth_date", "description"))
    req = await provider.requirements("PT", "national", "person")
    assert "description" in [f.name for f in req.fields]
    _draft_endpoints()
    fields, address, documents = _inputs()
    fields = {**fields, "description": "Freelancer", "not_asked": "x"}
    result = await provider.create_draft(
        organization_id=ORG,
        contact_email="ops@hail.test",
        requirements=req,
        fields=fields,
        address=address,
        documents=documents,
    )
    assert result.problems == []
    sent = next(
        json.loads(c.request.body)["data"]["attributes"]
        for c in responses.calls
        if c.request.method == "POST" and c.request.url.endswith("/identities")
    )
    assert sent["description"] == "Freelancer"
    assert "not_asked" not in sent
    assert "service_description" not in sent


@responses.activate
async def test_country_and_contact_email_are_never_asked(provider):
    """The country is a link the identity always has, and the email is the
    workspace's. A form filled before they went away sends neither."""
    _static()
    _requirement(personal_fields=("country", "contact_email", "birth_date"))
    req = await provider.requirements("PT", "national", "person")
    assert [f.name for f in req.fields] == ["first_name", "last_name", "birth_date"]
    _draft_endpoints()
    fields, address, documents = _inputs()
    result = await provider.create_draft(
        organization_id=ORG,
        contact_email="ops@hail.test",
        requirements=req,
        fields={**fields, "country": "PRT"},
        address=address,
        documents=documents,
    )
    assert result.problems == []
    identity = _posted("identities")
    assert "country" not in identity["attributes"]
    assert identity["attributes"]["contact_email"] == "ops@hail.test"
    assert identity["relationships"]["country"]["data"]["id"] == COUNTRY_ID


@responses.activate
async def test_country_of_birth_is_a_choice_sent_as_a_link(provider, monkeypatch):
    names = (("CA", "Canada"), ("PT", "Portugal"))
    monkeypatch.setattr(verification_mod, "country_names", lambda: names)
    _static()
    _requirement(personal_fields=("birth_country",))
    req = await provider.requirements("PT", "national", "person")
    box = next(f for f in req.fields if f.name == "birth_country")
    assert [(o.key, o.label) for o in box.options] == list(names)
    # Refused before anyone pays, not by the carrier after.
    [problem] = check_field(box, "Portugal", "birth_country")
    assert problem.message == "Country of birth is not one of the choices."
    assert check_field(box, "PT", "birth_country") == []
    _draft_endpoints()
    fields, address, documents = _inputs()
    result = await provider.create_draft(
        organization_id=ORG,
        contact_email="ops@hail.test",
        requirements=req,
        fields={**fields, "birth_country": "PT"},
        address=address,
        documents=documents,
    )
    assert result.problems == []
    identity = _posted("identities")
    assert "birth_country" not in identity["attributes"]
    assert identity["relationships"]["birth_country"]["data"] == {
        "id": COUNTRY_ID,
        "type": "countries",
    }


def _posted(kind: str) -> dict:
    return next(
        json.loads(c.request.body)["data"]
        for c in responses.calls
        if c.request.method == "POST" and c.request.url.endswith(f"/{kind}")
    )


@responses.activate
async def test_create_draft_validation_failure_discards_everything(provider):
    _static()
    _requirement()
    req = await provider.requirements("PT", "national", "person")
    _draft_endpoints(
        validation_status=422,
        validation_body={
            "errors": [
                {
                    "title": "Address in Portugal required",
                    "detail": "Address in Portugal required",
                    "source": {"pointer": "/data"},
                }
            ]
        },
    )
    for path in (
        "proofs/proof-1",
        "proofs/proof-2",
        "encrypted_files/file-1",
        "encrypted_files/file-2",
        "addresses/addr-1",
        "identities/id-1",
    ):
        responses.add(responses.DELETE, f"{BASE}/{path}", status=204)
    responses.add(responses.GET, f"{BASE}/addresses", json={"data": []})
    fields, address, documents = _inputs()
    result = await provider.create_draft(
        organization_id=ORG,
        contact_email="ops@hail.test",
        requirements=req,
        fields=fields,
        address=address,
        documents=documents,
    )
    assert result.refs == {}
    assert [p.message for p in result.problems] == [NOT_ACCEPTED]
    assert [p.raw for p in result.problems] == ["Address in Portugal required"]
    deleted = [
        c.request.url.split("/v3/")[1]
        for c in responses.calls
        if c.request.method == "DELETE"
    ]
    assert deleted == [
        "proofs/proof-1",
        "proofs/proof-2",
        "encrypted_files/file-1",
        "encrypted_files/file-2",
        "addresses/addr-1",
        "identities/id-1",
    ]


@responses.activate
async def test_create_draft_reuses_existing_identity(provider):
    _static()
    _requirement()
    req = await provider.requirements("PT", "national", "person")
    responses.add(
        responses.GET,
        f"{BASE}/identities",
        json={
            "data": [
                {
                    "id": "id-old",
                    "type": "identities",
                    "attributes": {
                        "external_reference_id": f"hail-{ORG}",
                        "identity_type": "personal",
                        "first_name": "Ana",
                        "last_name": "Silva",
                        "birth_date": "1990-01-02",
                        "id_number": "12345678",
                    },
                    "relationships": {
                        "country": {"data": {"id": COUNTRY_ID, "type": "countries"}}
                    },
                }
            ]
        },
    )
    responses.add(
        responses.POST,
        f"{BASE}/addresses",
        status=201,
        json={"data": {"id": "addr-1", "type": "addresses"}},
    )
    responses.add(
        responses.GET,
        f"{BASE}/public_keys",
        json={
            "data": [
                {"id": "k1", "type": "public_keys", "attributes": {"key": PEM}},
                {"id": "k2", "type": "public_keys", "attributes": {"key": PEM}},
            ]
        },
    )
    responses.add(
        responses.POST,
        f"{BASE}/encrypted_files",
        status=201,
        json={"data": {"id": "file-1", "type": "encrypted_files"}},
    )
    responses.add(
        responses.POST,
        f"{BASE}/encrypted_files",
        status=201,
        json={"data": {"id": "file-2", "type": "encrypted_files"}},
    )
    responses.add(
        responses.POST,
        f"{BASE}/proofs",
        status=201,
        json={"data": {"id": "proof-1", "type": "proofs"}},
    )
    responses.add(
        responses.POST,
        f"{BASE}/proofs",
        status=201,
        json={"data": {"id": "proof-2", "type": "proofs"}},
    )
    responses.add(
        responses.POST,
        f"{BASE}/address_requirement_validations",
        status=201,
        json={"data": {"id": "val-1", "type": "address_requirement_validations"}},
    )
    fields, address, documents = _inputs()
    result = await provider.create_draft(
        organization_id=ORG,
        contact_email="ops@hail.test",
        requirements=req,
        fields=fields,
        address=address,
        documents=documents,
    )
    assert (
        result.refs["identity_id"] == "id-old"
        and result.refs["identity_created"] is False
    )
    assert not any(
        c.request.method == "POST" and c.request.url.endswith("/identities")
        for c in responses.calls
    )


@responses.activate
async def test_create_draft_creates_new_identity_when_details_differ(provider):
    _static()
    _requirement()
    req = await provider.requirements("PT", "national", "person")
    responses.add(
        responses.GET,
        f"{BASE}/identities",
        json={
            "data": [
                {
                    "id": "id-old",
                    "type": "identities",
                    "attributes": {
                        "external_reference_id": f"hail-{ORG}",
                        "identity_type": "personal",
                        "first_name": "Bruno",
                        "last_name": "Silva",
                        "birth_date": "1990-01-02",
                        "id_number": "12345678",
                    },
                    "relationships": {
                        "country": {"data": {"id": COUNTRY_ID, "type": "countries"}}
                    },
                }
            ]
        },
    )
    responses.add(
        responses.POST,
        f"{BASE}/identities",
        status=201,
        json={"data": {"id": "id-new", "type": "identities"}},
    )
    responses.add(
        responses.POST,
        f"{BASE}/addresses",
        status=201,
        json={"data": {"id": "addr-1", "type": "addresses"}},
    )
    responses.add(
        responses.GET,
        f"{BASE}/public_keys",
        json={
            "data": [
                {"id": "k1", "type": "public_keys", "attributes": {"key": PEM}},
                {"id": "k2", "type": "public_keys", "attributes": {"key": PEM}},
            ]
        },
    )
    responses.add(
        responses.POST,
        f"{BASE}/encrypted_files",
        status=201,
        json={"data": {"id": "file-1", "type": "encrypted_files"}},
    )
    responses.add(
        responses.POST,
        f"{BASE}/encrypted_files",
        status=201,
        json={"data": {"id": "file-2", "type": "encrypted_files"}},
    )
    responses.add(
        responses.POST,
        f"{BASE}/proofs",
        status=201,
        json={"data": {"id": "proof-1", "type": "proofs"}},
    )
    responses.add(
        responses.POST,
        f"{BASE}/proofs",
        status=201,
        json={"data": {"id": "proof-2", "type": "proofs"}},
    )
    responses.add(
        responses.POST,
        f"{BASE}/address_requirement_validations",
        status=201,
        json={"data": {"id": "val-1", "type": "address_requirement_validations"}},
    )
    fields, address, documents = _inputs()  # first_name: "Ana", not "Bruno"
    result = await provider.create_draft(
        organization_id=ORG,
        contact_email="ops@hail.test",
        requirements=req,
        fields=fields,
        address=address,
        documents=documents,
    )
    assert (
        result.refs["identity_id"] == "id-new"
        and result.refs["identity_created"] is True
    )
    assert any(
        c.request.method == "POST" and c.request.url.endswith("/identities")
        for c in responses.calls
    )


@responses.activate
async def test_create_draft_rejects_unknown_document_option_before_any_write(provider):
    _static()
    _requirement()
    req = await provider.requirements("PT", "national", "person")
    fields, address, documents = _inputs()
    documents["identity_proof_1"] = DocumentInput(
        option="not-a-real-option", file=documents["identity_proof_1"].file
    )
    calls_before = len(responses.calls)
    result = await provider.create_draft(
        organization_id=ORG,
        contact_email="ops@hail.test",
        requirements=req,
        fields=fields,
        address=address,
        documents=documents,
    )
    assert result.refs == {}
    assert [p.message for p in result.problems] == [
        "Pick one of the offered document types."
    ]
    assert len(responses.calls) == calls_before


@responses.activate
async def test_submit_stamps_approved_reference(provider):
    responses.add(
        responses.PATCH,
        f"{BASE}/addresses/addr-1",
        json={"data": {"id": "addr-1", "type": "addresses"}},
    )
    await provider.submit(
        {
            "address_id": "addr-1",
            "organization_id": ORG,
            "country_code": "PT",
            "number_type": "national",
        }
    )
    sent = json.loads(responses.calls[0].request.body)["data"]
    assert sent == {
        "id": "addr-1",
        "type": "addresses",
        "attributes": {"external_reference_id": f"hail:{ORG}:PT:national"},
    }


@responses.activate
async def test_submit_refused_by_didww_is_final(provider):
    responses.add(
        responses.PATCH,
        f"{BASE}/addresses/addr-1",
        status=422,
        json={"errors": [{"title": "Address is not valid"}]},
    )
    with pytest.raises(SubmitRefused) as refused:
        await provider.submit(
            {
                "address_id": "addr-1",
                "organization_id": ORG,
                "country_code": "PT",
                "number_type": "national",
            }
        )
    assert [p.raw for p in refused.value.problems] == ["Address is not valid"]


@responses.activate
@pytest.mark.parametrize(
    ("ref", "state"),
    [
        (f"hail:{ORG}:PT:national", "approved"),
        (f"hail-draft:{ORG}:PT:national", "draft"),
        (f"hail-rejected:{ORG}:PT:national", "rejected"),
    ],
)
async def test_status_reads_reference(provider, ref, state):
    responses.add(
        responses.GET,
        f"{BASE}/addresses/addr-1",
        json={
            "data": {
                "id": "addr-1",
                "type": "addresses",
                "attributes": {"external_reference_id": ref},
            }
        },
    )
    assert (await provider.status({"address_id": "addr-1"})).state == state


async def test_purchase_handle(provider):
    assert await provider.purchase_handle(
        {"identity_id": "id-1", "address_id": "addr-1", "proof_ids": []}
    ) == {"verification_id": "addr-1", "address_id": "addr-1"}


@responses.activate
async def test_check_reruns_validation(provider):
    responses.add(
        responses.POST,
        f"{BASE}/address_requirement_validations",
        status=422,
        json={
            "errors": [
                {
                    "title": "Identity id number missing",
                    "detail": "Identity id number missing",
                }
            ]
        },
    )
    problems = await provider.check(
        {"identity_id": "id-1", "address_id": "addr-1", "requirement_id": REQ_ID}
    )
    assert [p.message for p in problems] == [NOT_ACCEPTED]
    assert [p.raw for p in problems] == ["Identity id number missing"]


@responses.activate
async def test_discard_keeps_reused_identity(provider):
    for path in ("proofs/proof-1", "encrypted_files/file-1", "addresses/addr-1"):
        responses.add(responses.DELETE, f"{BASE}/{path}", status=204)
    await provider.discard(
        {
            "identity_id": "id-old",
            "identity_created": False,
            "address_id": "addr-1",
            "proof_ids": ["proof-1"],
            "file_ids": ["file-1"],
        }
    )
    deleted = [
        c.request.url.split("/v3/")[1]
        for c in responses.calls
        if c.request.method == "DELETE"
    ]
    assert deleted == ["proofs/proof-1", "encrypted_files/file-1", "addresses/addr-1"]


def _created_refs():
    return {
        "identity_id": "id-1",
        "identity_created": True,
        "address_id": "addr-1",
        "proof_ids": ["proof-1"],
        "file_ids": ["file-1"],
    }


def _deleted():
    return [
        c.request.url.split("/v3/")[1]
        for c in responses.calls
        if c.request.method == "DELETE"
    ]


@responses.activate
async def test_discard_keeps_created_identity_another_address_uses(provider):
    """A later registration reused this identity. Dismissing the older draft
    must not delete it."""
    for path in ("proofs/proof-1", "encrypted_files/file-1", "addresses/addr-1"):
        responses.add(responses.DELETE, f"{BASE}/{path}", status=204)
    responses.add(
        responses.GET,
        f"{BASE}/addresses",
        json={"data": [{"id": "addr-2", "type": "addresses", "attributes": {}}]},
    )
    await provider.discard(_created_refs())
    assert _deleted() == [
        "proofs/proof-1",
        "encrypted_files/file-1",
        "addresses/addr-1",
    ]
    lookup = next(c.request.url for c in responses.calls if c.request.method == "GET")
    assert "filter%5Bidentity.id%5D=id-1" in lookup


@responses.activate
async def test_discard_deletes_created_identity_nothing_else_uses(provider):
    for path in (
        "proofs/proof-1",
        "encrypted_files/file-1",
        "addresses/addr-1",
        "identities/id-1",
    ):
        responses.add(responses.DELETE, f"{BASE}/{path}", status=204)
    responses.add(responses.GET, f"{BASE}/addresses", json={"data": []})
    await provider.discard(_created_refs())
    assert _deleted()[-1] == "identities/id-1"


@responses.activate
async def test_discard_keeps_identity_and_raises_when_the_lookup_fails(provider):
    """The caller keeps the ids and tries again, so the identity is not lost."""
    for path in ("proofs/proof-1", "encrypted_files/file-1", "addresses/addr-1"):
        responses.add(responses.DELETE, f"{BASE}/{path}", status=204)
    responses.add(
        responses.GET,
        f"{BASE}/addresses",
        status=500,
        json={"errors": [{"title": "x"}]},
    )
    with pytest.raises(VerificationProviderError):
        await provider.discard(_created_refs())
    assert "identities/id-1" not in _deleted()


@responses.activate
async def test_discard_runs_every_step_then_raises_on_an_outage(provider):
    responses.add(
        responses.DELETE,
        f"{BASE}/proofs/proof-1",
        status=503,
        json={"errors": [{"title": "x"}]},
    )
    for path in ("encrypted_files/file-1", "addresses/addr-1"):
        responses.add(responses.DELETE, f"{BASE}/{path}", status=204)
    with pytest.raises(VerificationProviderError):
        await provider.discard({**_created_refs(), "identity_created": False})
    assert _deleted() == [
        "proofs/proof-1",
        "encrypted_files/file-1",
        "addresses/addr-1",
    ]


@responses.activate
async def test_discard_counts_gone_as_done(provider):
    responses.add(
        responses.DELETE,
        f"{BASE}/addresses/addr-1",
        status=404,
        json={"errors": [{"title": "x"}]},
    )
    await provider.discard({"address_id": "addr-1"})
    assert _deleted() == ["addresses/addr-1"]


@pytest.mark.parametrize("status", [403, 409, 422])
@responses.activate
async def test_discard_raises_refused_on_a_refusal(provider, status):
    """The carrier still holds the address: the caller keeps the ids."""
    responses.add(
        responses.DELETE,
        f"{BASE}/addresses/addr-1",
        status=status,
        json={"errors": [{"title": "x"}]},
    )
    with pytest.raises(DiscardRefused):
        await provider.discard({"address_id": "addr-1"})


def test_registered_when_configured():
    assert isinstance(get_verification_provider("didww"), DidwwVerificationProvider)


def test_not_registered_without_key(monkeypatch):
    from hailhq.core.providers.verification import _INSTANCES

    monkeypatch.setattr(settings, "didww_api_key", "")
    _INSTANCES.pop(("didww", "number"), None)
    assert get_verification_provider("didww") is None


def test_not_registered_with_bad_environment(monkeypatch):
    from hailhq.core.providers.verification import _INSTANCES

    monkeypatch.setattr(settings, "didww_api_key", "test-key")
    monkeypatch.setattr(settings, "didww_environment", "staging")
    _INSTANCES.pop(("didww", "number"), None)
    assert get_verification_provider("didww") is None


ES_ID = "c0000000-0000-0000-0000-000000000009"


def _countries_by_iso():
    """``responses`` ignores query strings by default; match on ``filter[iso]``
    so each country gets its own id."""
    for iso, cid in (("PT", COUNTRY_ID), ("ES", ES_ID)):
        responses.add(
            responses.GET,
            f"{BASE}/countries",
            match=[matchers.query_param_matcher({"filter[iso]": iso})],
            json={"data": [{"id": cid, "type": "countries", "attributes": {}}]},
        )
    responses.add(
        responses.GET,
        f"{BASE}/countries",
        match=[matchers.query_param_matcher({"filter[iso]": "ZZ"})],
        json={"data": []},
    )
    responses.add(
        responses.GET,
        f"{BASE}/did_group_types",
        json={
            "data": [
                {
                    "id": NATIONAL_ID,
                    "type": "did_group_types",
                    "attributes": {"name": "National"},
                }
            ]
        },
    )


def _foreign_inputs(country: str):
    fields, address, documents = _inputs()
    return fields, address.model_copy(update={"country_code": country}), documents


@responses.activate
async def test_create_draft_world_wide_accepts_foreign_address(provider):
    _countries_by_iso()
    _requirement(area="world_wide")
    req = await provider.requirements("PT", "national", "person")
    _draft_endpoints()
    fields, address, documents = _foreign_inputs("ES")
    result = await provider.create_draft(
        organization_id=ORG,
        contact_email="ops@hail.test",
        requirements=req,
        fields=fields,
        address=address,
        documents=documents,
    )
    assert result.problems == []
    posted = {
        c.request.url.split("/v3/")[1]: json.loads(c.request.body)["data"]
        for c in responses.calls
        if c.request.method == "POST"
        and c.request.url.split("/v3/")[1] in ("addresses", "identities")
    }
    assert posted["addresses"]["relationships"]["country"]["data"] == {
        "id": ES_ID,
        "type": "countries",
    }
    # The identity stays in the number's country.
    assert posted["identities"]["relationships"]["country"]["data"]["id"] == (
        COUNTRY_ID
    )


@responses.activate
async def test_create_draft_country_level_rejects_foreign_address(provider):
    _countries_by_iso()
    _requirement(area="country")
    req = await provider.requirements("PT", "national", "person")
    fields, address, documents = _foreign_inputs("ES")
    # Also found with no draft, for a form saved before it is paid.
    assert [p.message for p in provider.own_problems(req, address, documents)] == [
        "The address must be in PT."
    ]
    result = await provider.create_draft(
        organization_id=ORG,
        contact_email="ops@hail.test",
        requirements=req,
        fields=fields,
        address=address,
        documents=documents,
    )
    assert result.refs == {}
    assert [(p.field, p.message) for p in result.problems] == [
        ("address", "The address must be in PT.")
    ]
    assert all(c.request.method == "GET" for c in responses.calls)
    assert not any("/identities" in c.request.url for c in responses.calls)


@responses.activate
async def test_create_draft_unknown_address_country(provider):
    _countries_by_iso()
    _requirement(area="world_wide")
    req = await provider.requirements("PT", "national", "person")
    fields, address, documents = _foreign_inputs("ZZ")
    result = await provider.create_draft(
        organization_id=ORG,
        contact_email="ops@hail.test",
        requirements=req,
        fields=fields,
        address=address,
        documents=documents,
    )
    assert [(p.field, p.message) for p in result.problems] == [
        ("address", "This country is not known to the carrier.")
    ]
    assert all(c.request.method == "GET" for c in responses.calls)


def _group_requirement(req_id, identity_type):
    return {
        "id": req_id,
        "type": "address_requirements",
        "attributes": {
            "identity_type": identity_type,
            "personal_proof_qty": 1,
            "business_proof_qty": 1,
            "address_proof_qty": 0,
            "personal_mandatory_fields": [],
            "business_mandatory_fields": [],
        },
        "relationships": {},
    }


@responses.activate
async def test_requirements_per_group_one_per_requirement(provider):
    _static()
    responses.add(
        responses.GET,
        f"{BASE}/address_requirements",
        json={
            "data": [
                _group_requirement("r1", "any"),
                _group_requirement("r2", "business"),
            ],
            "included": [],
        },
    )
    got = await provider.requirements_per_group("PT", "national", "person")
    assert len(got) == 1  # the business-only group is left out
    both = await provider.requirements_per_group("PT", "national", "business")
    assert len(both) == 2


@responses.activate
async def test_requirements_per_group_none_accepts_subject(provider):
    _static()
    responses.add(
        responses.GET,
        f"{BASE}/address_requirements",
        json={"data": [_group_requirement("r2", "business")], "included": []},
    )
    with pytest.raises(UnsupportedSubjectType):
        await provider.requirements_per_group("PT", "national", "person")


@responses.activate
async def test_requirements_null_mandatory_fields(provider):
    _static()
    req = _group_requirement("r1", "any")
    req["attributes"]["personal_mandatory_fields"] = None
    responses.add(
        responses.GET,
        f"{BASE}/address_requirements",
        json={"data": [req], "included": []},
    )
    got = await provider.requirements_per_group("PT", "national", "person")
    assert [f.name for f in got[0].fields] == ["first_name", "last_name"]


def test_address_scope_follows_the_address_level():
    from hailhq.core.providers.verification.didww import _address_scope

    assert _address_scope({"address_area_level": "world_wide"}) == "any"
    assert _address_scope({"address_area_level": "country"}) == "country"
    assert _address_scope({"address_area_level": "city"}) == "area"
    # A level this code does not know promises nothing.
    assert _address_scope({"address_area_level": "planet"}) is None
    assert _address_scope({}) is None


@responses.activate
async def test_a_blank_postal_code_is_refused_before_the_papers_are_paid(provider):
    _static()
    _requirement()
    req = await provider.requirements("PT", "national", "person")
    _, address, documents = _inputs()
    blank = address.model_copy(update={"postal_code": ""})
    assert [p.field for p in provider.own_problems(req, blank, documents)] == [
        "address"
    ]


@responses.activate
async def test_create_draft_takes_the_only_document_type_unnamed(provider):
    """The check before payment lets it through (``pick_option``), so the
    filing after it must too."""
    _static()
    _requirement()
    _draft_endpoints()
    req = await provider.requirements("PT", "national", "person")
    fields, address, documents = _inputs()
    slot = next(s for s in req.documents if len(s.options) == 1)
    documents[slot.name] = documents[slot.name].model_copy(update={"option": ""})
    assert validate_input(req, fields, address, documents) == []
    assert provider.own_problems(req, address, documents) == []
    result = await provider.create_draft(
        organization_id=ORG,
        contact_email="ops@hail.test",
        requirements=req,
        fields=fields,
        address=address,
        documents=documents,
    )
    assert result.problems == []
    proofs = [
        json.loads(c.request.body)["data"]["relationships"]["proof_type"]["data"]["id"]
        for c in responses.calls
        if c.request.method == "POST" and c.request.url.endswith("/proofs")
    ]
    assert slot.options[0].key in proofs
