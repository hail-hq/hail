"""Google Places Autocomplete (New): parsing and failing open."""

import asyncio
import json

import httpx
import pytest
from google.auth.exceptions import DefaultCredentialsError, RefreshError
from hailhq.core import google_cloud
from hailhq.core.config import settings
from hailhq.core.providers.places import google
from hailhq.core.schemas import NumberPlace
from opentelemetry.instrumentation.utils import is_instrumentation_enabled


def _suggestion(
    main: str, secondary: str | None, full: str, types: list[str] | None = None
) -> dict:
    fmt: dict = {"mainText": {"text": main}}
    if secondary is not None:
        fmt["secondaryText"] = {"text": secondary}
    prediction: dict = {"text": {"text": full}, "structuredFormat": fmt}
    if types is not None:
        prediction["types"] = types
    return {"placePrediction": prediction}


def _places(guesses: list[google.GooglePlace] | None) -> list[NumberPlace]:
    assert guesses is not None
    return [g.place for g in guesses]


def _google(handler) -> httpx.AsyncClient:
    return httpx.AsyncClient(transport=httpx.MockTransport(handler))


@pytest.fixture(autouse=True)
def _project(monkeypatch):
    monkeypatch.setattr(google, "_warned_no_project", False)
    monkeypatch.setattr(settings, "google_cloud_project", "test-project")

    async def signed(url):
        return {"Authorization": "Bearer test-token"}

    monkeypatch.setattr(google_cloud, "auth_headers", signed)


async def test_us_guess_has_its_state():
    sent = {}

    def handler(request: httpx.Request) -> httpx.Response:
        sent["url"] = str(request.url)
        sent["auth"] = request.headers["Authorization"]
        sent["body"] = json.loads(request.content)
        return httpx.Response(
            200,
            json={
                "suggestions": [
                    _suggestion("New York", "NY, USA", "New York, NY, USA"),
                    _suggestion("Brooklyn", "Brooklyn, NY, USA", "Brooklyn, NY, USA"),
                    _suggestion("Manhattan", "New York, NY, USA", "Manhattan, NY, USA"),
                ]
            },
        )

    async with _google(handler) as client:
        places = _places(await google.google_guesses("nyc", "US", client=client))

    assert places == [
        NumberPlace(city="New York", region="NY", label="New York, NY, USA"),
        NumberPlace(city="Brooklyn", region="NY", label="Brooklyn, NY, USA"),
        NumberPlace(city="Manhattan", region="NY", label="Manhattan, NY, USA"),
    ]
    assert sent["url"] == "https://places.googleapis.com/v1/places:autocomplete"
    assert sent["auth"] == "Bearer test-token"
    # No sessionToken: it would not lower the bill (module docstring).
    assert sent["body"] == {
        "input": "nyc",
        "includedRegionCodes": ["us"],
        "includedPrimaryTypes": [
            "locality",
            "sublocality",
            "postal_town",
            "administrative_area_level_3",
        ],
        "languageCode": "en",
    }


async def test_gb_guess_has_no_region():
    def handler(request: httpx.Request) -> httpx.Response:
        assert json.loads(request.content)["includedRegionCodes"] == ["gb"]
        return httpx.Response(
            200,
            json={
                "suggestions": [
                    _suggestion("Manchester", "UK", "Manchester, UK"),
                    # No secondary text: still a place.
                    _suggestion("Salford", None, "Salford"),
                ]
            },
        )

    async with _google(handler) as client:
        places = _places(await google.google_guesses("manc", "GB", client=client))

    assert places == [
        NumberPlace(city="Manchester", region=None, label="Manchester, UK"),
        NumberPlace(city="Salford", region=None, label="Salford"),
    ]


async def test_bad_suggestion_is_skipped_and_the_rest_kept():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "suggestions": [
                    {"queryPrediction": {"text": {"text": "pizza"}}},
                    {"placePrediction": {"structuredFormat": {"mainText": None}}},
                    _suggestion("", "ON, Canada", "ON, Canada"),
                    _suggestion("x" * 65, "ON, Canada", "too long"),
                    _suggestion("Toronto", "ON, Canada", "Toronto, ON, Canada"),
                ]
            },
        )

    async with _google(handler) as client:
        places = _places(await google.google_guesses("tor", "CA", client=client))

    assert places == [
        NumberPlace(city="Toronto", region="ON", label="Toronto, ON, Canada")
    ]


