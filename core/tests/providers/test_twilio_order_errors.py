import traceback
from unittest.mock import Mock
from uuid import uuid4

import pytest
from hailhq.core.providers.voice import CarrierRequestError, twilio
from twilio.base.exceptions import TwilioRestException


async def test_order_rejection_keeps_the_carriers_reason(monkeypatch):
    client = Mock()
    client.incoming_phone_numbers.create.side_effect = TwilioRestException(
        400, "/IncomingPhoneNumbers", "Bundle does not cover the number", code=21649
    )
    monkeypatch.setattr(twilio, "_order_client", lambda: client)
    with pytest.raises(CarrierRequestError) as caught:
        await twilio.purchase_ordered_number("+15550100", uuid4(), None)
    assert caught.value.status == 400
    assert caught.value.codes == ("21649",)
    assert caught.value.detail == "Bundle does not cover the number"
    # Nothing a logger prints for this error has the reason in it.
    assert "Bundle" not in "".join(traceback.format_exception(caught.value))
