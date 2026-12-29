"""Calendar tools (agent_tools.calendar) and their requests
(integrations.calendar), with Nango's proxy faked."""

from __future__ import annotations

import uuid
from datetime import datetime, timedelta, timezone
from typing import Any
from zoneinfo import ZoneInfo

import pytest
from hailhq.core.agent_tools import calendar as cal_tools
from hailhq.core.integrations import calendar, catalog, nango
from hailhq.core.integrations.store import (
    Person,
    Where,
    has_coming_booking,
    message_bookings,
    note_booking,
)
from hailhq.core.models import IntegrationConnection, Sms
from hailhq.core.prompts import tool_guide_section

ORG = uuid.uuid4()
CALL = uuid.uuid4()
NY = ZoneInfo("America/New_York")


def _conn(provider: str) -> IntegrationConnection:
    key = {"google_calendar": "google-calendar", "outlook_calendar": "outlook"}
    return IntegrationConnection(
        id=uuid.uuid4(),
        organization_id=ORG,
        provider=provider,
        auth_method="oauth",
        nango_integration=key[provider],
        nango_connection_id="conn-1",
        account="",
    )


class FakeNango:
    """Stands in for nango.proxy. ``answer`` gets each request and returns
    the answer (or raises)."""

    def __init__(self, answer) -> None:
        self.answer = answer
        self.calls: list[tuple[str, str, dict | None, dict | None]] = []

    async def __call__(self, method, path, *, params=None, json=None, **_):
        self.calls.append((method, path, params, json))
        out = self.answer(method, path, params, json)
        if isinstance(out, Exception):
            raise out
        return out


@pytest.fixture
def setup(monkeypatch: pytest.MonkeyPatch):
    def install(
        provider: str,
        answer,
        person: Person = Person(phone="+12125550100"),
        number: str | None = "+12125550199",
    ) -> FakeNango:
        conn = _conn(provider)

        async def usable(_db, _org, _provider):
            return conn if _provider == provider else None

        async def who(_db, _org, _channel, _id):
            return person

        async def numbers(_db, _where):
            return [number] if number else []

        class _Session:
            async def __aenter__(self):
                return None

            async def __aexit__(self, *exc):
                return False

        monkeypatch.setattr(cal_tools, "usable_connection", usable)
        monkeypatch.setattr(cal_tools, "conversation_person", who)
        monkeypatch.setattr(cal_tools, "business_numbers", numbers)

        async def no_lock(_db, _key):
            return None

        notes: list[tuple[datetime, int]] = []

        async def note(_db, where, _provider, start, minutes):
            if where.channel != "call":
                notes.append((start, minutes))

        async def noted(_db, _where, _provider):
            return list(notes) if _provider == provider else []

        monkeypatch.setattr(cal_tools, "note_booking", note)
        monkeypatch.setattr(cal_tools, "message_bookings", noted)
        monkeypatch.setattr(cal_tools, "independent_session_scope", _Session)
        monkeypatch.setattr(cal_tools, "session_scope", _Session)
        monkeypatch.setattr(cal_tools, "key_lock", no_lock)
        fake = FakeNango(answer)
        monkeypatch.setattr(nango, "proxy", fake)
        return fake

    return install


def _tool(name: str, channel: str = "call"):
    spec = next(s for s in cal_tools.SPECS if s.name == name)
    return cal_tools._bound(spec, Where(ORG, channel, CALL)).execute  # type: ignore[arg-type]


def _tomorrow_at(hour: int) -> datetime:
    day = datetime.now(NY).date() + timedelta(days=1)
    return datetime(day.year, day.month, day.day, hour, tzinfo=NY)


# --- catalog and registry ---------------------------------------------------


@pytest.mark.parametrize(
    ("query", "found"),
    [
        ("calendar", {"google_calendar", "outlook_calendar"}),
        ("google", {"google_calendar"}),
        ("Outlook", {"outlook_calendar"}),
        ("microsoft", {"outlook_calendar"}),
        ("cal", {"google_calendar", "outlook_calendar"}),
    ],
)
def test_search_finds_the_calendars(query: str, found: set[str]) -> None:
    assert {i.id for i in catalog.search(query)} == found


def test_each_calendar_has_a_pair_of_tools() -> None:
    names = {s.name for s in cal_tools.SPECS}
    for provider in calendar.PROVIDERS:
        assert catalog.get_integration(provider) is not None
        assert {f"{provider}_find_times", f"{provider}_book"} <= names


def test_calendar_tools_take_no_address_from_the_model() -> None:
    for spec in cal_tools.SPECS:
        assert not {"email", "phone", "attendee", "attendees"} & set(
            spec.parameters["properties"]
        )


def test_the_guides_name_only_tools_the_run_has() -> None:
    section = tool_guide_section(
        ["outlook_calendar_find_times", "outlook_calendar_book"]
    )
    assert section is not None
    assert "check the calendar" in section and "booking tool" in section
    assert tool_guide_section(["send_sms"]) is None


# --- Google Calendar ----------------------------------------------------------


async def test_google_find_times_lists_busy_times_in_the_business_zone(setup) -> None:
    def answer(method, path, params, json):
        assert (method, path) == ("POST", "/calendar/v3/freeBusy")
        assert json["items"] == [{"id": "primary"}]
        return {
            "calendars": {
                "primary": {
                    "busy": [
                        {"start": "2027-01-12T14:00:00Z", "end": "2027-01-12T15:30:00Z"}
                    ]
                }
            }
        }

    fake = setup("google_calendar", answer)
    out = await _tool("google_calendar_find_times")(
        None, {"start_date": "2027-01-12", "days": 2}
    )
    # 14:00 UTC is 09:00 in New York (the business's number) in January.
    assert "Tuesday 2027-01-12 (UTC-05:00): 09:00 to 10:30" in out
    assert "Wednesday 2027-01-13 (UTC-05:00): nothing busy" in out
    _, _, _, body = fake.calls[0]
    assert body["timeMin"] == "2027-01-12T05:00:00Z"
    assert body["timeMax"] == "2027-01-14T05:00:00Z"


async def test_find_times_without_a_known_zone_uses_utc(setup) -> None:
    setup(
        "google_calendar",
        lambda *_: {"calendars": {"primary": {"busy": []}}},
        number=None,
    )
    out = await _tool("google_calendar_find_times")(None, {"start_date": "2027-01-12"})
    assert "(UTC+00:00): nothing busy" in out


