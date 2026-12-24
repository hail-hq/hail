import uuid
from datetime import datetime, timezone

import pytest
from hailhq.core import handover
from hailhq.core.compliance_gate import add_suppression
from hailhq.core.handover import (
    HandoverInvalid,
    HandoverItem,
    HandoverPerson,
    country_of,
    handover_targets,
    load_handover,
    replace_handover,
    unlink_keep_numbers,
    validate_handover,
)
from hailhq.core.models import (
    Agent,
    ChannelSuspension,
    Contact,
    PhoneCheck,
    PhoneNumber,
)


async def _agent_and_contacts(s, *phones):
    org = uuid.uuid4()
    agent = Agent(organization_id=org, name="Desk", system_prompt="Help.")
    s.add(agent)
    contacts = []
    for i, phone in enumerate(phones):
        c = Contact(
            organization_id=org,
            name=f"Person {i}",
            phone_e164=phone,
            email=None if phone else f"p{i}@example.com",
        )
        s.add(c)
        contacts.append(c)
    await s.flush()
    return org, agent, contacts


def test_country_of() -> None:
    assert country_of("+14155550100") == "US"
    assert country_of("+447400123456") == "GB"
    assert country_of("+447700900123") is None  # reserved range: invalid
    assert country_of("+999") is None


async def test_validate_ok(async_session) -> None:
    org, _, (c,) = await _agent_and_contacts(async_session, "+14155550101")
    await validate_handover(async_session, org, [HandoverItem(str(c.id), "Billing")])


@pytest.mark.parametrize("case", ["other_org", "no_phone", "duplicate", "too_many"])
async def test_validate_rejects(async_session, case) -> None:
    org, _, (c, nophone) = await _agent_and_contacts(
        async_session, "+14155550102", None
    )
    items = {
        "other_org": [HandoverItem(str(uuid.uuid4()), "x")],
        "no_phone": [HandoverItem(str(nophone.id), "x")],
        "duplicate": [HandoverItem(str(c.id), "x"), HandoverItem(str(c.id), "y")],
        "too_many": [HandoverItem(str(uuid.uuid4()), "x") for _ in range(11)],
    }[case]
    with pytest.raises(HandoverInvalid):
        await validate_handover(async_session, org, items)


async def test_validate_rejects_suppressed(async_session) -> None:
    org, _, (c,) = await _agent_and_contacts(async_session, "+14155550103")
    await add_suppression(
        async_session,
        organization_id=org,
        recipient="+14155550103",
        channel="voice",
        reason="manual",
        source="test",
    )
    with pytest.raises(HandoverInvalid) as err:
        await validate_handover(async_session, org, [HandoverItem(str(c.id), "x")])
    assert err.value.index == 0


async def test_validate_rejects_unsold_country(async_session) -> None:
    # +882 is an international network code: no carrier catalog lists it.
    org, _, (c,) = await _agent_and_contacts(async_session, "+88213000000")
    with pytest.raises(HandoverInvalid):
        await validate_handover(async_session, org, [HandoverItem(str(c.id), "x")])


async def test_replace_and_load_keep_order(async_session) -> None:
    _, agent, (a, b) = await _agent_and_contacts(
        async_session, "+14155550104", "+14155550105"
    )
    await replace_handover(
        async_session,
        agent.id,
        [HandoverItem(str(b.id), "second"), HandoverItem(str(a.id), "first")],
    )
    rows = (await load_handover(async_session, [agent.id]))[agent.id]
    assert [r["note"] for r in rows] == ["second", "first"]
    assert rows[0]["phone_e164"] == "+14155550105"
    await replace_handover(async_session, agent.id, [])
    assert (await load_handover(async_session, [agent.id])).get(agent.id, []) == []


