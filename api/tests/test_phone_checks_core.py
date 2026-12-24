"""Phone check state: codes, expiry, tries, stop."""

from datetime import UTC, datetime, timedelta

import pytest
from hailhq.core import phone_checks as pc
from hailhq.core.config import settings
from hailhq.core.models import PhoneCheck
from hailhq.core.secret_cipher import SecretKeyMissing
from sqlalchemy import select

from tests.conftest import insert_org_and_key

NOW = datetime(2026, 12, 2, 12, 0, tzinfo=UTC)


def phone(i: int) -> str:
    return f"+1202555{i:04d}"


@pytest.fixture(autouse=True)
def secret(monkeypatch):
    monkeypatch.setattr(settings, "hail_provider_secret_key", "test-secret-key")


async def test_old_sends_leave_the_log(async_session, org_and_key):
    """Sends older than the window are pruned from the log. The rate limits
    on codes live in hailhq.core.free_codes."""
    org, _, _ = org_and_key
    await pc.issue_code(async_session, org, phone(1), "sms", now=NOW)
    later = NOW + pc.CODE_WINDOW + timedelta(1)
    row, _, _ = await pc.issue_code(async_session, org, phone(1), "sms", now=later)
    assert row.send_log == [{"at": later.isoformat(), "method": "sms"}]


async def test_confirm_flow(async_session, org_and_key):
    org, _, _ = org_and_key
    row, code, _ = await pc.issue_code(async_session, org, phone(3), "sms", now=NOW)
    assert len(code) == 6 and row.code_hash and code not in row.code_hash
    done = await pc.confirm_code(async_session, org, row.id, code, now=NOW)
    assert done.verified_at is not None and done.code_hash is None
    assert await pc.verified_phones(async_session, org, [phone(3), phone(4)]) == {
        phone(3)
    }
    # A new code keeps the phone verified.
    row, _, _ = await pc.issue_code(async_session, org, phone(3), "call", now=NOW)
    assert row.verified_at is not None and row.method == "call"
    # Stop then restart.
    await pc.stop_check(async_session, org, row.id, now=NOW)
    assert await pc.verified_phones(async_session, org, [phone(3)]) == set()
    row, _, _ = await pc.issue_code(async_session, org, phone(3), "sms", now=NOW)
    assert row.stopped_at is None and row.verified_at is None


async def test_a_carried_over_phone_keeps_existing_until_a_code_is_confirmed(
    async_session, org_and_key
):
    """A phone carried over from before checks stays verified for call flows
    while a code is open, but no code proved it until one is typed back."""
    org, _, _ = org_and_key
    carried = PhoneCheck(
        organization_id=org, phone_e164=phone(5), method="existing", verified_at=NOW
    )
    async_session.add(carried)
    await async_session.flush()
    row, code, undo = await pc.issue_code(async_session, org, phone(5), "call", now=NOW)
    assert row.method == "existing" and row.verified_at == NOW
    assert row.send_log[-1]["method"] == "call"
    await pc.undo_code(async_session, org, undo, now=NOW)
    assert row.method == "existing" and row.send_log == []
    row, code, _ = await pc.issue_code(async_session, org, phone(5), "call", now=NOW)
    done = await pc.confirm_code(async_session, org, row.id, code, now=NOW)
    assert done.method == "call"


async def test_expired(async_session, org_and_key):
    org, _, _ = org_and_key
    row, code, _ = await pc.issue_code(async_session, org, phone(5), "sms", now=NOW)
    with pytest.raises(pc.CodeExpired):
        await pc.confirm_code(
            async_session, org, row.id, code, now=NOW + pc.CODE_TTL + timedelta(1)
        )


async def test_five_wrong_end_code_and_resend_resets_tries(async_session, org_and_key):
    org, _, _ = org_and_key
    row, code, _ = await pc.issue_code(async_session, org, phone(6), "sms", now=NOW)
    wrong = "000000" if code != "000000" else "111111"
    for left in (4, 3, 2, 1, 0):
        with pytest.raises(pc.CodeWrong) as exc:
            await pc.confirm_code(async_session, org, row.id, wrong, now=NOW)
        assert exc.value.tries_left == left
    with pytest.raises(pc.CodeExpired):
        await pc.confirm_code(async_session, org, row.id, code, now=NOW)
    row, code, _ = await pc.issue_code(async_session, org, phone(6), "sms", now=NOW)
    assert row.code_attempts == 0
    assert len(row.send_log) == 2
    await pc.confirm_code(async_session, org, row.id, code, now=NOW)


async def test_code_of_another_row_never_matches(async_session, org_and_key):
    org, _, _ = org_and_key
    a, code_a, _ = await pc.issue_code(async_session, org, phone(7), "sms", now=NOW)
    b, _, _ = await pc.issue_code(async_session, org, phone(8), "sms", now=NOW)
    assert pc.hash_code(a.id, code_a) != pc.hash_code(b.id, code_a)
    other = "000000" if code_a != "000000" else "111111"
    b.code_hash = pc.hash_code(b.id, other)
    with pytest.raises(pc.CodeWrong):
        await pc.confirm_code(async_session, org, b.id, code_a, now=NOW)


async def test_wrong_org_not_found(async_session, org_and_key):
    org, _, _ = org_and_key
    row, code, _ = await pc.issue_code(async_session, org, phone(9), "sms", now=NOW)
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
    monkeypatch.setattr(settings, "hail_provider_secret_key", "")
    org, _, _ = org_and_key
    with pytest.raises(SecretKeyMissing):
        await pc.issue_code(async_session, org, phone(12), "sms", now=NOW)


