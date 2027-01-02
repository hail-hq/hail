from decimal import Decimal

import httpx
import pytest
from hailhq.core.providers.voice.telnyx import TelnyxNumberDiscovery
from pydantic import ValidationError


def offer(**changes):
    return {
        "phone_number": "+351300000001",
        "features": [{"name": "voice"}, {"name": "sms"}],
        "cost_information": {
            "upfront_cost": "2.15",
            "monthly_cost": "3.10",
            "currency": "USD",
        },
        **changes,
    }


@pytest.mark.asyncio
async def test_search_preserves_quotes_and_filters_capabilities():
    def handler(request):
        assert request.method == "GET"
        assert request.headers["Authorization"] == "Bearer test-key"
        assert request.url.params["filter[country_code]"] == "PT"
        assert request.url.params["filter[phone_number_type]"] == "toll_free"
        assert request.url.params["filter[features]"] == "sms,voice"
        return httpx.Response(
            200,
            json={
                "data": [
                    offer(),
                    offer(features=[{"name": "voice"}]),
                    offer(best_effort=True),
                    offer(cost_information=None),
                ]
            },
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        quotes = await TelnyxNumberDiscovery("test-key", client).search(
            "pt", "toll_free", ["voice", "sms"]
        )
    assert len(quotes) == 1
    assert quotes[0].monthly_cost == Decimal("3.10")
    assert quotes[0].upfront_cost == Decimal("2.15")


@pytest.mark.asyncio
@pytest.mark.parametrize("status", [401, 429, 500, 302])
async def test_errors_are_not_empty_inventory(status):
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(
            lambda request: httpx.Response(
                status, headers={"Location": "https://example.com"}
            )
        )
    ) as client:
        with pytest.raises(httpx.HTTPStatusError):
            await TelnyxNumberDiscovery("test-key", client).search(
                "PT", "local", ["voice"]
            )


@pytest.mark.asyncio
@pytest.mark.parametrize("amount", ["NaN", "Infinity", "-1"])
async def test_invalid_prices_fail_closed(amount):
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(
            lambda request: httpx.Response(
                200,
                json={
                    "data": [
                        offer(
                            cost_information={
                                "upfront_cost": "0",
                                "monthly_cost": amount,
                                "currency": "USD",
                            }
                        )
                    ]
                },
            )
        )
    ) as client:
        with pytest.raises(ValidationError):
            await TelnyxNumberDiscovery("test-key", client).search(
                "PT", "local", ["voice"]
            )