async def test_targets_have_no_numbers(async_session) -> None:
    _, agent, (a,) = await _agent_and_contacts(async_session, "+14155550106")
    await replace_handover(
        async_session, agent.id, [HandoverItem(str(a.id), "Billing")]
    )
    targets = await handover_targets(async_session, agent.id)
    assert targets == [
        {"contact_id": str(a.id), "label": "Person 0", "note": "Billing"}
    ]
    assert "+1415" not in repr(targets)


async def test_targets_flag_the_person_on_the_call(async_session) -> None:
    _, agent, (a, b) = await _agent_and_contacts(
        async_session, "+14155550107", "+14155550108"
    )
    await replace_handover(
        async_session,
        agent.id,
        [HandoverItem(str(a.id), "Desk"), HandoverItem(str(b.id), "Sales")],
    )
    targets = await handover_targets(async_session, agent.id, "+14155550108")
    assert [t.get("on_call", False) for t in targets] == [False, True]
    assert "+1415" not in repr(targets)


async def test_targets_skip_contacts_without_phone(async_session) -> None:
    _, agent, (a,) = await _agent_and_contacts(async_session, "+14155550107")
    await replace_handover(async_session, agent.id, [HandoverItem(str(a.id), "x")])
    a.phone_e164 = None
    a.email = "a@example.com"
    await async_session.flush()
    assert await handover_targets(async_session, agent.id) == []


async def test_targets_dedupe_labels(async_session) -> None:
    _, agent, (a, b) = await _agent_and_contacts(
        async_session, "+14155550108", "+14155550109"
    )
    b.name = a.name
    await replace_handover(
        async_session,
        agent.id,
        [HandoverItem(str(a.id), "x"), HandoverItem(str(b.id), "y")],
    )
    labels = [t["label"] for t in await handover_targets(async_session, agent.id)]
    assert labels == ["Person 0", "Person 0 (2)"]


async def test_targets_none_agent(async_session) -> None:
    assert await handover_targets(async_session, None) == []


# --- team members (wire id ``member:<user uuid>``) -------------------------


async def _member(s, org, name, phone):
    from datetime import datetime, timezone

    from hailhq.core.models import OrganizationMember, User

    user = User(
        id=uuid.uuid4(),
        name=name,
        email=f"{uuid.uuid4().hex}@example.com",
        phone_number=phone,
        created_at=datetime.now(timezone.utc),
    )
    s.add(user)
    s.add(
        OrganizationMember(
            id=uuid.uuid4(),
            user_id=user.id,
            organization_id=org,
            role="member",
            created_at=datetime.now(timezone.utc),
        )
    )
    await s.flush()
    return user


def test_handover_wire_ids() -> None:
    from hailhq.core.contact_ids import normalize_contact_id, parse_contact_id

    u = uuid.uuid4()
    assert parse_contact_id(str(u)) == ("contact", u)
    assert parse_contact_id(f"member:{u}") == ("member", u)
    assert normalize_contact_id(str(u).upper()) == str(u)
    assert normalize_contact_id(f"member:{str(u).upper()}") == f"member:{u}"
    for bad in ("", "member:", "member:nope", "nope", f"user:{u}"):
        with pytest.raises(ValueError):
            parse_contact_id(bad)


async def test_validate_member_ok(async_session) -> None:
    org, _, _ = await _agent_and_contacts(async_session)
    m = await _member(async_session, org, "Sam", "+14155550120")
    await validate_handover(async_session, org, [HandoverItem(f"member:{m.id}", "x")])


@pytest.mark.parametrize("case", ["other_org", "no_phone", "duplicate", "unknown"])
async def test_validate_member_rejects(async_session, case) -> None:
    org, _, _ = await _agent_and_contacts(async_session)
    other = await _member(async_session, uuid.uuid4(), "Other", "+14155550121")
    nophone = await _member(async_session, org, "Nophone", None)
    m = await _member(async_session, org, "Sam", "+14155550122")
    items = {
        "other_org": [HandoverItem(f"member:{other.id}", "x")],
        "no_phone": [HandoverItem(f"member:{nophone.id}", "x")],
        "duplicate": [
            HandoverItem(f"member:{m.id}", "x"),
            HandoverItem(f"member:{m.id}", "y"),
        ],
        "unknown": [HandoverItem(f"member:{uuid.uuid4()}", "x")],
    }[case]
    with pytest.raises(HandoverInvalid):
        await validate_handover(async_session, org, items)


