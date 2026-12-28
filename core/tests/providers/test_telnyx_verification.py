"""Unit tests for ``TelnyxVerificationProvider``.

Telnyx is mocked at the HTTP boundary (``httpx.MockTransport``); the
requirement data is Telnyx's real ``/regulatory_requirements`` answer for
Sweden saved under ``fixtures/``.
"""

from __future__ import annotations

import asyncio
import base64
import json
import subprocess
import sys
from pathlib import Path

import httpx
import pytest
from hailhq.core.providers.places import google
from hailhq.core.providers.telnyx import subject_types_for
from hailhq.core.providers.verification import (
    Address,
    DocumentInput,
    SubmitRefused,
    UnsupportedSubjectType,
    UploadedFile,
    VerificationProviderError,
    get_verification_provider,
)
from hailhq.core.providers.verification.base import (
    NOT_ACCEPTED,
    VALUE_NOT_ACCEPTED,
    DiscardRefused,
)
from hailhq.core.providers.verification.forms import near_code
from hailhq.core.providers.verification.telnyx import (
    TelnyxVerificationProvider,
    _corrections,
    _offered,
)

ORG = "11111111-2222-3333-4444-555555555555"
GROUP = "8a3c1e4e-0000-4000-8000-000000000001"
FIXTURES = Path(__file__).parent / "fixtures"


@pytest.fixture(autouse=True)
def _fresh_requirement_names(monkeypatch):
    """Requirement names are cached per process; each test starts empty."""
    from hailhq.core.providers.verification import telnyx as telnyx_mod

    monkeypatch.setattr(telnyx_mod, "_REQUIREMENT_NAMES", {})


def _rules(name: str) -> dict:
    return json.loads((FIXTURES / f"telnyx-regulatory-SE-{name}.json").read_text())


def _ids(name: str, field_type: str) -> list[str]:
    return [
        r["id"]
        for r in _rules(name)["data"][0]["regulatory_requirements"]
        if r["field_type"] == field_type
    ]


def _group(name: str, status: str = "unapproved", values: dict | None = None) -> dict:
    values = values or {}
    return {
        "id": GROUP,
        "country_code": "SE",
        "phone_number_type": name,
        "action": "ordering",
        "status": status,
        "customer_reference": f"hail-{ORG}",
        "regulatory_requirements": [
            {
                "requirement_id": r["id"],
                "field_type": r["field_type"],
                "field_value": values.get(r["id"], ""),
                "status": status,
            }
            for r in _rules(name)["data"][0]["regulatory_requirements"]
        ],
    }


class Telnyx:
    """A scripted Telnyx: records every request, answers from ``answers``.
    The address check answers from ``check``; every address is valid without
    one."""

    def __init__(self, answers, check=None):
        self.answers = answers
        self.check = check or (
            lambda body: httpx.Response(
                200, json={"data": {"result": "valid", "suggested": {}}}
            )
        )
        self.calls: list[httpx.Request] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.calls.append(request)
        if request.url.path.endswith("/addresses/actions/validate"):
            return self.check(json.loads(request.content))
        return self.answers(request)

    def client(self) -> httpx.AsyncClient:
        return httpx.AsyncClient(transport=httpx.MockTransport(self))

    def bodies(self, method: str, path: str) -> list[dict]:
        return [
            json.loads(c.content)
            for c in self.calls
            if c.method == method and c.url.path.endswith(path)
        ]


def provider(fake: Telnyx) -> TelnyxVerificationProvider:
    return TelnyxVerificationProvider(api_key="key", client=fake.client())


def rules_answer(name: str):
    def answers(request):
        assert request.url.path.endswith("/regulatory_requirements")
        return httpx.Response(200, json=_rules(name))

    return answers


async def test_requirements_sweden_mobile() -> None:
    fake = Telnyx(rules_answer("mobile"))
    req = await provider(fake).requirements("SE", "mobile", "person")
    assert req.provider == "telnyx" and req.required is True
    assert req.subject_types == ("person", "business")
    # The field and slot names are Telnyx's requirement ids, so the draft can
    # send the values back under requirement_id without a second lookup.
    assert [f.name for f in req.fields] == _ids("mobile", "textual")
    assert [s.name for s in req.documents] == _ids("mobile", "document")
    assert req.address_required is True
    contact = req.fields[0]
    assert contact.label.startswith("Contact Information")
    assert contact.kind == "text" and contact.required
    assert "Example:" in contact.help
    for slot in req.documents:
        assert slot.needs_input is True
        assert [o.key for o in slot.options] == ["file"]
        assert slot.options[0].file_required is True
    params = fake.calls[0].url.params
    assert params["filter[country_code]"] == "SE"
    assert params["filter[phone_number_type]"] == "mobile"
    assert params["filter[action]"] == "ordering"


async def test_requirements_sweden_local_email_field() -> None:
    fake = Telnyx(rules_answer("local"))
    req = await provider(fake).requirements("SE", "local", "business")
    email = next(f for f in req.fields if "Email" in f.label)
    assert email.kind == "email"
    # Telnyx's own limit reaches the form.
    assert email.max_length == 150
    assert len(req.fields) == 4 and len(req.documents) == 3
    assert req.address_required is True


@pytest.mark.parametrize("subject", ["person", "business"])
async def test_uk_website_is_only_collected_for_businesses(subject) -> None:
    # Captured from the carrier on 2026-10-26: the website explicitly says
    # "Business Use Only"; contact, identity and address apply to both kinds.
    payload = json.loads((FIXTURES / "telnyx-regulatory-GB-mobile.json").read_text())
    fake = Telnyx(lambda request: httpx.Response(200, json=payload))
    req = await provider(fake).requirements("GB", "mobile", subject)
    fields = {f.name: f for f in req.fields}
    website = "1ce58926-d0d9-41c7-be1b-23b7bbbc572d"
    if subject == "business":
        assert fields[website].required
    else:
        assert website not in fields
    assert fields["2708e569-696a-4fc7-9305-5fdb3eb9c7dd"].required
    assert req.address_required
    assert {s.name for s in req.documents} == {
        "1cfde0b1-f85e-4444-9c1a-413cfa3f079f",
        "b0197fa1-c2fd-4500-9875-2c658b2396eb",
    }


async def test_uk_person_draft_sends_na_for_the_company_website() -> None:
    payload = json.loads((FIXTURES / "telnyx-regulatory-GB-mobile.json").read_text())
    rules = payload["data"][0]["regulatory_requirements"]
    stored: dict[str, str] = {}
    website = "1ce58926-d0d9-41c7-be1b-23b7bbbc572d"

    def answers(request):
        path = request.url.path
        if path.endswith("/regulatory_requirements"):
            return httpx.Response(200, json=payload)
        if request.method == "POST" and path.endswith("/requirement_groups"):
            return httpx.Response(200, json={"data": {"id": GROUP}})
        if request.method == "POST" and path.endswith("/addresses"):
            return httpx.Response(200, json={"data": {"id": "addr-person"}})
        if request.method == "POST" and path.endswith("/documents"):
            return httpx.Response(200, json={"data": {"id": "doc-person"}})
        if request.method == "PATCH":
            for item in json.loads(request.content)["regulatory_requirements"]:
                stored[item["requirement_id"]] = item["field_value"]
            return httpx.Response(200, json={"data": {}})
        if request.method == "GET" and GROUP in path:
            return httpx.Response(
                200,
                json={
                    "data": {
                        "country_code": "GB",
                        "phone_number_type": "mobile",
                        "regulatory_requirements": [
                            {
                                "requirement_id": r["id"],
                                "field_type": r["field_type"],
                                "field_value": stored.get(r["id"], ""),
                                "status": "unapproved",
                            }
                            for r in rules
                        ],
                    }
                },
            )
        if request.method == "DELETE":
            return httpx.Response(204)
        raise AssertionError(f"unexpected {request.method} {path}")

    fake = Telnyx(answers)
    p = provider(fake)
    req = await p.requirements("GB", "mobile", "person")
    _, address, _ = _inputs("mobile")
    fields = {
        "2708e569-696a-4fc7-9305-5fdb3eb9c7dd": "Contact: Ada Lovelace | Business: N/A | Phone: +447700900123",
        "c34075fd-dde8-4e5d-b2d1-73155062e77a": "Personal calls. No sub-allocation.",
    }
    docs = {
        r["id"]: DocumentInput(
            option="file",
            file=UploadedFile(
                filename="proof.pdf",
                content_type="application/pdf",
                data=b"%PDF-1.4 test",
            ),
        )
        for r in rules
        if r["field_type"] == "document"
    }
    result = await p.create_draft(
        organization_id=ORG,
        contact_email="ops@hail.test",
        requirements=req,
        fields=fields,
        address=address,
        documents=docs,
    )
    assert result.problems == []
    assert result.refs["group_id"] == GROUP
    # Telnyx refuses to submit a group with an empty value, even one tagged
    # "Business Use Only" (seen live on 2026-10-26), so Hail fills it in.
    assert stored[website] == "N/A"
    refs = json.loads(json.dumps(result.refs))
    assert await provider(fake).check(refs) == []
    stored.pop("2708e569-696a-4fc7-9305-5fdb3eb9c7dd")
    assert [p.field for p in await provider(fake).check(refs)] == [
        "2708e569-696a-4fc7-9305-5fdb3eb9c7dd"
    ]