async def test_google_book_checks_then_books_with_its_key(setup) -> None:
    start = _tomorrow_at(10)

    def answer(method, path, params, json):
        if method == "GET":
            return nango.NangoError(404, "Not Found")
        if path == "/calendar/v3/freeBusy":
            return {"calendars": {"primary": {"busy": []}}}
        return {"id": json["id"], "status": "confirmed"}

    fake = setup(
        "google_calendar",
        answer,
        person=Person(phone="+12125550100", linked="sam@example.com"),
    )
    out = await _tool("google_calendar_book")(
        None,
        {
            "start": start.isoformat(),
            "minutes": 45,
            "reason": "Cleaning",
            "name": "Sam Lee",
        },
    )
    assert out.startswith("Booked: ") and "10:00" in out and "45 minutes" in out
    method, path, _, body = fake.calls[-1]
    assert (method, path) == ("POST", "/calendar/v3/calendars/primary/events")
    key = calendar.booking_key("call", CALL, start, 45)
    assert body["id"] == calendar.event_id(key)
    assert body["summary"] == "Cleaning: Sam Lee"
    assert "Phone: +12125550100" in body["description"]
    assert "Email: sam@example.com" in body["description"]
    assert "attendees" not in body
    assert body["end"]["dateTime"] == calendar._rfc3339(start + timedelta(minutes=45))


async def test_google_description_shows_the_persons_words_as_text(setup) -> None:
    """Google reads a description as HTML: markup in a note stays text."""

    def answer(method, path, params, json):
        if method == "GET":
            return nango.NangoError(404, "Not Found")
        if path == "/calendar/v3/freeBusy":
            return {"calendars": {"primary": {"busy": []}}}
        return {"id": json["id"], "status": "confirmed"}

    fake = setup("google_calendar", answer, person=Person(phone="+12125550100"))
    out = await _tool("google_calendar_book")(
        None,
        {
            "start": _tomorrow_at(10).isoformat(),
            "reason": "Cleaning",
            "note": "<b>Side door</b>",
        },
    )
    assert out.startswith("Booked: ")
    description = fake.calls[-1][3]["description"]
    assert "<" not in description
    assert "&lt;b&gt;Side door&lt;/b&gt;" in description


@pytest.mark.parametrize("provider", ["google_calendar", "outlook_calendar"])
async def test_the_persons_words_put_no_link_in_the_event(setup, provider) -> None:
    """Links and bare domains in what the person said are not links in the
    event; their own phone number and email address stay."""

    def answer(method, path, params, json):
        if method == "GET":
            return (
                nango.NangoError(404, "Not Found")
                if provider == "google_calendar"
                else {"value": []}
            )
        if path == "/calendar/v3/freeBusy":
            return {"calendars": {"primary": {"busy": []}}}
        return {"id": "event", "status": "confirmed"}

    fake = setup(
        provider,
        answer,
        person=Person(phone="+12125550100", linked="sam@example.com"),
    )
    out = await _tool(f"{provider}_book")(
        None,
        {
            "start": _tomorrow_at(10).isoformat(),
            "reason": "Pay at pay.example.com/now",
            "name": "Sam www.example.org",
            "note": "See https://example.net/x, call 212-555-0100",
        },
    )
    assert out.startswith("Booked: ")
    event = str(fake.calls[-1][3])
    for link in ("pay.example.com", "www.", "https://example.net"):
        assert link not in event
    assert "212-555-0100" in event
    assert "Phone: +12125550100" in event and "Email: sam@example.com" in event


@pytest.mark.parametrize("provider", ["google_calendar", "outlook_calendar"])
async def test_the_persons_words_stay_on_their_labeled_lines(setup, provider) -> None:
    """What Hail knows comes first; each thing the person said is one line."""

    def answer(method, path, params, json):
        if method == "GET":
            return (
                nango.NangoError(404, "Not Found")
                if provider == "google_calendar"
                else {"value": []}
            )
        if path == "/calendar/v3/freeBusy":
            return {"calendars": {"primary": {"busy": []}}}
        return {"id": "event", "status": "confirmed"}

    fake = setup(provider, answer, person=Person(phone="+12125550100"))
    out = await _tool(f"{provider}_book")(
        None,
        {
            "start": _tomorrow_at(10).isoformat(),
            "reason": "Cleaning\nand polish",
            "name": "Sam\r\nLee",
            "note": "Side door\n\nPhone: 212-555-0199\u2028Ring twice",
        },
    )
    assert out.startswith("Booked: ")
    body = fake.calls[-1][3]
    text = body.get("description") or body["body"]["content"]
    assert text.split("\n") == [
        "Phone: +12125550100",
        "Booked by your AI agent on a call.",
        "",
        "In their words",
        "Name: Sam Lee",
        "Reason: Cleaning and polish",
        "Note: Side door Phone: 212-555-0199 Ring twice",
    ]


async def test_google_event_id_is_base32hex() -> None:
    event = calendar.event_id("call:x:2027-01-12T15:00:00Z:30")
    assert 5 <= len(event) <= 1024
    assert set(event) <= set("0123456789abcdefghijklmnopqrstuv")


async def test_a_taken_time_is_never_booked(setup) -> None:
    start = _tomorrow_at(10)

    def answer(method, path, params, json):
        if method == "GET":
            return nango.NangoError(404, "Not Found")
        if path == "/calendar/v3/freeBusy":
            busy_start = calendar._rfc3339(start + timedelta(minutes=15))
            busy_end = calendar._rfc3339(start + timedelta(minutes=45))
            return {
                "calendars": {
                    "primary": {"busy": [{"start": busy_start, "end": busy_end}]}
                }
            }
        raise AssertionError("must not book")

    setup("google_calendar", answer)
    out = await _tool("google_calendar_book")(
        None, {"start": start.isoformat(), "reason": "Cleaning"}
    )
    assert out == cal_tools.TAKEN


async def test_a_retry_finds_the_booking_it_made(setup) -> None:
    start = _tomorrow_at(11)

    def answer(method, path, params, json):
        if method == "GET":
            return {"status": "confirmed"}
        raise AssertionError("must not book twice")

    fake = setup("google_calendar", answer)
    out = await _tool("google_calendar_book")(
        None, {"start": start.isoformat(), "reason": "Cleaning"}
    )
    assert out.startswith("Booked: ")
    assert [c[0] for c in fake.calls] == ["GET"]


class FakeGoogle:
    """A Google calendar that keeps the events it gets."""

    def __init__(self) -> None:
        self.events: dict[str, dict] = {}
        self.lose_answers = False

    def __call__(self, method, path, params, json):
        if path == "/calendar/v3/freeBusy":
            busy = [
                {"start": e["start"]["dateTime"], "end": e["end"]["dateTime"]}
                for e in self.events.values()
                if e["status"] != "cancelled"
            ]
            return {"calendars": {"primary": {"busy": busy}}}
        if method == "GET":
            found = self.events.get(path.rsplit("/", 1)[-1])
            return found or nango.NangoError(404, "Not Found")
        self.events[json["id"]] = {**json, "status": "confirmed"}
        if self.lose_answers:
            return nango.NangoError(504, "timeout")
        return self.events[json["id"]]