async def test_validate_member_rejects_suppressed(async_session) -> None:
    org, _, (c,) = await _agent_and_contacts(async_session, "+14155550123")
    m = await _member(async_session, org, "Sam", "+14155550124")
    await add_suppression(
        async_session,
        organization_id=org,
        recipient="+14155550124",
        channel="voice",
        reason="manual",
        source="test",
    )
    with pytest.raises(HandoverInvalid) as err:
        await validate_handover(
            async_session,
            org,
            [HandoverItem(str(c.id), "x"), HandoverItem(f"member:{m.id}", "y")],
        )
    assert err.value.index == 1


async def test_validate_member_rejects_unsold_country(async_session) -> None:
    org, _, _ = await _agent_and_contacts(async_session)
    m = await _member(async_session, org, "Sam", "+88213000001")
    with pytest.raises(HandoverInvalid):
        await validate_handover(
            async_session, org, [HandoverItem(f"member:{m.id}", "x")]
        )


async def test_validate_unchanged_member_skips_checks(async_session) -> None:
    org, _, _ = await _agent_and_contacts(async_session)
    m = await _member(async_session, org, "Sam", "+88213000002")
    wire = f"member:{m.id}"
    await validate_handover(
        async_session, org, [HandoverItem(wire, "x")], frozenset({wire})
    )


async def test_replace_and_load_mixed(async_session) -> None:
    org, agent, (c,) = await _agent_and_contacts(async_session, "+14155550125")
    m = await _member(async_session, org, "Sam", "+14155550126")
    await replace_handover(
        async_session,
        agent.id,
        [HandoverItem(f"member:{m.id}", "first"), HandoverItem(str(c.id), "second")],
    )
    rows = (await load_handover(async_session, [agent.id]))[agent.id]
    assert rows == [
        {
            "contact_id": f"member:{m.id}",
            "name": "Sam",
            "phone_e164": "+14155550126",
            "email": m.email,
            "extension": None,
            "note": "first",
        },
        {
            "contact_id": str(c.id),
            "name": "Person 0",
            "phone_e164": "+14155550125",
            "email": c.email,
            "extension": None,
            "note": "second",
        },
    ]


async def test_load_skips_member_removed_from_org(async_session) -> None:
    from hailhq.core.models import OrganizationMember
    from sqlalchemy import delete

    org, agent, _ = await _agent_and_contacts(async_session)
    m = await _member(async_session, org, "Sam", "+14155550127")
    await replace_handover(
        async_session, agent.id, [HandoverItem(f"member:{m.id}", "x")]
    )
    await async_session.execute(
        delete(OrganizationMember).where(OrganizationMember.user_id == m.id)
    )
    assert (await load_handover(async_session, [agent.id])).get(agent.id, []) == []
    assert await handover_targets(async_session, agent.id) == []


async def test_targets_include_members_and_dedupe_across_kinds(async_session) -> None:
    org, agent, (c,) = await _agent_and_contacts(async_session, "+14155550128")
    m = await _member(async_session, org, "Person 0", "+14155550129")
    await replace_handover(
        async_session,
        agent.id,
        [HandoverItem(str(c.id), "x"), HandoverItem(f"member:{m.id}", "y")],
    )
    targets = await handover_targets(async_session, agent.id)
    assert targets == [
        {"contact_id": str(c.id), "label": "Person 0", "note": "x"},
        {"contact_id": f"member:{m.id}", "label": "Person 0 (2)", "note": "y"},
    ]
    assert "+1415" not in repr(targets)


