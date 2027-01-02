import traceback
from unittest.mock import Mock
from uuid import uuid4

import pytest
from hailhq.core.providers.voice import CarrierRequestError, twilio
from twilio.base.exceptions import TwilioRestException, TwilioServiceException


@pytest.mark.parametrize(
    "error,detail",
    [
        (
            TwilioRestException(
                400,
                "/IncomingPhoneNumbers",
                "Bundle does not cover the number",
                code=21649,
            ),
            "Bundle does not cover the number",
        ),
        (
            TwilioServiceException(
                "https://x",
                "Invalid",
                400,
                21649,
                detail="Bundle does not cover the number",
                errors=[{"detail": "Wrong country", "pointer": "#/bundle"}],
            ),
            "Invalid: Bundle does not cover the number: Wrong country: #/bundle",
        ),
    ],
    ids=["rest", "rfc9457"],
)
async def test_order_rejection_keeps_the_carriers_reason(monkeypatch, error, detail):
    client = Mock()
    client.incoming_phone_numbers.create.side_effect = error
    monkeypatch.setattr(twilio, "_order_client", lambda: client)
    with pytest.raises(CarrierRequestError) as caught:
        await twilio.purchase_ordered_number("+15550100", uuid4(), None)
    assert caught.value.status == 400
    assert caught.value.codes == ("21649",)
    assert caught.value.detail == detail
    # Nothing a logger prints for this error has the reason in it.
    assert "Bundle" not in "".join(traceback.format_exception(caught.value))


@pytest.mark.parametrize(
    "status,errors,kept",
    [("400", 1, 400), (None, True, 502), ("bad", [None, "x"], 502), (200, None, 502)],
)
async def test_an_odd_error_body_is_still_a_refusal(monkeypatch, status, errors, kept):
    client = Mock()
    client.incoming_phone_numbers.create.side_effect = TwilioServiceException(
        "https://x", "Invalid", status, 21649, errors=errors
    )
    monkeypatch.setattr(twilio, "_order_client", lambda: client)
    with pytest.raises(CarrierRequestError) as caught:
        await twilio.purchase_ordered_number("+15550100", uuid4(), None)
    assert caught.value.status == kept
    assert caught.value.detail == "Invalid"


def test_only_numeric_codes_are_kept():
    error = CarrierRequestError(400, codes=("21649", "private\x00text", "1" * 11))
    assert error.codes == ("21649",)


@pytest.mark.parametrize("address,sent", [("AD1", {"address_sid": "AD1"}), (None, {})])
async def test_the_purchase_sends_the_address_a_number_asks_for(
    monkeypatch, address, sent
):
    client = Mock()
    client.incoming_phone_numbers.create.return_value.sid = "PN1"
    monkeypatch.setattr(twilio, "_order_client", lambda: client)
    assert await twilio.purchase_ordered_number("+15550100", uuid4(), "BU1", address)
    kwargs = client.incoming_phone_numbers.create.call_args.kwargs
    assert kwargs["bundle_sid"] == "BU1"
    assert {k: v for k, v in kwargs.items() if k == "address_sid"} == sent