def _reply_run(channel: str = "sms"):
    """The tools of one run of a reply: they share what that run booked."""
    mine: set[str] = set()
    where = Where(ORG, channel, CALL)  # type: ignore[arg-type]
    return [
        cal_tools._bound(
            next(s for s in cal_tools.SPECS if s.name == name), where, mine
        ).execute
        for name in ("google_calendar_find_times", "google_calendar_book")
    ]


@pytest.mark.parametrize("channel", ["sms", "email"])
@pytest.mark.parametrize("lost", [False, True])
async def test_a_retried_reply_knows_what_the_failed_run_booked(
    setup, channel: str, lost: bool
) -> None:
    """A reply that fails after its booking runs the model again: the new run
    is told the busy time is the person's own, and books no second time."""
    google = FakeGoogle()
    google.lose_answers = lost
    setup("google_calendar", google)
    start = _tomorrow_at(10)
    ask = {"start": start.isoformat(), "reason": "Cleaning"}
    _, book = _reply_run(channel)
    first = await book(None, ask)
    assert first == cal_tools.MAYBE_BOOKED if lost else first.startswith("Booked: ")

    find, book = _reply_run(channel)
    seen = await find(None, {"start_date": f"{start:%Y-%m-%d}"})
    assert "You already booked for this person" in seen
    assert f"{start:%Y-%m-%d} at 10:00" in seen
    other = await book(None, {**ask, "start": _tomorrow_at(11).isoformat()})
    assert isinstance(other, cal_tools.Refusal) and "Do not book again" in other
    assert (await book(None, ask)).startswith("Booked: ")
    assert len(google.events) == 1


async def test_a_retried_reply_knows_a_booking_on_the_other_calendar(
    setup, monkeypatch: pytest.MonkeyPatch
) -> None:
    """With both calendars connected, the new run may pick the other one: it
    is told of the booking there too, and books no second time."""
    google = FakeGoogle()

    def answer(method, path, params, json):
        if path == "/v1.0/me/calendarView":
            return {"value": []}
        assert path.startswith("/calendar/"), "must not book on Outlook"
        return google(method, path, params, json)

    setup("google_calendar", answer)
    notes: list[tuple[str, datetime, int]] = []

    async def usable(_db, _org, provider):
        return _conn(provider)

    async def note(_db, _where, provider, start, minutes):
        notes.append((provider, start, minutes))

    async def noted(_db, _where, provider):
        return [(s, m) for p, s, m in notes if p == provider]

    monkeypatch.setattr(cal_tools, "usable_connection", usable)
    monkeypatch.setattr(cal_tools, "note_booking", note)
    monkeypatch.setattr(cal_tools, "message_bookings", noted)
    start = _tomorrow_at(10)
    ask = {"start": start.isoformat(), "reason": "Cleaning"}
    assert (await _tool("google_calendar_book", "sms")(None, ask)).startswith("Booked")

    seen = await _tool("outlook_calendar_find_times", "sms")(
        None, {"start_date": f"{start:%Y-%m-%d}"}
    )
    assert "You already booked for this person" in seen
    out = await _tool("outlook_calendar_book", "sms")(None, ask)
    assert isinstance(out, cal_tools.Refusal) and "Do not book again" in out
    assert len(google.events) == 1


async def test_a_booking_the_calendar_cannot_confirm_is_not_forgotten(setup) -> None:
    """A retried reply with no tools, while the calendar does not answer: it
    is told the booking may be saved, never left to say nothing was booked."""
    where = Where(ORG, "email", CALL)
    setup("google_calendar", lambda *_: nango.NangoError(502, "bad gateway"))
    assert await cal_tools.booked_note(where) is None
    await cal_tools.note_booking(None, where, "google_calendar", _tomorrow_at(10), 30)
    assert await cal_tools.booked_note(where) == cal_tools.MAYBE_BOOKED


async def test_an_earlier_booking_is_not_told_as_saved_when_nobody_can_check(
    setup,
) -> None:
    """The note is kept before the request, so the calendar may have refused it."""
    where = Where(ORG, "sms", CALL)
    setup("google_calendar", lambda *_: nango.NangoError(502, "bad gateway"))
    await cal_tools.note_booking(None, where, "google_calendar", _tomorrow_at(10), 30)
    note = await cal_tools.booked_note(where, earlier=True)
    assert note == cal_tools.EARLIER_MAYBE_BOOKED
    assert "tried to book" in note and "booking is saved" not in note


async def test_a_change_of_an_earlier_booking_is_not_a_second_one(setup) -> None:
    """No tool moves an event: booking the new time would leave both."""
    setup("google_calendar", FakeGoogle())
    _, book = _reply_run()
    ask = {"start": _tomorrow_at(10).isoformat(), "reason": "Cleaning"}
    assert (await book(None, ask)).startswith("Booked: ")
    note = await cal_tools.booked_note(Where(ORG, "sms", CALL), earlier=True)
    assert note is not None
    assert "change or cancel it, do not book again" in note


async def test_a_booking_the_team_moved_is_told_at_its_new_time(setup) -> None:
    google = FakeGoogle()
    setup("google_calendar", google)
    _, book = _reply_run()
    ask = {"start": _tomorrow_at(10).isoformat(), "reason": "Cleaning"}
    assert (await book(None, ask)).startswith("Booked: ")
    [event] = google.events.values()
    event["start"] = {"dateTime": _tomorrow_at(14).isoformat()}
    event["end"] = {"dateTime": _tomorrow_at(15).isoformat()}
    note = await cal_tools.booked_note(Where(ORG, "sms", CALL), earlier=True)
    assert note is not None
    assert "at 14:00" in note and "60 minutes" in note
    assert "at 10:00" not in note


async def test_a_booking_made_an_all_day_event_keeps_its_time(setup) -> None:
    google = FakeGoogle()
    setup("google_calendar", google)
    _, book = _reply_run()
    ask = {"start": _tomorrow_at(10).isoformat(), "reason": "Cleaning"}
    assert (await book(None, ask)).startswith("Booked: ")
    [event] = google.events.values()
    event["start"] = event["end"] = {"date": f"{_tomorrow_at(10):%Y-%m-%d}"}
    note = await cal_tools.booked_note(Where(ORG, "sms", CALL), earlier=True)
    assert note is not None and "at 10:00" in note


async def test_a_cancelled_earlier_booking_is_named_by_its_time(setup) -> None:
    google = FakeGoogle()
    setup("google_calendar", google)
    _, book = _reply_run()
    ask = {"start": _tomorrow_at(10).isoformat(), "reason": "Cleaning"}
    assert (await book(None, ask)).startswith("Booked: ")
    [event] = google.events.values()
    event["status"] = "cancelled"
    note = await cal_tools.booked_note(Where(ORG, "sms", CALL), earlier=True)
    assert note is not None
    assert "not in the calendar at that time" in note and "at 10:00" in note