async def test_exact_number_preflight_uses_national_digits_and_checks_e164():
    def handler(request):
        assert request.url.params["filter[phone_number][ends_with]"] == "300000001"
        # No "emergency" filter: that is a US/CA emergency-address feature, not
        # an outbound-calling requirement, and most non-US numbers lack it.
        assert request.url.params["filter[features]"] == "voice"
        return httpx.Response(
            200,
            json={
                "data": [
                    offer(features=[{"name": "voice"}, {"name": "emergency"}]),
                    offer(
                        phone_number="+351300000002",
                        features=[{"name": "voice"}, {"name": "emergency"}],
                    ),
                ]
            },
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        quotes = await TelnyxNumberDiscovery("key", client).search(
            "PT", "local", ["voice"], e164="+351300000001"
        )
    assert [q.e164 for q in quotes] == ["+351300000001"]


async def test_area_code_filters_by_national_number_start():
    """starts_with works in every country; national_destination_code does not."""

    def handler(request):
        assert request.url.params["filter[phone_number][starts_with]"] == "20"
        return httpx.Response(
            200,
            json={
                "data": [
                    offer(
                        phone_number="+442045208418",
                        region_information=[
                            {"region_type": "location", "region_name": "LONDON, GB"},
                            {"region_type": "country_code", "region_name": "GB"},
                        ],
                    )
                ]
            },
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        quotes = await TelnyxNumberDiscovery("key", client).search(
            "GB", "local", ["voice"], area_code="20"
        )
    assert [(q.e164, q.locality, q.region) for q in quotes] == [
        ("+442045208418", "London", None)
    ]


@pytest.mark.parametrize("country", ["US", "CA"])
async def test_nanp_exact_search_separates_destination_code(country):
    """A full ten-digit suffix hides inventory; Telnyx needs NDC + subscriber."""

    def handler(request):
        params = request.url.params
        if (
            params.get("filter[national_destination_code]") != "866"
            or params.get("filter[phone_number][ends_with]") != "5550100"
        ):
            return httpx.Response(
                400,
                json={
                    "errors": [
                        {
                            "code": "10031",
                            "detail": "No numbers found for the given filters",
                        }
                    ]
                },
            )
        return httpx.Response(
            200,
            json={
                "data": [
                    offer(phone_number="+18665550100"),
                    offer(phone_number="+18555550100"),
                ]
            },
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        quotes = await TelnyxNumberDiscovery("key", client).search(
            country, "toll_free", ["voice", "sms"], e164="+18665550100"
        )
    assert [q.e164 for q in quotes] == ["+18665550100"]


@pytest.mark.parametrize("prefix,subscriber_prefix", [("704", None), ("704555", "555")])
async def test_nanp_area_search_separates_destination_code(prefix, subscriber_prefix):
    def handler(request):
        params = request.url.params
        if (
            params.get("filter[national_destination_code]") != "704"
            or params.get("filter[phone_number][starts_with]") != subscriber_prefix
        ):
            return httpx.Response(200, json={"data": []})
        return httpx.Response(200, json={"data": [offer(phone_number="+17045550100")]})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        quotes = await TelnyxNumberDiscovery("key", client).search(
            "US", "local", ["voice"], area_code=prefix
        )
    assert [q.e164 for q in quotes] == ["+17045550100"]


async def test_area_search_rejects_out_of_area_results_even_without_best_effort_flag():
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(
            lambda request: httpx.Response(
                200,
                json={
                    "data": [
                        offer(phone_number="+18558660100"),
                        offer(phone_number="+18665550100"),
                    ]
                },
            )
        )
    ) as client:
        quotes = await TelnyxNumberDiscovery("key", client).search(
            "CA", "toll_free", ["voice"], area_code="866"
        )
    assert [q.e164 for q in quotes] == ["+18665550100"]


async def test_city_and_region_filter_locality_and_state():
    def handler(request):
        assert request.url.params["filter[locality]"] == "Phoenix"
        assert request.url.params["filter[administrative_area]"] == "AZ"
        return httpx.Response(200, json={"data": [offer(phone_number="+16235550100")]})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        quotes = await TelnyxNumberDiscovery("key", client).search(
            "US", "local", ["voice"], city="Phoenix", region="AZ"
        )
    assert [q.e164 for q in quotes] == ["+16235550100"]


async def test_no_numbers_for_the_filters_is_empty_inventory():
    """An area code with no stock is not a carrier outage."""
    detail = (
        "No numbers found for the given filters. "
        "Please try again with best_effort=true."
    )
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(
            lambda request: httpx.Response(
                400, json={"errors": [{"code": "10031", "detail": detail}]}
            )
        )
    ) as client:
        discovery = TelnyxNumberDiscovery("key", client)
        assert await discovery.search("US", "local", ["voice"], area_code="999") == []


@pytest.mark.parametrize("no_coverage", [True, False])
async def test_only_explicit_no_coverage_is_empty_inventory(no_coverage):
    detail = (
        "No coverage found in the specified country based on the provided search parameters."
        if no_coverage
        else "Invalid search filter"
    )
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(
            lambda request: httpx.Response(
                400, json={"errors": [{"code": "10015", "detail": detail}]}
            )
        )
    ) as client:
        discovery = TelnyxNumberDiscovery("key", client)
        if no_coverage:
            assert await discovery.search("PT", "local", ["voice", "sms"]) == []
        else:
            with pytest.raises(httpx.HTTPStatusError):
                await discovery.search("PT", "local", ["voice", "sms"])


@pytest.mark.parametrize(
    "body",
    [
        {"errors": [{"code": "10015", "detail": None}]},
        {"errors": ["10015"]},
        {"errors": None},
        ["not", "an", "object"],
    ],
)
async def test_malformed_error_body_stays_a_carrier_error(body):
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(lambda request: httpx.Response(400, json=body))
    ) as client:
        discovery = TelnyxNumberDiscovery("key", client)
        with pytest.raises(httpx.HTTPStatusError):
            await discovery.search("PT", "local", ["voice", "sms"])


