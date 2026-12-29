"""GoHighLevel tools (agent_tools.highlevel) and their requests
(integrations.highlevel), with Nango's proxy faked."""

from __future__ import annotations

import uuid
from datetime import datetime, timedelta, timezone
from typing import Any
from zoneinfo import ZoneInfo

import httpx
import pytest
from hailhq.core.agent_tools import connected
from hailhq.core.agent_tools import highlevel as tools
from hailhq.core.agent_tools.spec import Refusal
from hailhq.core.integrations import highlevel, nango
from hailhq.core.integrations.store import (
    Person,
    Where,
    name_misses,
    note_name_miss,
    note_saved,
    note_was_saved,
)
from hailhq.core.models import Call, IntegrationConnection, PhoneNumber, Sms
from hailhq.core.prompts import tool_guide_section

ORG = uuid.uuid4()
CALL = uuid.uuid4()
NY = ZoneInfo("America/New_York")
CALLER = Person(phone="+12125550100", linked="sam.lee@example.com")
CHECKUP = {"id": "cal-1", "name": "Checkup", "isActive": True}
CLEANING = {"id": "cal-2", "name": "Cleaning", "isActive": True}
SAM = {"id": "c-1", "name": "Sam Lee"}


def _day() -> datetime:
    return (datetime.now(NY) + timedelta(days=3)).replace(
        hour=10, minute=0, second=0, microsecond=0
    )


class FakeCrm:
    """Stands in for nango.proxy with one business account behind it."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, str, dict | None, dict | None]] = []
        self.headers: list[dict | None] = []
        self.zone = "America/New_York"
        self.calendars = [CHECKUP]
        # Phone or email to contact.
        self.contacts: dict[str, dict] = {"+12125550100": SAM}
        self.slots = [_day(), _day() + timedelta(minutes=30)]
        self.booked: list[dict] = []
        # Path to an exception raised after (saved) or before the write.
        self.fails: dict[str, Exception] = {}
        self.save_then_fail = False

    def sent(self, path: str) -> list[dict]:
        return [j or {} for m, p, _, j in self.calls if p == path and m == "POST"]

    async def __call__(
        self, method, path, *, params=None, json=None, headers=None, **_
    ):
        self.calls.append((method, path, params, json))
        self.headers.append(headers)
        failure = self.fails.get(path)
        if failure is not None and not self.save_then_fail:
            raise failure
        out = self._answer(path, params or {}, json or {})
        if failure is not None:
            raise failure
        return out

    def _answer(self, path: str, params: dict, json: dict) -> Any:
        if path == "/locations/loc-1":
            return {"location": {"name": "Northgate Dental", "timezone": self.zone}}
        if path == "/calendars/":
            assert params == {"locationId": "loc-1"}
            return {"calendars": self.calendars}
        if path == "/contacts/search/duplicate":
            value = params.get("number") or params.get("email")
            return {"contact": self.contacts.get(value)}
        if path == "/contacts/upsert":
            new = {"id": "c-new", "name": json.get("name")}
            self.contacts[json.get("phone") or json["email"]] = new
            return {"new": True, "contact": new}
        if path.endswith("/appointments") and path.startswith("/contacts/"):
            return {"events": self.booked}
        if path.endswith("/free-slots"):
            low, high = int(params["startDate"]), int(params["endDate"])
            days: dict[str, Any] = {"traceId": "t"}
            for s in self.slots:
                if low <= s.timestamp() * 1000 < high:
                    days.setdefault(f"{s:%Y-%m-%d}", {"slots": []})["slots"].append(
                        s.isoformat()
                    )
            return days
        if path == "/calendars/events/appointments":
            at = datetime.fromisoformat(json["startTime"])
            self.booked.append(
                {
                    "calendarId": json["calendarId"],
                    "title": json["title"],
                    "startTime": f"{at.astimezone(NY):%Y-%m-%d %H:%M:%S}",
                    "appointmentStatus": "confirmed",
                }
            )
            self.slots = [s for s in self.slots if s != at]
            return {"id": "a-1"}
        if path == "/notes/":
            return {"id": "n-1"}
        raise AssertionError(path)


@pytest.fixture
def crm(monkeypatch: pytest.MonkeyPatch):
    fake = FakeCrm()
    fake.person = CALLER  # type: ignore[attr-defined]
    conn = IntegrationConnection(
        id=uuid.uuid4(),
        organization_id=ORG,
        provider="highlevel",
        auth_method="oauth",
        nango_integration="highlevel",
        nango_connection_id="conn-1",
        account="",
        account_id="loc-1",
    )
    fake.conn = conn  # type: ignore[attr-defined]
    notes: list[tuple[datetime, int]] = []

    async def usable(_db, _org, provider):
        return conn if provider == "highlevel" else None

    async def who(_db, _org, _channel, _id):
        return fake.person  # type: ignore[attr-defined]

    async def no_lock(_db, _key):
        return None

    async def note(_db, where, _provider, start, minutes):
        if where.channel != "call":
            notes.append((start, minutes))

    async def noted(_db, _where, provider):
        return list(notes) if provider == "highlevel" else []

    # Wrong names kept per conversation row, as the store keeps them.
    fake.misses = {}  # type: ignore[attr-defined]

    async def miss(_db, where, provider):
        assert provider == "highlevel"
        if where.channel != "email":
            fake.misses[where.id] = fake.misses.get(where.id, 0) + 1  # type: ignore[attr-defined]

    async def misses(_db, _org, phone, provider):
        assert provider == "highlevel"
        return sum(fake.misses.values()) if phone else 0  # type: ignore[attr-defined]

    async def connection(connection_id, key):
        return nango.NangoConnection(
            connection_id, key, {}, {"companyId": "co-1", "locationId": "loc-1"}
        )

    class _Session:
        async def __aenter__(self):
            return None

        async def __aexit__(self, *exc):
            return False

    monkeypatch.setattr(tools, "usable_connection", usable)
    monkeypatch.setattr(tools, "conversation_person", who)
    monkeypatch.setattr(tools, "key_lock", no_lock)
    monkeypatch.setattr(tools, "note_booking", note)
    monkeypatch.setattr(tools, "message_bookings", noted)
    kept: set[uuid.UUID] = set()

    async def saved(_db, where, _provider):
        if where.channel != "call":
            kept.add(where.id)

    async def was_saved(_db, where, _provider):
        return where.id in kept

    monkeypatch.setattr(tools, "note_saved", saved)
    monkeypatch.setattr(tools, "note_was_saved", was_saved)
    monkeypatch.setattr(tools, "note_name_miss", miss)
    monkeypatch.setattr(tools, "name_misses", misses)
    monkeypatch.setattr(tools, "session_scope", _Session)
    monkeypatch.setattr(tools, "independent_session_scope", _Session)
    monkeypatch.setattr(nango, "get_connection", connection)
    monkeypatch.setattr(nango, "proxy", fake)
    monkeypatch.setattr(highlevel, "_sign_ins", {})
    monkeypatch.setattr(highlevel, "_tokens", {})
    return fake


def _tools(channel: str = "call") -> dict[str, Any]:
    """One reply run's tools: they share what the run booked."""
    where = Where(ORG, channel, CALL)  # type: ignore[arg-type]
    mine: set[tuple[str, datetime]] = set()
    wrong: list[str] = []
    return {s.name: tools._bound(s, where, mine, wrong).execute for s in tools.SPECS}