@pytest.mark.parametrize(
    "respond",
    [
        lambda request: httpx.Response(403, json={"error": {"status": "DENIED"}}),
        lambda request: httpx.Response(500),
        lambda request: httpx.Response(200, content=b"not json"),
        lambda request: httpx.Response(200, json=["not", "an", "object"]),
        lambda request: httpx.Response(200, json={"suggestions": "odd"}),
    ],
    ids=["403", "500", "bad-json", "wrong-shape", "odd-suggestions"],
)
async def test_failure_gives_no_places(respond):
    async with _google(respond) as client:
        assert await google.google_guesses("nyc", "US", client=client) is None


async def test_timeout_gives_no_places(caplog):
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("slow", request=request)

    async with _google(handler) as client:
        assert await google.google_guesses("nyc", "US", client=client) is None
    assert "Google autocomplete failed" in caplog.text


async def test_no_project_asks_nobody_and_warns_once(monkeypatch, caplog):
    monkeypatch.setattr(settings, "google_cloud_project", "")

    def handler(request: httpx.Request) -> httpx.Response:
        raise AssertionError("Google must not be called without a project")

    async with _google(handler) as client:
        # Not a failure: exact city names only.
        assert await google.google_guesses("nyc", "US", client=client) == []
        assert await google.google_guesses("nyc", "US", client=client) == []
    assert caplog.text.count("GOOGLE_CLOUD_PROJECT is not set") == 1


@pytest.mark.parametrize("answer", [{}, {"suggestions": []}])
async def test_no_match_is_an_empty_list_not_a_failure(answer):
    async with _google(lambda request: httpx.Response(200, json=answer)) as client:
        assert await google.google_guesses("zzzz", "US", client=client) == []


async def test_city_part_is_searched_as_its_parent_city():
    """Carriers list Brooklyn's numbers under New York: the city sent to
    them is the parent city, and the label still names the borough."""
    sublocality = ["sublocality_level_1", "sublocality", "political"]

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "suggestions": [
                    _suggestion(
                        "Brooklyn",
                        "New York, NY, USA",
                        "Brooklyn, New York, NY, USA",
                        sublocality,
                    ),
                    # Google names no parent city here ("NY, USA") and the
                    # answer has no other field for it: the name stays, and
                    # the stock check leaves it out if carriers list nothing.
                    _suggestion("Bronx", "NY, USA", "Bronx, NY, USA", sublocality),
                    _suggestion(
                        "Camden Town",
                        "London, UK",
                        "Camden Town, London, UK",
                        sublocality,
                    ),
                    # A city keeps its own name.
                    _suggestion(
                        "Yonkers",
                        "NY, USA",
                        "Yonkers, NY, USA",
                        ["locality", "political"],
                    ),
                ]
            },
        )

    async with _google(handler) as client:
        us = _places(await google.google_guesses("bro", "US", client=client))
        gb = _places(await google.google_guesses("camden", "GB", client=client))

    assert us[0] == NumberPlace(
        city="New York", region="NY", label="Brooklyn, New York, NY, USA"
    )
    assert us[1] == NumberPlace(city="Bronx", region="NY", label="Bronx, NY, USA")
    assert us[3] == NumberPlace(city="Yonkers", region="NY", label="Yonkers, NY, USA")
    assert gb[2] == NumberPlace(
        city="London", region=None, label="Camden Town, London, UK"
    )


async def test_whole_call_has_one_deadline(monkeypatch, caplog):
    """httpx times each step on its own; the whole call still ends on time."""
    monkeypatch.setattr(google, "_TOTAL_SECONDS", 0.05)

    async def handler(request: httpx.Request) -> httpx.Response:
        await asyncio.sleep(1)
        return httpx.Response(200, json={})

    loop = asyncio.get_running_loop()
    started = loop.time()
    async with _google(handler) as client:
        assert await google.google_guesses("nyc", "US", client=client) is None
    assert loop.time() - started < 0.5
    assert "Google autocomplete failed (TimeoutError)" in caplog.text


async def test_place_id_comes_with_each_place():
    answer = {"suggestions": [_suggestion("NYC", "NY, USA", "NYC, NY, USA")]}
    answer["suggestions"][0]["placePrediction"]["placeId"] = "abc"
    async with _google(lambda request: httpx.Response(200, json=answer)) as client:
        guesses = await google.google_guesses("nyc", "US", client=client)
    assert guesses is not None
    assert guesses[0].place_id == "abc"


async def test_city_from_place_details():
    sent = {}

    def handler(request: httpx.Request) -> httpx.Response:
        sent["url"] = str(request.url)
        sent["mask"] = request.headers["X-Goog-FieldMask"]
        return httpx.Response(
            200,
            json={
                "addressComponents": [
                    {"longText": "New York", "types": ["locality", "political"]},
                    {
                        "longText": "New York",
                        "shortText": "NY",
                        "types": ["administrative_area_level_1"],
                    },
                ]
            },
        )

    async with _google(handler) as client:
        assert await google.google_city("abc", client=client) == ("New York", False)
    assert sent["url"].startswith(google.DETAILS_URL + "abc")
    assert sent["mask"] == "addressComponents,location"


