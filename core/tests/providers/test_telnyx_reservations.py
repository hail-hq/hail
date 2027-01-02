"""Keeping a picked number at Telnyx (number reservations)."""

from datetime import datetime, timezone
from unittest.mock import AsyncMock

import httpx
import pytest
from hailhq.core.carrier_routing import carrier
from hailhq.core.providers.voice.telnyx import extend_reservation, reserve_number


@pytest.fixture
def wire(monkeypatch):
    monkeypatch.setattr("hailhq.core.config.settings.telnyx_api_key", "test")
    request = AsyncMock(
        return_value={
            "data": {
                "id": "reservation-1",
                "phone_numbers": [
                    {"status": "success", "expired_at": "2027-01-01T12:30:00Z"}
                ],
            }
        }
    )
    monkeypatch.setattr("hailhq.core.providers.telnyx.TelnyxClient.request", request)
    return request


async def test_reserve_and_extend(wire):
    made = ("reservation-1", datetime(2027, 1, 1, 12, 30, tzinfo=timezone.utc))
    assert await reserve_number("+12025550111") == made
    assert wire.await_args.args == ("POST", "/number_reservations")
    assert wire.await_args.kwargs["json"] == {
        "phone_numbers": [{"phone_number": "+12025550111"}]
    }
    assert await extend_reservation("reservation-1") == made
    assert wire.await_args.args == (
        "POST",
        "/number_reservations/reservation-1/actions/extend",
    )


@pytest.mark.parametrize("numbers", [[], [{"status": "pending"}]])
async def test_an_answer_without_a_reserved_number_is_an_error(wire, numbers):
    refused = {"data": {"id": "reservation-2", "phone_numbers": numbers}}
    wire.side_effect = [refused, {"data": []}]
    with pytest.raises(ValueError):
        await reserve_number("+12025550111")


async def test_a_refused_number_goes_on_with_the_reservation_the_account_has(wire):
    def kept(rid, status, until):
        number = {"phone_number": "+12025550111", "status": status}
        return {"id": rid, "phone_numbers": [{**number, "expired_at": until}]}

    request = httpx.Request("POST", "https://api.telnyx.com/v2/number_reservations")
    wire.side_effect = [
        httpx.HTTPStatusError(
            "refused", request=request, response=httpx.Response(422, request=request)
        ),
        {
            "data": [
                kept("ended", "success", "2020-01-01T00:00:00Z"),
                kept("refused", "failure", "2999-01-02T00:00:00Z"),
                kept("now", "success", "2999-01-01T00:00:00Z"),
            ]
        },
    ]
    assert await reserve_number("+12025550111") == (
        "now",
        datetime(2999, 1, 1, tzinfo=timezone.utc),
    )
    assert wire.await_args.kwargs["params"] == {
        "filter[phone_numbers.phone_number]": "+12025550111"
    }


def test_which_carriers_keep_a_number():
    for name in ("twilio", "telnyx", "didww"):
        at = carrier(name)
        assert (at.reserve is None) == (at.extend_reservation is None)
        assert (at.reserve is not None) == (name == "telnyx")