def _start(at: datetime) -> str:
    return f"{at:%Y-%m-%dT%H:%M}"


async def _book(run: dict[str, Any], at: datetime, **more: str) -> str:
    args = {"start": _start(at), "reason": "Tooth pain", **more}
    return await run["highlevel_book"](None, args)


# --- Contacts -----------------------------------------------------------------


async def test_a_known_caller_shows_their_name_and_next_appointment(crm) -> None:
    past = datetime.now(NY) - timedelta(days=2)
    cancelled = _day() + timedelta(days=1)
    crm.booked = [
        {"title": "Old", "startTime": f"{past:%Y-%m-%d %H:%M:%S}"},
        {"title": "<b>Checkup", "startTime": f"{_day():%Y-%m-%d %H:%M:%S}"},
        {
            "title": "Gone",
            "startTime": f"{cancelled:%Y-%m-%d %H:%M:%S}",
            "appointmentStatus": "cancelled",
        },
    ]
    out = await _tools()["highlevel_find_contact"](None, {"name": "sam LEE"})
    assert "Name: Sam Lee" in out
    assert f"{_day():%Y-%m-%d} at 10:00" in out and "&lt;b&gt;Checkup" in out
    assert "Old" not in out and "Gone" not in out
    assert all(h == {"Version": "v4"} for h in crm.headers)


async def test_an_appointment_with_no_readable_time_hides_no_other(crm) -> None:
    coming = _day()
    crm.booked = [
        {"calendarId": "cal-1", "title": "Checkup", "startTime": ""},
        {
            "calendarId": "cal-1",
            "title": "Checkup",
            "startTime": f"{coming:%Y-%m-%d %H:%M:%S}",
            "appointmentStatus": "confirmed",
        },
    ]
    out = await _tools()["highlevel_find_contact"](None, {"name": "Sam Lee"})
    assert "Sam Lee" in out and "10:00" in out


