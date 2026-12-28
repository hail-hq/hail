# ruff: noqa: F811  (fixtures imported from the sibling test files)
"""Papers first, then payment: a number registration the credit does not
cover is saved on hold, as a 'draft' the carrier never sees. It is filed once
a plan or credit covers it, by the background pass or by
``POST /verifications/{id}/submit``."""

from __future__ import annotations

import asyncio
import json
import uuid
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from hailhq.api import verification_decisions
from hailhq.api.main import app
from hailhq.api.org_close import close_org_carrier_items
from hailhq.api.routes import verifications as routes
from hailhq.api.routes.verifications import sweep_verifications
from hailhq.api.superadmin import require_superadmin
from hailhq.core import verification_hold
from hailhq.core.carrier_offer import Approval
from hailhq.core.config import settings
from hailhq.core.db import session_scope
from hailhq.core.models import (
    AccountCredit,
    CarrierVerification,
    FileUpload,
    NumberOffer,
    OrganizationPlan,
    OrgClosure,
    PlanAllowance,
)
from hailhq.core.number_offers import CarrierOffer
from hailhq.core.providers.verification import (
    Problem,
    ProviderStatus,
    VerificationProviderError,
)
from hailhq.core.secret_cipher import generate_key
from sqlalchemy import delete, select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from .test_subscription_plans import _plan
from .test_verifications_api import (  # noqa: F401  (fixtures)
    _auth,
    _balance,
    _passport,
    _set_balance,
    _uncharged_company_filing,
    carrier,
    pinned_catalog,
)
from .test_verifications_credit_hold import MONTHLY, NEEDED, SETUP, _quote
from .test_verifications_kept import (  # noqa: F401  (fixtures)
    _JPEG,
    _kept,
    _registry,
    _row,
    store,
)
from .test_verifications_uploads import _upload

PLAN_MONTH = 200

pytestmark = pytest.mark.usefixtures("pinned_catalog")


@pytest.fixture()
def started(monkeypatch) -> list[str]:
    """The registrations the website was told have started."""
    asked: list[str] = []
    monkeypatch.setattr(
        verification_decisions, "notify_verification_started", asked.append
    )
    return asked


@pytest.fixture()
async def org(org_and_key, async_session):
    """A billed organization with no credit: (organization id, key)."""
    org_id, _, key = org_and_key
    await _set_balance(async_session, org_id, 0)
    return org_id, key


async def _post(client, key, quote_id, first="Ada", path="/verifications", **over):
    files = over.pop("files", _passport())
    data = {
        "quote_id": quote_id,
        "country_code": "GB",
        "number_type": "mobile",
        "subject_type": "person",
        "fields": json.dumps({"first_name": first, "last_name": "Lovelace"}),
        "documents": json.dumps({"proof_of_identity": {"option": "passport"}}),
        **over,
    }
    return await client.post(path, data=data, files=files, headers=_auth(key))


async def _saved(client, async_session, org, first="Ada") -> str:
    org_id, key = org
    resp = await _post(client, key, await _quote(async_session, org_id), first)
    assert resp.status_code == 201, resp.text
    assert resp.json()["state"] == "draft"
    return resp.json()["id"]


async def _submit(client, org, vid):
    return await client.post(f"/verifications/{vid}/submit", headers=_auth(org[1]))


async def _get(client, org, vid) -> dict:
    return (await client.get(f"/verifications/{vid}", headers=_auth(org[1]))).json()


async def _set(async_session, vid, **values) -> None:
    await async_session.execute(
        update(CarrierVerification)
        .where(CarrierVerification.id == uuid.UUID(vid))
        .values(**values)
    )
    await async_session.commit()


async def _sweep(async_session, carrier, vids=()) -> dict:
    """One background pass, with ``vids`` untouched for a while."""
    old = datetime.now(timezone.utc) - timedelta(minutes=5)
    for vid in vids:
        await _set(async_session, vid, updated_at=old)
    async with session_scope() as db:
        return await sweep_verifications(db, _registry(carrier))


async def _holds(async_session, org_id) -> list[int]:
    rows = await async_session.execute(
        select(AccountCredit.amount_cents).where(
            AccountCredit.organization_id == org_id,
            AccountCredit.source == verification_hold.HOLD_SOURCE,
        )
    )
    return [int(v) for v in rows.scalars()]


# -- saved, not filed --------------------------------------------------------


async def test_too_little_credit_saves_the_papers_and_calls_no_carrier(
    client, org, carrier, store, async_session, monkeypatch
) -> None:
    monkeypatch.setattr(settings, "hail_provider_secret_key", generate_key())
    org_id, key = org
    await _set_balance(async_session, org_id, 500)
    upload = await _upload(async_session, org_id)
    upload_id, s3_key = upload.id, upload.s3_key
    store.objects[s3_key] = _JPEG
    resp = await _post(
        client,
        key,
        await _quote(async_session, org_id),
        files={"_": (None, "1")},
        **{"upload.proof_of_identity": str(upload_id)},
    )
    assert resp.status_code == 201, resp.text
    body = resp.json()
    assert (body["state"], body["submitted_at"]) == ("draft", None)
    assert body["waiting_for_credit"] is True
    assert body["credit_needed_cents"] == NEEDED - 500
    assert body["cancellable"] is True and body["resubmittable"] is False
    assert body["kept_until"] is not None
    assert body["hold_cents"] == NEEDED
    assert (body["setup_cents"], body["monthly_cents"]) == (SETUP, MONTHLY)
    assert carrier.drafts == [] and carrier.submitted == []
    assert await _holds(async_session, org_id) == []
    row = await _row(async_session, body["id"])
    assert "sealed" in row.provider_refs["application"]
    assert "Ada" not in json.dumps(row.provider_refs)
    [file] = await _kept(async_session, body["id"])
    assert store.objects == {file.s3_key: _JPEG}  # the upload is used up
    assert await async_session.get(FileUpload, upload_id) is None
    app = await client.get(
        f"/verifications/{body['id']}/application", headers=_auth(key)
    )
    assert app.json()["fields"]["first_name"] == "Ada"
    assert app.json()["hold_cents"] == NEEDED


async def test_a_wrong_form_is_still_a_422_and_saves_nothing(
    client, org, carrier, store, async_session
) -> None:
    org_id, key = org
    quote_id = await _quote(async_session, org_id)
    resp = await _post(client, key, quote_id, files={"_": (None, "1")})
    assert resp.status_code == 422, resp.text
    assert resp.json()["detail"][0]["loc"] == ["body", "proof_of_identity"]
    rows = (await async_session.execute(select(CarrierVerification))).scalars().all()
    assert rows == [] and store.objects == {}


async def test_a_storage_error_saves_nothing(
    client, org, carrier, store, async_session
) -> None:
    org_id, key = org
    store.fail_put = True
    resp = await _post(client, key, await _quote(async_session, org_id))
    assert resp.status_code == 503, resp.text
    assert (await async_session.execute(select(CarrierVerification))).first() is None
    assert await _kept(async_session) == []


async def test_no_file_storage_answers_402(client, org, carrier, async_session) -> None:
    """Nowhere to keep the papers until they are paid."""
    org_id, key = org
    resp = await _post(client, key, await _quote(async_session, org_id))
    assert resp.status_code == 402, resp.text
    assert "$23.00" in resp.json()["detail"]
    assert (await async_session.execute(select(CarrierVerification))).first() is None


async def test_the_check_says_what_is_missing(
    client, org, carrier, store, async_session
) -> None:
    org_id, key = org
    quote_id = await _quote(async_session, org_id)
    resp = await _post(client, key, quote_id, path="/verifications/check")
    assert resp.status_code == 200, resp.text
    assert resp.json()["credit_needed_cents"] == NEEDED
    await _set_balance(async_session, org_id, NEEDED)
    resp = await _post(client, key, quote_id, path="/verifications/check")
    assert resp.json()["credit_needed_cents"] is None


async def test_the_credit_goes_to_the_oldest_draft_and_the_needs_add_up(
    client, org, carrier, store, async_session
) -> None:
    ada = await _saved(client, async_session, org, "Ada")
    bob = await _saved(client, async_session, org, "Bob")
    await _set_balance(async_session, org[0], 300)
    rows = (await client.get("/verifications", headers=_auth(org[1]))).json()
    needs = {r["id"]: r["credit_needed_cents"] for r in rows}
    assert needs == {ada: NEEDED - 300, bob: NEEDED}
    await _set_balance(async_session, org[0], NEEDED + 100)
    assert (await _get(client, org, ada))["waiting_for_credit"] is False
    assert (await _get(client, org, bob))["credit_needed_cents"] == NEEDED - 100


# -- filed once it is paid ---------------------------------------------------


