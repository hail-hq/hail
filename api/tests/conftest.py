"""Test fixtures for the API service."""

from __future__ import annotations

import json as _jwt_json
import secrets
import uuid
from collections.abc import AsyncIterator, Callable, Iterable
from datetime import datetime, timezone
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import httpx
import httpx as _httpx_for_jwt
import jwt as _jwt_lib
import pytest
from cryptography.hazmat.primitives import serialization as _serialization
from cryptography.hazmat.primitives.asymmetric import ed25519 as _ed25519
from hailhq.api import auth as _auth_module
from hailhq.api.auth import hash_key
from hailhq.api.main import app
from hailhq.api.routes.calls import get_livekit, get_livekit_optional
from hailhq.api.routes.email_domains import get_email_provider
from hailhq.core import ai_line_check, compliance_gate, voice_catalog
from hailhq.core.config import settings
from hailhq.core.db import get_session
from hailhq.core.livekit import LiveKitClient
from hailhq.core.models import (
    AccountCredit,
    ApiKey,
    OrganizationMember,
    PhoneNumber,
    SmsTrialPhone,
)
from hailhq.core.providers.email import EmailProvider
from hailhq.core.providers.email.base import (
    DkimRecord,
    ProviderIdentity,
    ProviderSendResult,
)
from hailhq.core.providers.sms import ProviderSmsResult, SmsProvider
from hailhq.core.testing.fixtures import (  # noqa: F401
    async_session,
    database_schemas,
    database_url,
    db,
    fresh_db_pools,
    session_factory,
)
from jwt.algorithms import OKPAlgorithm as _OKPAlgorithm
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from twilio.request_validator import RequestValidator


def mint_test_key() -> tuple[str, str]:
    """Generate an auth-backend-shaped plaintext + its storage hash."""
    plain = "hl_live_" + secrets.token_urlsafe(32)
    return plain, hash_key(plain)


async def approve_us_sms(
    session: AsyncSession, organization_id, provider: str = "twilio"
):
    """An approved US SMS registration on ``provider`` (reused when one
    exists) holding every active US number of the org on that carrier: the
    send gate lets US-to-US texts leave those numbers."""
    from hailhq.core.models import CarrierVerification, PhoneNumber
    from sqlalchemy import select

    row = (
        await session.execute(
            select(CarrierVerification).where(
                CarrierVerification.organization_id == organization_id,
                CarrierVerification.provider == provider,
                CarrierVerification.purpose == "sms",
                CarrierVerification.state == "approved",
            )
        )
    ).scalar_one_or_none()
    if row is None:
        row = CarrierVerification(
            organization_id=organization_id,
            provider=provider,
            country_code="US",
            number_type="local",
            subject_type="business",
            purpose="sms",
            state="approved",
            provider_refs={},
            requirements_version="x",
        )
        session.add(row)
        await session.flush()
    numbers = (
        await session.execute(
            select(PhoneNumber).where(
                PhoneNumber.organization_id == organization_id,
                PhoneNumber.provider == provider,
                PhoneNumber.country_code == "US",
                PhoneNumber.provisioning_state == "active",
            )
        )
    ).scalars()
    for number in numbers:
        number.sms_registration_id = row.id
    await session.commit()
    return row


async def insert_org_and_key(
    session: AsyncSession,
    *,
    org_name: str = "Acme",
    org_slug: str = "acme",
    auth_user_id: str | None = None,
    initial_credit_cents: int = 100_000,
) -> tuple[uuid.UUID, ApiKey, str]:
    """Insert a member + apikey row tied to a synthetic organization id.

    Returns ``(organization_id, api_key, plaintext)``. ``organization_id`` is
    a freshly-generated UUID; the matching row in ``members`` is what
    ``deps.py`` joins on to resolve ``api_keys.reference_id`` →
    ``members.organization_id``.

    ``initial_credit_cents`` (default $1000) seeds a credit row so the
    balance gate on POST /v1/calls passes. Pass 0 for billing tests that
    specifically want a zero-balance org.
    """
    user_uuid = uuid.UUID(auth_user_id) if auth_user_id else uuid.uuid4()
    auth_user_id = str(user_uuid)
    organization_id = uuid.uuid4()

    now = datetime.now(timezone.utc)
    session.add(
        OrganizationMember(
            id=uuid.uuid4(),
            user_id=user_uuid,
            organization_id=organization_id,
            role="owner",
            created_at=now,
        )
    )

    if initial_credit_cents > 0:
        session.add(
            AccountCredit(
                organization_id=organization_id,
                kind="credit",
                channel="credit",
                amount_cents=initial_credit_cents,
                source="test.fixture",
                ref="test.fixture",
            )
        )

    plain, hashed = mint_test_key()
    api_key = ApiKey(
        id=uuid.uuid4(),
        name="test-key",
        start=plain[:14],
        reference_id=auth_user_id,
        prefix="hl_live_",
        key=hashed,
        created_at=now,
        updated_at=now,
    )
    session.add(api_key)
    await session.commit()
    await session.refresh(api_key)
    return organization_id, api_key, plain


