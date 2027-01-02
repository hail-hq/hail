from datetime import datetime, timezone
from types import SimpleNamespace
from uuid import UUID, uuid4

import pytest
from hailhq.core.schemas import (
    CallCreate,
    CallSettingsUpdate,
    EmailCreate,
    EmailResponse,
    EmailSummary,
    LLMConfig,
    NumberQuoteRequest,
    VoiceConfig,
    parse_resource_id,
)
from pydantic import ValidationError


def test_call_create_minimal_valid():
    req = CallCreate(to="+14155551234", system_prompt="Hi", recipient_consent=True)
    assert req.to == "+14155551234"
    assert req.system_prompt == "Hi"
    assert req.llm is None


def test_call_create_with_byo_endpoint():
    req = CallCreate(
        to="+14155551234",
        llm=LLMConfig(base_url="https://byo.example.com/v1", api_key="k", model="m"),
        recipient_consent=True,
    )
    assert req.llm is not None
    assert req.llm.base_url == "https://byo.example.com/v1"


def test_call_create_rejects_non_e164():
    with pytest.raises(ValidationError):
        CallCreate(to="4155551234", system_prompt="Hi", recipient_consent=True)


def test_call_create_requires_prompt_or_llm():
    with pytest.raises(ValidationError):
        CallCreate(to="+14155551234", recipient_consent=True)


def test_call_create_accepts_prompt_and_llm_together():
    """Mode B plus a task prompt is a legitimate combination — the voicebot's
    ``build_instructions`` composes the preamble + prompt for either LLM."""
    req = CallCreate(
        to="+14155551234",
        system_prompt="Hi",
        llm=LLMConfig(base_url="https://byo.example.com/v1", api_key="k", model="m"),
        recipient_consent=True,
    )
    assert req.system_prompt == "Hi"
    assert req.llm is not None
    assert req.llm.model == "m"


def test_call_create_requires_recipient_consent_field():
    """``recipient_consent`` is required — no default — omitting it is a 422."""
    with pytest.raises(ValidationError, match="recipient_consent"):
        CallCreate(to="+14155551234", system_prompt="Hi")


def test_call_create_message_type_defaults_to_informational():
    req = CallCreate(to="+14155551234", system_prompt="Hi", recipient_consent=True)
    assert req.message_type == "informational"


def test_voice_config_defaults():
    cfg = VoiceConfig()
    assert cfg.tts == "cartesia"
    assert cfg.vad == "silero"


def test_parse_resource_id_call_happy_path():
    u = uuid4()
    rtype, rid = parse_resource_id(f"call:{u}")
    assert rtype == "call"
    assert rid == u
    assert isinstance(rid, UUID)


def test_parse_resource_id_missing_colon():
    with pytest.raises(ValueError, match="missing ':'"):
        parse_resource_id("nocolon")


def test_parse_resource_id_supports_sms():
    u = uuid4()
    rtype, rid = parse_resource_id(f"sms:{u}")
    assert rtype == "sms"
    assert rid == u


def test_parse_resource_id_unsupported_type():
    with pytest.raises(ValueError, match=r"unsupported resource type 'fax'"):
        parse_resource_id(f"fax:{uuid4()}")


def test_parse_resource_id_empty_type():
    with pytest.raises(ValueError, match="missing resource type"):
        parse_resource_id(":")


def test_parse_resource_id_empty_id():
    with pytest.raises(ValueError, match="missing resource id"):
        parse_resource_id("call:")


def test_parse_resource_id_bad_uuid():
    with pytest.raises(ValueError, match="invalid uuid"):
        parse_resource_id("call:not-a-uuid")


def _email_row_stub(**overrides) -> SimpleNamespace:
    """Duck-typed stand-in for the ``Email`` SQLAlchemy model.

    ``model_validate(from_attributes=True)`` reads attributes, not dict
    keys — ``SimpleNamespace`` is enough and keeps the test free of a
    DB dependency.
    """
    base = {
        "id": uuid4(),
        "organization_id": uuid4(),
        "email_domain_id": uuid4(),
        "from_address": "alice+acme@mail.hail.so",
        "to_addresses": ["dest@example.com"],
        "cc_addresses": None,
        "bcc_addresses": None,
        "reply_to": None,
        "subject": "hi",
        "body_text": "hello",
        "body_html": None,
        "status": "sent",
        "end_reason": None,
        "provider_message_id": "ses-msg-1",
        "requested_at": datetime.now(timezone.utc),
        "sent_at": datetime.now(timezone.utc),
        "failed_at": None,
        "metadata_": {"campaign_id": "spring-2026"},
    }
    base.update(overrides)
    return SimpleNamespace(**base)