async def test_a_submit_with_too_little_credit_changes_nothing(
    client, org, carrier, store, async_session
) -> None:
    vid = await _saved(client, async_session, org)
    await _set_balance(async_session, org[0], 300)
    before = await _get(client, org, vid)
    refs = (await _row(async_session, vid)).provider_refs
    resp = await _submit(client, org, vid)
    assert resp.status_code == 200, resp.text
    assert resp.json() == before
    assert (before["state"], before["waiting_for_credit"]) == ("draft", True)
    assert before["credit_needed_cents"] == NEEDED - 300
    assert (await _row(async_session, vid)).provider_refs == refs
    assert carrier.drafts == [] and await _holds(async_session, org[0]) == []


async def test_any_credit_starts_it_with_no_other_call(
    client, org, carrier, store, async_session, started
) -> None:
    vid = await _saved(client, async_session, org)
    await _set_balance(async_session, org[0], NEEDED)
    counts = await _sweep(async_session, carrier, [vid])
    assert counts["drafts_filed"] == 1
    body = await _get(client, org, vid)
    assert (body["state"], body["hold_cents"]) == ("submitted", None)
    assert (body["setup_cents"], body["monthly_cents"]) == (None, None)
    assert await _holds(async_session, org[0]) == [-NEEDED]
    await _sweep(async_session, carrier, [vid])
    assert started == [vid]  # told once


async def test_a_start_is_told_when_the_carrier_took_it_not_before(
    client, org, carrier, store, async_session, started
) -> None:
    vid = await _saved(client, async_session, org)
    await _set_balance(async_session, org[0], 3 * NEEDED)
    real = carrier.submit

    async def down(refs):
        raise RuntimeError("carrier down")

    carrier.submit = down
    assert (await _submit(client, org, vid)).json()["state"] == "awaiting_review"
    assert started == []
    carrier.submit = real
    await _sweep(async_session, carrier, [vid])
    assert started == [vid]
    # One paid when it was sent never waited: nothing to tell.
    quote_id = await _quote(async_session, org[0])
    resp = await _post(client, org[1], quote_id, "Bob")
    assert resp.json()["state"] == "submitted" and started == [vid]


async def test_a_submit_after_payment_files_the_saved_papers(
    client, org, carrier, store, async_session, monkeypatch
) -> None:
    pinged: list[str] = []
    monkeypatch.setattr(routes, "notify_balance_debited", pinged.append)
    vid = await _saved(client, async_session, org)
    await _set_balance(async_session, org[0], NEEDED)
    resp = await _submit(client, org, vid)
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert (body["id"], body["state"]) == (vid, "submitted")
    assert body["waiting_for_credit"] is False
    [draft] = carrier.drafts
    assert draft["fields"] == {"first_name": "Ada", "last_name": "Lovelace"}
    assert draft["documents"]["proof_of_identity"].option == "passport"
    assert draft["documents"]["proof_of_identity"].file.data == _JPEG
    [sent] = carrier.submitted
    assert sent["bundle_sid"] == "B1"
    assert await _balance(async_session, org[0]) == 0
    assert pinged == [str(org[0])]
    row = await _row(async_session, vid)
    assert set(row.provider_refs) == {"bundle_sid", "application", "kept_from"}
    # Kept from the submit on, for a fix: also the bucket's own clock.
    [file] = await _kept(async_session, vid)
    assert store.touched == [(file.s3_key, True)]

    # Asked again: the same answer, nothing filed or set aside twice.
    resp = await _submit(client, org, vid)
    assert resp.status_code == 200 and resp.json()["state"] == "submitted"
    assert len(carrier.drafts) == 1
    assert await _holds(async_session, org[0]) == [-NEEDED]


async def test_the_background_pass_files_what_has_credit_oldest_first(
    client, org, carrier, store, async_session
) -> None:
    ada = await _saved(client, async_session, org, "Ada")
    bob = await _saved(client, async_session, org, "Bob")
    counts = await _sweep(async_session, carrier, [ada, bob])
    assert counts["drafts_filed"] == 0 and carrier.drafts == []
    await _set_balance(async_session, org[0], NEEDED)
    counts = await _sweep(async_session, carrier, [ada, bob])
    assert counts["drafts_filed"] == 1
    assert (await _row(async_session, ada)).state == "submitted"
    assert (await _row(async_session, bob)).state == "draft"


async def test_the_background_pass_leaves_a_draft_saved_just_now(
    client, org, carrier, store, async_session
) -> None:
    vid = await _saved(client, async_session, org)
    await _set_balance(async_session, org[0], NEEDED)
    await _sweep(async_session, carrier)
    assert (await _row(async_session, vid)).state == "draft"


async def test_two_submits_at_once_file_and_charge_once(
    client, org, carrier, store, async_session
) -> None:
    vid = await _saved(client, async_session, org)
    await _set_balance(async_session, org[0], 3 * NEEDED)
    real = carrier.create_draft

    async def slow(**kwargs):
        await asyncio.sleep(0.2)
        return await real(**kwargs)

    carrier.create_draft = slow

    async def file_it():
        # The test client shares one session; real requests do not.
        async with session_scope() as db:
            return await routes._file_draft(
                db, uuid.UUID(vid), _registry(carrier), store, actor=(None, "system")
            )

    outcomes = await asyncio.gather(*(file_it() for _ in range(3)))
    assert sorted(outcomes) == ["filed", "moved", "moved"]
    assert len(carrier.drafts) == 1
    assert await _holds(async_session, org[0]) == [-NEEDED]


async def test_the_price_is_the_one_shown_when_it_was_saved(
    client, org, carrier, store, async_session
) -> None:
    vid = await _saved(client, async_session, org)
    quote_id = (await _row(async_session, vid)).provider_refs["application"]["quote_id"]
    offer = await async_session.get(NumberOffer, uuid.UUID(quote_id))
    offer.offer = {**offer.offer, "monthly_cents": MONTHLY * 10}
    await async_session.commit()
    app = await client.get(f"/verifications/{vid}/application", headers=_auth(org[1]))
    assert app.json()["hold_cents"] == NEEDED
    await _set_balance(async_session, org[0], 20_000)
    assert (await _submit(client, org, vid)).json()["state"] == "submitted"
    assert await _holds(async_session, org[0]) == [-(SETUP + MONTHLY)]


# -- the carrier is down, or refuses -----------------------------------------


async def test_an_outage_keeps_the_draft_and_the_next_pass_files_it(
    client, org, carrier, store, async_session
) -> None:
    vid = await _saved(client, async_session, org)
    await _set_balance(async_session, org[0], NEEDED)
    real = carrier.create_draft

    async def down(**kwargs):
        raise RuntimeError("carrier down")

    carrier.create_draft = down
    resp = await _submit(client, org, vid)
    assert resp.status_code == 200, resp.text
    # Paid: it waits for the carrier, not for credit.
    assert resp.json()["state"] == "draft"
    assert resp.json()["waiting_for_credit"] is False
    assert await _balance(async_session, org[0]) == 0

    carrier.create_draft = real
    counts = await _sweep(async_session, carrier, [vid])
    assert counts["drafts_filed"] == 1
    assert (await _row(async_session, vid)).state == "submitted"
    assert await _holds(async_session, org[0]) == [-NEEDED]


async def test_a_refused_field_can_be_fixed_and_the_credit_comes_back(
    client, org, carrier, store, async_session
) -> None:
    vid = await _saved(client, async_session, org)
    await _set_balance(async_session, org[0], NEEDED)
    carrier.problems = [Problem(field="first_name", message="First name is wrong.")]
    body = (await _submit(client, org, vid)).json()
    assert body["state"] == "rejected"
    assert body["rejection_reason"] == "first_name: First name is wrong."
    assert body["resubmittable"] is True
    assert await _balance(async_session, org[0]) == NEEDED

    carrier.problems = []
    resp = await client.post(
        f"/verifications/{vid}/resubmit",
        data={"fields": json.dumps({"first_name": "Eve", "last_name": "Lovelace"})},
        files={"_": (None, "1")},
        headers=_auth(org[1]),
    )
    assert resp.status_code == 201, resp.text
    assert resp.json()["state"] == "submitted"
    assert carrier.drafts[-1]["documents"]["proof_of_identity"].file.data == _JPEG


async def test_an_offer_no_longer_sold_asks_for_a_new_quote(
    client, org, carrier, store, async_session, monkeypatch
) -> None:
    vid = await _saved(client, async_session, org)
    await _set_balance(async_session, org[0], NEEDED)
    monkeypatch.setattr(routes.telephony_catalog, "not_sold", lambda *a: True)
    body = (await _submit(client, org, vid)).json()
    assert body["state"] == "rejected" and "new quote" in body["rejection_reason"]
    assert carrier.drafts == [] and await _balance(async_session, org[0]) == NEEDED