@pytest.fixture()
def livekit_mock() -> AsyncMock:
    mock = AsyncMock(spec=LiveKitClient)
    mock.create_room.return_value = "hail-test-room"
    mock.dispatch_agent.return_value = "AD_test_dispatch"

    counter = {"n": 0}

    async def _make_participant(**kwargs):
        counter["n"] += 1
        return SimpleNamespace(
            sip_call_id=f"PA_test_sid_{counter['n']}",
            participant_identity=kwargs.get("participant_identity", "caller-test"),
            participant_id=f"PI_test_{counter['n']}",
            room_name=kwargs.get("room_name", "hail-test-room"),
        )

    mock.create_sip_participant.side_effect = _make_participant
    return mock


def _mail_from_dns_records(domain: str) -> list[DkimRecord]:
    """The MAIL FROM MX + SPF TXT records SES returns for a custom domain."""
    return [
        DkimRecord(
            name=f"send.{domain}",
            value="feedback-smtp.us-east-1.amazonses.com",
            type="MX",
            priority=10,
        ),
        DkimRecord(
            name=f"send.{domain}",
            value="v=spf1 include:amazonses.com ~all",
            type="TXT",
        ),
    ]


@pytest.fixture()
def email_mock() -> AsyncMock:
    """Default mock email provider — happy-path for every operation.

    Per-test reconfiguration is fine: assign to ``mock.send_email.side_effect``
    to simulate an SES error, or swap return values for create_identity.
    """
    mock = AsyncMock(spec=EmailProvider)

    counter = {"n": 0}

    async def _send(**kwargs):
        counter["n"] += 1
        return ProviderSendResult(provider_message_id=f"ses-msg-{counter['n']}")

    mock.send_email.side_effect = _send

    async def _create_identity(domain: str) -> ProviderIdentity:
        return ProviderIdentity(
            domain=domain,
            verification_status="pending",
            dkim_records=[
                DkimRecord(
                    name=f"t._domainkey.{domain}",
                    value="t.dkim.amazonses.com",
                ),
                *_mail_from_dns_records(domain),
            ],
            mail_from_domain=f"send.{domain}",
            mail_from_status="pending",
            provider_resource_id=domain,
        )

    mock.create_identity.side_effect = _create_identity

    async def _get_identity(domain: str) -> ProviderIdentity:
        # Default: caller has published DKIM, SES marks it verified.
        # Returns all 5 records (3 DKIM CNAMEs + MAIL FROM MX + SPF TXT) to
        # match real SesEmailProvider.get_identity behavior after the fix.
        return ProviderIdentity(
            domain=domain,
            verification_status="verified",
            dkim_records=[
                DkimRecord(
                    name=f"sel{i}._domainkey.{domain}",
                    value=f"sel{i}.dkim.amazonses.com",
                )
                for i in (1, 2, 3)
            ]
            + _mail_from_dns_records(domain),
            mail_from_domain=f"send.{domain}",
            mail_from_status="verified",
            provider_resource_id=domain,
        )

    mock.get_identity.side_effect = _get_identity
    mock.delete_identity.return_value = None
    return mock