async def test_undo_code_puts_back_the_old_code(async_session, org_and_key):
    org, _, _ = org_and_key
    row, old_code, _ = await pc.issue_code(
        async_session, org, phone(13), "sms", now=NOW
    )
    later = NOW + timedelta(minutes=1)
    row, _, undo = await pc.issue_code(async_session, org, phone(13), "call", now=later)
    await pc.undo_code(async_session, org, undo, now=later)
    assert row.send_log == [{"at": NOW.isoformat(), "method": "sms"}]
    assert row.method == "sms"
    done = await pc.confirm_code(async_session, org, row.id, old_code, now=later)
    assert done.verified_at is not None


async def test_undo_code_keeps_a_newer_code(async_session, org_and_key):
    """A code issued after the failed one wins: nothing changes and the
    failed send stays counted."""
    org, _, _ = org_and_key
    await pc.issue_code(async_session, org, phone(14), "sms", now=NOW)
    t1, t2 = NOW + timedelta(minutes=1), NOW + timedelta(minutes=2)
    _, _, undo = await pc.issue_code(async_session, org, phone(14), "call", now=t1)
    row, newer, _ = await pc.issue_code(async_session, org, phone(14), "sms", now=t2)
    await pc.undo_code(async_session, org, undo, now=t2)
    assert [e["at"] for e in row.send_log] == [
        NOW.isoformat(),
        t1.isoformat(),
        t2.isoformat(),
    ]
    await pc.confirm_code(async_session, org, row.id, newer, now=t2)


async def test_undo_code_after_a_confirm_try_changes_nothing(
    async_session, org_and_key
):
    """A confirm try on the call code, then the dial fails: the send stays
    counted and the old code is not put back."""
    org, _, _ = org_and_key
    _, old_code, _ = await pc.issue_code(async_session, org, phone(15), "sms", now=NOW)
    t1 = NOW + timedelta(minutes=1)
    row, call_code, undo = await pc.issue_code(
        async_session, org, phone(15), "call", now=t1
    )
    wrong = next(
        c for c in ("000000", "111111", "222222") if c not in (old_code, call_code)
    )
    with pytest.raises(pc.CodeWrong):
        await pc.confirm_code(async_session, org, row.id, wrong, now=t1)
    await pc.undo_code(async_session, org, undo, now=t1)
    assert len(row.send_log) == 2
    assert row.method == "call" and row.code_attempts == 1
    assert row.code_hash == undo.issued_hash
    if old_code != call_code:
        with pytest.raises(pc.CodeWrong):
            await pc.confirm_code(async_session, org, row.id, old_code, now=t1)


async def test_undo_code_keeps_a_row_made_for_the_send(async_session, org_and_key):
    """The row's id was handed out: it stays, with no code and no send."""
    org, _, _ = org_and_key
    row, _, undo = await pc.issue_code(async_session, org, phone(16), "call", now=NOW)
    await pc.undo_code(async_session, org, undo, now=NOW)
    found = (
        await async_session.execute(select(PhoneCheck).where(PhoneCheck.id == row.id))
    ).scalar_one()
    assert (found.code_hash, found.code_expires_at, found.send_log) == (None, None, [])
    assert found.verified_at is None and found.stopped_at is None


async def test_undo_code_never_puts_back_a_code_that_failed(async_session, org_and_key):
    """Two sends at the carrier at once, and both fail, the older first: the
    older code never reached the phone, so it is not put back."""
    org, _, _ = org_and_key
    t1 = NOW + timedelta(minutes=1)
    _, _, first = await pc.issue_code(async_session, org, phone(17), "sms", now=NOW)
    row, _, second = await pc.issue_code(async_session, org, phone(17), "sms", now=t1)
    assert await pc.undo_code(async_session, org, first, now=t1) is False
    assert await pc.undo_code(async_session, org, second, now=t1) is False
    assert (row.code_hash, row.code_expires_at) == (None, None)


@pytest.mark.parametrize("minutes, works", [(1, True), (11, False)])
async def test_undo_code_says_whether_the_earlier_code_still_works(
    async_session, org_and_key, minutes, works
):
    """The earlier code is put back, but past its ten minutes it is dead."""
    org, _, _ = org_and_key
    later = NOW + timedelta(minutes=minutes)
    await pc.issue_code(async_session, org, phone(18), "sms", now=NOW)
    _, _, undo = await pc.issue_code(async_session, org, phone(18), "sms", now=later)
    assert await pc.undo_code(async_session, org, undo, now=later) is works


async def test_undo_code_says_no_code_works_after_the_last_try(
    async_session, org_and_key
):
    """The earlier code ran out of tries: there is no code to go back to."""
    org, _, _ = org_and_key
    row, code, _ = await pc.issue_code(async_session, org, phone(19), "sms", now=NOW)
    wrong = "000000" if code != "000000" else "111111"
    for _ in range(pc.MAX_CODE_TRIES):
        with pytest.raises(pc.CodeWrong):
            await pc.confirm_code(async_session, org, row.id, wrong, now=NOW)
    later = NOW + timedelta(minutes=1)
    _, _, undo = await pc.issue_code(async_session, org, phone(19), "sms", now=later)
    assert await pc.undo_code(async_session, org, undo, now=later) is False