async def test_a_lost_file_is_asked_for_again(
    client, org, carrier, store, async_session
) -> None:
    vid = await _saved(client, async_session, org)
    await _set_balance(async_session, org[0], NEEDED)
    store.objects.clear()
    body = (await _submit(client, org, vid)).json()
    assert body["state"] == "rejected"
    assert body["rejection_reason"] == "Add the file for Proof of identity again."
    assert carrier.drafts == [] and await _balance(async_session, org[0]) == NEEDED


async def test_a_cut_off_filing_starts_again_later(
    client, org, carrier, store, async_session
) -> None:
    vid = await _saved(client, async_session, org)
    await _set_balance(async_session, org[0], NEEDED)
    row = await _row(async_session, vid)
    refs = dict(row.provider_refs)
    for minutes, state in ((1, "draft"), (11, "submitted")):
        at = datetime.now(timezone.utc) - timedelta(minutes=minutes)
        marker = {**refs["draft"], "filing_at": at.isoformat()}
        await _set(async_session, vid, provider_refs={**refs, "draft": marker})
        assert (await _submit(client, org, vid)).json()["state"] == state


async def test_credit_spent_during_the_carrier_call_saves_the_papers(
    client, org, carrier, store, async_session
) -> None:
    org_id, key = org
    await _set_balance(async_session, org_id, NEEDED)
    real = carrier.create_draft

    async def spent_meanwhile(**kwargs):
        async with session_scope() as other:
            await _set_balance(other, org_id, 100)
        return await real(**kwargs)

    carrier.create_draft = spent_meanwhile
    resp = await _post(client, key, await _quote(async_session, org_id))
    assert resp.status_code == 201, resp.text
    assert resp.json()["state"] == "draft"
    assert resp.json()["credit_needed_cents"] == NEEDED - 100
    assert carrier.discarded == [{"bundle_sid": "B1"}]
    assert await _holds(async_session, org_id) == []


# -- replaced, cancelled, expired --------------------------------------------


async def test_a_new_filing_replaces_an_unpaid_one_of_the_same_person(
    client, org, carrier, store, async_session
) -> None:
    org_id, key = org
    first = await _saved(client, async_session, org)
    second = await _saved(client, async_session, org)
    assert (await _row(async_session, first)).state == "cancelled"
    assert "application" not in (await _row(async_session, first)).provider_refs
    [file] = await _kept(async_session)
    assert file.verification_id == uuid.UUID(second)
    assert list(store.objects) == [file.s3_key]

    # With credit the new one is filed at once, and is then a duplicate.
    await _set_balance(async_session, org_id, 2 * NEEDED)
    third = await _post(client, key, await _quote(async_session, org_id))
    assert third.status_code == 201 and third.json()["state"] == "submitted"
    assert (await _row(async_session, second)).state == "cancelled"
    again = await _post(client, key, await _quote(async_session, org_id))
    assert again.status_code == 409
    assert carrier.discarded == []


async def test_a_form_with_no_name_never_replaces_a_saved_one(
    client, org, carrier, store, async_session, monkeypatch
) -> None:
    """No name on either: the two may be for different people."""
    monkeypatch.setattr(carrier, "subject_name", lambda *a: None)
    org_id, key = org
    vid = await _saved(client, async_session, org)
    for path in ("/verifications/check", "/verifications"):
        resp = await _post(
            client, key, await _quote(async_session, org_id), "Bob", path=path
        )
        assert resp.status_code == 409, resp.text
        assert "Cancel it first" in resp.json()["detail"]
    row = await _row(async_session, vid)
    assert row.state == "draft" and len(await _kept(async_session, vid)) == 1


async def test_a_replaced_draft_gives_its_credit_to_the_new_one(
    client, org, carrier, store, async_session
) -> None:
    """The carrier was down after payment; the customer sends it again."""
    org_id, key = org
    vid = await _saved(client, async_session, org)
    await _set_balance(async_session, org_id, NEEDED)
    real = carrier.create_draft

    async def down(**kwargs):
        raise RuntimeError("carrier down")

    carrier.create_draft = down
    await _submit(client, org, vid)
    carrier.create_draft = real
    resp = await _post(client, key, await _quote(async_session, org_id))
    assert resp.status_code == 201 and resp.json()["state"] == "submitted"
    assert await _balance(async_session, org_id) == 0


async def test_a_draft_is_cancelled_with_no_carrier_call(
    client, org, carrier, store, async_session
) -> None:
    vid = await _saved(client, async_session, org)
    resp = await client.delete(f"/verifications/{vid}", headers=_auth(org[1]))
    assert resp.status_code == 200 and resp.json()["state"] == "cancelled"
    assert carrier.discarded == []
    assert await _kept(async_session) == [] and store.objects == {}
    await _set_balance(async_session, org[0], NEEDED)
    assert (await _submit(client, org, vid)).status_code == 409


async def test_a_draft_cancelled_while_it_is_filed_leaves_nothing_at_the_carrier(
    client, org, carrier, store, async_session
) -> None:
    vid = await _saved(client, async_session, org)
    await _set_balance(async_session, org[0], NEEDED)
    real = carrier.create_draft

    async def cancelled_meanwhile(**kwargs):
        await client.delete(f"/verifications/{vid}", headers=_auth(org[1]))
        return await real(**kwargs)

    carrier.create_draft = cancelled_meanwhile
    assert (await _submit(client, org, vid)).status_code == 409
    assert carrier.submitted == [] and carrier.discarded == [{"bundle_sid": "B1"}]
    assert await _balance(async_session, org[0]) == NEEDED


async def test_a_cancel_just_before_the_submit_is_refused(
    client, org, carrier, store, async_session, monkeypatch
) -> None:
    """The carrier's copy is saved and about to be submitted: a cancel would
    be overwritten by the submit, with its carrier ids already gone."""
    vid = await _saved(client, async_session, org)
    await _set_balance(async_session, org[0], NEEDED)
    real = routes._submit_row
    cancels: list[int] = []

    async def cancel_first(*args, **kwargs):
        resp = await client.delete(f"/verifications/{vid}", headers=_auth(org[1]))
        cancels.append(resp.status_code)
        return await real(*args, **kwargs)

    monkeypatch.setattr(routes, "_submit_row", cancel_first)
    assert (await _submit(client, org, vid)).json()["state"] == "submitted"
    assert cancels == [409] and carrier.discarded == []
    assert await _holds(async_session, org[0]) == [-NEEDED]
    assert await _balance(async_session, org[0]) == 0


@pytest.mark.parametrize("committed", ["no", "yes", "late"])
async def test_a_failed_save_never_strands_the_registration(
    client, org, carrier, store, async_session, monkeypatch, committed
) -> None:
    """The commit that saves the carrier's ids fails. When it worked and only
    its answer was lost, also a moment later, the carrier's copy stays and is
    submitted once."""
    vid = await _saved(client, async_session, org)
    await _set_balance(async_session, org[0], NEEDED)
    real_draft, real_commit = carrier.create_draft, AsyncSession.commit
    armed: list[bool] = []
    late: list[asyncio.Task] = []

    async def draft(**kwargs):
        out = await real_draft(**kwargs)
        armed.append(True)
        return out

    async def commit(self):
        if not armed:
            return await real_commit(self)
        armed.clear()
        if committed == "yes":
            await real_commit(self)
        if committed == "late":
            # The server still works on the commit when the client gives up.
            [mine] = [r for r in self.dirty if isinstance(r, CarrierVerification)]
            values = {k: getattr(mine, k) for k in ("provider_refs", "state")}
            await self.rollback()
            other = async_sessionmaker(async_session.bind)()
            await other.execute(
                update(CarrierVerification)
                .where(CarrierVerification.id == uuid.UUID(vid))
                .values(**values)
            )

            async def finish():
                await asyncio.sleep(0.3)
                await real_commit(other)
                await other.close()

            late.append(asyncio.create_task(finish()))
        raise RuntimeError("connection lost")

    carrier.create_draft = draft
    monkeypatch.setattr(AsyncSession, "commit", commit)
    resp = await _submit(client, org, vid)
    carrier.create_draft = real_draft
    await asyncio.gather(*late)
    assert resp.json()["state"] == ("draft" if committed == "no" else "submitting")
    assert carrier.submitted == []
    assert carrier.discarded == ([{"bundle_sid": "B1"}] if committed == "no" else [])

    # The background pass ends it: settled from the carrier, then submitted.
    carrier.remote_status = ProviderStatus(state="draft")
    for _ in range(2):
        old = datetime.now(timezone.utc) - routes._SUBMITTING_STUCK_AFTER
        await _set(async_session, vid, updated_at=old)
        async with session_scope() as db:
            await sweep_verifications(db, _registry(carrier))
        if carrier.submitted:
            carrier.remote_status = ProviderStatus(state="pending")
    assert (await _row(async_session, vid)).state == "submitted"
    [sent] = carrier.submitted
    assert sent["bundle_sid"] == ("B2" if committed == "no" else "B1")
    assert await _holds(async_session, org[0]) == [-NEEDED]