async def test_a_person_is_also_found_by_their_other_detail(crm) -> None:
    crm.contacts = {"sam.lee@example.com": SAM}
    out = await _tools()["highlevel_find_contact"](None, {"name": "Sam Lee"})
    assert "Name: Sam Lee" in out


@pytest.mark.parametrize("channel", ["call", "sms"])
async def test_a_faked_number_hears_nothing_from_the_record(crm, channel) -> None:
    crm.booked = [{"title": "Checkup", "startTime": f"{_day():%Y-%m-%d %H:%M:%S}"}]
    find = _tools(channel)["highlevel_find_contact"]
    assert await find(None, {}) == tools.NAME_NEEDED
    for name in ("Sam", "Alex Kim"):
        assert await find(None, {"name": name}) == tools.NAME_UNCONFIRMED
    for on_file in ("", "Sam"):  # Too little on file to tell who it is.
        crm.contacts["+12125550100"] = {"id": "c-1", "name": on_file}
        find = _tools(channel)["highlevel_find_contact"]
        assert await find(None, {"name": "Sam Lee"}) == tools.NAME_UNCONFIRMED
    assert not any(p.endswith("/appointments") for _, p, _, _ in crm.calls)


async def test_a_name_cannot_be_guessed(crm) -> None:
    find = _tools()["highlevel_find_contact"]
    many = {"name": "Alex Kim Maria Lopez Sam Lee"}
    assert await find(None, many) == tools.NAME_UNCONFIRMED
    for _ in range(tools.MAX_WRONG_NAMES - 1):
        assert await find(None, {"name": "Alex Kim"}) == tools.NAME_UNCONFIRMED
    assert await find(None, {"name": "Sam Lee"}) == tools.NAME_UNCONFIRMED


async def test_a_proven_sender_needs_no_name(crm) -> None:
    crm.person = Person(email="sam.lee@example.com")
    crm.contacts = {"sam.lee@example.com": SAM}
    assert "Name: Sam Lee" in await _tools("email")["highlevel_find_contact"](None, {})


async def test_a_senders_address_with_capitals_is_the_same_person(crm) -> None:
    crm.person = Person(email="Sam.Lee@Example.com")
    crm.contacts = {"sam.lee@example.com": SAM}
    run = _tools("email")
    assert "Name: Sam Lee" in await run["highlevel_find_contact"](None, {})
    crm.contacts = {}
    await run["highlevel_add_note"](None, {"note": "Call back"})
    [added] = crm.sent("/contacts/upsert")
    assert added["email"] == "sam.lee@example.com"


async def test_a_full_name_written_with_no_space_matches_whole(crm) -> None:
    crm.contacts["+12125550100"] = {"id": "c-1", "name": "김민수"}
    find = _tools()["highlevel_find_contact"]
    assert await find(None, {"name": "민수"}) == tools.NAME_UNCONFIRMED
    assert "Name: 김민수" in await find(None, {"name": "김 민수"})


@pytest.mark.parametrize(
    ("on_file", "part"),
    [
        ("Anne-Marie Lopez", "Anne-Marie"),
        ("राम कुमार", "कुमार"),
        ("สมหญิง ใจดี", "สมหญิง"),
        ("علی\u200cرضا کریمی", "علی\u200cرضا"),
    ],
)
async def test_one_word_of_a_name_is_never_the_full_name(crm, on_file, part) -> None:
    """Part of a name is not the full name, and one word on file is never
    enough, in every script."""
    crm.contacts["+12125550100"] = {"id": "c-1", "name": on_file}
    find = _tools()["highlevel_find_contact"]
    assert await find(None, {"name": part}) == tools.NAME_UNCONFIRMED
    assert f"Name: {on_file}" in await find(None, {"name": on_file})
    crm.contacts["+12125550100"] = {"id": "c-1", "name": part}
    assert await find(None, {"name": part}) == tools.NAME_UNCONFIRMED


async def test_wrong_names_count_across_texts(crm) -> None:
    """Every text starts a new run of the tools: the wrong names of earlier
    texts from the same number still count."""
    for _ in range(tools.MAX_WRONG_NAMES):
        where = Where(ORG, "sms", uuid.uuid4())  # type: ignore[arg-type]
        run = {s.name: tools._bound(s, where, set(), []).execute for s in tools.SPECS}
        out = await run["highlevel_find_contact"](None, {"name": "Alex Kim"})
        assert out == tools.NAME_UNCONFIRMED
    out = await _tools("sms")["highlevel_find_contact"](None, {"name": "Sam Lee"})
    assert out == tools.NAME_UNCONFIRMED and "Sam Lee" not in out