@pytest.fixture()
def sms_mock(monkeypatch: pytest.MonkeyPatch) -> AsyncMock:
    """Default mock SMS provider — happy-path send for every call. It stands
    in for the Twilio SMS client."""
    mock = AsyncMock(spec=SmsProvider)
    # Twilio sends from an alphanumeric sender ID without a messaging service.
    mock.sender_id_needs_messaging_service = False
    monkeypatch.setattr(
        "hailhq.core.providers.sms.twilio.twilio_sms_provider", lambda: mock
    )
    # SMS setup runs on its own at purchase and routing: give it a service id.
    mock.ensure_messaging_service.return_value = "MG_test_service"

    counter = {"n": 0}

    async def _send(**kwargs):
        counter["n"] += 1
        return ProviderSmsResult(
            provider_message_sid=f"SM_test_{counter['n']}",
            status="queued",
            segment_count=1,
            error_code=None,
        )

    mock.send_sms.side_effect = _send
    return mock


@pytest.fixture()
def voice_provider_mock(monkeypatch: pytest.MonkeyPatch) -> AsyncMock:
    """Default mock voice provider. A Twilio release lands on its
    ``release_number``."""
    from hailhq.core.providers.voice import VoiceProvider

    mock = AsyncMock(spec=VoiceProvider)
    mock.carrier = "twilio"
    monkeypatch.setattr(
        "hailhq.core.providers.voice.twilio.release_twilio_number",
        mock.release_number,
    )
    return mock


@pytest.fixture()
async def client(
    async_session: AsyncSession,  # noqa: F811 (re-used as a fixture parameter name)
    livekit_mock: AsyncMock,
    email_mock: AsyncMock,
    sms_mock: AsyncMock,
    voice_provider_mock: AsyncMock,
) -> AsyncIterator[httpx.AsyncClient]:
    async def override_get_session() -> AsyncIterator[AsyncSession]:
        yield async_session

    app.dependency_overrides[get_session] = override_get_session
    app.dependency_overrides[get_livekit] = lambda: livekit_mock
    app.dependency_overrides[get_livekit_optional] = lambda: livekit_mock
    app.dependency_overrides[get_email_provider] = lambda: email_mock

    transport = httpx.ASGITransport(app=app)
    try:
        async with httpx.AsyncClient(transport=transport, base_url="http://t") as c:
            yield c
    finally:
        app.dependency_overrides.pop(get_session, None)
        app.dependency_overrides.pop(get_livekit, None)
        app.dependency_overrides.pop(get_livekit_optional, None)
        app.dependency_overrides.pop(get_email_provider, None)


@pytest.fixture()
async def org_and_key(
    async_session: AsyncSession,  # noqa: F811 (re-used as a fixture parameter name)
) -> tuple[uuid.UUID, ApiKey, str]:
    return await insert_org_and_key(async_session)


@pytest.fixture()
async def free_org_and_key(
    async_session: AsyncSession,  # noqa: F811 (re-used as a fixture parameter name)
) -> tuple[uuid.UUID, ApiKey, str]:
    """A workspace that never paid: only one of those gets free trial calls
    and emails."""
    return await insert_org_and_key(async_session, initial_credit_cents=0)


@pytest.fixture(autouse=True)
def no_live_intent_model(monkeypatch: pytest.MonkeyPatch):
    """Tests never call a real model for the send intent check: it is not
    configured, unless a test sets it."""
    monkeypatch.setattr(compliance_gate, "text_reader_configured", lambda: False)
    # Nor for the AI line check on save.
    monkeypatch.setattr(ai_line_check, "text_reader_configured", lambda: False)


@pytest.fixture(autouse=True)
def no_live_reranker(monkeypatch: pytest.MonkeyPatch):
    """Tests never call the real re-ranker: no key, unless a test sets one
    (a COHERE_API_KEY in the .env would otherwise send billed requests)."""
    monkeypatch.setattr(settings, "cohere_api_key", "")


@pytest.fixture(autouse=True)
def twilio_trunk_configured(monkeypatch: pytest.MonkeyPatch):
    """POST /calls refuses to dial a carrier with no LiveKit trunk. Tests
    never set .env, so give the default (Twilio) carrier a trunk id."""
    from hailhq.core.config import settings

    monkeypatch.setattr(
        settings, "livekit_twilio_sip_outbound_trunk_id", "ST_twilio_test"
    )


@pytest.fixture(autouse=True)
def reset_deps_caches():
    """Clear deps.py process-wide caches between tests."""
    from hailhq.api import deps

    deps.reset_caches()
    _auth_module.reset_jwks_cache_for_testing()
    yield
    deps.reset_caches()
    _auth_module.reset_jwks_cache_for_testing()