def test_email_response_metadata_alias_maps_from_metadata_underscore():
    """The wire field ``metadata`` reads the ORM attribute ``metadata_``.

    ``metadata`` is reserved by SQLAlchemy's ``DeclarativeBase``, so the
    ``Email`` model stores the column under ``metadata_`` with
    ``Column("metadata")``. ``EmailResponse`` bridges that via
    ``validation_alias='metadata_'``. If anyone ever changes the alias,
    the response field would silently go empty — catch that with a
    direct assertion rather than relying on the API integration test.
    """
    row = _email_row_stub(metadata_={"campaign_id": "spring-2026", "tier": "free"})
    resp = EmailResponse.model_validate(row, from_attributes=True)
    assert resp.metadata == {"campaign_id": "spring-2026", "tier": "free"}

    dumped = resp.model_dump()
    assert dumped["metadata"] == {"campaign_id": "spring-2026", "tier": "free"}
    assert "metadata_" not in dumped


def test_email_summary_omits_bodies_keeps_metadata_alias():
    """``EmailSummary`` (used by ``GET /emails``) must drop ``body_text``
    and ``body_html`` while still wiring ``metadata_`` to ``metadata``.
    """
    row = _email_row_stub(
        body_text="secret notes",
        body_html="<p>secret</p>",
        metadata_={"tier": "free"},
    )
    summary = EmailSummary.model_validate(row, from_attributes=True)
    dumped = summary.model_dump()
    assert "body_text" not in dumped
    assert "body_html" not in dumped
    assert dumped["metadata"] == {"tier": "free"}


def test_sms_create_requires_consent() -> None:
    import pytest
    from hailhq.core.schemas import SmsCreate
    from pydantic import ValidationError

    with pytest.raises(ValidationError):
        SmsCreate(to="+14155551234", body="hi")  # missing recipient_consent


def test_sms_create_validates_e164() -> None:
    import pytest
    from hailhq.core.schemas import SmsCreate
    from pydantic import ValidationError

    with pytest.raises(ValidationError):
        SmsCreate(to="not-a-number", body="hi", recipient_consent=True)


@pytest.mark.parametrize(
    "bad",
    [
        "+14155550142\n",
        "+14155550142 ",
        " +14155550142",
        # Full-width digits: ``\d`` matches them unless the check is ASCII.
        "+1\uff14\uff11\uff15\uff15\uff15\uff15\uff10\uff11\uff14\uff12",
    ],
)
def test_e164_fields_refuse_extra_or_non_ascii_characters(bad) -> None:
    """Python ``$`` matches before a trailing newline, and ``\\d`` matches
    non-ASCII digits; the check must refuse both."""
    from hailhq.core.schemas import SmsCreate, SmsTrialPhoneStart

    with pytest.raises(ValidationError):
        SmsCreate(to=bad, body="hi", recipient_consent=True)
    with pytest.raises(ValidationError):
        SmsTrialPhoneStart(phone=bad, recipient_consent=True, consent_version="v1")
    with pytest.raises(ValidationError):
        CallCreate(to=bad, system_prompt="Hi", recipient_consent=True)


@pytest.mark.parametrize("bad", ["\uff11\uff12\uff13\uff14\uff15\uff16", "12345\uff16"])
def test_trial_code_refuses_non_ascii_digits(bad) -> None:
    from hailhq.core.schemas import SmsTrialPhoneConfirm

    with pytest.raises(ValidationError):
        SmsTrialPhoneConfirm(code=bad)
    assert SmsTrialPhoneConfirm(code="123456").code == "123456"


def test_sms_create_happy_path() -> None:
    from hailhq.core.schemas import SmsCreate

    sms = SmsCreate(to="+14155551234", body="hi", recipient_consent=True)
    assert sms.to == "+14155551234"
    assert sms.message_type == "informational"


def test_call_create_still_requires_consent_after_mixin_refactor() -> None:
    """Regression: CallCreate moving onto ConsentAttestationMixin must not
    change its externally-visible required-field behavior."""
    import pytest
    from hailhq.core.schemas import CallCreate
    from pydantic import ValidationError

    with pytest.raises(ValidationError):
        CallCreate(to="+14155551234", system_prompt="hi")  # missing recipient_consent


def test_email_create_still_requires_consent_after_mixin_refactor() -> None:
    import pytest
    from hailhq.core.schemas import EmailCreate
    from pydantic import ValidationError

    with pytest.raises(ValidationError):
        EmailCreate(
            to=["a@example.com"], subject="hi", body_text="hi"
        )  # missing recipient_consent


def test_email_create_accepts_from_name() -> None:
    email = EmailCreate(
        to=["a@example.com"],
        subject="hi",
        body_text="hi",
        from_name="Acme Billing",
        recipient_consent=True,
    )
    assert email.from_name == "Acme Billing"