def _tagged_rules() -> dict:
    """Brazil-style rules: one shared, one per kind of end user."""
    rules = [
        ("shared", "Contact Information (Name, Business Name, Phone Number)"),
        ("biz", "Brazilian CNPJ Tax Number (Business Use Only)"),
        (
            "ita",
            "Italian VAT Number (For Legal Entities and Sole Proprietorships Only)",
        ),
        ("per", "Brazilian CPF Tax Number (Personal Use Only)"),
    ]
    return {
        "data": [
            {
                "country_code": "BR",
                "phone_number_type": "local",
                "action": "ordering",
                "regulatory_requirements": [
                    {"id": rid, "name": name, "field_type": "textual"}
                    for rid, name in rules
                ],
            }
        ]
    }


@pytest.mark.parametrize(
    ("subject", "expected"),
    [("person", ["shared", "ita", "per"]), ("business", ["shared", "biz", "ita"])],
)
async def test_rules_tagged_for_the_other_subject_are_left_out(
    subject, expected
) -> None:
    fake = Telnyx(lambda request: httpx.Response(200, json=_tagged_rules()))
    req = await provider(fake).requirements("BR", "local", subject)
    assert [f.name for f in req.fields] == expected


def _with_business_file() -> dict:
    payload = _tagged_rules()
    payload["data"][0]["regulatory_requirements"].append(
        {
            "id": "biz-doc",
            "name": "Company Registration (Business Use Only)",
            "field_type": "document",
        }
    )
    return payload


async def test_business_only_file_means_only_a_business_can_buy() -> None:
    # A file cannot be filled in, and Telnyx will not submit without it.
    fake = Telnyx(lambda request: httpx.Response(200, json=_with_business_file()))
    with pytest.raises(UnsupportedSubjectType) as refused:
        await provider(fake).requirements("BR", "local", "person")
    assert refused.value.allowed == ("business",)
    req = await provider(fake).requirements("BR", "local", "business")
    assert req.subject_types == ("business",)
    assert [d.name for d in req.documents] == ["biz-doc"]


@pytest.mark.parametrize(
    ("rule", "allowed"),
    [
        ({"name": "Company Registration (Business Use Only)"}, ("business",)),
        ({"name": "Legal Rep Address (Legal Entity Only)"}, ("business",)),
        # A business can give its representative's ID.
        ({"name": "ID/Passport Copy (Personal Use Only)"}, ("person", "business")),
        # An untagged company certificate is still company only.
        ({"name": "Business Registration Certificate"}, ("business",)),
        (
            {"name": "VAT (For Legal Entities and Sole Proprietorships Only)"},
            ("person", "business"),
        ),
    ],
)
def test_subject_types_for_file_rules(rule, allowed) -> None:
    assert subject_types_for([{**rule, "field_type": "document"}]) == allowed
    # A text rule never limits who can buy: Hail sends N/A for it.
    assert subject_types_for([{**rule, "field_type": "textual"}]) == (
        "person",
        "business",
    )


def _live(name: str) -> list[dict]:
    data = json.loads((FIXTURES / f"telnyx-regulatory-{name}.json").read_text())
    return data["data"][0]["regulatory_requirements"]


@pytest.mark.parametrize(
    ("cc", "expected"),
    [
        ("CH", ("business",)),
        ("PT", ("business",)),
        ("ES", ("business", "person")),
    ],
)
def test_subject_types_live_fixtures(cc, expected) -> None:
    got = subject_types_for(_live(f"{cc}-local"))
    assert tuple(sorted(got)) == tuple(sorted(expected))


def test_se_local_company_only() -> None:
    assert subject_types_for(_live("SE-local")) == ("business",)


def test_se_mobile_unchanged() -> None:
    got = subject_types_for(_live("SE-mobile"))
    assert sorted(got) == ["business", "person"]


def test_gb_mobile_unchanged() -> None:
    got = subject_types_for(_live("GB-mobile"))
    assert sorted(got) == ["business", "person"]


def test_gb_national_refuses_a_person() -> None:
    # Telnyx declines private individuals for UK numbers (its website rule
    # is on every GB order). Twilio has no GB national numbers, so Telnyx
    # keeps them, for companies only. The GB rules alone allow a person.
    rules = _live("GB-mobile")
    p = TelnyxVerificationProvider("secret")
    with pytest.raises(UnsupportedSubjectType) as refused:
        p.requirements_from_rules("GB", "national", "person", rules)
    assert refused.value.allowed == ("business",)
    business = p.requirements_from_rules("GB", "national", "business", rules)
    assert business.subject_types == ("business",)
    # Other GB types and other countries keep what the rules say.
    person = p.requirements_from_rules("GB", "mobile", "person", rules)
    assert sorted(person.subject_types) == ["business", "person"]


async def test_person_form_for_company_only_raises() -> None:
    payload = json.loads((FIXTURES / "telnyx-regulatory-CH-local.json").read_text())
    fake = Telnyx(lambda request: httpx.Response(200, json=payload))
    with pytest.raises(UnsupportedSubjectType):
        await provider(fake).requirements("CH", "local", "person")


async def test_requirements_needed_when_only_other_subject_rules_exist() -> None:
    payload = _tagged_rules()
    rules = payload["data"][0]["regulatory_requirements"]
    payload["data"][0]["regulatory_requirements"] = [
        r for r in rules if r["id"] == "biz"
    ]
    fake = Telnyx(lambda request: httpx.Response(200, json=payload))
    req = await provider(fake).requirements("BR", "local", "person")
    # The carrier still wants a group, so the number is not open to buy.
    assert req.required is True and req.fields == ()


async def test_requirements_none_needed_when_telnyx_answers_empty() -> None:
    fake = Telnyx(lambda request: httpx.Response(200, json={"data": []}))
    req = await provider(fake).requirements("US", "local", "person")
    assert req.required is False and req.fields == () and req.documents == ()


async def test_requirements_carrier_outage_is_a_provider_error() -> None:
    fake = Telnyx(lambda request: httpx.Response(503, json={"errors": []}))
    with pytest.raises(VerificationProviderError):
        await provider(fake).requirements("SE", "mobile", "person")


def _inputs(name: str):
    textual, documents = _ids(name, "textual"), _ids(name, "document")
    fields = {tid: f"value for {tid[:8]}" for tid in textual}
    docs = {
        did: DocumentInput(
            option="file",
            file=UploadedFile(
                filename="my passport.pdf",
                content_type="application/pdf",
                data=b"%PDF-1.4 test",
            ),
        )
        for did in documents
    }
    address = Address(
        customer_name="Anna Svensson",
        street="Storgatan 1",
        city="Stockholm",
        region="Stockholm",
        postal_code="11122",
        country_code="SE",
    )
    return fields, address, docs


