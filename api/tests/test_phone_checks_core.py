"""Phone check state: code budgets, expiry, tries, stop."""

from datetime import UTC, datetime, timedelta

import pytest
from hailhq.core import phone_checks as pc
from hailhq.core.config import settings
from hailhq.core.models import PhoneCheck
from sqlalchemy import select

from tests.conftest import insert_org_and_key

NOW = datetime(2026, 12, 2, 12, 0, tzinfo=UTC)


def phone(i: int) -> str:
    return f"+1202555{i:04d}"


@pytest.fixture(autouse=True)
def secret(monkeypatch):
    monkeypatch.setattr(settings, "hail_provider_secret_key", "test-secret-key")


async def test_per_phone_budget(async_session, org_and_key):
    org, _, _ = org_and_key
    for i in range(5):
        await pc.issue_code(async_session, org, phone(1), "sms", now=NOW)
    with pytest.raises(pc.TooManyCodes) as exc:
        await pc.issue_code(async_session, org, phone(1), "sms", now=NOW)
    assert exc.value.retry_after > 0
    # Window passed: allowed again.
    await pc.issue_code(
        async_session, org, phone(1), "sms", now=NOW + pc.CODE_WINDOW + timedelta(1)
    )


async def test_budget_across_workspaces(async_session):
    orgs = []
    for n in range(3):
        o, _, _ = await insert_org_and_key(
            async_session, org_name=f"O{n}", org_slug=f"o{n}"
        )
        orgs.append(o)
    for i in range(10):
        await pc.issue_code(async_session, orgs[i % 3], phone(2), "call", now=NOW)
    with pytest.raises(pc.TooManyCodes):
        await pc.issue_code(async_session, orgs[0], phone(2), "call", now=NOW)


async def test_phones_per_day(async_session, org_and_key):
    org, _, _ = org_and_key
    for i in range(20):
        await pc.issue_code(async_session, org, phone(100 + i), "sms", now=NOW)
    with pytest.raises(pc.TooManyCodes):
        await pc.issue_code(async_session, org, phone(200), "sms", now=NOW)
    # An existing phone can still get a code.
    await pc.issue_code(async_session, org, phone(100), "sms", now=NOW)


async def test_confirm_flow(async_session, org_and_key):
    org, _, _ = org_and_key
    row, code = await pc.issue_code(async_session, org, phone(3), "sms", now=NOW)
    assert len(code) == 6 and row.code_hash and code not in row.code_hash
    done = await pc.confirm_code(async_session, org, row.id, code, now=NOW)
    assert done.verified_at is not None and done.code_hash is None
    assert await pc.verified_phones(async_session, org, [phone(3), phone(4)]) == {
        phone(3)
    }
    # A new code keeps the phone verified.
    row, _ = await pc.issue_code(async_session, org, phone(3), "call", now=NOW)
    assert row.verified_at is not None and row.method == "call"
    # Stop then restart.
    await pc.stop_check(async_session, org, row.id, now=NOW)
    assert await pc.verified_phones(async_session, org, [phone(3)]) == set()
    row, _ = await pc.issue_code(async_session, org, phone(3), "sms", now=NOW)
    assert row.stopped_at is None and row.verified_at is None


async def test_expired(async_session, org_and_key):
    org, _, _ = org_and_key
    row, code = await pc.issue_code(async_session, org, phone(5), "sms", now=NOW)
    with pytest.raises(pc.CodeExpired):
        await pc.confirm_code(
            async_session, org, row.id, code, now=NOW + pc.CODE_TTL + timedelta(1)
        )


async def test_five_wrong_end_code_and_resend_resets_tries(async_session, org_and_key):
    org, _, _ = org_and_key
    row, code = await pc.issue_code(async_session, org, phone(6), "sms", now=NOW)
    wrong = "000000" if code != "000000" else "111111"
    for left in (4, 3, 2, 1, 0):
        with pytest.raises(pc.CodeWrong) as exc:
            await pc.confirm_code(async_session, org, row.id, wrong, now=NOW)
        assert exc.value.tries_left == left
    with pytest.raises(pc.CodeExpired):
        await pc.confirm_code(async_session, org, row.id, code, now=NOW)
    row, code = await pc.issue_code(async_session, org, phone(6), "sms", now=NOW)
    assert row.code_attempts == 0
    assert len(row.send_log) == 2
    await pc.confirm_code(async_session, org, row.id, code, now=NOW)


async def test_code_of_another_row_never_matches(async_session, org_and_key):
    org, _, _ = org_and_key
    a, code_a = await pc.issue_code(async_session, org, phone(7), "sms", now=NOW)
    b, _ = await pc.issue_code(async_session, org, phone(8), "sms", now=NOW)
    assert pc.hash_code(a.id, code_a) != pc.hash_code(b.id, code_a)
    other = "000000" if code_a != "000000" else "111111"
    b.code_hash = pc.hash_code(b.id, other)
    with pytest.raises(pc.CodeWrong):
        await pc.confirm_code(async_session, org, b.id, code_a, now=NOW)


async def test_wrong_org_not_found(async_session, org_and_key):
    org, _, _ = org_and_key
    row, code = await pc.issue_code(async_session, org, phone(9), "sms", now=NOW)
    other, _, _ = await insert_org_and_key(async_session, org_name="B", org_slug="b")
    with pytest.raises(pc.CheckNotFound):
        await pc.confirm_code(async_session, other, row.id, code, now=NOW)


async def test_hail_number_refused(async_session, org_and_key, add_phone_number):
    org, _, _ = org_and_key
    await add_phone_number(async_session, org, e164=phone(10))
    with pytest.raises(pc.PhoneIsHailNumber):
        await pc.issue_code(async_session, org, phone(10), "sms", now=NOW)
    await add_phone_number(
        async_session, org, e164=phone(11), state="released", provider_resource_id="x"
    )
    await pc.issue_code(async_session, org, phone(11), "sms", now=NOW)
    assert (await async_session.execute(select(PhoneCheck))).scalars().all()


async def test_secret_missing(async_session, org_and_key, monkeypatch):
    from hailhq.core.secret_cipher import SecretKeyMissing

    monkeypatch.setattr(settings, "hail_provider_secret_key", "")
    org, _, _ = org_and_key
    with pytest.raises(SecretKeyMissing):
        await pc.issue_code(async_session, org, phone(12), "sms", now=NOW)