def test_email_create_rejects_newlines_in_from_name() -> None:
    """A display name lands in the From: header — CR/LF would allow
    header injection. U+0085 (NEL) is a C1 control some header parsers
    treat as a line break."""
    for bad in (
        "Acme\r\nBcc: evil@x.com",
        "Acme\nX",
        "Acme\rX",
        "Acme\x00X",
        "Acme\x85X",
    ):
        with pytest.raises(ValidationError):
            EmailCreate(
                to=["a@example.com"],
                subject="hi",
                body_text="hi",
                from_name=bad,
                recipient_consent=True,
            )


def test_email_create_rejects_overlong_from_name() -> None:
    with pytest.raises(ValidationError):
        EmailCreate(
            to=["a@example.com"],
            subject="hi",
            body_text="hi",
            from_name="x" * 257,
            recipient_consent=True,
        )


def test_email_create_strips_from_name_before_length_check() -> None:
    """Whitespace padding must not push a valid name over max_length."""
    email = EmailCreate(
        to=["a@example.com"],
        subject="hi",
        body_text="hi",
        from_name="Acme" + " " * 260,
        recipient_consent=True,
    )
    assert email.from_name == "Acme"


@pytest.mark.parametrize(
    "key", ["pbx_check_number_id", "pbx_check_code_sha256", "pbx_check_anything"]
)
def test_call_create_rejects_pbx_check_metadata(key):
    """Ownership check calls are found by these keys: a caller (API or MCP)
    must not be able to plant them."""
    with pytest.raises(ValidationError, match="reserved"):
        CallCreate(
            to="+14155551234",
            system_prompt="Hi",
            recipient_consent=True,
            metadata={key: "x"},
        )


@pytest.mark.parametrize(
    ("country", "e164"),
    [
        # A range the phone number library does not list yet.
        ("US", "+15555550123"),
        # Canadian toll-free shares the +1 range and is filed under US.
        ("CA", "+18005550123"),
        # Territories Hail does not sell on their own, which a carrier may
        # list under the parent country.
        ("US", "+16715550123"),
        ("GB", "+441534555012"),
    ],
)
def test_number_quote_e164_accepts_shared_and_unlisted_ranges(country, e164) -> None:
    assert (
        NumberQuoteRequest(country_code=country, capabilities=["voice"], e164=e164).e164
        == e164
    )


@pytest.mark.parametrize(
    ("country", "e164", "msg"),
    [
        # A place number of another country Hail sells: send its own code.
        ("US", "+14165550123", "e164 is not a phone number in US"),
        ("US", "+447911123456", "e164 is not a phone number in US"),
        ("US", "+999123456", "e164 is not a phone number. Check the digits"),
    ],
)
def test_number_quote_e164_refuses_another_sold_country(country, e164, msg) -> None:
    with pytest.raises(ValidationError, match=msg):
        NumberQuoteRequest(country_code=country, capabilities=["voice"], e164=e164)


@pytest.mark.parametrize("key", ["transcript_retention_days", "transcript_erased_at"])
def test_call_create_rejects_transcript_metadata(key):
    """Only the workspace's setting says how long a call's transcript is
    kept: a caller (API or MCP) must not be able to set it on a call."""
    with pytest.raises(ValidationError, match="reserved"):
        CallCreate(
            to="+14155551234",
            system_prompt="Hi",
            recipient_consent=True,
            metadata={key: 0},
        )


@pytest.mark.parametrize("key", ["transcript_id", "transcript_", "transcripts"])
def test_call_create_keeps_a_callers_own_transcript_keys(key):
    """Only Hail's two keys are refused, never every key that starts like
    them."""
    call = CallCreate(
        to="+14155551234",
        system_prompt="Hi",
        recipient_consent=True,
        metadata={key: "t-1"},
    )
    assert call.metadata == {key: "t-1"}


@pytest.mark.parametrize("switch", [False, True])
def test_call_settings_refuse_a_switch_value_for_transcript_days(switch):
    """A true or false is never read as a number of days: the switch is
    ``transcript_enabled``."""
    with pytest.raises(ValidationError, match="transcript_retention_days"):
        CallSettingsUpdate(transcript_retention_days=switch)


def test_call_settings_take_the_transcript_switch_and_three_periods():
    """The same pair recording has: a switch, and 7, 30 or 365 days. 0 is no
    period (the switch turns transcripts off), and null days is the default,
    kept while the account is open."""
    assert CallSettingsUpdate(transcript_enabled=False).transcript_enabled is False
    for days in (7, 30, 365, None):
        got = CallSettingsUpdate(transcript_retention_days=days)
        assert got.transcript_retention_days == days
    for body in (
        {"transcript_retention_days": 0},
        {"transcript_retention_days": 14},
        {"transcript_enabled": None},
    ):
        with pytest.raises(ValidationError):
            CallSettingsUpdate(**body)