async def test_wrong_names_are_kept_per_number_for_a_day(async_session) -> None:
    org, phone, ours = uuid.uuid4(), "+12125550100", "+12125550199"
    number = PhoneNumber(
        organization_id=org,
        e164=ours,
        country_code="US",
        number_type="local",
        provider="twilio",
        provisioning_state="active",
    )
    async_session.add(number)
    await async_session.flush()

    def call(direction: str, **more: Any) -> Call:
        side = "to" if direction == "inbound" else "from"
        return Call(
            organization_id=org,
            **{f"{side}_number_id": number.id},
            from_e164=phone if direction == "inbound" else ours,
            to_e164=ours if direction == "inbound" else phone,
            direction=direction,
            voice_config={},
            **more,
        )

    def text(sender: str, **more: Any) -> Sms:
        return Sms(
            organization_id=org,
            provider="twilio",
            from_e164=sender,
            to_e164=ours,
            direction="inbound",
            status="received",
            body="Hi",
            **more,
        )

    inbound, outbound = call("inbound"), call("outbound")
    first, other = text(phone, metadata_={"kept": "yes"}), text("+12125550111")
    old = text(phone, requested_at=datetime.now(timezone.utc) - timedelta(days=2))
    async_session.add_all([inbound, outbound, first, other, old])
    await async_session.commit()
    for row, channel in (
        (inbound, "call"),
        (outbound, "call"),
        (first, "sms"),
        (first, "sms"),
        (other, "sms"),
        (old, "sms"),
    ):
        await note_name_miss(async_session, Where(org, channel, row.id), "highlevel")
    # The inbound call and both misses on the first text; never the outbound
    # call, another number or a text of two days ago.
    assert await name_misses(async_session, org, phone, "highlevel") == 3
    assert await name_misses(async_session, org, phone, "other") == 0
    assert await name_misses(async_session, uuid.uuid4(), phone, "highlevel") == 0
    assert await name_misses(async_session, org, None, "highlevel") == 0
    await async_session.refresh(first)
    assert first.metadata_["kept"] == "yes"


async def test_an_accent_or_a_middle_name_still_matches(crm) -> None:
    crm.contacts["+12125550100"] = {"id": "c-1", "name": "Zoé O'Neil"}
    find = _tools()["highlevel_find_contact"]
    out = await find(None, {"name": "Zoe Marie O'Neil"})
    assert "Name: Zo" in out


async def test_brackets_never_hide_a_link_in_a_title(crm) -> None:
    await _book(_tools(), _day(), reason="https:/<>/evil<>.example/pay")
    [sent] = crm.sent("/calendars/events/appointments")
    assert "://" not in sent["title"] and "evil.example" not in sent["title"]


async def test_markup_in_a_booking_is_shown_as_text(crm) -> None:
    await _book(_tools(), _day(), reason="<b>Pain", name="<i>Sam", note="<img src=x>")
    [sent] = crm.sent("/calendars/events/appointments")
    assert "<" not in sent["title"] + sent["description"]
    assert "&lt;img src=x&gt;" in sent["description"]


async def test_a_new_person_is_added_with_their_note(crm) -> None:
    crm.contacts = {}
    out = await _tools()["highlevel_add_note"](
        None, {"note": "Wants a quote for <2 rooms>", "name": "Sam Lee"}
    )
    assert out == "Saved. The team can see the note."
    assert crm.sent("/contacts/upsert") == [
        {
            "source": "Hail AI agent",
            "name": "Sam Lee",
            "phone": "+12125550100",
            "email": "sam.lee@example.com",
        }
    ]
    [note] = crm.sent("/notes/")
    assert note["relations"] == [{"objectKey": "contact", "recordId": "c-new"}]
    assert "Wants a quote for &lt;2 rooms&gt;" in note["body"]


@pytest.mark.parametrize("channel", ["sms", "email"])
async def test_a_reply_that_runs_again_saves_no_second_note(crm, channel) -> None:
    args = {"note": "Wants a quote", "name": "Sam Lee"}
    first = await _tools(channel)["highlevel_add_note"](None, args)
    assert first == "Saved. The team can see the note."
    # The reply failed after the note: a new run of the same message.
    assert await _tools(channel)["highlevel_add_note"](None, args) == (
        tools.ALREADY_NOTED
    )
    assert len(crm.sent("/notes/")) == 1


async def test_a_note_the_crm_refused_can_be_sent_again(crm, monkeypatch) -> None:
    add = highlevel.add_note

    async def refuse(*_args):
        raise nango.NangoError(400, "no")

    monkeypatch.setattr(highlevel, "add_note", refuse)
    run = _tools("sms")["highlevel_add_note"]
    assert await run(None, {"note": "x"}) == tools.REFUSED_NOTE
    monkeypatch.setattr(highlevel, "add_note", add)
    assert await run(None, {"note": "x"}) == "Saved. The team can see the note."