async def test_create_draft_reports_missing_input_without_calling_the_carrier() -> None:
    fake = Telnyx(rules_answer("mobile"))
    p = provider(fake)
    req = await p.requirements("SE", "mobile", "person")
    result = await p.create_draft(
        organization_id=ORG,
        contact_email="ops@hail.test",
        requirements=req,
        fields={},
        address=None,
        documents={},
    )
    fields = {pr.field for pr in result.problems}
    assert set(_ids("mobile", "textual")) <= fields
    assert set(_ids("mobile", "document")) <= fields
    assert "address" in fields
    assert result.refs == {}
    assert len(fake.calls) == 1  # only the requirements lookup


async def test_create_draft_happy_path() -> None:
    fields, address, docs = _inputs("mobile")
    uploads = iter(["doc-1", "doc-2"])
    stored: dict[str, str] = {}

    def answers(request):
        path = request.url.path
        if path.endswith("/regulatory_requirements"):
            return httpx.Response(200, json=_rules("mobile"))
        if request.method == "POST" and path.endswith("/requirement_groups"):
            # The create answer carries no requirement list; the draft must
            # read the group back before it fills anything in.
            return httpx.Response(200, json={"data": {"id": GROUP}})
        if request.method == "POST" and path.endswith("/addresses"):
            return httpx.Response(200, json={"data": {"id": "addr-1"}})
        if request.method == "POST" and path.endswith("/documents"):
            return httpx.Response(200, json={"data": {"id": next(uploads)}})
        if request.method == "PATCH":
            for v in json.loads(request.content)["regulatory_requirements"]:
                stored[v["requirement_id"]] = v["field_value"]
            return httpx.Response(200, json={"data": _group("mobile", values=stored)})
        if request.method == "GET" and GROUP in path:
            return httpx.Response(200, json={"data": _group("mobile", values=stored)})
        raise AssertionError(f"unexpected {request.method} {path}")

    fake = Telnyx(answers)
    p = provider(fake)
    req = await p.requirements("SE", "mobile", "person")
    result = await p.create_draft(
        organization_id=ORG,
        contact_email="ops@hail.test",
        requirements=req,
        fields=fields,
        address=address,
        documents=docs,
    )
    assert result.problems == []
    assert result.refs == {
        "group_id": GROUP,
        "address_id": "addr-1",
        "address_validated": True,
        "document_ids": ["doc-1", "doc-2"],
    }

    (group,) = fake.bodies("POST", "/requirement_groups")
    assert group == {
        "country_code": "SE",
        "phone_number_type": "mobile",
        "action": "ordering",
        "customer_reference": f"hail-{ORG}",
    }
    (addr,) = fake.bodies("POST", "/addresses")
    assert addr["first_name"] == "Anna" and addr["last_name"] == "Svensson"
    assert addr["country_code"] == "SE" and addr["customer_reference"] == f"hail-{ORG}"
    assert "business_name" not in addr
    uploaded = fake.bodies("POST", "/documents")
    # A fixed file name: the customer's own file name never reaches Telnyx.
    assert {u["filename"] for u in uploaded} == {"document.pdf"}
    assert base64.b64decode(uploaded[0]["file"]) == b"%PDF-1.4 test"
    (patch,) = fake.bodies("PATCH", GROUP)
    by_id = {
        v["requirement_id"]: v["field_value"] for v in patch["regulatory_requirements"]
    }
    for tid in _ids("mobile", "textual"):
        assert by_id[tid] == fields[tid]
    (address_id,) = _ids("mobile", "address")
    assert by_id[address_id] == "addr-1"
    assert sorted(by_id[d] for d in _ids("mobile", "document")) == ["doc-1", "doc-2"]


async def test_create_draft_business_address_uses_business_name() -> None:
    fields, address, docs = _inputs("local")

    def answers(request):
        path = request.url.path
        if path.endswith("/regulatory_requirements"):
            return httpx.Response(200, json=_rules("local"))
        if request.method == "POST" and path.endswith("/requirement_groups"):
            return httpx.Response(200, json={"data": {"id": GROUP}})
        if (
            request.method == "GET"
            and GROUP in path
            and not fake.bodies("PATCH", GROUP)
        ):
            return httpx.Response(200, json={"data": _group("local")})
        if request.method == "POST" and path.endswith("/addresses"):
            return httpx.Response(200, json={"data": {"id": "addr-b"}})
        if request.method == "POST" and path.endswith("/documents"):
            return httpx.Response(200, json={"data": {"id": "doc"}})
        if request.method == "PATCH":
            return httpx.Response(200, json={"data": {}})
        values = {
            r["id"]: "x" for r in _rules("local")["data"][0]["regulatory_requirements"]
        }
        return httpx.Response(200, json={"data": _group("local", values=values)})

    fake = Telnyx(answers)
    p = provider(fake)
    req = await p.requirements("SE", "local", "business")
    result = await p.create_draft(
        organization_id=ORG,
        contact_email="ops@hail.test",
        requirements=req,
        fields=fields,
        address=address.model_copy(update={"customer_name": "Svensson AB"}),
        documents=docs,
    )
    assert result.problems == []
    (addr,) = fake.bodies("POST", "/addresses")
    assert addr["business_name"] == "Svensson AB" and "first_name" not in addr


# 500: the cleanup fails, and the customer still gets the carrier's problem.
@pytest.mark.parametrize("delete_status", [204, 500])
async def test_create_draft_carrier_400_becomes_a_problem_and_deletes_the_draft(
    delete_status,
) -> None:
    fields, address, docs = _inputs("mobile")

    def answers(request):
        path = request.url.path
        if path.endswith("/regulatory_requirements"):
            return httpx.Response(200, json=_rules("mobile"))
        if request.method == "POST" and path.endswith("/requirement_groups"):
            return httpx.Response(200, json={"data": {"id": GROUP}})
        if request.method == "GET" and GROUP in path:
            return httpx.Response(200, json={"data": _group("mobile")})
        if request.method == "POST" and path.endswith("/addresses"):
            return httpx.Response(200, json={"data": {"id": "addr-1"}})
        if request.method == "POST" and path.endswith("/documents"):
            return httpx.Response(
                400,
                json={"errors": [{"title": "Bad Request", "detail": "File too large"}]},
            )
        if request.method == "DELETE":
            return httpx.Response(delete_status)
        raise AssertionError(f"unexpected {request.method} {path}")

    fake = Telnyx(answers)
    p = provider(fake)
    req = await p.requirements("SE", "mobile", "person")
    result = await p.create_draft(
        organization_id=ORG,
        contact_email="ops@hail.test",
        requirements=req,
        fields=fields,
        address=address,
        documents=docs,
    )
    assert result.refs == {}
    # Hail's wording for the customer; the carrier's text is kept for the log.
    assert [pr.message for pr in result.problems] == [NOT_ACCEPTED]
    assert [pr.raw for pr in result.problems] == ["File too large"]
    # Telnyx lists the first document before the address, so the failed upload
    # happens before any address exists: only the group is deleted.
    deleted = [c.url.path for c in fake.calls if c.method == "DELETE"]
    assert deleted == [f"/v2/requirement_groups/{GROUP}"]