def _near(city: str, state: str, *, holds: bool) -> dict:
    """A Nearby Search place whose area holds (or not) the point 40.67,-73.94."""
    low = (
        {"latitude": 40.4, "longitude": -74.3}
        if holds
        else {"latitude": 41, "longitude": -74}
    )
    high = (
        {"latitude": 40.9, "longitude": -73.7}
        if holds
        else {"latitude": 41.1, "longitude": -73.9}
    )
    return {
        "addressComponents": [
            {"longText": city, "types": ["locality"]},
            {"longText": state, "types": ["administrative_area_level_1"]},
        ],
        "viewport": {"low": low, "high": high},
    }


async def test_city_part_with_no_city_gets_the_nearest_city_in_its_state():
    """Brooklyn's details name no city: its city is the nearest town or city
    in the same state whose area holds it, not a closer one across a state
    line, and not a nearer small town whose area does not hold it."""
    sent = {}

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "GET":
            return httpx.Response(
                200,
                json={
                    "addressComponents": [
                        {"longText": "Brooklyn", "types": ["sublocality_level_1"]},
                        {
                            "longText": "New York",
                            "types": ["administrative_area_level_1"],
                        },
                    ],
                    "location": {"latitude": 40.67, "longitude": -73.94},
                },
            )
        sent["body"] = json.loads(request.content)
        sent["mask"] = request.headers["X-Goog-FieldMask"]
        return httpx.Response(
            200,
            json={
                "places": [
                    _near("Jersey City", "New Jersey", holds=True),
                    _near("Mount Vernon", "New York", holds=False),
                    _near("New York", "New York", holds=True),
                ]
            },
        )

    async with _google(handler) as client:
        assert await google.google_city("brooklyn-id", client=client) == (
            "New York",
            False,
        )
    assert sent["body"]["rankPreference"] == "DISTANCE"
    assert sent["body"]["maxResultCount"] == 20
    assert sent["body"]["includedPrimaryTypes"] == ["locality"]
    assert sent["mask"] == "places.addressComponents,places.viewport"


async def test_city_part_with_no_named_parent_needs_a_city():
    answer = {
        "suggestions": [
            _suggestion(
                "Brooklyn", "NY, USA", "Brooklyn, NY, USA", ["sublocality", "political"]
            ),
            _suggestion(
                "Manhattan",
                "New York, NY, USA",
                "Manhattan, New York, NY, USA",
                ["sublocality", "political"],
            ),
            _suggestion("Austin", "TX, USA", "Austin, TX, USA", ["locality"]),
        ]
    }
    async with _google(lambda request: httpx.Response(200, json=answer)) as client:
        guesses = await google.google_guesses("b", "US", client=client)
    assert guesses is not None
    assert [g.needs_city for g in guesses] == [True, False, False]


@pytest.mark.parametrize(
    ("status", "body", "expected"),
    [
        # A failure to retry.
        (500, None, (None, True)),
        (429, None, (None, True)),
        # Refused: asking again will not help, so no city.
        (403, None, (None, False)),
        (400, None, (None, False)),
        # No city in the answer.
        (200, {"addressComponents": []}, (None, False)),
    ],
)
async def test_failure_is_told_apart_from_no_city(status, body, expected):
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(status, json=body or {})

    async with _google(handler) as client:
        assert await google.google_city("abc", client=client) == expected


async def test_place_with_no_state_takes_the_city_whose_area_holds_it():
    """With no state to match, the area check alone picks the city."""

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "GET":
            return httpx.Response(
                200,
                json={
                    "addressComponents": [{"longText": "X", "types": ["sublocality"]}],
                    "location": {"latitude": 40.67, "longitude": -73.94},
                },
            )
        return httpx.Response(
            200,
            json={
                "places": [
                    _near("Near Town", "A", holds=False),
                    _near("Big City", "B", holds=True),
                ]
            },
        )

    async with _google(handler) as client:
        assert await google.google_city("abc", client=client) == ("Big City", False)


def test_area_across_the_180th_meridian_holds_its_points():
    viewport = {
        "low": {"latitude": -18.5, "longitude": 179.5},
        "high": {"latitude": -17.5, "longitude": -179.5},
    }
    assert google._contains(viewport, {"latitude": -18.0, "longitude": 179.9})
    assert google._contains(viewport, {"latitude": -18.0, "longitude": -179.9})
    assert not google._contains(viewport, {"latitude": -18.0, "longitude": 0.0})