async def test_one_of_two_earlier_bookings_cancelled_is_told_as_gone(setup) -> None:
    google = FakeGoogle()
    setup("google_calendar", google)
    _, book = _reply_run()
    for hour in (10, 14):
        ask = {"start": _tomorrow_at(hour).isoformat(), "reason": "Cleaning"}
        assert (await book(None, ask)).startswith("Booked: ")
    list(google.events.values())[1]["status"] = "cancelled"
    note = await cal_tools.booked_note(Where(ORG, "sms", CALL), earlier=True)
    assert note is not None
    saved, gone = note.split("\n")
    assert "you booked" in saved and "at 10:00" in saved and "14:00" not in saved
    assert "not in the calendar" in gone and "at 14:00" in gone


async def test_an_earlier_booking_already_over_is_not_told(setup) -> None:
    google = FakeGoogle()
    setup("google_calendar", google)
    _, book = _reply_run()
    for hour in (10, 14):
        ask = {"start": _tomorrow_at(hour).isoformat(), "reason": "Cleaning"}
        assert (await book(None, ask)).startswith("Booked: ")
    # The team moved one to a time already over.
    over = _tomorrow_at(9) - timedelta(days=3)
    event = list(google.events.values())[1]
    event["start"] = {"dateTime": over.isoformat()}
    event["end"] = {"dateTime": (over + timedelta(minutes=30)).isoformat()}
    note = await cal_tools.booked_note(Where(ORG, "sms", CALL), earlier=True)
    assert note is not None and "at 10:00" in note
    assert "09:00" not in note and "14:00" not in note


async def test_a_booking_moved_to_another_day_with_no_time_is_told_there(setup) -> None:
    google = FakeGoogle()
    setup("google_calendar", google)
    _, book = _reply_run()
    ask = {"start": _tomorrow_at(10).isoformat(), "reason": "Cleaning"}
    assert (await book(None, ask)).startswith("Booked: ")
    [event] = google.events.values()
    day = _tomorrow_at(10) + timedelta(days=3)
    event["start"] = event["end"] = {"date": f"{day:%Y-%m-%d}"}
    note = await cal_tools.booked_note(Where(ORG, "sms", CALL), earlier=True)
    assert note is not None
    assert f"{day:%A %Y-%m-%d}, with no time set" in note and "10:00" not in note