async def test_a_save_that_never_started_removes_the_carriers_copy(
    client, org, carrier, store, async_session, monkeypatch
) -> None:
    vid = await _saved(client, async_session, org)
    await _set_balance(async_session, org[0], NEEDED)
    real_draft, real_lock = carrier.create_draft, routes._lock_draft

    async def down(*args):
        monkeypatch.setattr(routes, "_lock_draft", real_lock)  # down once
        raise RuntimeError("connection lost")

    async def draft(**kwargs):
        monkeypatch.setattr(routes, "_lock_draft", down)
        return await real_draft(**kwargs)

    carrier.create_draft = draft
    monkeypatch.setattr(routes, "_ids_not_saved", down)  # nothing to ask
    await _submit(client, org, vid)
    assert carrier.discarded == [{"bundle_sid": "B1"}]
    assert (await _row(async_session, vid)).state == "draft"


async def test_a_lock_a_lost_connection_still_holds_is_not_waited_for(
    client, org, carrier, store, async_session, monkeypatch, caplog
) -> None:
    vid = await _saved(client, async_session, org)
    monkeypatch.setattr(routes, "_SHORT_LOCK_WAIT", "SET LOCAL lock_timeout = '100ms'")
    await async_session.execute(
        select(CarrierVerification.id)
        .where(CarrierVerification.id == uuid.UUID(vid))
        .with_for_update()
    )
    async with session_scope() as db:
        saved = routes._ids_not_saved(db, uuid.UUID(vid), {"bundle_sid": "B1"})
        assert await asyncio.wait_for(saved, 5) is False
    assert "B1" in caplog.text
    await async_session.rollback()


async def test_a_claim_nobody_could_free_still_answers_with_the_draft(
    client, org, carrier, store, async_session, monkeypatch
) -> None:
    vid = await _saved(client, async_session, org)
    await _set_balance(async_session, org[0], NEEDED)
    real_lock = routes._lock_draft

    async def down(*args, **kwargs):
        raise RuntimeError("connection lost")

    async def draft(**kwargs):
        monkeypatch.setattr(routes, "_lock_draft", down)
        raise RuntimeError("carrier down")

    real_draft, carrier.create_draft = carrier.create_draft, draft
    resp = await _submit(client, org, vid)
    assert resp.status_code == 200, resp.text
    assert resp.json()["state"] == "draft"

    # The claim runs out, then the background pass files it once.
    monkeypatch.setattr(routes, "_lock_draft", real_lock)
    carrier.create_draft = real_draft
    monkeypatch.setattr(routes, "_DRAFT_FILING_FOR", timedelta(0))
    await _sweep(async_session, carrier, [vid])
    assert (await _row(async_session, vid)).state == "submitted"
    assert await _holds(async_session, org[0]) == [-NEEDED]


async def test_carrier_ids_nobody_could_check_are_logged(caplog) -> None:
    db = AsyncMock()
    db.scalar.side_effect = RuntimeError("connection lost")
    vid = uuid.uuid4()
    assert await routes._ids_not_saved(db, vid, {"bundle_sid": "B1"}) is False
    assert str(vid) in caplog.text and "B1" in caplog.text


async def test_a_storage_error_keeps_the_draft_it_would_replace(
    client, org, carrier, store, async_session
) -> None:
    org_id, key = org
    vid = await _saved(client, async_session, org)
    await _submit(client, org, vid)
    before = dict(store.objects)
    store.fail_put = True
    resp = await _post(client, key, await _quote(async_session, org_id))
    assert resp.status_code == 503, resp.text
    row = await _row(async_session, vid)
    assert row.state == "draft" and "application" in row.provider_refs
    [file] = await _kept(async_session)
    assert str(file.verification_id) == vid and store.objects == before

    # Still sent once it is paid.
    await _set_balance(async_session, org_id, NEEDED)
    assert (await _submit(client, org, vid)).json()["state"] == "submitted"


async def test_a_new_filing_that_is_not_saved_leaves_no_files(
    client, org, carrier, store, async_session, monkeypatch
) -> None:
    """The old draft was filed while the new papers were being stored."""
    org_id, key = org
    vid = await _saved(client, async_session, org)
    await _submit(client, org, vid)
    before = dict(store.objects)
    real = routes.store_verification_files

    async def filed_meanwhile(*args):
        await _set(async_session, vid, state="submitted")
        return await real(*args)

    monkeypatch.setattr(routes, "store_verification_files", filed_meanwhile)
    resp = await _post(client, key, await _quote(async_session, org_id))
    assert resp.status_code == 409, resp.text
    assert (await _row(async_session, vid)).state == "submitted"
    assert store.objects == before and len(await _kept(async_session)) == 1


async def test_saved_registrations_are_capped_per_organization(
    client, org, carrier, store, async_session, monkeypatch
) -> None:
    monkeypatch.setattr(routes, "MAX_SAVED_DRAFTS", 2)
    org_id, key = org
    ada = await _saved(client, async_session, org, "Ada")
    bob = await _saved(client, async_session, org, "Bob")
    before = dict(store.objects)
    quote_id = await _quote(async_session, org_id)
    for path in ("/verifications", "/verifications/check"):
        resp = await _post(client, key, quote_id, "Eve", path=path)
        assert resp.status_code == 409, resp.text
        assert "Pay for one or cancel one" in resp.json()["detail"]
    assert store.objects == before and len(store.puts) == 2

    # A replacement is not one more.
    resp = await _post(client, key, quote_id, "Ada", path="/verifications/check")
    assert resp.status_code == 200, resp.text
    await _saved(client, async_session, org, "Ada")
    assert (await _row(async_session, ada)).state == "cancelled"

    # A cancelled one frees a place.
    await client.delete(f"/verifications/{bob}", headers=_auth(key))
    await _saved(client, async_session, org, "Eve")

    # With credit it is filed, not saved: no cap.
    await _set_balance(async_session, org_id, NEEDED)
    resp = await _post(client, key, await _quote(async_session, org_id), "Zoe")
    assert resp.status_code == 201 and resp.json()["state"] == "submitted"


async def test_the_cap_holds_for_requests_sent_together(
    client, org, carrier, store, async_session, monkeypatch
) -> None:
    """Another request takes the last place while these files are stored."""
    monkeypatch.setattr(routes, "MAX_SAVED_DRAFTS", 1)
    org_id, key = org
    real = routes.store_verification_files
    inner: list[int] = []

    async def other_first(*args):
        monkeypatch.setattr(routes, "store_verification_files", real)
        quote_id = await _quote(async_session, org_id)
        inner.append((await _post(client, key, quote_id, "Bob")).status_code)
        return await real(*args)

    monkeypatch.setattr(routes, "store_verification_files", other_first)
    resp = await _post(client, key, await _quote(async_session, org_id), "Ada")
    assert (inner, resp.status_code) == ([201], 409), resp.text
    [file] = await _kept(async_session)
    assert list(store.objects) == [file.s3_key]


async def test_an_expired_draft_is_not_started(
    client, org, carrier, store, async_session
) -> None:
    vid = await _saved(client, async_session, org)
    old = datetime.now(timezone.utc) - timedelta(days=30, minutes=1)
    await _set(async_session, vid, created_at=old)
    resp = await _submit(client, org, vid)
    assert resp.status_code == 409 and "no longer kept" in resp.json()["detail"]


async def test_a_refusal_before_submit_restarts_the_30_days(
    client, org, carrier, store, async_session
) -> None:
    vid = await _saved(client, async_session, org)
    old = datetime.now(timezone.utc) - timedelta(days=29)
    await _set(async_session, vid, created_at=old)
    await _set_balance(async_session, org[0], NEEDED)
    carrier.problems = [Problem(field="first_name", message="First name is wrong.")]
    body = (await _submit(client, org, vid)).json()
    assert body["state"] == "rejected"
    until = datetime.fromisoformat(body["kept_until"])
    assert until > datetime.now(timezone.utc) + timedelta(days=29)
    [file] = await _kept(async_session, vid)
    assert store.touched == [(file.s3_key, True)]  # the bucket's clock too

    carrier.problems = []
    await _set(async_session, vid, created_at=old - timedelta(days=10))
    await _sweep(async_session, carrier)
    assert len(await _kept(async_session, vid)) == 1
    resp = await client.post(
        f"/verifications/{vid}/resubmit",
        files={"_": (None, "1")},
        headers=_auth(org[1]),
    )
    assert resp.status_code == 201, resp.text

    # Refused 30 days ago: gone.
    other = await _saved(client, async_session, org, "Bob")
    await _set_balance(async_session, org[0], NEEDED)
    carrier.problems = [Problem(field="first_name", message="First name is wrong.")]
    await _submit(client, org, other)
    refs = (await _row(async_session, other)).provider_refs
    gone = datetime.now(timezone.utc) - timedelta(days=30, minutes=1)
    await _set(
        async_session, other, provider_refs={**refs, "kept_from": gone.isoformat()}
    )
    assert (await _get(client, org, other))["resubmittable"] is False
    await _sweep(async_session, carrier)
    assert await _kept(async_session, other) == []