async def test_city_without_a_project_asks_nobody(monkeypatch):
    monkeypatch.setattr(settings, "google_cloud_project", "")

    def handler(request: httpx.Request) -> httpx.Response:
        raise AssertionError("asked Google with no project")

    async with _google(handler) as client:
        assert await google.google_city("abc", client=client) == (None, False)


async def test_missing_credentials_turn_google_off_with_one_warning(
    monkeypatch, caplog
):
    monkeypatch.setattr(google, "_warned_no_credentials", False)

    async def missing(url):
        try:
            raise DefaultCredentialsError("no key file")
        except DefaultCredentialsError as exc:
            raise google_cloud.GoogleCloudUnavailable("unavailable") from exc

    monkeypatch.setattr(google_cloud, "auth_headers", missing)

    def handler(request):
        raise AssertionError("Google must not be called without credentials")

    async with _google(handler) as client:
        for _ in range(3):
            assert await google.google_guesses("nyc", "US", client=client) == []
        assert await google.google_city("place-1", client=client) == (
            google.GoogleCity(None, False)
        )
    assert caplog.text.count("credentials cannot load") == 1


async def test_a_failed_token_refresh_is_a_failure_to_retry(monkeypatch):
    # The key file loaded, but Google's token endpoint failed this once: not
    # "no credentials", so the caller does not read it as "no match".
    async def refused(url):
        try:
            raise RefreshError("token endpoint said 503")
        except RefreshError as exc:
            raise google_cloud.GoogleCloudUnavailable("refresh") from exc

    monkeypatch.setattr(google_cloud, "auth_headers", refused)

    def handler(request):
        raise AssertionError("no request without a token")

    async with _google(handler) as client:
        assert await google.google_guesses("nyc", "US", client=client) is None
        assert (await google.google_city("place-1", client=client)).failed


async def test_a_slow_token_refresh_is_a_failure_to_retry(monkeypatch):
    async def slow(url):
        try:
            raise TimeoutError
        except TimeoutError as exc:
            raise google_cloud.GoogleCloudUnavailable("slow") from exc

    monkeypatch.setattr(google_cloud, "auth_headers", slow)

    def handler(request):
        raise AssertionError("no request without a token")

    async with _google(handler) as client:
        assert await google.google_guesses("nyc", "US", client=client) is None
        assert (await google.google_city("place-1", client=client)).failed


# -- google_address: a whole street address -----------------------------------


async def test_an_address_comes_from_the_first_match():
    asked = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "POST":
            asked.append(json.loads(request.content))
            ids = [{"placePrediction": {"placeId": i}} for i in ("p1", "p2")]
            return httpx.Response(200, json={"suggestions": ids})
        assert request.url.path == "/v1/places/p1"
        # The place id stands for the address: the request is not traced.
        assert not is_instrumentation_enabled()
        assert request.headers["X-Goog-FieldMask"] == "postalAddress"
        address = {
            "addressLines": ["7 Main Street"],
            "locality": "Oldtown",
            "postalCode": "60611",
        }
        return httpx.Response(200, json={"postalAddress": address})

    async with _google(handler) as client:
        found = await google.google_address(
            "7 MAIN ST", "OLDTOWN", "60699", "US", client=client
        )
    assert asked == [
        {"input": "7 MAIN ST, 60699 OLDTOWN", "includedRegionCodes": ["us"]}
    ]
    assert found == {
        "street": "7 Main Street",
        "city": "Oldtown",
        "region": "",
        "postal_code": "60611",
    }


@pytest.mark.parametrize(
    "answer",
    [
        httpx.Response(200, json={}),
        httpx.Response(200, json=[]),
        httpx.Response(429, json={"error": "7 MAIN ST"}),
    ],
)
async def test_no_address_and_a_failure_give_none_and_log_no_address(answer, caplog):
    async with _google(lambda request: answer) as client:
        assert (
            await google.google_address(
                "7 MAIN ST", "OLDTOWN", "1", "US", client=client
            )
            is None
        )
    assert "MAIN" not in caplog.text


async def test_a_place_with_no_street_is_no_address():
    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "POST":
            return httpx.Response(
                200, json={"suggestions": [{"placePrediction": {"placeId": "p1"}}]}
            )
        return httpx.Response(200, json={"postalAddress": {"locality": "Oldtown"}})

    async with _google(handler) as client:
        assert (
            await google.google_address("x", "OLDTOWN", "1", "US", client=client)
            is None
        )