@pytest.mark.parametrize(
    "country,capabilities,code,detail,outcome",
    [
        (
            "KN",
            ["voice", "sms"],
            "10015",
            "No coverage found in the specified country based on the provided search parameters.",
            "no_coverage",
        ),
        (
            "KN",
            ["sms"],
            "10015",
            "No coverage found in the specified country based on the provided search parameters.",
            "no_coverage",
        ),
        (
            "TT",
            ["voice", "sms"],
            "10015",
            "No coverage found in the specified country based on the provided search parameters.",
            "no_coverage",
        ),
        (
            "US",
            ["voice"],
            "10031",
            "No numbers found for the given filters. Please try again with best_effort=true.",
            "no_inventory",
        ),
    ],
)
async def test_expected_empty_inventory_logs_safe_search_outcome(
    caplog, country, capabilities, code, detail, outcome
):
    """Expected carrier 400s need an application outcome, not just a failed HTTP span."""
    import logging

    caplog.set_level(logging.INFO, logger="hailhq.core.providers.voice.telnyx")
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(
            lambda request: httpx.Response(
                400, json={"errors": [{"code": code, "detail": detail}]}
            )
        )
    ) as client:
        assert (
            await TelnyxNumberDiscovery("private-key", client).search(
                country, "toll_free", capabilities, e164="+18665550100"
            )
            == []
        )
    records = [r for r in caplog.records if hasattr(r, "number_search_outcome")]
    # The exact search, then the two lists the number could still be in.
    assert len(records) == 3
    for record in records:
        assert record.levelno == logging.INFO
        assert record.number_search_outcome == outcome
        assert record.number_search_country == country
        assert record.number_search_type == "toll_free"
        assert record.number_search_capabilities == sorted(capabilities)
        assert record.carrier_error_codes == [code]
        assert "private-key" not in str(record.__dict__)
        assert "+18665550100" not in str(record.__dict__)
        assert detail not in str(record.__dict__)


async def test_unknown_inventory_error_does_not_log_expected_empty_outcome(caplog):
    import logging

    caplog.set_level(logging.INFO, logger="hailhq.core.providers.voice.telnyx")
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(
            lambda request: httpx.Response(
                400, json={"errors": [{"code": "10015", "detail": "Invalid filter"}]}
            )
        )
    ) as client:
        with pytest.raises(httpx.HTTPStatusError):
            await TelnyxNumberDiscovery("key", client).search(
                "KN", "toll_free", ["voice", "sms"]
            )
    assert not any(hasattr(r, "number_search_outcome") for r in caplog.records)


async def test_normal_empty_inventory_does_not_add_a_search_log(caplog):
    import logging

    caplog.set_level(logging.INFO, logger="hailhq.core.providers.voice.telnyx")
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(
            lambda request: httpx.Response(200, json={"data": []})
        )
    ) as client:
        assert (
            await TelnyxNumberDiscovery("key", client).search(
                "KN", "toll_free", ["voice", "sms"]
            )
            == []
        )
    assert not any(hasattr(r, "number_search_outcome") for r in caplog.records)


async def test_mixed_empty_inventory_codes_are_not_called_no_coverage(caplog):
    import logging

    caplog.set_level(logging.INFO, logger="hailhq.core.providers.voice.telnyx")
    errors = [
        {
            "code": "10015",
            "detail": "No coverage found in the specified country based on the provided search parameters.",
        },
        {
            "code": "10031",
            "detail": "No numbers found for the given filters. Please try again with best_effort=true.",
        },
    ]
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(
            lambda request: httpx.Response(400, json={"errors": errors})
        )
    ) as client:
        assert (
            await TelnyxNumberDiscovery("key", client).search(
                "US", "toll_free", ["voice"]
            )
            == []
        )
    record = next(r for r in caplog.records if hasattr(r, "number_search_outcome"))
    assert record.number_search_outcome == "mixed"
    assert record.carrier_error_codes == ["10015", "10031"]


@pytest.mark.parametrize(
    ("country", "search", "expected"),
    [
        # US/CA: the area code goes in the national destination code and the
        # digits match the 7 subscriber digits after it.
        (
            "US",
            {"area_code": "415", "ends_with": "2026"},
            {
                "filter[national_destination_code]": "415",
                "filter[phone_number][ends_with]": "2026",
            },
        ),
        (
            "US",
            {"area_code": "415", "contains": "777"},
            {
                "filter[national_destination_code]": "415",
                "filter[phone_number][contains]": "777",
            },
        ),
        # Longer than the subscriber digits: no destination code, the area
        # code is checked on the results.
        (
            "US",
            {"area_code": "415", "ends_with": "45550123"},
            {"filter[phone_number][ends_with]": "45550123"},
        ),
        # Elsewhere the digits win the one pattern; the area code is checked
        # on the results.
        (
            "GB",
            {"area_code": "20", "contains": "777"},
            {"filter[phone_number][contains]": "777"},
        ),
        ("PT", {"ends_with": "2026"}, {"filter[phone_number][ends_with]": "2026"}),
    ],
)
async def test_digit_search_params(country, search, expected):
    seen = {}

    def handler(request):
        seen.update(
            {
                k: v
                for k, v in request.url.params.items()
                if k.startswith("filter[phone_number]")
                or k == "filter[national_destination_code]"
            }
        )
        return httpx.Response(200, json={"data": []})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        await TelnyxNumberDiscovery("key", client).search(
            country, "local", ["voice"], **search
        )
    assert seen == expected