@pytest.fixture(autouse=True)
def reset_rate_limit_storage():
    """Clear the general limiter's process-wide in-memory buckets between
    tests, so one test's requests (notably anonymous ones sharing the
    remote-IP bucket) can never count against another's."""
    from hailhq.api.ratelimit import limiter

    limiter.limiter.storage.reset()
    yield
    limiter.limiter.storage.reset()


@pytest.fixture()
def add_phone_number():
    """Factory fixture: ``await add_phone_number(session, org_id, e164=...)``.

    Pass ``organization_id=None`` together with ``is_pool=True`` to create a
    shared-pool number (the CHECK constraint requires both or neither).
    """

    async def _add(
        session: AsyncSession,
        organization_id: uuid.UUID | None,
        e164: str = "+14155551234",
        state: str = "active",
        provider_resource_id: str = "PN_test",
        is_pool: bool = False,
        provider: str = "twilio",
    ) -> PhoneNumber:
        pn = PhoneNumber(
            organization_id=organization_id,
            e164=e164,
            country_code="US",
            number_type="local",
            provider=provider,
            provider_resource_id=provider_resource_id,
            provisioning_state=state,
            is_pool=is_pool,
        )
        session.add(pn)
        await session.commit()
        await session.refresh(pn)
        return pn

    return _add


# ----------------------------------------------------------------------
# JWT fixtures — shared across api/tests/test_auth_jwt.py.
# ----------------------------------------------------------------------

_TEST_KID = "test-kid-1"


@pytest.fixture(scope="session")
def signing_keypair() -> tuple[bytes, dict[str, Any]]:
    """A throwaway Ed25519 keypair: (private_pem, public_jwk_dict)."""
    key = _ed25519.Ed25519PrivateKey.generate()
    private_pem = key.private_bytes(
        encoding=_serialization.Encoding.PEM,
        format=_serialization.PrivateFormat.PKCS8,
        encryption_algorithm=_serialization.NoEncryption(),
    )
    public_jwk = _jwt_json.loads(_OKPAlgorithm.to_jwk(key.public_key()))
    public_jwk["kid"] = _TEST_KID
    public_jwk["use"] = "sig"
    public_jwk["alg"] = "EdDSA"
    return private_pem, public_jwk


@pytest.fixture()
def jwks_dict(signing_keypair) -> dict[str, Any]:
    _, public_jwk = signing_keypair
    return {"keys": [public_jwk]}


@pytest.fixture()
def sign_jwt(signing_keypair) -> Callable[..., str]:
    """Returns a function that signs an EdDSA JWT with the test key."""
    private_pem, _ = signing_keypair

    def _sign(
        claims: dict[str, Any], *, kid: str = _TEST_KID, alg: str = "EdDSA"
    ) -> str:
        return _jwt_lib.encode(claims, private_pem, algorithm=alg, headers={"kid": kid})

    return _sign


@pytest.fixture()
def jwks_client_factory(jwks_dict) -> Callable[[], _httpx_for_jwt.AsyncClient]:
    """A factory returning httpx clients whose MockTransport serves the JWKS."""

    def _factory() -> _httpx_for_jwt.AsyncClient:
        def _handler(_req: _httpx_for_jwt.Request) -> _httpx_for_jwt.Response:
            return _httpx_for_jwt.Response(200, json=jwks_dict)

        return _httpx_for_jwt.AsyncClient(
            transport=_httpx_for_jwt.MockTransport(_handler)
        )

    return _factory


def _now_ts() -> int:
    return int(datetime.now(timezone.utc).timestamp())


@pytest.fixture()
def base_claims() -> Callable[..., dict[str, Any]]:
    """Builds a minimal valid claim set, allowing per-test overrides."""

    def _make(
        *,
        sub: str | None = None,
        iss: str = "https://issuer.example.com",
        aud: str | Iterable[str] = "https://api.example.com",
        exp_offset_seconds: int = 300,
        scope: str | None = None,
        scopes: list[str] | None = None,
    ) -> dict[str, Any]:
        import uuid

        claims: dict[str, Any] = {
            "sub": sub or str(uuid.uuid4()),
            "iss": iss,
            "aud": list(aud) if not isinstance(aud, str) else aud,
            "exp": _now_ts() + exp_offset_seconds,
            "iat": _now_ts(),
        }
        if scope is not None:
            claims["scope"] = scope
        if scopes is not None:
            claims["scopes"] = scopes
        return claims

    return _make