@pytest.mark.parametrize("status", [401, 408, 425, 429])
async def test_create_draft_not_now_answer_is_an_outage_not_a_refusal(status) -> None:
    """A rate limit says nothing about the customer's details: the filing is
    tried again, never rejected."""
    fields, address, docs = _inputs("mobile")

    def answers(request):
        path = request.url.path
        if path.endswith("/regulatory_requirements"):
            return httpx.Response(200, json=_rules("mobile"))
        if request.method == "POST" and path.endswith("/requirement_groups"):
            return httpx.Response(200, json={"data": {"id": GROUP}})
        if request.method == "GET" and GROUP in path:
            return httpx.Response(200, json={"data": _group("mobile")})
        if request.method == "POST" and path.endswith("/documents"):
            return httpx.Response(status, json={"errors": [{"title": "Not now"}]})
        if request.method == "DELETE":
            return httpx.Response(200)
        raise AssertionError(f"unexpected {request.method} {path}")

    fake = Telnyx(answers)
    p = provider(fake)
    req = await p.requirements("SE", "mobile", "person")
    with pytest.raises(VerificationProviderError):
        await p.create_draft(
            organization_id=ORG,
            contact_email="ops@hail.test",
            requirements=req,
            fields=fields,
            address=address,
            documents=docs,
        )
    deleted = [c.url.path for c in fake.calls if c.method == "DELETE"]
    assert deleted == [f"/v2/requirement_groups/{GROUP}"]


async def test_create_draft_carrier_outage_raises_and_deletes_the_draft() -> None:
    fields, address, docs = _inputs("mobile")

    def answers(request):
        path = request.url.path
        if path.endswith("/regulatory_requirements"):
            return httpx.Response(200, json=_rules("mobile"))
        if request.method == "POST" and path.endswith("/requirement_groups"):
            return httpx.Response(200, json={"data": {"id": GROUP}})
        if request.method == "GET" and GROUP in path:
            return httpx.Response(200, json={"data": _group("mobile")})
        if request.method == "DELETE":
            return httpx.Response(204)
        return httpx.Response(502, text="bad gateway")

    fake = Telnyx(answers)
    p = provider(fake)
    req = await p.requirements("SE", "mobile", "person")
    with pytest.raises(VerificationProviderError):
        await p.create_draft(
            organization_id=ORG,
            contact_email="ops@hail.test",
            requirements=req,
            fields=fields,
            address=address,
            documents=docs,
        )
    assert [c.url.path for c in fake.calls if c.method == "DELETE"] == [
        f"/v2/requirement_groups/{GROUP}"
    ]


async def test_create_draft_timeout_is_a_provider_error() -> None:
    fields, address, docs = _inputs("mobile")

    def answers(request):
        path = request.url.path
        if path.endswith("/regulatory_requirements"):
            return httpx.Response(200, json=_rules("mobile"))
        if request.method == "POST" and path.endswith("/requirement_groups"):
            return httpx.Response(200, json={"data": {"id": GROUP}})
        if request.method == "GET" and GROUP in path:
            return httpx.Response(200, json={"data": _group("mobile")})
        if request.method == "DELETE":
            return httpx.Response(204)
        raise httpx.ReadTimeout("slow upload", request=request)

    fake = Telnyx(answers)
    p = provider(fake)
    req = await p.requirements("SE", "mobile", "person")
    with pytest.raises(VerificationProviderError):
        await p.create_draft(
            organization_id=ORG,
            contact_email="ops@hail.test",
            requirements=req,
            fields=fields,
            address=address,
            documents=docs,
        )
    assert [c.url.path for c in fake.calls if c.method == "DELETE"] == [
        f"/v2/requirement_groups/{GROUP}"
    ]
    upload = next(c for c in fake.calls if c.url.path.endswith("/documents"))
    assert upload.extensions["timeout"]["read"] == 60


async def test_check_reports_missing_and_declined_values() -> None:
    textual = _ids("mobile", "textual")
    group = _group("mobile", values={textual[0]: "ok"})
    for req in group["regulatory_requirements"]:
        if req["requirement_id"] == textual[0]:
            req["status"] = "declined"
    fake = Telnyx(lambda request: httpx.Response(200, json={"data": group}))
    problems = await provider(fake).check({"group_id": GROUP})
    assert {p.field for p in problems} == {
        r["requirement_id"] for r in group["regulatory_requirements"]
    }
    assert any(p.message == VALUE_NOT_ACCEPTED for p in problems)


async def test_submit_posts_for_approval() -> None:
    fake = Telnyx(lambda request: httpx.Response(200, json={"data": _group("mobile")}))
    await provider(fake).submit({"group_id": GROUP})
    (call,) = fake.calls
    assert call.method == "POST"
    assert call.url.path == f"/v2/requirement_groups/{GROUP}/submit_for_approval"


def _submit_422(group_status: str):
    errors = {"errors": [{"title": "Invalid", "detail": "Group is not fulfilled"}]}

    def answers(request):
        if request.method == "POST":
            return httpx.Response(422, json=errors)
        return httpx.Response(200, json={"data": _group("mobile", group_status)})

    return Telnyx(answers)


@pytest.mark.parametrize("group_status", ["pending-approval", "approved"])
async def test_submit_of_a_group_already_sent_succeeds(group_status) -> None:
    # Telnyx answers 422 when a group is sent again; it is already in review.
    await provider(_submit_422(group_status)).submit({"group_id": GROUP})


async def test_submit_refused_by_telnyx_is_final() -> None:
    fake = _submit_422("unapproved")
    with pytest.raises(SubmitRefused) as refused:
        await provider(fake).submit({"group_id": GROUP})
    assert [(p.message, p.raw) for p in refused.value.problems] == [
        (NOT_ACCEPTED, "Group is not fulfilled")
    ]


@pytest.mark.parametrize("code", [401, 429, 503])
async def test_submit_other_errors_stay_retryable(code) -> None:
    fake = Telnyx(lambda request: httpx.Response(code, json={"errors": []}))
    with pytest.raises(VerificationProviderError) as failed:
        await provider(fake).submit({"group_id": GROUP})
    assert not isinstance(failed.value, SubmitRefused)


@pytest.mark.parametrize(
    ("telnyx_status", "state"),
    [
        ("unapproved", "draft"),
        ("pending-approval", "pending"),
        ("approved", "approved"),
        ("declined", "rejected"),
        ("expired", "rejected"),
    ],
)
async def test_status_mapping(telnyx_status, state) -> None:
    fake = Telnyx(
        lambda request: httpx.Response(
            200, json={"data": _group("mobile", status=telnyx_status)}
        )
    )
    status = await provider(fake).status({"group_id": GROUP})
    assert status.state == state
    assert (status.reason is not None) == (state == "rejected")


async def test_rejection_names_each_failed_requirement() -> None:
    group = _group("mobile", status="declined")
    reqs = group["regulatory_requirements"]
    for r in reqs:
        r["status"] = "approved"
    reqs[0]["status"], reqs[1]["status"] = "declined", "expired"
    reqs[1]["field_type"] = "document"
    reqs[2]["status"], reqs[2]["field_type"] = "expired", "textual"
    names = {reqs[0]["requirement_id"]: "Proof of Address"}

    def answers(request):
        if "/requirement_types/" in request.url.path:
            req_id = request.url.path.rsplit("/", 1)[1]
            if req_id in names:
                return httpx.Response(200, json={"data": {"name": names[req_id]}})
            return httpx.Response(404, json={"errors": []})
        return httpx.Response(200, json={"data": group})

    status = await provider(Telnyx(answers)).status({"group_id": GROUP})
    assert status.state == "rejected"
    assert 'The carrier did not accept "Proof of Address".' in status.reason
    assert "A document has expired. Upload one" in status.reason
    # An expired text field asks for the text, not a file.
    assert "A detail has expired. Enter it again." in status.reason
    assert reqs[0]["requirement_id"] not in status.reason
    assert status.raw_reason == (
        f"Proof of Address: declined; {reqs[1]['requirement_id']}: expired; "
        f"{reqs[2]['requirement_id']}: expired"
    )


async def test_purchase_handle_is_the_group_id() -> None:
    fake = Telnyx(lambda request: httpx.Response(200, json={"data": {}}))
    assert await provider(fake).purchase_handle({"group_id": GROUP}) == {
        "verification_id": GROUP,
        "address_id": None,
    }