async def test_a_late_filing_the_carrier_did_not_take_yet_keeps_its_papers(
    client, org, carrier, store, async_session
) -> None:
    vid = await _saved(client, async_session, org)
    old = datetime.now(timezone.utc) - timedelta(days=29)
    await _set(async_session, vid, created_at=old)
    await _set_balance(async_session, org[0], NEEDED)
    real = carrier.submit

    async def down(refs):
        raise RuntimeError("carrier down")

    carrier.submit = down
    assert (await _submit(client, org, vid)).json()["state"] == "awaiting_review"
    # The 30 days since it was saved end while it waits for the carrier.
    await _set(async_session, vid, created_at=old - timedelta(days=2))
    await _sweep(async_session, carrier)
    [key] = [file.s3_key for file in await _kept(async_session, vid)]

    carrier.submit = real
    store.touched.clear()
    await _sweep(async_session, carrier, [vid])
    row = await _row(async_session, vid)
    assert row.state == "submitted" and "application" in row.provider_refs
    assert store.touched == [(key, True)]  # the bucket's clock too
    body = await _get(client, org, vid)
    until = datetime.fromisoformat(body["kept_until"])
    assert until == row.submitted_at + timedelta(days=30)


async def test_a_carriers_own_rules_are_checked_before_payment(
    client, org, carrier, store, async_session, monkeypatch
) -> None:
    problem = Problem(field="address", message="A full address is required.")
    monkeypatch.setattr(carrier, "own_problems", lambda *a: [problem], raising=False)
    org_id, key = org
    quote = await _quote(async_session, org_id)
    for path in ("/verifications/check", "/verifications"):
        resp = await _post(client, key, quote, path=path)
        assert resp.status_code == 422, resp.text
        assert problem.message in resp.text
    assert await _kept(async_session) == [] and store.objects == {}


async def test_an_unpaid_draft_ends_after_30_days(
    client, org, carrier, store, async_session
) -> None:
    vid = await _saved(client, async_session, org)
    old = datetime.now(timezone.utc) - timedelta(days=31)
    await _set(async_session, vid, created_at=old)
    await _set_balance(async_session, org[0], NEEDED)
    counts = await _sweep(async_session, carrier, [vid])
    assert (counts["drafts_ended"], counts["drafts_filed"]) == (1, 0)
    row = await _row(async_session, vid)
    assert row.state == "cancelled" and "application" not in row.provider_refs
    assert await _kept(async_session) == [] and store.objects == {}


async def test_a_draft_paid_late_keeps_its_answers_30_days_after_submit(
    client, org, carrier, store, async_session
) -> None:
    vid = await _saved(client, async_session, org)
    old = datetime.now(timezone.utc) - timedelta(days=25)
    await _set(async_session, vid, created_at=old)
    await _set_balance(async_session, org[0], NEEDED)
    await _submit(client, org, vid)
    old = datetime.now(timezone.utc) - timedelta(days=40)
    await _set(async_session, vid, created_at=old)
    carrier.remote_status = ProviderStatus(state="rejected", reason="Blurry photo.")
    routes._last_polled.clear()
    body = await _get(client, org, vid)
    assert body["resubmittable"] is True
    until = datetime.fromisoformat(body["kept_until"])
    assert until > datetime.now(timezone.utc) + timedelta(days=29)
    await _sweep(async_session, carrier)
    assert len(await _kept(async_session, vid)) == 1


async def test_a_closed_account_ends_its_drafts_without_the_carrier(
    client, org, carrier, store, async_session
) -> None:
    vid = await _saved(client, async_session, org)
    await _set_balance(async_session, org[0], NEEDED)
    now = datetime.now(timezone.utc)
    async_session.add(OrgClosure(organization_id=org[0], closed_at=now, source="test"))
    await async_session.commit()
    await _sweep(async_session, carrier, [vid])
    assert carrier.drafts == []
    async with session_scope() as db:  # no carrier is configured here
        await close_org_carrier_items(
            db, datetime.now(timezone.utc), lambda *a: None, None
        )
    assert (await _row(async_session, vid)).state == "cancelled"
    assert carrier.discarded == []


async def test_a_resubmit_without_credit_waits_for_payment_too(
    client, org, carrier, store, async_session
) -> None:
    org_id, key = org
    await _set_balance(async_session, org_id, NEEDED)
    filed = await _post(client, key, await _quote(async_session, org_id))
    carrier.remote_status = ProviderStatus(state="rejected", reason="Blurry photo.")
    routes._last_polled.clear()
    old = filed.json()["id"]
    assert (await _get(client, org, old))["state"] == "rejected"
    carrier.remote_status = ProviderStatus(state="pending")
    await _set_balance(async_session, org_id, 0)
    store.fail_put = True  # a new file that cannot be stored changes nothing
    resp = await client.post(
        f"/verifications/{old}/resubmit", files=_passport(), headers=_auth(key)
    )
    assert resp.status_code == 503, resp.text
    assert (await _get(client, org, old))["resubmittable"] is True
    assert len(await _kept(async_session)) == 1
    store.fail_put = False
    resp = await client.post(
        f"/verifications/{old}/resubmit",
        files={"_": (None, "1")},
        headers=_auth(key),
    )
    assert resp.status_code == 201, resp.text
    new = resp.json()
    assert new["state"] == "draft" and new["credit_needed_cents"] == NEEDED
    assert (await _row(async_session, old)).state == "cancelled"
    await _set_balance(async_session, org_id, NEEDED)
    assert (await _submit(client, org, new["id"])).json()["state"] == "submitted"
    assert carrier.drafts[-1]["documents"]["proof_of_identity"].file.data == _JPEG


# -- with a plan --------------------------------------------------------------


async def _plan_quote(async_session, org, setup=0) -> str:
    """A quote whose first month the plan of ``_plan`` pays whole."""
    quote_id = await _quote(async_session, org[0])
    quote = await async_session.get(NumberOffer, uuid.UUID(quote_id))
    quote.offer = {**quote.offer, "setup_cents": setup, "monthly_cents": PLAN_MONTH}
    await async_session.commit()
    return quote_id


async def _saved_plan(client, async_session, org, first="Ada", setup=0) -> dict:
    quote_id = await _plan_quote(async_session, org, setup)
    resp = await _post(client, org[1], quote_id, first)
    assert resp.status_code == 201, resp.text
    return resp.json()


async def test_a_plan_bought_with_no_balance_starts_it(
    client, org, carrier, store, async_session, started
) -> None:
    body = await _saved_plan(client, async_session, org)
    vid = body["id"]
    assert (body["state"], body["hold_cents"]) == ("draft", PLAN_MONTH)
    # The number's own price: what the plan pays is not taken off.
    assert (body["setup_cents"], body["monthly_cents"]) == (0, PLAN_MONTH)
    await _plan(async_session, org[0], numbers=1, cap=PLAN_MONTH)
    body = await _get(client, org, vid)
    assert (body["waiting_for_credit"], body["hold_cents"]) == (False, 0)
    app = await client.get(f"/verifications/{vid}/application", headers=_auth(org[1]))
    assert app.json()["hold_cents"] == 0
    counts = await _sweep(async_session, carrier, [vid])
    assert counts["drafts_filed"] == 1 and started == [vid]
    assert (await _row(async_session, vid)).state == "submitted"
    assert await _holds(async_session, org[0]) == []


async def test_with_a_plan_only_the_rest_is_set_aside(
    client, org, carrier, store, async_session
) -> None:
    """The setup fee is not the plan's."""
    await _plan(async_session, org[0], numbers=1, cap=PLAN_MONTH)
    quote_id = await _plan_quote(async_session, org, setup=500)
    resp = await _post(client, org[1], quote_id, path="/verifications/check")
    assert resp.json()["credit_needed_cents"] == 500
    body = await _saved_plan(client, async_session, org, setup=500)
    assert (body["credit_needed_cents"], body["hold_cents"]) == (500, 500)
    await _set_balance(async_session, org[0], 500)
    assert (await _submit(client, org, body["id"])).json()["state"] == "submitted"
    assert await _holds(async_session, org[0]) == [-500]