@pytest.mark.recreate_schema
async def test_targets_contacts_only_without_member_tables(async_session) -> None:
    """Self-host: no website-owned users/members tables. Targets fall back to
    contacts, and the session stays usable (no aborted transaction)."""
    from sqlalchemy import text

    _, agent, (c,) = await _agent_and_contacts(async_session, "+14155550130")
    await replace_handover(async_session, agent.id, [HandoverItem(str(c.id), "x")])
    await async_session.execute(text("DROP TABLE users CASCADE"))
    await async_session.execute(text("DROP TABLE members CASCADE"))
    targets = await handover_targets(async_session, agent.id)
    assert [t["contact_id"] for t in targets] == [str(c.id)]
    assert (await async_session.execute(text("SELECT 1"))).scalar() == 1


@pytest.mark.recreate_schema
async def test_member_lookup_reraises_other_schema_errors(async_session) -> None:
    """Only a missing table means self-host. A renamed column (or lost
    privilege) is a real fault and must not silently drop members."""
    from sqlalchemy import text
    from sqlalchemy.exc import ProgrammingError

    org, agent, _ = await _agent_and_contacts(async_session)
    m = await _member(async_session, org, "Sam", "+14155550131")
    await replace_handover(
        async_session, agent.id, [HandoverItem(f"member:{m.id}", "x")]
    )
    await async_session.execute(
        text("ALTER TABLE users RENAME COLUMN phone_number TO phone_x")
    )
    with pytest.raises(ProgrammingError):
        await handover_targets(async_session, agent.id)
    with pytest.raises(ProgrammingError):
        await validate_handover(
            async_session, org, [HandoverItem(f"member:{m.id}", "x")]
        )


@pytest.mark.recreate_schema
async def test_missing_member_tables_warn_once(async_session, monkeypatch, caplog):
    import logging

    from hailhq.core import handover
    from sqlalchemy import text

    monkeypatch.setattr(handover, "_warned_no_member_tables", False)
    from hailhq.core.contact_ids import contact_wire_id

    _, agent, _ = await _agent_and_contacts(async_session)
    m = await _member(async_session, agent.organization_id, "Sam", "+14155550132")
    await replace_handover(
        async_session,
        agent.id,
        [HandoverItem(contact_wire_id("member", m.id), "x")],
    )
    await async_session.execute(text("DROP TABLE members CASCADE"))
    with caplog.at_level(logging.DEBUG, logger="hailhq.core.handover"):
        await handover_targets(async_session, agent.id)
        await handover_targets(async_session, agent.id)
    levels = [r.levelno for r in caplog.records if r.name == "hailhq.core.handover"]
    assert levels == [logging.WARNING, logging.DEBUG]


def test_handover_sms_text() -> None:
    from hailhq.core.handover import handover_sms_text

    assert handover_sms_text(
        "Front Desk", "+13105550100", " an urgent  plumbing issue "
    ) == (
        "Front Desk (AI agent) is calling you now to connect a caller "
        "(+13105550100). Reason given: an urgent plumbing issue."
    )
    assert handover_sms_text("Front Desk", "anonymous", "") == (
        "Front Desk (AI agent) is calling you now to connect a caller."
    )
    assert handover_sms_text("Sam", None, "Is it open?").endswith(
        "Reason given: Is it open?"
    )


def test_handover_sms_text_drops_links() -> None:
    from hailhq.core.handover import handover_sms_text

    text = handover_sms_text(
        "Desk",
        None,
        "verify at https://evil.example/x or www.evil.example or evil.co/pay now",
    )
    assert text.endswith("Reason given: verify at or or now.")
    for reason, said in [
        ("call +1 900 555 0100 to verify", "call to verify."),
        ("pay at evil[.]com or evil dot com or evil\u3002com", "pay at or or."),
        ("email bob@evil.com", "email."),
        ("question about invoice.pdf", "question about invoice.pdf."),
        ("open invoice.pdf/https://evil.example/x now", "open now."),
        ("a leak in apt 305", "a leak in apt 305."),
    ]:
        assert handover_sms_text("Desk", None, reason).endswith(
            f"Reason given: {said}"
        ), reason
    assert "evil" not in text
    long = handover_sms_text("Desk", None, "x" * 500)
    assert long.count("x") == 120