async def test_a_saved_note_is_kept_on_its_message(async_session) -> None:
    org = uuid.uuid4()
    sms = Sms(
        organization_id=org,
        provider="twilio",
        from_e164="+12125550100",
        to_e164="+12125550199",
        direction="inbound",
        status="received",
        body="Hi",
        metadata_={"kept": "yes"},
    )
    async_session.add(sms)
    await async_session.commit()
    where = Where(org, "sms", sms.id)
    assert not await note_was_saved(async_session, where, "highlevel")
    await note_saved(async_session, where, "highlevel")
    assert await note_was_saved(async_session, where, "highlevel")
    assert not await note_was_saved(async_session, where, "other")
    # Another workspace never reads it.
    other = Where(uuid.uuid4(), "sms", sms.id)
    assert not await note_was_saved(async_session, other, "highlevel")
    await async_session.refresh(sms)
    assert sms.metadata_["kept"] == "yes"


async def test_a_note_keeps_an_email_address_but_no_link(crm) -> None:
    said = "Send it to sam.lee@example.com. See https://a@evil.example/x"
    await _tools()["highlevel_add_note"](None, {"note": said})
    [note] = crm.sent("/notes/")
    assert "to sam [dot] lee [at] example [dot] com." in note["body"]
    assert "@" not in note["body"] and "evil" not in note["body"]


async def test_a_new_persons_booking_searches_for_them_once(crm) -> None:
    """Every request counts against the run's time."""
    crm.contacts = {}
    assert (await _book(_tools(), _day())).startswith("Booked: ")
    searches = [
        p for _, path, p, _ in crm.calls if path == "/contacts/search/duplicate"
    ]
    # By phone, then by the linked email address.
    assert len(searches) == 2
    assert len(crm.sent("/contacts/upsert")) == 1


async def test_a_senders_own_name_is_saved_without_a_link(crm) -> None:
    crm.contacts = {}
    crm.person = Person(email="sam.lee@example.com", name="Sam https://evil.example")
    out = await _book(_tools("email"), _day())
    assert out.startswith("Booked: ")
    [contact] = crm.sent("/contacts/upsert")
    [sent] = crm.sent("/calendars/events/appointments")
    for shown in (contact["name"], sent["title"]):
        assert "Sam" in shown and "evil.example" not in shown


async def test_a_saved_contact_is_never_changed(crm) -> None:
    await _tools()["highlevel_add_note"](None, {"note": "Call back", "name": "Bob"})
    assert crm.sent("/contacts/upsert") == []
    assert len(crm.sent("/notes/")) == 1


@pytest.mark.parametrize(
    ("person", "answer"),
    [
        (Person(), tools.UNKNOWN_PERSON),
        (Person(unverified_email=True), tools.UNVERIFIED_SENDER),
    ],
)
async def test_an_unproven_person_reads_and_writes_nothing(crm, person, answer) -> None:
    crm.person = person
    run = _tools("email")
    assert await run["highlevel_find_contact"](None, {}) == answer
    assert await run["highlevel_add_note"](None, {"note": "x"}) == answer
    assert await _book(run, _day()) == answer
    assert crm.calls == []


# --- Times and bookings ---------------------------------------------------------


async def test_free_times_are_the_calendars_own(crm) -> None:
    crm.person = Person()  # A withheld number can still hear the free times.
    out = await _tools()["highlevel_find_times"](
        None, {"start_date": f"{_day():%Y-%m-%d}", "days": 2}
    )
    assert f"{_day():%Y-%m-%d}" in out and "10:00, 10:30" in out


async def test_several_calendars_must_be_named(crm) -> None:
    crm.calendars = [CHECKUP, CLEANING, {"id": "d", "name": "Draft", "isActive": False}]
    run = _tools()
    ask = {"start_date": f"{_day():%Y-%m-%d}"}
    out = await run["highlevel_find_times"](None, ask)
    assert isinstance(out, Refusal) and '"Checkup"; "Cleaning"' in out
    assert "Draft" not in out
    assert isinstance(await _book(run, _day()), Refusal)
    assert "10:00" in await run["highlevel_find_times"](
        None, {**ask, "calendar": "cleaning"}
    )


async def test_a_calendar_with_no_name_is_never_taken_for_the_one_asked(
    crm,
) -> None:
    crm.calendars = [CHECKUP, {"id": "cal-3", "name": "", "isActive": True}]
    out = await _book(_tools(), _day())
    assert isinstance(out, Refusal) and '"Checkup"' in out
    assert not crm.sent("/calendars/events/appointments")