async def test_discard_runs_every_step_then_raises_on_an_outage() -> None:
    fake = Telnyx(lambda request: httpx.Response(500, text="boom"))
    with pytest.raises(VerificationProviderError):
        await provider(fake).discard(
            {"group_id": GROUP, "document_ids": ["doc-1"], "address_id": "addr-1"}
        )
    assert [c.method for c in fake.calls] == ["DELETE"] * 3


@pytest.mark.parametrize("status", [404, 410])
async def test_discard_counts_gone_as_done(status) -> None:
    fake = Telnyx(lambda request: httpx.Response(status, json={"errors": []}))
    await provider(fake).discard({"group_id": GROUP, "address_id": "addr-1"})
    assert [c.method for c in fake.calls] == ["DELETE"] * 2


@pytest.mark.parametrize("status", [401, 408, 425, 429])
async def test_discard_raises_an_outage_on_a_4xx_that_means_not_now(status) -> None:
    fake = Telnyx(lambda request: httpx.Response(status, json={"errors": []}))
    with pytest.raises(VerificationProviderError) as raised:
        await provider(fake).discard({"address_id": "addr-1"})
    assert not isinstance(raised.value, DiscardRefused)


@pytest.mark.parametrize("status", [400, 403, 409, 422])
async def test_discard_raises_refused_on_a_refusal(status) -> None:
    fake = Telnyx(lambda request: httpx.Response(status, json={"errors": []}))
    with pytest.raises(DiscardRefused):
        await provider(fake).discard({"group_id": GROUP, "address_id": "addr-1"})
    assert [c.method for c in fake.calls] == ["DELETE"] * 2


async def test_discard_an_outage_wins_over_a_refusal() -> None:
    """One step refused, another down: retried, since the outage may pass."""

    def answer(request):
        code = 409 if "/addresses/" in request.url.path else 503
        return httpx.Response(code, json={"errors": []})

    with pytest.raises(VerificationProviderError) as raised:
        await provider(Telnyx(answer)).discard(
            {"group_id": GROUP, "address_id": "addr-1"}
        )
    assert not isinstance(raised.value, DiscardRefused)


def test_registry_returns_plugin_when_configured(monkeypatch) -> None:
    from hailhq.core.config import settings
    from hailhq.core.providers import verification as registry

    monkeypatch.setattr(registry, "_INSTANCES", {})
    monkeypatch.setattr(settings, "telnyx_api_key", "key")
    first = get_verification_provider("telnyx")
    assert isinstance(first, TelnyxVerificationProvider)
    assert get_verification_provider("telnyx") is first


def test_registry_none_without_api_key(monkeypatch) -> None:
    from hailhq.core.config import settings
    from hailhq.core.providers import verification as registry

    monkeypatch.setattr(registry, "_INSTANCES", {})
    monkeypatch.setattr(settings, "telnyx_api_key", "")
    assert get_verification_provider("telnyx") is None


def test_default_provider_stays_twilio_when_both_are_configured(monkeypatch) -> None:
    from hailhq.core.config import settings
    from hailhq.core.providers import verification as registry

    monkeypatch.setattr(registry, "_INSTANCES", {})
    monkeypatch.setattr(settings, "twilio_account_sid", "ACtest")
    monkeypatch.setattr(settings, "twilio_auth_token", "tok")
    monkeypatch.setattr(settings, "telnyx_api_key", "key")
    assert registry.default_verification_provider_name() == "twilio"


@pytest.mark.parametrize(
    "value,limit", [(150, 150), (True, None), (0, None), ("150", None), (None, None)]
)
def test_max_length_takes_only_a_positive_whole_number(value, limit) -> None:
    from hailhq.core.providers.verification.telnyx import _max_length

    assert _max_length({"max_length": value}) == limit


async def test_create_draft_refuses_a_value_over_the_carrier_limit() -> None:
    fake = Telnyx(rules_answer("local"))
    p = provider(fake)
    req = await p.requirements("SE", "local", "business")
    email = next(f for f in req.fields if "Email" in f.label)
    fields, address, docs = _inputs("local")
    fields[email.name] = "a" * 141 + "@acme.test"
    result = await p.create_draft(
        organization_id=ORG,
        contact_email="ops@hail.test",
        requirements=req,
        fields=fields,
        address=address,
        documents=docs,
    )
    assert [(pr.field, pr.message) for pr in result.problems] == [
        (email.name, "Use at most 150 characters.")
    ]
    assert len(fake.calls) == 1  # only the requirements lookup


@pytest.mark.parametrize(
    "module",
    [
        "hailhq.core.providers.telnyx",
        "hailhq.core.requirement_categories",
        "hailhq.core.providers.sms.telnyx",
        "hailhq.api.routes.sms_webhooks.telnyx",
    ],
)
def test_module_imports_in_a_fresh_interpreter(module) -> None:
    done = subprocess.run(
        [sys.executable, "-c", f"import {module}"],
        capture_output=True,
        text=True,
        check=False,
    )
    assert done.returncode == 0, done.stderr


async def test_requirements_from_rules_makes_no_request() -> None:
    fake = Telnyx(rules_answer("mobile"))
    p = provider(fake)
    rules = await p.rules("SE", "mobile")
    person = p.requirements_from_rules("SE", "mobile", "person", rules)
    business = p.requirements_from_rules("SE", "mobile", "business", rules)
    assert len(fake.calls) == 1
    assert person == await p.requirements("SE", "mobile", "person")
    assert business.subject_type == "business"


async def test_rules_outage_is_a_provider_error() -> None:
    def down(request):
        raise httpx.ConnectError("boom")

    with pytest.raises(VerificationProviderError):
        await provider(Telnyx(down)).rules("SE", "mobile")


async def test_not_for_outage_is_a_provider_error() -> None:
    def down(request):
        raise httpx.ConnectError("boom")

    with pytest.raises(VerificationProviderError):
        await provider(Telnyx(down))._not_for("SE", "mobile", "person")


# -- the address check before a filing --------------------------------------

VALIDATE = "/addresses/actions/validate"


def _refused(*pointers: str, suggested: dict | None = None, **error) -> httpx.Response:
    return httpx.Response(
        422,
        json={
            "data": {"result": "invalid", "suggested": suggested or {}},
            "errors": [
                {"detail": "carrier text", "source": {"pointer": f"/{p}"}, **error}
                for p in pointers
            ],
        },
    )


async def _file_address(check, create=None, **typed):
    """A Swedish filing for 'Storgatan 5, 111 22 Oldtown', with ``check`` as
    the carrier's address check."""
    fields, address, docs = _inputs("mobile")
    address = address.model_copy(
        update={
            "street": "Storgatan 5",
            "city": "Oldtown",
            "region": "North",
            "postal_code": "111 22",
            "country_code": "SE",
            **typed,
        }
    )
    stored: dict[str, str] = {}

    def answers(request):
        path = request.url.path
        if path.endswith("/regulatory_requirements"):
            return httpx.Response(200, json=_rules("mobile"))
        if request.method == "POST" and path.endswith("/requirement_groups"):
            return httpx.Response(200, json={"data": {"id": GROUP}})
        if request.method == "POST" and path.endswith("/addresses"):
            return create or httpx.Response(200, json={"data": {"id": "addr-1"}})
        if request.method == "POST" and path.endswith("/documents"):
            return httpx.Response(200, json={"data": {"id": "doc"}})
        if request.method == "PATCH":
            for v in json.loads(request.content)["regulatory_requirements"]:
                stored[v["requirement_id"]] = v["field_value"]
            return httpx.Response(200, json={"data": {}})
        if request.method == "DELETE":
            return httpx.Response(204)
        return httpx.Response(200, json={"data": _group("mobile", values=stored)})

    fake = Telnyx(answers, check)
    p = provider(fake)
    result = await p.create_draft(
        organization_id=ORG,
        contact_email="ops@hail.test",
        requirements=await p.requirements("SE", "mobile", "person"),
        fields=fields,
        address=address,
        documents=docs,
    )
    return fake, result