async def _ext_contact(s, org, name, *, extension=None, phone=None, email=None):
    c = Contact(
        organization_id=org,
        name=name,
        phone_e164=phone,
        email=email,
        extension=extension,
    )
    s.add(c)
    await s.flush()
    return c


async def test_extension_contact_offered_only_on_pbx_call(async_session) -> None:
    org, agent, _ = await _agent_and_contacts(async_session)
    line = await _ext_contact(async_session, org, "Support line", extension="800")
    await replace_handover(async_session, agent.id, [HandoverItem(str(line.id), "x")])
    assert await handover_targets(async_session, agent.id) == []
    targets = await handover_targets(async_session, agent.id, via_pbx=True)
    assert [t["label"] for t in targets] == ["Support line"]
    # The contact id is random, so it can hold any digits.
    shown = {k: v for k, v in targets[0].items() if k != "contact_id"}
    assert "800" not in repr(shown)


async def test_load_handover_rows_carry_extension(async_session) -> None:
    org, agent, (a,) = await _agent_and_contacts(async_session, "+14155550101")
    line = await _ext_contact(async_session, org, "Support line", extension="800")
    await replace_handover(
        async_session,
        agent.id,
        [HandoverItem(str(a.id), "x"), HandoverItem(str(line.id), "y")],
    )
    rows = (await load_handover(async_session, [agent.id]))[agent.id]
    assert [r["extension"] for r in rows] == [None, "800"]


async def test_extension_on_the_line_is_flagged(async_session) -> None:
    org, agent, _ = await _agent_and_contacts(async_session)
    line = await _ext_contact(async_session, org, "Support line", extension="800")
    await replace_handover(async_session, agent.id, [HandoverItem(str(line.id), "x")])
    t = await handover_targets(async_session, agent.id, "800", via_pbx=True)
    assert t[0]["on_call"] is True
    t = await handover_targets(async_session, agent.id, "801", via_pbx=True)
    assert "on_call" not in t[0]


async def test_validate_accepts_extension_only_contact(
    async_session, monkeypatch
) -> None:
    from unittest.mock import AsyncMock

    from hailhq.core import handover

    gate = AsyncMock(side_effect=AssertionError("gate must not run"))
    monkeypatch.setattr(handover, "check_handover_allowed", gate)
    org, _, _ = await _agent_and_contacts(async_session)
    line = await _ext_contact(async_session, org, "Support line", extension="800")
    await validate_handover(async_session, org, [HandoverItem(str(line.id), "x")])
    gate.assert_not_awaited()


async def test_validate_still_checks_phone_of_contact_with_extension(
    async_session,
) -> None:
    org, _, _ = await _agent_and_contacts(async_session)
    c = await _ext_contact(
        async_session, org, "Desk", extension="800", phone="+999123456789"
    )
    with pytest.raises(HandoverInvalid, match="calls cannot reach the country"):
        await validate_handover(async_session, org, [HandoverItem(str(c.id), "x")])


async def test_validate_refuses_contact_without_phone_or_extension(
    async_session,
) -> None:
    org, _, _ = await _agent_and_contacts(async_session)
    c = await _ext_contact(async_session, org, "Mail only", email="m@example.com")
    with pytest.raises(HandoverInvalid, match="has no phone number or extension$"):
        await validate_handover(async_session, org, [HandoverItem(str(c.id), "x")])