async def test_calendars_with_one_name_can_each_be_picked(crm) -> None:
    crm.calendars = [
        {"id": "cal-1", "name": "Consultation", "widgetSlug": "sam"},
        {"id": "cal-2", "name": "consultation", "widgetSlug": "alex"},
    ]
    run = _tools()
    out = await _book(run, _day())
    assert "Consultation (sam)" in out and "consultation (alex)" in out
    out = await _book(run, _day(), calendar="consultation (alex)")
    assert out.startswith("Booked: ")
    [sent] = crm.sent("/calendars/events/appointments")
    assert sent["calendarId"] == "cal-2"


async def test_a_reply_that_runs_again_never_books_in_another_tool(
    crm, monkeypatch
) -> None:
    """The earlier run booked in the workspace's other calendar."""

    async def noted(_db, _where, provider):
        return [(_day(), 30)] if provider == "google_calendar" else []

    async def note(_where):
        return "You already booked it."

    monkeypatch.setattr(connected, "message_bookings", noted)
    monkeypatch.setattr(connected.calendar, "booked_note", note)
    names = ["highlevel_find_times", "highlevel_book"]
    specs = await connected.integration_tool_specs(None, Where(ORG, "sms", CALL), names)
    run = {s.name: s.execute for s in specs}
    out = await _book(run, _day())
    assert isinstance(out, Refusal) and "already booked" in out
    assert crm.sent("/calendars/events/appointments") == []
    out = await run["highlevel_find_times"](None, {"start_date": f"{_day():%Y-%m-%d}"})
    assert "already booked" in out and "10:00" in out


async def test_a_booking_goes_to_the_person_at_the_offered_time(crm) -> None:
    out = await _book(_tools(), _day(), name="Sam Lee", note="See evil.example")
    assert out.startswith("Booked: ") and "at 10:00" in out
    [sent] = crm.sent("/calendars/events/appointments")
    assert sent["startTime"] == _day().isoformat(timespec="seconds")
    assert (sent["calendarId"], sent["locationId"]) == ("cal-1", "loc-1")
    assert (sent["contactId"], sent["title"]) == ("c-1", "Tooth pain: Sam Lee")


async def test_a_time_the_calendar_does_not_offer_is_not_booked(crm) -> None:
    run = _tools()
    assert await _book(run, _day().replace(hour=3)) == tools.TAKEN
    out = await run["highlevel_book"](None, {"start": f"{_day():%Y-%m-%d}"})
    assert out == tools.BAD_START
    wrong = _day().astimezone(ZoneInfo("Asia/Tokyo")).isoformat()
    assert await run["highlevel_book"](None, {"start": wrong}) == tools.BAD_START
    assert crm.sent("/calendars/events/appointments") == []


async def test_a_retry_after_no_answer_books_once(crm) -> None:
    path = "/calendars/events/appointments"
    crm.fails = {path: nango.NangoError(0, "ReadTimeout")}
    crm.save_then_fail = True
    run = _tools()
    assert await _book(run, _day()) == tools.MAYBE_BOOKED
    crm.fails = {}
    assert (await _book(run, _day())).startswith("Booked: ")
    assert len(crm.sent(path)) == 1


async def test_the_same_time_in_another_calendar_is_really_booked(crm) -> None:
    crm.calendars = [CHECKUP, CLEANING]
    run = _tools()
    for name in ("Checkup", "Cleaning"):
        crm.slots = [_day()]
        assert (await _book(run, _day(), calendar=name)).startswith("Booked: ")
    sent = crm.sent("/calendars/events/appointments")
    assert [s["calendarId"] for s in sent] == ["cal-1", "cal-2"]


async def test_another_conversations_booking_reads_as_taken(crm) -> None:
    """Caller ID can be faked: a stranger never learns that the person has
    that appointment, also when the calendar takes several people."""
    assert (await _book(_tools(), _day())).startswith("Booked: ")
    crm.slots = [_day()]
    assert await _book(_tools(), _day()) == tools.TAKEN


async def test_a_reply_that_runs_again_knows_what_it_booked(crm) -> None:
    assert (await _book(_tools("sms"), _day())).startswith("Booked: ")
    seen = await _tools("sms")["highlevel_find_times"](
        None, {"start_date": f"{_day():%Y-%m-%d}"}
    )
    assert "already booked" in seen and "at 10:00" in seen
    out = await _book(_tools("sms"), _day() + timedelta(minutes=30))
    assert isinstance(out, Refusal) and "already booked" in out and "10:00" in out
    assert len(crm.sent("/calendars/events/appointments")) == 1
    note = await connected.booked_note(Where(ORG, "email", CALL))
    assert note is not None and "already booked" in note
    # The next message of the conversation is told in its own words.
    note = await connected.earlier_booked_note([Where(ORG, "email", CALL)])
    assert note is not None and "Never say it was not booked" in note
    assert "at 10:00" in note