# ----------------------------------------------------------------------
# US trial texting helpers.
# ----------------------------------------------------------------------


async def seed_sms_trial(
    session: AsyncSession,
    *,
    e164: str = "+18005550199",
    ready: bool = True,
) -> PhoneNumber:
    """A Hail pool toll-free number marked for trial texts, committed. With
    ``ready`` its carrier approval is cached as approved."""
    from hailhq.core.sms_trial import APPROVED_AT_KEY, POOL_PURPOSE

    number = PhoneNumber(
        id=uuid.uuid4(),
        organization_id=None,
        is_pool=True,
        pool_purpose=POOL_PURPOSE,
        e164=e164,
        country_code="US",
        number_type="toll_free",
        capabilities=["sms"],
        provider="twilio",
        provider_resource_id="PN_trial",
        provisioning_state="active",
        provisioning_metadata=(
            {APPROVED_AT_KEY: datetime.now(timezone.utc).isoformat()} if ready else {}
        ),
    )
    session.add(number)
    await session.commit()
    return number


async def set_sms_trial(session: AsyncSession, *, marked=True, ready=True) -> None:
    """Change every seeded trial number: unmark it (no trial configured) or
    drop its cached approval (configured, not available). Committed."""
    from hailhq.core.sms_trial import APPROVED_AT_KEY, POOL_PURPOSE

    numbers = (
        (
            await session.execute(
                select(PhoneNumber).where(PhoneNumber.pool_purpose == POOL_PURPOSE)
            )
        )
        .scalars()
        .all()
    )
    for number in numbers:
        if not marked:
            number.pool_purpose = None
        if not ready:
            number.provisioning_metadata = {
                k: v
                for k, v in number.provisioning_metadata.items()
                if k != APPROVED_AT_KEY
            }
    await session.commit()


async def verify_trial_phone(
    session: AsyncSession,
    organization_id: uuid.UUID,
    phone: str = "+14155550142",
    *,
    status: str = "verified",
) -> SmsTrialPhone:
    """The workspace's trial phone row, committed."""
    now = datetime.now(timezone.utc)
    row = SmsTrialPhone(
        organization_id=organization_id,
        phone_e164=phone,
        status=status,
        verified_at=now if status == "verified" else None,
        consent_version="test",
        consent_at=now,
    )
    session.add(row)
    await session.commit()
    return row


async def seed_trial_texts(
    session: AsyncSession,
    organization_id: uuid.UUID,
    n: int,
    *,
    status: str = "sent",
    to: str = "+14155550142",
) -> None:
    """``n`` outbound trial texts of the workspace, committed."""
    from hailhq.core.models import Sms
    from hailhq.core.sms_trial import SMS_TRIAL_META_KEY

    for _ in range(n):
        session.add(
            Sms(
                organization_id=organization_id,
                from_e164="+18005550199",
                to_e164=to,
                direction="outbound",
                status=status,
                body="[Hail trial] hi\nHail does not read replies.",
                provider="twilio",
                metadata_={SMS_TRIAL_META_KEY: True},
            )
        )
    await session.commit()


STATUS_AUTH_TOKEN = "test-twilio-auth-token"
STATUS_URL = "http://t/sms/status"


def _signed_status_form(
    params: dict[str, str],
) -> tuple[dict[str, str], dict[str, str]]:
    sig = RequestValidator(STATUS_AUTH_TOKEN).compute_signature(STATUS_URL, params)
    return params, {"X-Twilio-Signature": sig}


@pytest.fixture(autouse=True)
def no_live_voice_lists(monkeypatch: pytest.MonkeyPatch):
    """Tests never load a provider's real voice list; each starts empty."""
    voice_catalog.reset_preset_voice_cache()
    monkeypatch.setattr(
        voice_catalog, "_fetch_preset_voices", AsyncMock(return_value=[])
    )
    # Hail's picker cannot be checked, so no voice is refused for a key.
    monkeypatch.setattr(
        voice_catalog,
        "voice_catalogue",
        AsyncMock(return_value={"voices": [], "partial": True}),
    )
    yield
    voice_catalog.reset_preset_voice_cache()