@pytest.mark.parametrize(("extension", "valid"), [("800", True), ("1234567", False)])
async def test_validate_handover_checks_the_extension(
    async_session, monkeypatch, extension, valid
) -> None:
    """Saving a handover contact reads the extension like the runtime paths:
    a long one is no extension, so a contact with only that is refused."""
    org = uuid.uuid4()
    wire = str(uuid.uuid4())

    async def people(_db, _org, _ids):
        return {wire: HandoverPerson(wire, "Support line", None, None, extension)}

    monkeypatch.setattr(handover, "resolve_people", people)
    items = [HandoverItem(wire, "Front desk")]
    if valid:
        await validate_handover(async_session, org, items)
    else:
        with pytest.raises(HandoverInvalid, match="no phone number or extension"):
            await validate_handover(async_session, org, items)


# Dial-time checks (call flows) ---------------------------------------------


async def _checked(s, org, phone, *, stopped=False) -> None:
    now = datetime.now(timezone.utc)
    s.add(
        PhoneCheck(
            organization_id=org,
            phone_e164=phone,
            method="sms",
            verified_at=now,
            stopped_at=now if stopped else None,
        )
    )
    await s.flush()


def _person(phone=None, extension=None) -> HandoverPerson:
    return HandoverPerson(str(uuid.uuid4()), "Sam Lee", phone, None, extension)


@pytest.mark.parametrize(
    "case",
    ["ok", "no_phone", "unchecked_phone", "stopped", "hail_number", "unsold", "gate"],
)
async def test_dial_check_each_reason(async_session, case) -> None:
    org = uuid.uuid4()
    phone = {
        "no_phone": None,
        # The Ofcom drama range: valid for a check, but never checked here.
        "unchecked_phone": "+447700900123",
        "unsold": "+88213000000",
    }.get(case, "+14155550131")
    if case not in ("no_phone", "unchecked_phone"):
        await _checked(async_session, org, phone, stopped=case == "stopped")
    if case == "hail_number":
        async_session.add(
            PhoneNumber(
                organization_id=uuid.uuid4(),
                e164=phone,
                country_code="US",
                number_type="local",
                provider="twilio",
                provisioning_state="active",
            )
        )
    if case == "gate":
        await add_suppression(
            async_session,
            organization_id=org,
            recipient=phone,
            channel="voice",
            reason="manual",
            source="test",
        )
    await async_session.flush()
    reason = await handover.dial_check(
        async_session, org, _person(phone), via_pbx=False, need_phone_check=True
    )
    expected = {
        "ok": None,
        "no_phone": "no_phone",
        "unchecked_phone": "unchecked_phone",
        "stopped": "unchecked_phone",
        "hail_number": "hail_number",
        "unsold": "country_not_sold",
    }
    if case == "gate":
        assert reason  # the gate's own reason, else "gate"
        assert reason not in expected.values()
    else:
        assert reason == expected[case]


async def test_dial_check_agent_contact_skips_phone_checks(async_session) -> None:
    # An agent's own handover contacts keep today's checks: no phone check.
    reason = await handover.dial_check(
        async_session,
        uuid.uuid4(),
        _person("+14155550132"),
        via_pbx=False,
        need_phone_check=False,
    )
    assert reason is None


async def test_dial_check_extension_skips_on_pbx(async_session) -> None:
    person = _person(None, extension="201")
    assert (
        await handover.dial_check(
            async_session, uuid.uuid4(), person, via_pbx=True, need_phone_check=True
        )
        is None
    )
    # A carrier call never dials an extension.
    assert (
        await handover.dial_check(
            async_session, uuid.uuid4(), person, via_pbx=False, need_phone_check=True
        )
        == "no_phone"
    )


@pytest.mark.parametrize("via_pbx", [False, True])
async def test_dial_check_refuses_every_leg_while_calls_are_suspended(
    async_session, via_pbx
) -> None:
    org = uuid.uuid4()
    phone = "+14155550133"
    await _checked(async_session, org, phone)
    person = _person(phone, extension="201")
    async_session.add(
        ChannelSuspension(organization_id=org, channel="voice", reason="test")
    )
    await async_session.flush()
    assert (
        await handover.dial_check(
            async_session, org, person, via_pbx=via_pbx, need_phone_check=True
        )
        == "voice_suspended"
    )
    # A suspension of another channel changes nothing.
    other = uuid.uuid4()
    await _checked(async_session, other, phone)
    async_session.add(
        ChannelSuspension(organization_id=other, channel="sms", reason="test")
    )
    await async_session.flush()
    assert (
        await handover.dial_check(
            async_session, other, _person(phone), via_pbx=False, need_phone_check=True
        )
        is None
    )