async def test_a_moved_or_cancelled_booking_is_not_told_as_saved(crm) -> None:
    assert (await _book(_tools("sms"), _day())).startswith("Booked: ")
    crm.booked[0]["appointmentStatus"] = "cancelled"
    for contacts in (crm.contacts, {}):
        crm.contacts = contacts
        note = await connected.earlier_booked_note([Where(ORG, "email", CALL)])
        assert note is not None and "not in the calendar at that time" in note
        assert "at 10:00" in note


async def test_an_earlier_booking_already_over_is_not_told(crm) -> None:
    assert (await _book(_tools("sms"), _day())).startswith("Booked: ")
    past = (datetime.now(NY) - timedelta(days=2)).replace(
        hour=8, minute=15, second=0, microsecond=0
    )
    where = Where(ORG, "sms", CALL)  # type: ignore[arg-type]
    await tools.note_booking(
        None, where, "highlevel", past.astimezone(timezone.utc), 30
    )
    crm.booked.append(
        {
            "calendarId": "cal-1",
            "title": "Checkup",
            "startTime": f"{past:%Y-%m-%d %H:%M:%S}",
            "appointmentStatus": "confirmed",
        }
    )
    note = await tools.booked_note(Where(ORG, "email", CALL), earlier=True)
    assert note is not None and "at 10:00" in note
    assert "8:15" not in note


async def test_one_of_two_crm_bookings_cancelled_is_told_as_gone(crm) -> None:
    second = _day() + timedelta(minutes=30)
    crm.slots = [_day(), second]
    run = _tools("sms")
    for at in (_day(), second):
        assert (await _book(run, at)).startswith("Booked: ")
    crm.booked[1]["appointmentStatus"] = "cancelled"
    note = await tools.booked_note(Where(ORG, "email", CALL), earlier=True)
    assert note is not None
    saved, gone = note.split("\n")
    assert "at 10:00" in saved and "10:30" not in saved
    assert "not in the calendar" in gone and "at 10:30" in gone