async def test_an_ordinary_registration_leaves_the_plans_part_out(
    client, org, carrier, store, async_session
) -> None:
    await _plan(async_session, org[0], numbers=2, cap=PLAN_MONTH)
    await _set_balance(async_session, org[0], -40)  # the plan pays all of it
    body = await _saved_plan(client, async_session, org)
    assert body["state"] == "submitted"
    assert await _holds(async_session, org[0]) == []
    await _set_balance(async_session, org[0], 500)
    body = await _saved_plan(client, async_session, org, "Bob", setup=500)
    assert body["state"] == "submitted"
    assert await _holds(async_session, org[0]) == [-500]


async def test_a_plan_that_ended_before_the_filing_pays_nothing(
    client, org, carrier, store, async_session
) -> None:
    await _plan(async_session, org[0], numbers=1, cap=PLAN_MONTH)
    vid = (await _saved_plan(client, async_session, org, setup=500))["id"]
    await async_session.execute(
        update(OrganizationPlan)
        .where(OrganizationPlan.organization_id == org[0])
        .values(status="canceled", ended_at=datetime.now(timezone.utc))
    )
    await _set_balance(async_session, org[0], 500)  # enough with the plan
    counts = await _sweep(async_session, carrier, [vid])
    assert counts["drafts_filed"] == 0 and carrier.drafts == []
    body = await _get(client, org, vid)
    assert (body["hold_cents"], body["credit_needed_cents"]) == (
        500 + PLAN_MONTH,
        PLAN_MONTH,
    )
    await _set_balance(async_session, org[0], 500 + PLAN_MONTH)
    await _sweep(async_session, carrier, [vid])
    assert await _holds(async_session, org[0]) == [-500 - PLAN_MONTH]


async def test_an_outage_keeps_what_was_set_aside_when_the_plan_ends(
    client, org, carrier, store, async_session
) -> None:
    await _plan(async_session, org[0], numbers=1, cap=PLAN_MONTH)
    vid = (await _saved_plan(client, async_session, org, setup=500))["id"]
    await _set_balance(async_session, org[0], 500)
    real = carrier.create_draft

    async def down(**kwargs):
        raise RuntimeError("carrier down")

    carrier.create_draft = down
    await _submit(client, org, vid)
    carrier.create_draft = real
    await async_session.execute(delete(PlanAllowance))
    await async_session.commit()
    body = await _get(client, org, vid)
    assert (body["waiting_for_credit"], body["hold_cents"]) == (False, 500)
    await _sweep(async_session, carrier, [vid])
    assert (await _row(async_session, vid)).state == "submitted"
    assert await _holds(async_session, org[0]) == [-500]


async def _approve(async_session, vid, days=0) -> None:
    at = datetime.now(timezone.utc) - timedelta(days=days)
    await _set(async_session, vid, state="approved", approved_at=at)


async def _buy(client, async_session, monkeypatch, org, vid, *, setup=0, n=1):
    """Buy a number with an approval, at the price of ``_plan_quote``."""
    offer = CarrierOffer(
        provider="twilio",
        e164=f"+44770090000{n}",
        country_code="GB",
        number_type="mobile",
        capabilities=["voice", "sms"],
        monthly_cents=PLAN_MONTH,
        setup_cents=setup,
        readiness="ready",
        subject_types=["person"] if vid else [],
        approvals=(
            [
                Approval(
                    row_id=vid,
                    subject_type="person",
                    verification_id="BU_person",
                    subject_name="Ada Lovelace",
                )
            ]
            if vid
            else []
        ),
    )
    quote = NumberOffer(
        organization_id=org[0],
        offer=offer.model_dump(mode="json"),
        expires_at=datetime.now(timezone.utc) + timedelta(minutes=10),
    )
    async_session.add(quote)
    await async_session.commit()
    monkeypatch.setattr(
        "hailhq.core.providers.voice.twilio.purchase_ordered_number",
        AsyncMock(return_value=f"PN_{n}"),
    )
    monkeypatch.setattr(
        "hailhq.api.number_orders.discover_offers",
        AsyncMock(return_value=([offer], [])),
    )
    monkeypatch.setattr(
        "hailhq.api.number_orders.approved_handles", AsyncMock(return_value={})
    )
    return await client.post(
        "/numbers",
        json={"country_code": "GB", "quote_id": str(quote.id)},
        headers=_auth(org[1]),
    )


async def test_a_submit_takes_no_credit_of_an_older_draft(
    client, org, carrier, store, async_session
) -> None:
    ada = await _saved(client, async_session, org, "Ada")
    bob = (await _saved_plan(client, async_session, org, "Bob"))["id"]
    await _set_balance(async_session, org[0], NEEDED)
    resp = await _submit(client, org, bob)
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert (body["state"], body["credit_needed_cents"]) == ("draft", PLAN_MONTH)
    assert carrier.drafts == [] and await _holds(async_session, org[0]) == []
    assert (await _get(client, org, ada))["credit_needed_cents"] is None
    # Enough for both: the younger one may go first.
    await _set_balance(async_session, org[0], NEEDED + PLAN_MONTH)
    assert (await _submit(client, org, bob)).json()["state"] == "submitted"
    assert (await _submit(client, org, ada)).json()["state"] == "submitted"
    assert await _balance(async_session, org[0]) == 0


async def test_the_application_of_a_draft_that_just_moved_still_answers(
    client, org, carrier, store, async_session, monkeypatch
) -> None:
    vid = await _saved(client, async_session, org)

    async def moved(*args):
        return {}

    monkeypatch.setattr(routes, "_drafts_credit", moved)
    resp = await client.get(f"/verifications/{vid}/application", headers=_auth(org[1]))
    assert resp.status_code == 200 and resp.json()["hold_cents"] is None


async def test_two_registrations_on_a_plan_with_one_number(
    client, org, carrier, store, async_session, monkeypatch
) -> None:
    """Both checks start with no credit. The plan pays one number: the second
    purchase asks for its own fee."""
    await _plan(async_session, org[0], numbers=1, cap=PLAN_MONTH)
    vids = []
    for first in ("Ada", "Bob"):
        body = await _saved_plan(client, async_session, org, first)
        assert body["state"] == "submitted"
        await _approve(async_session, body["id"])
        vids.append(body["id"])
    resp = await _buy(client, async_session, monkeypatch, org, vids[0], n=1)
    assert resp.status_code == 201, resp.text
    resp = await _buy(client, async_session, monkeypatch, org, vids[1], n=2)
    assert resp.status_code == 402, resp.text
    assert "$2.00" in resp.json()["detail"]
    await _set_balance(async_session, org[0], PLAN_MONTH)
    resp = await _buy(client, async_session, monkeypatch, org, vids[1], n=2)
    assert resp.status_code == 201, resp.text
    assert await _balance(async_session, org[0]) == 0


@pytest.mark.parametrize(
    ("numbers", "cap", "needed"),
    [
        (1, PLAN_MONTH - 50, 50),  # a month above the cap: the difference
        (0, PLAN_MONTH, PLAN_MONTH),  # a plan with no number changes nothing
    ],
)
async def test_the_plan_pays_up_to_its_cap(
    client, org, carrier, store, async_session, numbers, cap, needed
) -> None:
    await _plan(async_session, org[0], numbers=numbers, cap=cap)
    body = await _saved_plan(client, async_session, org)
    assert (body["hold_cents"], body["credit_needed_cents"]) == (needed, needed)
    await _set_balance(async_session, org[0], needed)
    await _sweep(async_session, carrier, [body["id"]])
    assert (await _row(async_session, body["id"])).state == "submitted"
    assert await _holds(async_session, org[0]) == [-needed]


async def test_a_texting_fee_not_charged_yet_comes_first(
    client, org, carrier, store, async_session
) -> None:
    """The fee is owed: the draft waits for it, and leaves room to pay it."""
    vid = await _saved(client, async_session, org)
    await _uncharged_company_filing(async_session, org[0], {})
    owed = await routes._uncharged_cents(async_session, org[0])
    assert owed > 0
    await _set_balance(async_session, org[0], NEEDED)
    assert (await _get(client, org, vid))["credit_needed_cents"] == owed
    await _sweep(async_session, carrier, [vid])
    body = (await _submit(client, org, vid)).json()
    assert (body["state"], body["credit_needed_cents"]) == ("draft", owed)
    assert carrier.drafts == []
    await _set_balance(async_session, org[0], NEEDED + owed)
    assert (await _submit(client, org, vid)).json()["state"] == "submitted"
    assert await _balance(async_session, org[0]) == owed