async def test_a_valid_address_is_filed_as_typed() -> None:
    fake, result = await _file_address(None)
    assert result.problems == []
    assert "address_corrected" not in result.refs
    (checked,) = fake.bodies("POST", VALIDATE)
    assert "first_name" not in checked
    (filed,) = fake.bodies("POST", "/addresses")
    assert filed["locality"] == "Oldtown"
    # An address made without the check is refused by every later order.
    assert filed["validate_address"] is True


@pytest.mark.parametrize("own_borough_works", [True, False])
async def test_the_carriers_names_for_the_same_place_are_filed(
    own_borough_works,
) -> None:
    suggested = {
        "street_address": "STORGATAN 5",
        "postal_code": "11122",
        "country_code": "SE",
        "locality": "NEWTOWN",
        "neighborhood": "HILLSIDE",
        "borough": "N.",
        "administrative_area": "North",
    }

    def check(body):
        good = ("N.",) if own_borough_works else ("NEWTOWN",)
        if body["locality"] == "NEWTOWN" and body.get("borough") in good:
            return httpx.Response(200, json={"data": {"result": "valid"}})
        if body["locality"] == "NEWTOWN":
            return _refused("borough")
        return _refused("locality", "neighborhood", suggested=suggested)

    fake, result = await _file_address(check)
    assert result.problems == []
    (filed,) = fake.bodies("POST", "/addresses")
    assert filed["street_address"] == "Storgatan 5"
    assert filed["postal_code"] == "11122"
    assert filed["locality"] == "NEWTOWN" and filed["neighborhood"] == "HILLSIDE"
    assert filed["borough"] == ("N." if own_borough_works else "NEWTOWN")
    # Which parts changed, never their values: the address is personal data.
    assert result.refs["address_corrected"] == [
        "borough",
        "locality",
        "neighborhood",
        "postal_code",
    ]


@pytest.mark.parametrize(
    "answer,message",
    [
        (
            _refused("locality", "postal_code"),
            "This address was not confirmed. Check the city and postal code.",
        ),
        (
            httpx.Response(400, json={"errors": [{"code": "20208", "detail": "x"}]}),
            "This address was not confirmed. Check the street and house number.",
        ),
        (
            httpx.Response(422, json={"errors": None}),
            (
                "This address was not confirmed. Check the street and house "
                "number, city and postal code."
            ),
        ),
        (
            _refused(
                "postal_code",
                suggested={
                    "street_address": "STORGATAN 5",
                    "postal_code": "999 99",
                    "country_code": "SE",
                    "locality": "OLDTOWN",
                },
            ),
            (
                "This address was not confirmed. Check the postal code. "
                "The closest address we found: STORGATAN 5, OLDTOWN, 999 99. "
                "If it is yours, use it exactly like that."
            ),
        ),
        (
            _refused(
                "locality",
                suggested={
                    "street_address": "STORG 5",
                    "postal_code": "111 22",
                    "country_code": "SE",
                    "locality": "NEWTOWN",
                },
            ),
            (
                "This address was not confirmed. Check the city and street and "
                "house number. The closest address we found: STORG 5, NEWTOWN, "
                "111 22. If it is yours, use it exactly like that."
            ),
        ),
        (
            _refused(
                "locality",
                suggested={
                    "street_address": "STORGATAN 5",
                    "postal_code": "0101",
                    "country_code": "NO",
                    "locality": "NEWTOWN",
                },
            ),
            (
                "This address was not confirmed. Check the city, postal code and "
                "country. The closest address we found: STORGATAN 5, NEWTOWN, 0101, "
                "NO. If it is yours, use it exactly like that."
            ),
        ),
    ],
)
async def test_a_refused_address_is_a_problem_before_anything_is_made(
    answer, message
) -> None:
    fake, result = await _file_address(lambda body: answer)
    assert result.refs == {}
    assert [(p.field, p.message) for p in result.problems] == [("address", message)]
    # One check: another street or postal code is the customer's to decide.
    assert [c.url.path for c in fake.calls if c.method != "GET"] == [f"/v2{VALIDATE}"]


@pytest.mark.parametrize("status", [401, 403, 429, 500, 503])
async def test_an_address_check_that_does_not_answer_is_an_outage(status) -> None:
    with pytest.raises(VerificationProviderError):
        await _file_address(lambda body: httpx.Response(status, json={}))


async def test_an_address_refused_when_it_is_made_is_an_address_problem() -> None:
    fake, result = await _file_address(None, create=_refused("locality"))
    assert [p.field for p in result.problems] == ["address"]
    assert "Check the city." in result.problems[0].message
    assert any(c.method == "DELETE" for c in fake.calls)


@pytest.mark.parametrize(
    "typed,street,unit,same",
    [
        ("Rua São João 12", "RUA SAO JOAO, 12", "", True),
        ("12 5th Ave Fl 20", "12 5TH AVE", "FL 20", True),
        ("12 5th Ave Fl 20", "12 5TH AVE", "", False),
        ("007 Main Street", "7 MAIN STREET", "", True),
        ("7, Main Street", "7 Main Street", "", True),
        ("07bis Main Street", "7BIS MAIN STREET", "", True),
        ("70 Main Street", "7 MAIN STREET", "", False),
        ("Main St 5", "MAIN STREET 5", "", False),
        ("Main Street 1 23", "MAIN STREET 12 3", "", False),
        ("Main Street 5", "MAIN ST 7", "", False),
        ("Main Street 5", "MILL STREET 5", "", False),
        ("5 Oakland Street", "5 OAK STREET", "", False),
    ],
)
def test_only_the_same_street_is_corrected(typed, street, unit, same) -> None:
    rest = {"postal_code": "111 22", "country_code": "SE"}
    forms = _corrections(
        {"street_address": typed, "locality": "A", **rest},
        {
            **rest,
            "street_address": street,
            "extended_address": unit,
            "locality": "B",
            "postal_code": "11122",
        },
    )
    assert bool(forms) is same
    if unit and same:
        assert forms[0]["street_address"] == street
        assert forms[0]["extended_address"] == unit


@pytest.mark.parametrize("typed", ["05 Storgatan", "5, Storgatan", "005,  storgatan"])
async def test_a_street_written_another_way_is_filed_as_the_carrier_writes_it(
    typed,
) -> None:
    """The carrier refuses its own street over a zero or a comma, and names
    no part of the address."""
    suggested = {
        "street_address": "5 Storgatan",
        "postal_code": "111 22",
        "country_code": "SE",
        "locality": "Oldtown",
        "administrative_area": "North",
    }

    def check(body):
        if body["street_address"] == "5 Storgatan":
            return httpx.Response(200, json={"data": {"result": "valid"}})
        return httpx.Response(
            200,
            json={
                "data": {"result": "invalid", "suggested": suggested},
                "errors": [{"code": "20200", "detail": "Invalid address"}],
            },
        )

    fake, result = await _file_address(check, street=typed)
    assert result.problems == []
    (filed,) = fake.bodies("POST", "/addresses")
    assert filed["street_address"] == "5 Storgatan"
    assert result.refs["address_corrected"] == ["street_address"]


async def test_a_postal_code_the_carrier_suggests_and_refuses_is_sent_as_typed() -> (
    None
):
    def check(body):
        if body["locality"] == "NEWTOWN" and body["postal_code"] == "111 22":
            return httpx.Response(200, json={"data": {"result": "valid"}})
        return _refused(
            "locality",
            suggested={
                "street_address": "STORGATAN 5",
                "postal_code": "11122",
                "country_code": "SE",
                "locality": "NEWTOWN",
            },
        )

    fake, result = await _file_address(check)
    assert result.problems == []
    (filed,) = fake.bodies("POST", "/addresses")
    assert filed["postal_code"] == "111 22" and filed["locality"] == "NEWTOWN"
    assert result.refs["address_corrected"] == ["locality"]


async def test_a_postal_code_is_sent_as_its_country_writes_it() -> None:
    fake, result = await _file_address(None, postal_code="11122")
    assert result.problems == []
    (checked,) = fake.bodies("POST", VALIDATE)
    assert checked["postal_code"] == "111 22"


