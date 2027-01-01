"""Keeping a picked number at Telnyx (number reservations)."""

from datetime import datetime, timezone
from unittest.mock import AsyncMock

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
    wire.return_value["data"]["phone_numbers"] = numbers
    with pytest.raises(ValueError):
        await reserve_number("+12025550111")


def test_which_carriers_keep_a_number():
    for name in ("twilio", "telnyx", "didww"):
        at = carrier(name)
        assert (at.reserve is None) == (at.extend_reservation is None)
        assert (at.reserve is not None) == (name == "telnyx")