async def test_digit_search_keeps_only_numbers_that_really_match():
    """A pattern may match across the country code or miss the area code:
    every returned quote has the digits after the country code."""

    def handler(request):
        return httpx.Response(
            200,
            json={
                "data": [
                    offer(phone_number="+442077770001"),  # area 20, has 777
                    offer(phone_number="+441617770002"),  # has 777, area 161
                    offer(phone_number="+442012345678"),  # area 20, no 777
                ]
            },
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        quotes = await TelnyxNumberDiscovery("key", client).search(
            "GB", "local", ["voice"], area_code="20", contains="777"
        )
    assert [q.e164 for q in quotes] == ["+442077770001"]


async def test_ends_with_matches_the_end_of_the_national_number():
    def handler(request):
        return httpx.Response(
            200,
            json={
                "data": [
                    offer(phone_number="+351300002026"),
                    offer(phone_number="+351320260001"),
                ]
            },
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        quotes = await TelnyxNumberDiscovery("key", client).search(
            "PT", "local", ["voice"], ends_with="2026"
        )
    assert [q.e164 for q in quotes] == ["+351300002026"]


def _lists(exact, by_city=(), by_prefix=(), seen=None):
    """Telnyx's answers: to a search for the whole number, for a city, and for
    the first digits. An int is an HTTP error."""

    def handler(request):
        params = request.url.params
        if seen is not None:
            seen.append(params)
        if "filter[phone_number][ends_with]" in params:
            answer = exact
        elif "filter[phone_number][starts_with]" in params:
            answer = by_prefix
        else:
            answer = by_city
        if isinstance(answer, int):
            return httpx.Response(answer, json={"errors": []})
        return httpx.Response(
            200, json={"data": [offer(phone_number=n) for n in answer]}
        )

    return httpx.AsyncClient(transport=httpx.MockTransport(handler))


WANTED, ELSE = "+351210000001", "+351210000002"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "answers",
    [
        # Other numbers, or none, for the whole number: it is in a list.
        {"exact": [ELSE], "by_city": [ELSE, WANTED]},
        {"exact": [], "by_prefix": [ELSE, WANTED]},
        # One list fails: the other one has it.
        {"exact": [], "by_city": 500, "by_prefix": [WANTED]},
    ],
)
async def test_exact_number_is_found_in_the_lists(answers):
    seen = []
    async with _lists(**answers, seen=seen) as client:
        found = await TelnyxNumberDiscovery("key", client).search(
            "PT", "local", ["voice"], e164=WANTED, city="Lisbon"
        )
    assert [q.e164 for q in found] == [WANTED]
    # The city is no filter on the exact search, only the place to look next.
    assert "filter[locality]" not in seen[0]
    assert [p["filter[locality]"] for p in seen if "filter[locality]" in p] == [
        "Lisbon"
    ]


@pytest.mark.asyncio
async def test_exact_number_found_at_once_asks_nothing_more():
    seen = []
    async with _lists([WANTED], seen=seen) as client:
        await TelnyxNumberDiscovery("key", client).search(
            "PT", "local", ["voice"], e164=WANTED, city="Lisbon"
        )
    assert len(seen) == 1


@pytest.mark.asyncio
async def test_exact_number_in_no_list_is_gone_but_a_failure_is_not():
    async with _lists([ELSE], by_city=[ELSE], by_prefix=[ELSE]) as client:
        search = TelnyxNumberDiscovery("key", client).search
        assert await search("PT", "local", ["voice"], e164=WANTED) == []
    async with _lists([ELSE], by_city=[ELSE], by_prefix=500) as client:
        search = TelnyxNumberDiscovery("key", client).search
        with pytest.raises(httpx.HTTPStatusError):
            await search("PT", "local", ["voice"], e164=WANTED)


@pytest.mark.asyncio
@pytest.mark.parametrize("status", [400, 422])
async def test_a_place_telnyx_refuses_does_not_block_the_exact_number(status):
    async with _lists([ELSE], by_city=status, by_prefix=[ELSE]) as client:
        search = TelnyxNumberDiscovery("key", client).search
        assert await search("PT", "local", ["voice"], e164=WANTED, city="X") == []
    async with _lists([ELSE], by_city=status, by_prefix=[WANTED]) as client:
        search = TelnyxNumberDiscovery("key", client).search
        found = await search("PT", "local", ["voice"], e164=WANTED, city="X")
    assert [q.e164 for q in found] == [WANTED]
    # A refusal never hides that the other list failed.
    async with _lists([ELSE], by_city=status, by_prefix=500) as client:
        search = TelnyxNumberDiscovery("key", client).search
        with pytest.raises(httpx.HTTPStatusError):
            await search("PT", "local", ["voice"], e164=WANTED, city="X")