async def test_the_closest_address_fills_the_form() -> None:
    suggested = {
        "street_address": "STORG 5",
        "extended_address": "LGH 3",
        "postal_code": "111 22",
        "country_code": "SE",
        "locality": "NEWTOWN",
        "administrative_area": "",
    }
    answer = _refused(suggested=suggested)
    _, result = await _file_address(lambda body: answer)
    (problem,) = result.problems
    # Only the part that differs is named when the carrier names none.
    assert "Check the street and house number. The closest" in problem.message
    assert problem.suggested_address == {
        "street": "STORG 5 LGH 3",
        "city": "NEWTOWN",
        "region": "North",
        "postal_code": "111 22",
        "country_code": "SE",
    }


async def test_a_closest_address_without_the_house_number_is_not_offered() -> None:
    suggested = {"street_address": "STORGATAN", "postal_code": "111 22"}
    answer = _refused(suggested=suggested)
    _, result = await _file_address(lambda body: answer)
    assert result.problems[0].suggested_address is None
    assert "closest" not in result.problems[0].message


@pytest.mark.parametrize(
    "typed,street,unit,offered",
    [
        ("12 5th Ave", "5TH AVE", "", None),
        ("12 5th Ave Fl 20", "12 5TH AVE", "", "12 5TH AVE"),
        ("Unit 3, 12 Main Street", "12 MAIN ST", "UNIT 3", "12 MAIN ST UNIT 3"),
        ("5-7 Main Street", "5 MAIN ST", "", "5 MAIN ST"),
        ("Calle 8 15", "CALLE 8", "", None),
        # Reads like the one above, so a dropped unit is not offered either.
        ("Storgatan 5 lgh 1102", "STORGATAN 5", "", None),
        ("Storgatan 5 lgh 1102", "STORG 5", "LGH 1102", "STORG 5 LGH 1102"),
        ("Platz des 4. Mai 12", "PLATZ DES 4 MAI", "", None),
        ("Platz des 4. Mai 12", "PL DES 4 MAI 12", "", "PL DES 4 MAI 12"),
        ("Main Street", "MAIN ST", "", "MAIN ST"),
    ],
)
def test_the_street_own_number_is_not_the_house_number(
    typed, street, unit, offered
) -> None:
    boxes = _offered(
        {"street_address": typed}, {"street_address": street, "extended_address": unit}
    )
    assert (boxes and boxes["street"]) == offered


@pytest.mark.parametrize("country,region", [("NO", ""), ("se", "North"), ("", "North")])
def test_the_typed_region_is_not_offered_in_another_country(country, region) -> None:
    typed = {
        "street_address": "Main Street 5",
        "locality": "Oldtown",
        "administrative_area": "North",
        "postal_code": "111 22",
        "country_code": "SE",
    }
    suggested = {
        "street_address": "MAIN STREET 5",
        "locality": "NEWTOWN",
        "postal_code": "0101",
        "country_code": country,
    }
    boxes = _offered(typed, suggested)
    assert boxes and boxes["region"] == region
    assert boxes["city"] == "NEWTOWN" and boxes["postal_code"] == "0101"


async def test_an_address_is_checked_with_nothing_made() -> None:
    _, address, _ = _inputs("mobile")

    fake = Telnyx(rules_answer("mobile"), lambda body: _refused("locality"))
    p = provider(fake)
    req = await p.requirements("SE", "mobile", "person")
    (problem,) = await p.address_problems(req, address)
    assert "Check the city." in problem.message
    assert [c.url.path for c in fake.calls if c.method != "GET"] == [f"/v2{VALIDATE}"]


async def test_an_address_the_carrier_refused_is_not_offered() -> None:
    suggested = {
        "street_address": "STORGATAN 5",
        "postal_code": "111 22",
        "country_code": "SE",
        "locality": "NEWTOWN",
    }
    _, result = await _file_address(lambda b: _refused("borough", suggested=suggested))
    assert [p.message for p in result.problems] == [
        "This address was not confirmed. Check the city."
    ]


class _Google:
    """Stands for the address lookup: answers ``found``, keeps what was asked."""

    def __init__(self, monkeypatch, found: dict | None) -> None:
        self.asked: list[tuple] = []

        async def lookup(*args):
            self.asked.append(args)
            return found

        monkeypatch.setattr(google, "google_address", lookup)


@pytest.fixture(autouse=True)
def _no_live_lookup(monkeypatch):
    _Google(monkeypatch, None)


_OK = httpx.Response(200, json={"data": {"result": "valid"}})
_FOUND = {
    "street": "Storgatan 5",
    "city": "Oldtown",
    "region": "North",
    "postal_code": "111 36",
}


@pytest.mark.parametrize("street", ["Storgatan 5", "5 STORGATAN"])
async def test_a_wrong_postal_code_of_the_same_place_is_corrected(
    monkeypatch, street
) -> None:
    looked = _Google(monkeypatch, {**_FOUND, "street": street})
    fake, result = await _file_address(
        lambda b: _OK if b["postal_code"] == "111 36" else _refused("")
    )
    assert looked.asked == [("Storgatan 5", "Oldtown", "111 22", "SE")]
    assert result.problems == []
    (filed,) = fake.bodies("POST", "/addresses")
    assert (filed["street_address"], filed["postal_code"]) == ("Storgatan 5", "111 36")
    assert result.refs["address_corrected"] == ["postal_code"]


@pytest.mark.parametrize("code,offered", [("111 36", True), ("999 36", False)])
async def test_a_city_named_in_english_is_offered_only_in_the_same_area(
    monkeypatch, code, offered
) -> None:
    _Google(monkeypatch, {**_FOUND, "city": "Vieille Ville", "postal_code": code})
    _, result = await _file_address(
        lambda b: _OK if b["postal_code"] == code else _refused("")
    )
    (problem,) = result.problems
    if offered:
        # The customer's own name for the city stays.
        assert problem.suggested_address["city"] == "Oldtown"
        assert problem.suggested_address["postal_code"] == code
    else:
        assert problem.suggested_address is None


@pytest.mark.parametrize(
    "city,code,filed",
    [
        ("OLDTOWN", "111 36", True),
        ("NEWTOWN", "111 36", False),
        ("OLDTOWN", "118 36", False),
    ],
)
async def test_the_carriers_own_postal_code_is_filed_for_the_same_place(
    city, code, filed
) -> None:
    suggested = {
        "street_address": "STORGATAN 5",
        "locality": city,
        "postal_code": code,
        "country_code": "SE",
    }
    _, result = await _file_address(
        lambda b: _OK if b["postal_code"] == code else _refused("", suggested=suggested)
    )
    assert (result.problems == []) is filed
    if not filed:
        assert result.problems[0].suggested_address["postal_code"] == code


async def test_a_postal_code_of_another_area_is_offered(monkeypatch) -> None:
    _Google(monkeypatch, {**_FOUND, "postal_code": "118 36"})
    _, result = await _file_address(
        lambda b: _OK if b["postal_code"] == "118 36" else _refused("")
    )
    (problem,) = result.problems
    assert problem.message.startswith(
        "This address was not confirmed. Check the postal code. The closest"
    )
    assert problem.suggested_address == {
        "street": "Storgatan 5",
        "city": "Oldtown",
        "region": "North",
        "postal_code": "118 36",
        "country_code": "SE",
    }


async def test_a_street_the_lookup_writes_another_way_is_offered(monkeypatch) -> None:
    _Google(monkeypatch, {**_FOUND, "street": "Stora gatan 5"})
    _, result = await _file_address(
        lambda b: _OK if b["street_address"] == "Stora gatan 5" else _refused("")
    )
    assert result.problems[0].suggested_address["street"] == "Stora gatan 5"