CLOSEST = {
    "street": "7 Main Street",
    "city": "London",
    "region": "London",
    "postal_code": "SW1A 1AA",
    "country_code": "GB",
}


@pytest.mark.parametrize("path", ["/verifications", "/verifications/check"])
async def test_a_refused_address_is_told_before_anyone_pays(
    client, async_session, org, carrier, store, path
) -> None:
    carrier.address_problems = AsyncMock(
        return_value=[
            Problem(
                field="address", message="Check the street.", suggested_address=CLOSEST
            )
        ]
    )
    quote = await _quote(async_session, org[0])
    resp = await _post(client, org[1], quote, path=path)
    assert resp.status_code == 422, resp.text
    (entry,) = resp.json()["detail"]
    assert entry["loc"] == ["body", "address"]
    assert entry["ctx"] == {"suggested_address": CLOSEST}
    saved = await async_session.execute(
        select(CarrierVerification).where(CarrierVerification.organization_id == org[0])
    )
    assert saved.first() is None


@pytest.mark.parametrize(
    "error", [VerificationProviderError("down"), ValueError("not JSON")]
)
@pytest.mark.parametrize(
    "path,ok", [("/verifications", 201), ("/verifications/check", 200)]
)
async def test_an_address_check_with_no_answer_stops_nobody(
    client, async_session, org, carrier, store, path, ok, error
) -> None:
    carrier.address_problems = AsyncMock(side_effect=error)
    quote = await _quote(async_session, org[0])
    resp = await _post(client, org[1], quote, path=path)
    assert resp.status_code == ok, resp.text
    carrier.address_problems.assert_awaited_once()


@pytest.mark.parametrize(
    "path,ok", [("/verifications", 201), ("/verifications/check", 200)]
)
async def test_a_slow_address_check_stops_nobody(
    client, async_session, org, carrier, store, monkeypatch, path, ok
) -> None:
    async def slow(*args):
        await asyncio.sleep(30)

    carrier.address_problems = slow
    monkeypatch.setattr(routes, "_ADDRESS_CHECK_SECONDS", 0.05)
    quote = await _quote(async_session, org[0])
    resp = await _post(client, org[1], quote, path=path)
    assert resp.status_code == ok, resp.text


async def test_a_form_check_asks_about_the_address_within_the_minutes_checks(
    client, async_session, org, carrier, store, monkeypatch
) -> None:
    refused = Problem(
        field="address", message="Check the street.", suggested_address=CLOSEST
    )
    carrier.address_problems = AsyncMock(return_value=[refused])
    monkeypatch.setattr(routes, "_ADDRESS_CHECKS_PER_MINUTE", 1)
    quote = await _quote(async_session, org[0])
    codes = [
        (await _post(client, org[1], quote, path="/verifications/check")).status_code
        for _ in range(2)
    ]
    assert codes == [422, 200]
    carrier.address_problems.assert_awaited_once()
    # Submit still refuses it, before anything is saved or paid.
    assert (await _post(client, org[1], quote)).status_code == 422


# -- an address the carrier does not know: staff settle it -------------------


def _unknown(suggested=None) -> list[Problem]:
    return [Problem(field="address", message="Check it.", suggested_address=suggested)]


TYPED = {
    "customer_name": "Ada Lovelace",
    "street": "7 Main St",
    "city": "London",
    "region": "London",
    "postal_code": "SW1A 9ZZ",
    "country_code": "GB",
}
RIGHT = {k: CLOSEST[k] for k in ("street", "city", "region", "postal_code")}


@pytest.fixture()
def staff():
    app.dependency_overrides[require_superadmin] = lambda: SimpleNamespace(
        user_id=uuid.uuid4(), api_key_id=None, superadmin=True
    )
    yield
    app.dependency_overrides.pop(require_superadmin, None)


@pytest.fixture()
def told(monkeypatch) -> list[str]:
    """The registrations staff were told about, by the background pass."""
    asked: list[str] = []

    async def tell(verification_id: str) -> bool:
        asked.append(verification_id)
        return True

    monkeypatch.setattr(routes, "tell_staff_of_address", tell)
    return asked


async def _unsettled(client, async_session, org, **over) -> dict:
    quote = await _quote(async_session, org[0])
    resp = await _post(client, org[1], quote, address=json.dumps(TYPED), **over)
    assert resp.status_code == 201, resp.text
    return resp.json()


@pytest.mark.parametrize("paid", [True, False])
async def test_papers_with_an_unknown_address_are_saved_until_staff_settle_it(
    client, async_session, org, carrier, store, told, staff, monkeypatch, paid
) -> None:
    monkeypatch.setattr(settings, "hail_provider_secret_key", generate_key())
    if paid:
        await _set_balance(async_session, org[0], NEEDED)
        carrier.problems = _unknown()  # found when it is filed
    carrier.address_problems = AsyncMock(return_value=_unknown())
    body = await _unsettled(client, async_session, org)
    vid = body["id"]
    assert (body["state"], body["address_check"]) == ("draft", True)
    assert body["waiting_for_credit"] is not paid
    await _sweep(async_session, carrier)
    assert told == [vid]
    # Paid or not, neither the background pass nor the customer files it.
    await _set_balance(async_session, org[0], NEEDED)
    carrier.drafts.clear()
    await _sweep(async_session, carrier, [vid])
    assert (await _submit(client, org, vid)).json()["address_check"] is True
    assert carrier.drafts == []

    [row] = (await client.get("/admin/verifications", headers=_auth(org[1]))).json()
    assert (row["id"], row["address"]["postal_code"]) == (vid, "SW1A 9ZZ")
    path = f"/admin/verifications/{vid}/address"
    resp = await client.post(path, json=RIGHT, headers=_auth(org[1]))
    assert resp.status_code == 422, resp.text  # the carrier refuses this one too
    carrier.address_problems = AsyncMock(return_value=[])
    carrier.problems = []
    resp = await client.post(path, json=RIGHT, headers=_auth(org[1]))
    assert resp.status_code == 200, resp.text
    assert (resp.json()["state"], resp.json()["address"]) == ("submitted", None)
    [draft] = carrier.drafts
    assert draft["address"].postal_code == CLOSEST["postal_code"]
    assert draft["address"].customer_name == "Ada Lovelace"
    resp = await client.post(path, json=RIGHT, headers=_auth(org[1]))
    assert resp.status_code == 409


async def test_staff_are_told_once_and_again_after_a_failure(
    client, async_session, org, carrier, store, monkeypatch
) -> None:
    carrier.address_problems = AsyncMock(return_value=_unknown())
    vid = (await _unsettled(client, async_session, org))["id"]
    tell = AsyncMock(side_effect=[False, True])
    monkeypatch.setattr(routes, "tell_staff_of_address", tell)
    for calls in (1, 2, 2):
        await _sweep(async_session, carrier)
        assert tell.await_count == calls
    tell.assert_awaited_with(vid)
    # Settled, then refused again when it is filed: another thing to tell.
    row = await _row(async_session, vid)
    marker = {k: v for k, v in row.provider_refs["draft"].items()}
    del marker[routes.ADDRESS_CHECK]
    await _set(async_session, vid, provider_refs={**row.provider_refs, "draft": marker})
    await _set_balance(async_session, org[0], NEEDED)
    carrier.problems = _unknown()
    tell.side_effect = [True]
    assert (await _submit(client, org, vid)).json()["address_check"] is True
    await _sweep(async_session, carrier)
    assert tell.await_count == 3


async def test_a_settled_address_waits_for_payment(
    client, async_session, org, carrier, store, told, staff
) -> None:
    carrier.address_problems = AsyncMock(return_value=_unknown())
    vid = (await _unsettled(client, async_session, org))["id"]
    carrier.address_problems = AsyncMock(return_value=[])
    resp = await client.post(
        f"/admin/verifications/{vid}/address", json=RIGHT, headers=_auth(org[1])
    )
    assert (resp.json()["state"], resp.json()["address_check"]) == ("draft", False)
    assert carrier.drafts == []
    await _set_balance(async_session, org[0], NEEDED)
    assert (await _submit(client, org, vid)).json()["state"] == "submitted"


async def test_a_customer_can_keep_the_address_typed(
    client, async_session, org, carrier, store, told
) -> None:
    carrier.address_problems = AsyncMock(return_value=_unknown(CLOSEST))
    quote = await _quote(async_session, org[0])
    resp = await _post(client, org[1], quote, address=json.dumps(TYPED))
    assert resp.status_code == 422 and told == []
    body = await _unsettled(client, async_session, org, keep_address="true")
    await _sweep(async_session, carrier)
    assert body["address_check"] is True and told == [body["id"]]