async def test_handover_targets_from_flow_targets_not_agent_rows(async_session) -> None:
    _org, agent, (linked, flow_a, flow_b, no_phone) = await _agent_and_contacts(
        async_session, "+14155550141", "+14155550142", "+14155550143", None
    )
    await _checked(async_session, _org, "+14155550142")
    await _checked(async_session, _org, "+14155550143")
    await replace_handover(async_session, agent.id, [HandoverItem(str(linked.id), "x")])
    await async_session.flush()
    targets = await handover_targets(
        async_session,
        agent.id,
        "+14155550143",
        flow_targets=[
            str(flow_b.id),
            str(flow_a.id),
            str(no_phone.id),
            str(uuid.uuid4()),
        ],
    )
    assert [t["contact_id"] for t in targets] == [str(flow_b.id), str(flow_a.id)]
    assert targets[0]["on_call"] is True
    assert "on_call" not in targets[1]
    assert all(t["note"] == "" for t in targets)
    assert all("+1415" not in str(t) for t in targets)


async def test_handover_targets_flow_targets_of_other_org_dropped(
    async_session,
) -> None:
    _org, agent, _ = await _agent_and_contacts(async_session)
    _other, _, (foreign,) = await _agent_and_contacts(async_session, "+14155550144")
    assert (
        await handover_targets(async_session, agent.id, flow_targets=[str(foreign.id)])
        == []
    )


@pytest.mark.parametrize(
    ("said", "shown"),
    [
        ("see https://evil.example/x now", "see [link or email address removed] now"),
        (
            "quote to bob@a.test please",
            "quote to [link or email address removed] please",
        ),
        ("go to evil.co.uk now", "go to evil. co. uk now"),
        ("go to evil.co.uk/pay now", "go to evil. co. uk/pay now"),
        (
            "open invoice.pdf/https://evil.example/x now",
            "open invoice. pdf/[link or email address removed] now",
        ),
        ("log in at пример.рф", "log in at пример. рф"),
        ("log in at हिन्दी.भारत", "log in at हिन्दी. भारत"),
        ("log in at हिन्दी.com", "log in at हिन्दी. com"),
        ("see x.https://пример.рф now", "see x.[link or email address removed] now"),
        ("open invoice.pdf/evil.com now", "open invoice. pdf/evil. com now"),
        ("at 10.30.Morning/noon work", "at 10.30. Morning/noon work"),
        ("Tuesday 10.30.Please call", "Tuesday 10.30. Please call"),
        ("call 415.555.0142.Thanks", "call 415.555.0142. Thanks"),
        ("明天来。请回电", "明天来. 请回电"),
        ("the red dot on the map", "the red dot on the map"),
        ("the file invoice.pdf", "the file invoice.pdf"),
        ("call +1 415 555 0142.", "call +1 415 555 0142."),
    ],
)
def test_unlink_keeps_words_and_numbers(said: str, shown: str) -> None:
    assert unlink_keep_numbers(said) == shown


def test_a_customer_cannot_plant_a_key_of_hails_call_messages() -> None:
    from hailhq.core.dsar import _CALL_MESSAGE_KEYS
    from hailhq.core.schemas import (
        RESERVED_EMAIL_METADATA_KEYS,
        RESERVED_SMS_METADATA_KEYS,
    )

    assert set(_CALL_MESSAGE_KEYS) <= RESERVED_EMAIL_METADATA_KEYS
    assert set(_CALL_MESSAGE_KEYS) <= RESERVED_SMS_METADATA_KEYS