@pytest.mark.parametrize(
    "found",
    [
        None,
        {**_FOUND, "city": "Newtown", "postal_code": "999 36"},
        {**_FOUND, "city": "", "postal_code": "999 36"},
        {**_FOUND, "street": "Storgatan"},
    ],
)
async def test_another_place_from_the_lookup_is_not_offered(monkeypatch, found) -> None:
    _Google(monkeypatch, found)
    _, result = await _file_address(
        lambda b: _OK if b["postal_code"] in ("111 36", "999 36") else _refused("")
    )
    assert result.problems[0].suggested_address is None


async def test_another_house_number_from_the_lookup_is_not_offered(
    monkeypatch,
) -> None:
    _Google(monkeypatch, {**_FOUND, "street": "Storgatan 9"})
    _, result = await _file_address(
        lambda b: _OK if b["street_address"] == "Storgatan 9" else _refused("")
    )
    assert result.problems[0].suggested_address is None


async def test_an_address_found_but_refused_by_the_carrier_is_not_offered(
    monkeypatch,
) -> None:
    _Google(monkeypatch, _FOUND)
    _, result = await _file_address(lambda b: _refused("postal_code"))
    assert result.problems[0].suggested_address is None
    assert "closest" not in result.problems[0].message


@pytest.mark.parametrize(
    "typed,found,near",
    [
        ("60699", "60611", True),
        ("SW1A 1AA", "SW1A 2AA", True),
        ("12345-6789", "12345", True),
        ("E1 6AN", "E16 1AA", False),
        ("1211", "1213", True),
        ("1211", "1221", False),
        ("111 22", "118 36", False),
        ("", "111 22", False),
        ("111 22", "", False),
    ],
)
def test_postal_codes_of_one_area(typed, found, near) -> None:
    assert near_code(typed, found) is near


async def test_a_street_with_its_numbers_swapped_is_offered_not_filed(
    monkeypatch,
) -> None:
    _Google(monkeypatch, {**_FOUND, "street": "Calle 15 8"})
    fake, result = await _file_address(
        lambda b: _OK if b["street_address"] == "Calle 15 8" else _refused(""),
        street="Calle 8 15",
    )
    assert result.problems[0].suggested_address["street"] == "Calle 15 8"
    assert fake.bodies("POST", "/addresses") == []


async def test_an_address_without_the_typed_unit_is_not_offered(monkeypatch) -> None:
    _Google(monkeypatch, {**_FOUND, "street": "5 Main Street"})
    _, result = await _file_address(
        lambda b: _OK if b["street_address"] == "5 Main Street" else _refused(""),
        street="5 Main Street Apt 12",
    )
    assert result.problems[0].suggested_address is None


async def test_the_city_as_the_lookup_writes_it_is_offered(monkeypatch) -> None:
    _Google(monkeypatch, _FOUND)
    _, result = await _file_address(
        lambda b: _OK if b["locality"] == "Oldtown" else _refused(""),
        city="Oldtown City",
    )
    assert result.problems[0].suggested_address["city"] == "Oldtown"


@pytest.mark.parametrize("from_carrier", [True, False])
async def test_a_right_postal_code_is_also_tried_as_its_country_writes_it(
    monkeypatch, from_carrier
) -> None:
    _Google(monkeypatch, None if from_carrier else {**_FOUND, "postal_code": "11136"})
    suggested = {"street_address": "STORGATAN 5", "postal_code": "11136"}
    fake, result = await _file_address(
        lambda b: (
            _OK
            if b["postal_code"] == "111 36"
            else _refused("", suggested=suggested if from_carrier else None)
        )
    )
    assert result.problems == []
    (filed,) = fake.bodies("POST", "/addresses")
    assert filed["postal_code"] == "111 36"


@pytest.mark.parametrize(
    "answer", [httpx.Response(503, json={}), httpx.Response(200, text="busy"), None]
)
async def test_a_lookup_that_fails_keeps_the_refusal(monkeypatch, answer) -> None:
    if answer is None:
        monkeypatch.setattr(
            "hailhq.core.providers.verification.telnyx._LOOKUP_SECONDS", 0.01
        )

        async def lookup(*args):
            await asyncio.sleep(5)

        monkeypatch.setattr(google, "google_address", lookup)
    else:
        _Google(monkeypatch, _FOUND)
    _, address, _ = _inputs("mobile")
    typed = {"street": "Storgatan 5", "city": "Oldtown", "postal_code": "111 22"}
    address = address.model_copy(update=typed)
    fake = Telnyx(
        rules_answer("mobile"),
        lambda b: (_refused("locality") if b["postal_code"] == "111 22" else answer),
    )
    p = provider(fake)
    req = await p.requirements("SE", "mobile", "person")
    (problem,) = await p.address_problems(req, address)
    assert "Check the city." in problem.message


async def test_the_lookup_ends_by_the_time_since_the_check_started(
    monkeypatch,
) -> None:
    # The API ends the whole check at its own limit, and the refusal with it.
    monkeypatch.setattr(
        "hailhq.core.providers.verification.telnyx._LOOKUP_SECONDS", 0.1
    )
    done = []

    async def lookup(*args):
        await asyncio.sleep(0.05)
        done.append(args)

    monkeypatch.setattr(google, "google_address", lookup)
    _, address, _ = _inputs("mobile")
    p = provider(Telnyx(rules_answer("mobile"), lambda b: _refused("locality")))
    req = await p.requirements("SE", "mobile", "person")
    known = p._known_address

    async def slow(payload):
        await asyncio.sleep(0.15)
        return await known(payload)

    monkeypatch.setattr(p, "_known_address", slow)
    (problem,) = await p.address_problems(req, address)
    assert "Check the city." in problem.message
    assert done == []


async def test_the_lookup_is_not_asked_when_the_carrier_knows_the_address(
    monkeypatch,
) -> None:
    looked = _Google(monkeypatch, _FOUND)
    await _file_address(None)
    closest = {"street_address": "STORG 5", "postal_code": "111 22"}
    await _file_address(lambda b: _refused("", suggested=closest))
    assert looked.asked == []


async def test_a_refused_name_is_not_an_address_problem() -> None:
    _, result = await _file_address(None, create=_refused("first_name"))
    assert [(p.field, p.message) for p in result.problems] == [("", NOT_ACCEPTED)]


@pytest.mark.parametrize(
    "refs,held,state",
    [
        ({"address_validated": True}, None, "approved"),
        (
            {},
            httpx.Response(200, json={"data": {"validate_address": True}}),
            "approved",
        ),
        (
            {},
            httpx.Response(200, json={"data": {"validate_address": False}}),
            "rejected",
        ),
        ({}, httpx.Response(404, json={}), "rejected"),
    ],
)
async def test_an_approval_needs_a_validated_address(refs, held, state) -> None:
    def answers(request):
        if "/addresses/" in request.url.path:
            assert held is not None, "asked once only"
            return held
        return httpx.Response(200, json={"data": _group("mobile", "approved")})

    refs = {"group_id": GROUP, "address_id": "addr-1", **refs}
    p = provider(Telnyx(answers))
    status = await p.status(refs)
    assert status.state == state
    assert p.recheck_approved(refs) is (state == "rejected")
    if state == "rejected":
        assert "address" in status.reason


async def test_an_unread_address_decides_nothing() -> None:
    def answers(request):
        if "/addresses/" in request.url.path:
            return httpx.Response(503, json={})
        return httpx.Response(200, json={"data": _group("mobile", "approved")})

    with pytest.raises(VerificationProviderError):
        await provider(Telnyx(answers)).status(
            {"group_id": GROUP, "address_id": "addr-1"}
        )


def test_a_part_the_carrier_leaves_out_stays_as_typed() -> None:
    typed = {
        "street_address": "Storgatan 5",
        "locality": "Oldtown",
        "postal_code": "111 22",
        "country_code": "SE",
    }
    (form,) = _corrections(
        typed, {"street_address": "STORGATAN 5", "locality": "NEWTOWN"}
    )
    assert form == {**typed, "locality": "NEWTOWN"}