async def test_a_missing_house_number_is_asked_before_staff(
    client, async_session, org, carrier, store, told
) -> None:
    carrier.address_problems = AsyncMock(return_value=_unknown())
    quote = await _quote(async_session, org[0])
    bare = json.dumps({**TYPED, "street": "Main Street"})
    assert (await _post(client, org[1], quote, address=bare)).status_code == 422
    assert told == []
    # A house with no number: the customer says so.
    body = (
        await _post(client, org[1], quote, address=bare, keep_address="true")
    ).json()
    await _sweep(async_session, carrier)
    assert body["address_check"] is True and told == [body["id"]]


async def test_an_address_refused_after_payment_is_not_sent_back(
    client, async_session, org, carrier, store, told
) -> None:
    """Saved with no answer from the carrier, refused when it is filed."""
    carrier.address_problems = AsyncMock(side_effect=VerificationProviderError("down"))
    vid = (await _unsettled(client, async_session, org))["id"]
    assert told == []
    await _set_balance(async_session, org[0], NEEDED)
    carrier.problems = _unknown(CLOSEST)
    body = (await _submit(client, org, vid)).json()
    assert (body["state"], body["address_check"]) == ("draft", True)
    await _sweep(async_session, carrier)
    assert told == [vid]
    assert await _holds(async_session, org[0]) == [-NEEDED]


async def test_papers_held_for_staff_get_their_30_days_again(
    client, async_session, org, carrier, store, told, staff
) -> None:
    """Paid on the last day, then the carrier refuses the address: the time
    the papers waited for payment is not taken from staff, nor the time staff
    took from the customer."""
    carrier.address_problems = AsyncMock(side_effect=VerificationProviderError("down"))
    vid = (await _unsettled(client, async_session, org))["id"]
    old = datetime.now(timezone.utc) - timedelta(days=29)
    await _set(async_session, vid, created_at=old)
    await _set_balance(async_session, org[0], NEEDED)
    carrier.problems = _unknown()
    assert (await _submit(client, org, vid)).json()["address_check"] is True
    [file] = await _kept(async_session, vid)
    assert store.touched == [(file.s3_key, True)]  # the bucket's clock too

    await _set(async_session, vid, created_at=old - timedelta(days=2))
    await _sweep(async_session, carrier, [vid])
    row = await _row(async_session, vid)
    assert row.state == "draft" and "application" in row.provider_refs
    assert await _holds(async_session, org[0]) == [-NEEDED]

    held = datetime.now(timezone.utc) - timedelta(days=20)
    refs = {**row.provider_refs, "kept_from": held.isoformat()}
    await _set(async_session, vid, provider_refs=refs)
    resp = await client.post(
        f"/admin/verifications/{vid}/reject",
        json={"reason": "Send a paper with your address."},
        headers=_auth(org[1]),
    )
    assert resp.status_code == 200, resp.text
    until = datetime.fromisoformat((await _get(client, org, vid))["kept_until"])
    assert until > datetime.now(timezone.utc) + timedelta(days=29)


async def test_papers_held_while_the_pass_runs_are_not_cancelled(
    client, async_session, org, carrier, store, told, monkeypatch
) -> None:
    """The pass read the draft as over; a filing then held it for staff."""
    vid = await _saved(client, async_session, org)
    now = datetime.now(timezone.utc)
    await _set(async_session, vid, created_at=now - timedelta(days=31))
    refs = (await _row(async_session, vid)).provider_refs
    marker = {**refs["draft"], routes.ADDRESS_CHECK: True}
    held = {**refs, "draft": marker, routes.KEPT_FROM: now.isoformat()}
    org_lock = routes.org_lock

    async def held_first(db, organization_id):
        await _set(async_session, vid, provider_refs=held)
        await org_lock(db, organization_id)

    monkeypatch.setattr(routes, "org_lock", held_first)
    async with session_scope() as db:
        await routes._sweep_drafts(db, _registry(carrier), now)
    row = await _row(async_session, vid)
    assert row.state == "draft" and "application" in row.provider_refs


async def test_another_problem_beside_the_address_is_still_a_422(
    client, async_session, org, carrier, store, told
) -> None:
    await _set_balance(async_session, org[0], NEEDED)
    carrier.problems = [*_unknown(), Problem(field="first_name", message="Check it.")]
    quote = await _quote(async_session, org[0])
    resp = await _post(client, org[1], quote, address=json.dumps(TYPED))
    assert resp.status_code == 422 and told == []


async def test_the_check_does_not_stop_on_an_address_staff_settle(
    client, async_session, org, carrier, store, told
) -> None:
    carrier.address_problems = AsyncMock(return_value=_unknown())
    quote = await _quote(async_session, org[0])
    typed = json.dumps(TYPED)
    path = "/verifications/check"
    resp = await _post(client, org[1], quote, path=path, address=typed)
    assert resp.status_code == 200, resp.text


async def test_staff_can_send_the_papers_back(
    client, async_session, org, carrier, store, told, staff
) -> None:
    carrier.address_problems = AsyncMock(return_value=_unknown())
    vid = (await _unsettled(client, async_session, org))["id"]
    resp = await client.post(
        f"/admin/verifications/{vid}/reject",
        json={"reason": "Send a paper with your address."},
        headers=_auth(org[1]),
    )
    assert resp.status_code == 200, resp.text
    body = await _get(client, org, vid)
    assert (body["state"], body["resubmittable"]) == ("rejected", True)
    assert body["rejection_reason"] == "Send a paper with your address."


async def test_a_paid_filing_with_no_way_to_keep_its_answers_is_a_422(
    client, async_session, org, carrier, store, told, monkeypatch
) -> None:
    """A key that seals nothing: the address problem, never "add credit"."""
    monkeypatch.setattr(settings, "hail_provider_secret_key", "not a key")
    await _set_balance(async_session, org[0], NEEDED)
    carrier.problems = _unknown()
    quote = await _quote(async_session, org[0])
    resp = await _post(client, org[1], quote, address=json.dumps(TYPED))
    assert resp.status_code == 422 and told == []


async def test_staff_cannot_settle_an_address_with_an_empty_part(
    client, async_session, org, carrier, store, told, staff
) -> None:
    carrier.address_problems = AsyncMock(return_value=_unknown())
    vid = (await _unsettled(client, async_session, org))["id"]
    carrier.address_problems = AsyncMock(return_value=[])
    resp = await client.post(
        f"/admin/verifications/{vid}/address",
        json={**RIGHT, "postal_code": " "},
        headers=_auth(org[1]),
    )
    assert resp.status_code == 422
    assert (await _get(client, org, vid))["address_check"] is True


async def test_staff_can_correct_a_wrong_country(
    client, async_session, org, carrier, store, told, staff
) -> None:
    carrier.address_problems = AsyncMock(return_value=_unknown())
    quote = await _quote(async_session, org[0])
    typed = json.dumps({**TYPED, "country_code": "UK"})
    vid = (await _post(client, org[1], quote, address=typed)).json()["id"]
    carrier.address_problems = AsyncMock(return_value=[])
    resp = await client.post(
        f"/admin/verifications/{vid}/address",
        json={**RIGHT, "country_code": "GB"},
        headers=_auth(org[1]),
    )
    assert resp.status_code == 200, resp.text
    assert carrier.address_problems.await_args.args[1].country_code == "GB"
    await _set_balance(async_session, org[0], NEEDED)
    assert (await _submit(client, org, vid)).json()["state"] == "submitted"
    assert carrier.drafts[0]["address"].country_code == "GB"


async def test_an_unreadable_draft_does_not_break_the_staff_list(
    client, async_session, org, carrier, store, told, staff
) -> None:
    carrier.address_problems = AsyncMock(return_value=_unknown())
    vid = (await _unsettled(client, async_session, org))["id"]
    row = await async_session.get(CarrierVerification, uuid.UUID(vid))
    row.provider_refs = {
        k: v for k, v in row.provider_refs.items() if k != "application"
    }
    await async_session.commit()
    resp = await client.get("/admin/verifications", headers=_auth(org[1]))
    assert resp.status_code == 200, resp.text
    [listed] = resp.json()
    assert (listed["id"], listed["address"]) == (vid, None)


async def test_papers_with_staff_do_not_keep_the_credit_from_newer_ones(
    client, async_session, org, carrier, store, told
) -> None:
    carrier.address_problems = AsyncMock(return_value=_unknown())
    older = (await _unsettled(client, async_session, org))["id"]
    carrier.address_problems = AsyncMock(return_value=[])
    newer = await _saved(client, async_session, org, first="Grace")
    await _set_balance(async_session, org[0], NEEDED)
    assert (await _get(client, org, newer))["waiting_for_credit"] is False
    assert (await _submit(client, org, newer)).json()["state"] == "submitted"
    assert (await _get(client, org, older))["address_check"] is True