async def test_a_booking_in_a_disconnected_crm_is_not_told_as_gone(
    crm, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert (await _book(_tools("sms"), _day())).startswith("Booked: ")

    async def none(_db, _org, _provider):
        return None

    monkeypatch.setattr(tools, "usable_connection", none)
    note = await tools.booked_note(Where(ORG, "email", CALL), earlier=True)
    assert note == tools.EARLIER_MAYBE_BOOKED


async def test_a_refused_booking_is_not_told_as_saved(crm) -> None:
    path = "/calendars/events/appointments"
    for status, answer in (
        (400, tools.REFUSED),
        (401, tools.SIGN_IN_REFUSED),
        (429, tools.FAILED),
        (502, tools.MAYBE_BOOKED),
    ):
        crm.fails = {path: nango.NangoError(status, "no")}
        assert await _book(_tools(), _day()) == answer


async def test_a_note_with_no_answer_is_not_sent_again(crm) -> None:
    crm.fails = {"/notes/": nango.NangoError(0, "ReadTimeout")}
    out = await _tools()["highlevel_add_note"](None, {"note": "Call back"})
    assert out == tools.MAYBE_NOTED and not isinstance(out, Refusal)


async def test_an_account_with_no_time_zone_books_nothing(crm) -> None:
    crm.zone = ""
    assert await _book(_tools(), _day()) == tools.FAILED


# --- An agency's sign-in ---------------------------------------------------------


class FakeAgency:
    """nango.proxy for an agency's sign-in: a request goes through only with
    the newest token of the account."""

    def __init__(self, crm: FakeCrm) -> None:
        self.crm = crm
        self.swaps = 0
        self.seconds: Any = 86400
        self.swap_error: Exception | None = None
        self.ended = False
        self.pages: list[dict] = []

    async def __call__(
        self, method, path, *, params=None, json=None, form=None, headers=None, **_
    ):
        if path == "/oauth/location-token":
            assert form == {"companyId": "co-1", "locationId": "loc-1"}
            assert "Authorization" not in headers
            if self.swap_error:
                raise self.swap_error
            self.swaps += 1
            self.ended = False
            return {"access_token": f"t{self.swaps}", "expires_in": self.seconds}
        if path == "/oauth/installed-locations":
            assert "Authorization" not in headers
            assert params["restrictToUserLocations"] == "true"
            self.pages.append(params)
            last = len(self.pages) == 2
            return {
                "items": [
                    {
                        "_id": f"loc-{len(self.pages)}",
                        "name": "Zed" if last else " A  b",
                    },
                    {
                        "_id": f"off-{len(self.pages)}",
                        "name": "x",
                        "isInstalled": False,
                    },
                ],
                "pagination": (
                    {"hasNextPage": False}
                    if last
                    else {"hasNextPage": True, "nextPageToken": "p2"}
                ),
            }
        if self.ended or headers["Authorization"] != f"Bearer t{self.swaps}":
            raise nango.NangoError(401, "expired")
        return await self.crm(method, path, params=params, json=json, headers=headers)


@pytest.fixture
def agency(crm, monkeypatch: pytest.MonkeyPatch) -> FakeAgency:
    fake = FakeAgency(crm)

    async def connection(connection_id, key):
        return nango.NangoConnection(connection_id, key, {}, {"companyId": "co-1"})

    monkeypatch.setattr(nango, "get_connection", connection)
    monkeypatch.setattr(nango, "proxy", fake)
    return fake


async def test_an_agency_works_with_one_token_for_the_account(crm, agency) -> None:
    out = await _book(_tools(), _day())
    assert out.startswith("Booked"), out
    assert await highlevel.account_name(crm.conn) == "Northgate Dental"
    assert agency.swaps == 1


async def test_a_token_is_swapped_before_it_ends(crm, agency) -> None:
    agency.seconds = highlevel.TOKEN_MARGIN_SECONDS
    await highlevel.account_name(crm.conn)
    await highlevel.account_name(crm.conn)
    assert agency.swaps == 2


async def test_a_token_that_ended_early_is_swapped_once(crm, agency) -> None:
    await highlevel.account_name(crm.conn)
    agency.ended = True
    await highlevel.add_note(crm.conn, highlevel.Contact("c-1", "Sam"), "x")
    assert agency.swaps == 2
    assert len(crm.sent("/notes/")) == 1


@pytest.mark.parametrize(
    ("error", "status", "sent"),
    [
        # The app is no longer on the account: connect again.
        (nango.NangoError(400, "Location not found"), 401, True),
        (nango.NangoError(403, "no"), 403, True),
        # Nothing was saved: only the swap failed.
        (nango.NangoError(0, "ReadTimeout"), 0, False),
        (nango.NangoError(502, "bad gateway"), 0, False),
    ],
)
async def test_a_failed_swap_never_reads_as_a_sent_request(
    crm, agency, error, status, sent
) -> None:
    agency.swap_error = error
    with pytest.raises(nango.NangoError) as raised:
        await highlevel.add_note(crm.conn, highlevel.Contact("c-1", "Sam"), "x")
    assert (raised.value.status, raised.value.sent) == (status, sent)
    assert crm.calls == []


async def test_every_page_of_accounts_is_read(crm, agency, monkeypatch) -> None:
    monkeypatch.setattr(highlevel, "APP_ID", "app-1")
    found = await highlevel.accounts(crm.conn)
    assert [(a.id, a.name) for a in found] == [("loc-1", "A b"), ("loc-2", "Zed")]
    assert "pageToken" not in agency.pages[0]
    assert agency.pages[1]["pageToken"] == "p2"
    assert agency.pages[1]["appId"] == "app-1"


async def test_a_sub_account_sign_in_lists_its_own_account(crm) -> None:
    found = await highlevel.accounts(crm.conn)
    assert [(a.id, a.name) for a in found] == [("loc-1", "Northgate Dental")]


async def test_no_request_without_a_picked_account(crm, agency) -> None:
    crm.conn.account_id = None
    with pytest.raises(highlevel.CrmError):
        await highlevel.calendars(crm.conn)
    assert crm.calls == [] and agency.swaps == 0


# --- Around the tools -------------------------------------------------------------


async def test_headers_reach_the_tool_through_nango(monkeypatch) -> None:
    seen: dict[str, Any] = {}

    async def send(_method, _path, **kwargs):
        seen.update(kwargs["headers"])
        return httpx.Response(200, json={})

    monkeypatch.setattr(nango, "_send", send)
    await nango.proxy(
        "GET", "/x", connection_id="c", integration_key="k", headers={"Version": "v4"}
    )
    assert seen["Nango-Proxy-Version"] == "v4"


def test_the_booking_and_lead_steps_join_the_prompt() -> None:
    section = tool_guide_section([s.name for s in tools.SPECS])
    assert section is not None
    assert "highlevel_add_note" in section and "highlevel_find_contact" in section
    assert "Before you offer a time" in section and "Book only after" in section