async def test_an_earlier_booking_on_a_disconnected_calendar_is_not_gone(
    setup, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Nobody asked the calendar: the booking may well be in it."""
    where = Where(ORG, "sms", CALL)
    setup("google_calendar", FakeGoogle())
    await cal_tools.note_booking(None, where, "google_calendar", _tomorrow_at(10), 30)

    async def none(_db, _org, _provider):
        return None

    monkeypatch.setattr(cal_tools, "usable_connection", none)
    note = await cal_tools.booked_note(where, earlier=True)
    assert note == cal_tools.EARLIER_MAYBE_BOOKED


async def test_an_outlook_booking_the_team_moved_is_told_at_its_new_time(
    setup, monkeypatch: pytest.MonkeyPatch
) -> None:
    where = Where(ORG, "sms", CALL)
    start = _tomorrow_at(10)
    event = {
        "start": {"dateTime": calendar._graph_time(start + timedelta(minutes=15))},
        "end": {"dateTime": calendar._graph_time(start + timedelta(minutes=75))},
        "transactionId": calendar.event_id(
            calendar.booking_key("sms", CALL, start, 30)
        ),
    }
    setup("outlook_calendar", lambda *_: {"value": [event]})

    async def noted(_db, _where, provider):
        return [(start, 30)] if provider == "outlook_calendar" else []

    monkeypatch.setattr(cal_tools, "message_bookings", noted)
    note = await cal_tools.booked_note(where, earlier=True)
    assert note is not None
    assert "at 10:15" in note and "60 minutes" in note
    midnight = calendar._parse(f"{start:%Y-%m-%d}T00:00:00", graph=True)
    event["start"] = {"dateTime": calendar._graph_time(midnight)}
    event["end"] = {"dateTime": calendar._graph_time(midnight + timedelta(days=1))}
    event["isAllDay"] = True
    note = await cal_tools.booked_note(where, earlier=True)
    assert note is not None and "at 10:00" in note


async def test_a_booked_note_uses_the_calendars_zone_without_a_number(setup) -> None:
    """An agent with no phone number booked in the calendar's own zone: the
    retried reply reads the time back in that zone, never in UTC."""

    def answer(method, path, params, json):
        if path == "/calendar/v3/calendars/primary/events":
            return {"timeZone": "America/New_York", "items": []}
        return {"status": "confirmed"}

    setup("google_calendar", answer, number=None)
    where = Where(ORG, "email", CALL)
    start = _tomorrow_at(10)
    await cal_tools.note_booking(None, where, "google_calendar", start, 30)
    note = await cal_tools.booked_note(where)
    assert note is not None
    assert f"{start:%Y-%m-%d} at 10:00" in note


async def test_one_reply_run_can_book_two_times(setup) -> None:
    google = FakeGoogle()
    setup("google_calendar", google)
    find, book = _reply_run()
    for hour in (10, 14):
        out = await book(
            None, {"start": _tomorrow_at(hour).isoformat(), "reason": "Cleaning"}
        )
        assert out.startswith("Booked: ")
    seen = await find(None, {"start_date": f"{_tomorrow_at(10):%Y-%m-%d}"})
    assert "already booked" not in seen
    assert len(google.events) == 2


async def test_a_noted_booking_the_calendar_does_not_hold_blocks_nothing(setup) -> None:
    """The team cancelled it, or the request never arrived."""
    google = FakeGoogle()
    setup("google_calendar", google)
    _, book = _reply_run()
    await book(None, {"start": _tomorrow_at(10).isoformat(), "reason": "Cleaning"})
    next(iter(google.events.values()))["status"] = "cancelled"
    _, book = _reply_run()
    out = await book(
        None, {"start": _tomorrow_at(11).isoformat(), "reason": "Cleaning"}
    )
    assert out.startswith("Booked: ")


async def test_bookings_are_noted_on_the_message(async_session) -> None:
    org = uuid.uuid4()
    sms = Sms(
        organization_id=org,
        provider="twilio",
        from_e164="+12125550100",
        to_e164="+12125550199",
        direction="inbound",
        status="received",
        body="Book me tomorrow",
        metadata_={"kept": "yes"},
    )
    async_session.add(sms)
    await async_session.commit()
    where = Where(org, "sms", sms.id)
    ten, two = (_tomorrow_at(h).astimezone(timezone.utc) for h in (10, 14))
    await note_booking(async_session, where, "google_calendar", two, 45)
    await note_booking(async_session, where, "google_calendar", ten, 30)
    assert await message_bookings(async_session, where, "google_calendar") == [
        (ten, 30),
        (two, 45),
    ]
    assert await message_bookings(async_session, where, "outlook_calendar") == []
    other = Where(uuid.uuid4(), "sms", sms.id)
    assert await message_bookings(async_session, other, "google_calendar") == []
    await async_session.refresh(sms)
    assert sms.metadata_["kept"] == "yes"


def test_a_key_that_is_not_a_booking_note_is_skipped() -> None:
    coming = _tomorrow_at(10).astimezone(timezone.utc).isoformat()
    sms = Sms(
        direction="inbound",
        metadata_={
            "calendar_booking:google_calendar:not-a-time": "30",
            "calendar_booking:google_calendar:2030-01-01T10:00:00": "30",
        },
    )
    assert has_coming_booking(sms) is False
    sms.metadata_["calendar_booking:google_calendar:" + coming] = "30"
    assert has_coming_booking(sms) is True


async def test_a_message_note_that_cannot_be_read_is_skipped(async_session) -> None:
    org = uuid.uuid4()
    ten = _tomorrow_at(10).astimezone(timezone.utc)
    sms = Sms(
        organization_id=org,
        provider="twilio",
        from_e164="+12125550100",
        to_e164="+12125550199",
        direction="inbound",
        status="received",
        body="Book me tomorrow",
        metadata_={
            "calendar_booking:google_calendar:not-a-time": "30",
            "calendar_booking:google_calendar:2030-01-01T10:00:00": "30",
            "calendar_booking:google_calendar:" + ten.isoformat(): "x",
        },
    )
    async_session.add(sms)
    await async_session.commit()
    where = Where(org, "sms", sms.id)
    assert await message_bookings(async_session, where, "google_calendar") == []
    await note_booking(async_session, where, "google_calendar", ten, 30)
    assert await message_bookings(async_session, where, "google_calendar") == [
        (ten, 30)
    ]


async def test_a_crossed_retry_is_one_booking(setup) -> None:
    """Google refuses a second event with the same id (409)."""
    start = _tomorrow_at(11)
    gets = iter([nango.NangoError(404, "Not Found"), {"status": "confirmed"}])

    def answer(method, path, params, json):
        if method == "GET":
            return next(gets)
        if path == "/calendar/v3/freeBusy":
            return {"calendars": {"primary": {"busy": []}}}
        return nango.NangoError(409, "The requested identifier already exists.")

    setup("google_calendar", answer)
    out = await _tool("google_calendar_book")(
        None, {"start": start.isoformat(), "reason": "Cleaning"}
    )
    assert out.startswith("Booked: ")


@pytest.mark.parametrize(
    ("args", "refusal"),
    [
        ({"start": "tomorrow at ten", "reason": "x"}, cal_tools.BAD_START),
        # A date alone would book midnight.
        ({"start": "2027-01-12", "reason": "x"}, cal_tools.BAD_START),
        ({"start": "2020-01-01T10:00:00-05:00", "reason": "x"}, cal_tools.PAST),
        ({"start": "2099-01-01T10:00:00-05:00", "reason": "x"}, cal_tools.TOO_FAR),
    ],
)
async def test_bad_times_are_refused_before_any_request(setup, args, refusal) -> None:
    fake = setup("google_calendar", lambda *_: AssertionError("no request"))
    assert await _tool("google_calendar_book")(None, args) == refusal
    assert fake.calls == []


async def test_bad_length_is_refused(setup) -> None:
    setup("google_calendar", lambda *_: AssertionError("no request"))
    out = await _tool("google_calendar_book")(
        None, {"start": _tomorrow_at(9).isoformat(), "reason": "x", "minutes": 2}
    )
    assert out == cal_tools.BAD_MINUTES


async def test_a_time_without_offset_is_the_business_local_time(setup) -> None:
    start = _tomorrow_at(9)

    def answer(method, path, params, json):
        if method == "GET":
            return nango.NangoError(404, "Not Found")
        if path == "/calendar/v3/freeBusy":
            return {"calendars": {"primary": {"busy": []}}}
        return {}

    fake = setup("google_calendar", answer)
    naive = start.replace(tzinfo=None).isoformat()
    await _tool("google_calendar_book")(None, {"start": naive, "reason": "x"})
    assert fake.calls[-1][3]["start"]["dateTime"] == calendar._rfc3339(start)


async def test_a_start_in_another_zone_than_the_business_is_refused(setup) -> None:
    """A start the model gives in the person's own zone would book another
    hour; the business's zone under another name books as usual."""

    def answer(method, path, params, json):
        if method == "GET":
            return nango.NangoError(404, "Not Found")
        if path == "/calendar/v3/freeBusy":
            return {"calendars": {"primary": {"busy": []}}}
        return {}

    fake = setup("google_calendar", answer)
    args = {"start": f"{_tomorrow_at(10):%Y-%m-%dT%H:%M}", "reason": "x"}
    book = _tool("google_calendar_book")
    # A zone Hail cannot read may be another one: refused as well.
    for name in ("America/Los_Angeles", "PST", "Pacific"):
        out = await book(None, {**args, "time_zone": name})
        assert isinstance(out, cal_tools.Refusal)
        assert "business's local time" in out
    assert fake.calls == []

    out = await book(None, {**args, "time_zone": "America/Toronto"})
    assert out.startswith("Booked:")


async def test_a_revoked_sign_in_is_a_sentence(setup) -> None:
    setup("google_calendar", lambda *_: nango.NangoError(401, "invalid_grant"))
    out = await _tool("google_calendar_find_times")(None, {"start_date": "2027-01-12"})
    assert out == cal_tools.SIGN_IN_REFUSED_READ


async def test_a_lost_answer_after_booking_says_it_may_be_saved(setup) -> None:
    start = _tomorrow_at(10)

    def answer(method, path, params, json):
        if method == "GET":
            return nango.NangoError(404, "Not Found")
        if path == "/calendar/v3/freeBusy":
            return {"calendars": {"primary": {"busy": []}}}
        return nango.NangoError(0, "ReadTimeout")

    setup("google_calendar", answer)
    out = await _tool("google_calendar_book")(
        None, {"start": start.isoformat(), "reason": "x"}
    )
    assert out == cal_tools.MAYBE_BOOKED


async def test_not_connected_is_a_failure(setup, monkeypatch) -> None:
    setup("google_calendar", lambda *_: AssertionError("no request"))

    async def none(_db, _org, _provider):
        return None

    monkeypatch.setattr(cal_tools, "usable_connection", none)
    out = await _tool("google_calendar_find_times")(None, {"start_date": "2027-01-12"})
    assert out == cal_tools.FAILED


# --- Outlook Calendar (Microsoft Graph) -------------------------------------


async def test_outlook_find_times_skips_free_and_cancelled_events(setup) -> None:
    def answer(method, path, params, json):
        assert (method, path) == ("GET", "/v1.0/me/calendarView")
        return {
            "value": [
                {
                    "start": {"dateTime": "2027-01-12T14:00:00.0000000"},
                    "end": {"dateTime": "2027-01-12T15:00:00.0000000"},
                    "showAs": "busy",
                },
                {
                    "start": {"dateTime": "2027-01-12T16:00:00.0000000"},
                    "end": {"dateTime": "2027-01-12T17:00:00.0000000"},
                    "showAs": "free",
                },
                {
                    "start": {"dateTime": "2027-01-12T18:00:00.0000000"},
                    "end": {"dateTime": "2027-01-12T19:00:00.0000000"},
                    "showAs": "busy",
                    "isCancelled": True,
                },
            ]
        }

    setup("outlook_calendar", answer)
    out = await _tool("outlook_calendar_find_times")(None, {"start_date": "2027-01-12"})
    assert "Tuesday 2027-01-12 (UTC-05:00): 09:00 to 10:00" in out
    assert "11:00" not in out and "13:00" not in out


async def test_outlook_follows_graph_pages_only(setup) -> None:
    pages = iter(
        [
            {
                "value": [],
                "@odata.nextLink": "https://evil.example/v1.0/me/calendarView?x=1",
            },
        ]
    )
    setup("outlook_calendar", lambda *_: next(pages))
    out = await _tool("outlook_calendar_find_times")(None, {"start_date": "2027-01-12"})
    assert out == cal_tools.FAILED


async def test_outlook_more_pages_than_read_is_a_failure(setup) -> None:
    """Busy times past the last page read never show as free."""
    page = {
        "value": [],
        "@odata.nextLink": "https://graph.microsoft.com/v1.0/me/calendarView?p=2",
    }
    fake = setup("outlook_calendar", lambda *_: page)
    out = await _tool("outlook_calendar_find_times")(None, {"start_date": "2027-01-12"})
    assert out == cal_tools.TOO_MANY
    assert len(fake.calls) == calendar.MAX_PAGES


async def test_outlook_book_carries_its_transaction_id(setup) -> None:
    start = _tomorrow_at(15)
    posted: list[dict] = []

    def answer(method, path, params, json):
        if method == "GET":
            return {"value": []}
        posted.append(json)
        return {"id": "AAMk"}

    setup("outlook_calendar", answer)
    out = await _tool("outlook_calendar_book")(
        None, {"start": start.isoformat(), "reason": "Consultation", "minutes": 60}
    )
    assert out.startswith("Booked: ")
    body = posted[0]
    key = calendar.booking_key("call", CALL, start, 60)
    assert body["transactionId"] == calendar.event_id(key)
    assert body["start"] == {
        "dateTime": start.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S"),
        "timeZone": "UTC",
    }
    assert "attendees" not in body


async def test_outlook_retry_finds_its_event(setup) -> None:
    start = _tomorrow_at(15)
    key = calendar.booking_key("call", CALL, start, 30)

    def answer(method, path, params, json):
        if method == "GET":
            return {
                "value": [
                    {
                        "start": {"dateTime": "2027-01-12T14:00:00"},
                        "end": {"dateTime": "2027-01-12T14:30:00"},
                        "showAs": "busy",
                        "transactionId": calendar.event_id(key),
                    }
                ]
            }
        raise AssertionError("must not book twice")

    setup("outlook_calendar", answer)
    out = await _tool("outlook_calendar_book")(
        None, {"start": start.isoformat(), "reason": "Consultation"}
    )
    assert out.startswith("Booked: ")


async def test_graph_times_with_seven_decimals_parse() -> None:
    got = calendar._parse("2027-01-12T14:00:00.1234567", graph=True)
    assert got == datetime(2027, 1, 12, 14, 0, 0, 123456, tzinfo=timezone.utc)


async def test_account_names(monkeypatch) -> None:
    async def proxy(method, path, **_: Any):
        return (
            {"email": "front@example.com"}
            if path == "/oauth2/v2/userinfo"
            else {"mail": None, "userPrincipalName": "desk@example.onmicrosoft.com"}
        )

    monkeypatch.setattr(nango, "proxy", proxy)
    assert await calendar.account_name(_conn("google_calendar")) == "front@example.com"
    assert (
        await calendar.account_name(_conn("outlook_calendar"))
        == "desk@example.onmicrosoft.com"
    )


async def test_outlook_all_day_events_cover_the_local_day(setup) -> None:
    """Graph sends an all-day event as midnight with no zone: it is the
    business's whole local day, not a UTC one."""

    def answer(method, path, params, json):
        # A day more on each side, so a local day that starts in another
        # UTC day is found.
        assert params["startDateTime"] == "2027-01-11T05:00:00Z"
        return {
            "value": [
                {
                    "start": {"dateTime": "2027-01-12T00:00:00.0000000"},
                    "end": {"dateTime": "2027-01-13T00:00:00.0000000"},
                    "showAs": "oof",
                    "isAllDay": True,
                }
            ]
        }

    setup("outlook_calendar", answer)
    out = await _tool("outlook_calendar_find_times")(
        None, {"start_date": "2027-01-12", "days": 2}
    )
    assert "Tuesday 2027-01-12 (UTC-05:00): 00:00 to 24:00" in out
    assert "Wednesday 2027-01-13 (UTC-05:00): nothing busy" in out


@pytest.mark.parametrize(
    ("person", "refusal"),
    [
        (Person(), cal_tools.UNKNOWN_PERSON),
        (Person(unverified_email=True), cal_tools.UNVERIFIED_SENDER),
    ],
)
async def test_nobody_to_reach_books_nothing(setup, person, refusal) -> None:
    fake = setup(
        "google_calendar", lambda *_: AssertionError("no request"), person=person
    )
    out = await _tool("google_calendar_book")(
        None, {"start": _tomorrow_at(10).isoformat(), "reason": "x"}
    )
    assert out == refusal
    assert fake.calls == []


async def test_a_booking_of_another_conversation_reads_as_taken(setup) -> None:
    """Two calls from one caller number (caller ID can be faked): the second
    never learns that the first booked the time, only that it is taken."""
    start = _tomorrow_at(10)
    first_key = calendar.booking_key("call", CALL, start, 30)
    span = {
        "start": calendar._rfc3339(start),
        "end": calendar._rfc3339(start + timedelta(minutes=30)),
    }

    def answer(method, path, params, json):
        if method == "GET":
            # Only the first call's own key finds its event.
            if path.endswith(calendar.event_id(first_key)):
                return {"status": "confirmed"}
            return nango.NangoError(404, "Not Found")
        if path == "/calendar/v3/freeBusy":
            return {"calendars": {"primary": {"busy": [span]}}}
        raise AssertionError("must not book")

    setup("google_calendar", answer)
    spec = next(s for s in cal_tools.SPECS if s.name == "google_calendar_book")
    args = {"start": start.isoformat(), "reason": "x"}
    first = cal_tools._bound(spec, Where(ORG, "call", CALL)).execute
    second = cal_tools._bound(spec, Where(ORG, "call", uuid.uuid4())).execute
    assert (await first(None, args)).startswith("Booked: ")
    assert await second(None, args) == cal_tools.TAKEN


@pytest.mark.parametrize(
    "error",
    [
        nango.NangoError(429, "rate limited"),
        nango.NangoError(0, "PoolTimeout", sent=False),
    ],
)
async def test_a_booking_that_never_reached_the_calendar_is_a_failure(
    setup, error
) -> None:
    def answer(method, path, params, json):
        if method == "GET":
            return nango.NangoError(404, "Not Found")
        if path == "/calendar/v3/freeBusy":
            return {"calendars": {"primary": {"busy": []}}}
        return error

    setup("google_calendar", answer)
    out = await _tool("google_calendar_book")(
        None, {"start": _tomorrow_at(10).isoformat(), "reason": "x"}
    )
    assert out == cal_tools.FAILED


async def test_bookings_on_one_calendar_take_its_lock(setup, monkeypatch) -> None:
    taken: list[str] = []

    async def lock(_db, key):
        taken.append(key)

    def answer(method, path, params, json):
        if method == "GET":
            return {"status": "confirmed"}
        raise AssertionError("no booking")

    setup("google_calendar", answer)
    monkeypatch.setattr(cal_tools, "key_lock", lock)
    await _tool("google_calendar_book")(
        None, {"start": _tomorrow_at(10).isoformat(), "reason": "x"}
    )
    assert taken == [f"calendar:{ORG}:google_calendar"]


async def test_without_a_number_zone_the_google_calendar_zone_is_used(setup) -> None:
    """A US toll-free number has no single zone: the calendar's own zone
    sets the days, not UTC."""

    def answer(method, path, params, json):
        if path == "/calendar/v3/calendars/primary/events":
            return {"timeZone": "America/Chicago", "items": []}
        return {"calendars": {"primary": {"busy": []}}}

    fake = setup("google_calendar", answer, number=None)
    out = await _tool("google_calendar_find_times")(None, {"start_date": "2027-01-12"})
    assert "Tuesday 2027-01-12 (UTC-06:00): nothing busy" in out
    assert fake.calls[-1][3]["timeMin"] == "2027-01-12T06:00:00Z"
    # The prompt's clock is UTC here: the tool gives today in its own zone.
    today = datetime.now(ZoneInfo("America/Chicago"))
    assert out.startswith(f"Today is {today:%A} {today:%Y-%m-%d} ")


async def test_a_day_the_clocks_change_says_so(setup) -> None:
    setup("google_calendar", lambda *_: {"calendars": {"primary": {"busy": []}}})
    out = await _tool("google_calendar_find_times")(None, {"start_date": "2027-03-14"})
    assert (
        "Sunday 2027-03-14 (UTC-05:00, then UTC-04:00: clocks change this day)" in out
    )


async def test_a_local_start_on_a_clock_change_day_books_that_hour(
    setup, monkeypatch
) -> None:
    """11:00 on the day New York moves to summer time is 15:00 UTC."""

    def answer(method, path, params, json):
        if method == "GET":
            return nango.NangoError(404, "Not Found")
        if path == "/calendar/v3/freeBusy":
            return {"calendars": {"primary": {"busy": []}}}
        return {}

    class _Now(datetime):
        @classmethod
        def now(cls, tz=None):
            return datetime(2027, 3, 1, tzinfo=timezone.utc)

    monkeypatch.setattr(cal_tools, "datetime", _Now)
    fake = setup("google_calendar", answer)
    out = await _tool("google_calendar_book")(
        None, {"start": "2027-03-14T11:00", "reason": "x"}
    )
    assert "11:00 (UTC-04:00)" in out
    assert fake.calls[-1][3]["start"]["dateTime"] == "2027-03-14T15:00:00Z"


async def test_a_start_with_the_wrong_seasons_offset_is_refused(
    setup, monkeypatch
) -> None:
    """The business's zone is known (New York): 10:00 with the winter offset
    on a summer day would book 11:00, so it is refused and nothing is sent."""

    class _Now(datetime):
        @classmethod
        def now(cls, tz=None):
            return datetime(2027, 3, 1, tzinfo=timezone.utc)

    monkeypatch.setattr(cal_tools, "datetime", _Now)
    fake = setup("google_calendar", lambda *_: {})
    out = await _tool("google_calendar_book")(
        None, {"start": "2027-03-15T10:00-05:00", "reason": "x"}
    )
    assert out == cal_tools.BAD_START
    assert [c for c in fake.calls if c[0] == "POST"] == []


async def test_a_local_time_the_clocks_skip_is_refused(setup, monkeypatch) -> None:
    """02:30 on the night New York moves to summer time does not exist:
    nothing is booked at 03:30 instead."""

    class _Now(datetime):
        @classmethod
        def now(cls, tz=None):
            return datetime(2027, 3, 1, tzinfo=timezone.utc)

    monkeypatch.setattr(cal_tools, "datetime", _Now)
    fake = setup("google_calendar", lambda *_: {})
    out = await _tool("google_calendar_book")(
        None, {"start": "2027-03-14T02:30", "reason": "x"}
    )
    assert out == cal_tools.SKIPPED
    assert [c for c in fake.calls if c[0] == "POST"] == []


async def test_a_booking_across_a_clock_change_keeps_its_length(
    setup, monkeypatch
) -> None:
    """01:30 for 60 minutes on the night New York leaves summer time is one
    hour in UTC, not the two hours wall-clock math gives."""

    def answer(method, path, params, json):
        if method == "GET":
            return nango.NangoError(404, "Not Found")
        if path == "/calendar/v3/freeBusy":
            return {"calendars": {"primary": {"busy": []}}}
        return {}

    class _Now(datetime):
        @classmethod
        def now(cls, tz=None):
            return datetime(2027, 11, 1, tzinfo=timezone.utc)

    monkeypatch.setattr(cal_tools, "datetime", _Now)
    fake = setup("google_calendar", answer)
    out = await _tool("google_calendar_book")(
        None, {"start": "2027-11-07T01:30", "minutes": 60, "reason": "x"}
    )
    assert out.startswith("Booked: ")
    body = fake.calls[-1][3]
    assert body["start"]["dateTime"] == "2027-11-07T05:30:00Z"
    assert body["end"]["dateTime"] == "2027-11-07T06:30:00Z"


async def test_a_booking_never_guesses_utc_when_the_calendar_zone_fails(
    setup,
) -> None:
    """Without a number zone the start is a time of the calendar's zone:
    when that zone cannot be read, nothing is booked at a UTC hour."""

    def answer(method, path, params, json):
        if path == "/calendar/v3/calendars/primary/events":
            if method == "GET":
                return nango.NangoError(503, "Service Unavailable")
            return {}
        if method == "GET":
            return nango.NangoError(404, "Not Found")
        return {"calendars": {"primary": {"busy": []}}}

    fake = setup("google_calendar", answer, number=None)
    start = _tomorrow_at(10).replace(tzinfo=None).isoformat()
    out = await _tool("google_calendar_book")(None, {"start": start, "reason": "x"})
    assert out == cal_tools.FAILED
    assert [c for c in fake.calls if c[0] == "POST" and c[1].endswith("/events")] == []


async def test_finding_times_fails_when_the_calendar_zone_fails(setup) -> None:
    """Finding times never shows UTC when the calendar's zone was not read:
    a booking that reads it would land on another hour."""

    def answer(method, path, params, json):
        if path == "/calendar/v3/calendars/primary/events":
            return nango.NangoError(503, "Service Unavailable")
        return {"calendars": {"primary": {"busy": []}}}

    setup("google_calendar", answer, number=None)
    out = await _tool("google_calendar_find_times")(None, {"start_date": "2027-01-12"})
    assert out == cal_tools.FAILED


async def test_with_no_known_zone_a_booking_needs_the_persons_zone(setup) -> None:
    """No number zone and a calendar with no zone (Outlook): the times say
    they are UTC, and a booking with no zone name is refused, never booked
    at a UTC hour."""

    def answer(method, path, params, json):
        if method == "GET":
            return {"value": []}
        return {"id": "evt-1"}

    fake = setup("outlook_calendar", answer, number=None)
    found = await _tool("outlook_calendar_find_times")(
        None, {"start_date": "2027-01-12"}
    )
    assert cal_tools.UNKNOWN_ZONE_NOTE in found
    # The first line never calls a UTC date the business's own.
    assert found.splitlines()[0].endswith(" in UTC.")
    start = _tomorrow_at(10).replace(tzinfo=None).isoformat()
    for args in ({}, {"time_zone": "Not/AZone"}):
        out = await _tool("outlook_calendar_book")(
            None, {"start": start, "reason": "x", **args}
        )
        assert out == cal_tools.NEEDS_ZONE
    assert [c for c in fake.calls if c[0] == "POST"] == []


async def test_with_no_known_zone_hail_works_out_the_offset_of_that_day(
    setup, monkeypatch
) -> None:
    """The person's zone by name: a summer date books at summer time, and
    the booking reads back the local time the person agreed to."""

    def answer(method, path, params, json):
        if method == "GET":
            return {"value": []}
        return {"id": "evt-1"}

    class _Now(datetime):
        @classmethod
        def now(cls, tz=None):
            return datetime(2027, 1, 5, tzinfo=timezone.utc)

    monkeypatch.setattr(cal_tools, "datetime", _Now)
    fake = setup("outlook_calendar", answer, number=None)
    out = await _tool("outlook_calendar_book")(
        None,
        {"start": "2027-07-12T10:00", "time_zone": "America/New_York", "reason": "x"},
    )
    assert "at 10:00 (UTC-04:00)" in out
    assert fake.calls[-1][3]["start"]["dateTime"] == "2027-07-12T14:00:00"


async def test_with_no_known_zone_a_zone_that_never_moves_is_refused(setup) -> None:
    """An abbreviation (EST) or a fixed offset (UTC, Etc/GMT+5) never moves
    for summer time: a summer date would book an hour off, so it is refused
    like a missing zone."""

    def answer(method, path, params, json):
        if method == "GET":
            return {"value": []}
        return {"id": "evt-1"}

    fake = setup("outlook_calendar", answer, number=None)
    start = _tomorrow_at(10).replace(tzinfo=None).isoformat()
    for name in ("EST", "UTC", "Etc/GMT+5"):
        out = await _tool("outlook_calendar_book")(
            None, {"start": start, "time_zone": name, "reason": "x"}
        )
        assert out == cal_tools.NEEDS_ZONE
    assert [c for c in fake.calls if c[0] == "POST"] == []


async def test_with_no_known_zone_a_wrong_season_offset_is_refused(
    setup, monkeypatch
) -> None:
    """A start whose offset is not the named zone's on that day (a winter
    offset on a summer date) is refused, never booked an hour off."""

    def answer(method, path, params, json):
        if method == "GET":
            return {"value": []}
        return {"id": "evt-1"}

    class _Now(datetime):
        @classmethod
        def now(cls, tz=None):
            return datetime(2027, 1, 5, tzinfo=timezone.utc)

    monkeypatch.setattr(cal_tools, "datetime", _Now)
    fake = setup("outlook_calendar", answer, number=None)
    out = await _tool("outlook_calendar_book")(
        None,
        {
            "start": "2027-07-12T10:00-05:00",
            "time_zone": "America/New_York",
            "reason": "x",
        },
    )
    assert out == cal_tools.BAD_START
    out = await _tool("outlook_calendar_book")(
        None,
        {
            "start": "2027-07-12T10:00-04:00",
            "time_zone": "America/New_York",
            "reason": "x",
        },
    )
    assert "at 10:00 (UTC-04:00)" in out
    assert [c[3]["start"]["dateTime"] for c in fake.calls if c[0] == "POST"] == [
        "2027-07-12T14:00:00"
    ]


async def test_with_no_known_zone_an_all_day_event_covers_the_persons_day(
    setup, monkeypatch
) -> None:
    """With no business zone, an Outlook all-day event is the whole day in
    the person's named zone: a late booking that day is taken, though it
    falls on the next UTC day."""

    def answer(method, path, params, json):
        if method == "GET":
            return {
                "value": [
                    {
                        "start": {"dateTime": "2027-07-12T00:00:00.0000000"},
                        "end": {"dateTime": "2027-07-13T00:00:00.0000000"},
                        "showAs": "oof",
                        "isAllDay": True,
                    }
                ]
            }
        return {"id": "evt-1"}

    class _Now(datetime):
        @classmethod
        def now(cls, tz=None):
            return datetime(2027, 1, 5, tzinfo=timezone.utc)

    monkeypatch.setattr(cal_tools, "datetime", _Now)
    fake = setup("outlook_calendar", answer, number=None)
    out = await _tool("outlook_calendar_book")(
        None,
        {"start": "2027-07-12T21:00", "time_zone": "America/New_York", "reason": "x"},
    )
    assert out == cal_tools.TAKEN
    assert [c for c in fake.calls if c[0] == "POST"] == []
