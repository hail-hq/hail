"""The setup a workspace chose at onboarding, put on its first new number.

Onboarding can finish before the workspace has a number: the number is
picked later, or it needs documents and Hail buys it once they are approved
(hailhq.api.pending_purchases). The website then saves, in
``onboarding_setups``, the call flow and the texts agent that number gets.
They go once to the number Hail buys on approval when one was asked for
since onboarding began, else to the workspace's first number bought after
onboarding began that can take them (``_first``), when it becomes active with no call
flow and no agents of its own, whatever bought it (the console, the API, a
purchase Hail made on approval, a carrier order that finished later). If the
workspace routed that number itself, the setup retires (``applied_at`` with
no ``applied_number_id``) and never goes to a later number:

- ``apply_setup`` right after a purchase turns active (``finish_order``);
- ``apply_waiting_setups``, a background pass, for any number the first
  path missed (a LiveKit error, a restart in between).

Each step is checked as ``PUT /numbers/{id}/call-flow`` and
``PATCH /numbers/{id}`` check it, and like them it turns calls and texts on
for the agents it connects. A call flow loses the agents and people that left
the workspace since it was saved (``fitting_flows``). One with nobody left, or
that no longer fits, is logged and dropped, and the rest of the setup goes on,
so it never blocks the number or runs again. A number that cannot be registered
for inbound calls (a LiveKit or carrier error) leaves the setup waiting, up
to a week after the purchase. A number that can take no part of it (an
SMS-only number for a call flow) leaves it for the next one. Nothing here
raises: a purchase never fails because of its setup.

A purchase on approval can name an agent (``number_offers.buy_connect_agent_id``),
a call flow (``buy_call_flow``), or both: the flow then takes the calls and the
agent the texts (``name_answer``). Its number owes each channel in
``buy_agent_owes`` until the agent or the flow has it, or the workspace routed
that channel itself (``end_named_agent``). ``connect_named_agent`` connects
what is still owed and has nobody, on the same two paths: texts at once, calls
again for up to a week when the registration fails. When nobody in the flow is
left, the calls stay with nobody: the agent of the texts was not picked for
them. Such a purchase and its number are outside the setup
above, before and after it is bought: the setup never goes on that number, is
never retired by it, and keeps waiting for its own. The same holds when the
workspace buys the picked number itself: that ends the purchase as bought.
"""

from __future__ import annotations

import logging
from collections.abc import Mapping, Sequence
from datetime import datetime, timedelta, timezone
from typing import NamedTuple
from uuid import UUID

from hailhq.api.agent_channels import audit_turned_on_by_hail, turn_on_channels
from hailhq.api.routes.calls import get_livekit_optional
from hailhq.core import inbound_routing, verification_hold
from hailhq.core.call_flows import (
    FlowSaveError,
    InboundNotConfigured,
    agent_flow,
    check_graph,
    fitting_flows,
    refresh_registration,
    replace_flow,
    undo_registration_on_error,
)
from hailhq.core.db import org_lock, session_scope
from hailhq.core.livekit import LiveKitClient
from hailhq.core.models import (
    Agent,
    CallFlow,
    CarrierVerification,
    NumberOffer,
    OnboardingSetup,
    PhoneNumber,
)
from hailhq.core.plans import plan_number_cap_cents
from hailhq.core.retention import org_is_closed
from hailhq.core.schemas import FlowIn
from pydantic import ValidationError
from sqlalchemy import and_, any_, exists, func, literal, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession

logger = logging.getLogger(__name__)

# What the agent or call flow a purchase names can answer on its number.
CHANNELS = ("voice", "sms")


def _serves(setup: OnboardingSetup, number: PhoneNumber) -> bool:
    """The number can take a part of the setup: calls for its call flow, or
    texts for its texts agent. A number that can take neither (an SMS-only
    number for a call flow) leaves the setup for the next one."""
    return _serves_caps(setup, number.capabilities or [])


def _serves_caps(setup: OnboardingSetup, caps: list[str]) -> bool:
    return (setup.number_flow is not None and "voice" in caps) or (
        setup.number_sms_agent_id is not None and "sms" in caps
    )


# Verification states a pending purchase of that kind can still be bought with
# (hailhq.api.pending_purchases): approved, in review, or saved on hold until
# a plan or credit pays for it (``SAVED``).
FILED_STATES = ("draft", "awaiting_review", "submitting", "submitted", "approved")


# Saved on hold: nothing was sent to the carrier yet, so it is not in review.
# It keeps its purchase waiting, and ranks after every filed one.
SAVED = "draft"

# A purchase is asked for just before its papers are sent, which can take
# hours. Until then no approval the workspace already had buys it: the number
# would be registered to whoever that one names.
PAPERS_COME_WITHIN = timedelta(hours=24)


class Pick(NamedTuple):
    """A purchase that waits: its quote, the number picked, and the kind of
    verification that buys it."""

    quote_id: UUID
    e164: str | None
    provider: str
    country_code: str
    number_type: str
    subject_type: str
    asked_at: datetime
    # The approval the last buy pass chose: the best one the carrier accepts.
    buys_with: UUID | None = None


def _same_kind(filing, pick: Pick) -> bool:
    return (
        filing.provider == pick.provider
        and filing.country_code == pick.country_code
        and filing.number_type == pick.number_type
        and filing.subject_type == pick.subject_type
    )


def made_for(filing, pick: Pick) -> bool:
    """The verification, in any state, was filed for this purchase: from its
    quote, or for the same number since the purchase was asked for. A resubmit
    of one keeps the purchase's quote (``purchase_of``), and one still on hold
    or in review when the purchase is asked for gets it (``claim_filings``)."""
    return _same_kind(filing, pick) and (
        filing.filed_quote_id == pick.quote_id
        or (
            pick.e164 is not None
            and filing.filed_e164 == pick.e164
            and filing.created_at >= pick.asked_at
        )
    )


def _same_subject(a, b) -> bool:
    """Both name the same person or company. A nameless one matches none."""
    return bool(a.subject_name and b.subject_name) and (
        a.subject_name.casefold() == b.subject_name.casefold()
    )


def newest_made(pick: Pick, filings: Sequence):
    """The newest verification made for the purchase, which names who the
    number is registered to, or None. One cancelled and never refused
    (``rejection_reason``) counts only when there is no other. ``filings``
    come newest first (``purchase_filings``)."""
    made = [f for f in filings if made_for(f, pick)]
    return next(
        (f for f in made if f.state != "cancelled" or f.rejection_reason),
        next(iter(made), None),
    )


def buy_order(
    pick: Pick,
    filings: Sequence,
    picks: Sequence[Pick],
    holds: Mapping[UUID, int],
    *,
    later: bool = False,
) -> list:
    """The verifications in ``FILED_STATES`` ``pick`` may be bought with, best
    first. The one rule for this, read by every part that asks.

    The newest filing made for the purchase (``newest_made``), also a refused
    one, names the person or company to register the number to: only that
    filing and others of the same one may buy. With none made for it, any the workspace has may
    buy, once the papers had time to come (``PAPERS_COME_WITHIN``; ``later``:
    also those that may buy only then). One made for another purchase of ``picks`` (every
    waiting purchase of the workspace) is left to that one: its credit pays.

    Best first: approved, then in review, then saved on hold (``SAVED``); of
    these, with credit set aside (``holds``) first, then the newest.
    ``filings`` come newest first (``purchase_filings``).
    """
    newest = newest_made(pick, filings)
    if (
        newest is None
        and not later
        and datetime.now(timezone.utc) - pick.asked_at < PAPERS_COME_WITHIN
    ):
        return []
    others = [p for p in picks if p.quote_id != pick.quote_id]
    return sorted(
        (
            f
            for f in filings
            if f.state in FILED_STATES
            and _same_kind(f, pick)
            and (newest is None or f is newest or _same_subject(f, newest))
            and (made_for(f, pick) or not any(made_for(f, p) for p in others))
        ),
        key=lambda f: (f.state != "approved", f.state == SAVED, holds[f.id] <= 0),
    )


def may_buy_ever(pick: Pick, filings: Sequence, holds: Mapping[UUID, int]) -> list:
    """The ``buy_order`` of ``pick`` as if it were the only purchase and its
    wait for papers were over: also a verification left to another waiting
    purchase, which may end without it. Empty: none the workspace has can
    buy it."""
    return buy_order(pick, filings, [pick], holds, later=True)


def buys_now(order: list) -> list:
    """The approvals of a ``buy_order`` that buy now: none while its first
    is in review or saved on hold."""
    if not order or order[0].state != "approved":
        return []
    return [f for f in order if f.state == "approved"]


def buyer(pick: Pick, order: list):
    """The one of a ``buy_order`` that pays: the approval the last buy pass
    chose while it may still buy, else the first. None with an empty order."""
    chosen = (f for f in buys_now(order) if f.id == pick.buys_with)
    return next(chosen, order[0] if order else None)


class Waiting(NamedTuple):
    """What ``buy_order`` reads, for one workspace."""

    filings: Sequence
    picks: list[Pick]
    holds: dict[UUID, int]

    def order(self, pick: Pick, holds: Mapping[UUID, int] | None = None) -> list:
        return buy_order(
            pick, self.filings, self.picks, self.holds if holds is None else holds
        )


async def waiting_state(db: AsyncSession, org: UUID) -> Waiting:
    filings = await purchase_filings(db, org)
    return Waiting(
        filings,
        await waiting_picks(db, org),
        await verification_hold.open_holds(db, org, [f.id for f in filings]),
    )


async def still_buys(db: AsyncSession, row: NumberOffer, approval_id: UUID) -> bool:
    """The approval may still buy the waiting purchase on ``row``: papers can
    be sent for it while a buy pass searches. Under the org lock, which a
    filing takes too."""
    state = await waiting_state(db, row.organization_id)
    return any(f.id == approval_id for f in buys_now(state.order(pick_of(row))))


async def held_for(db: AsyncSession, row: NumberOffer) -> int | None:
    """The credit that pays the waiting purchase on ``row`` beside the
    balance, as its own credit check counts it. None while the verification
    that buys it is only saved on hold: that one asks for the payment."""
    state = await waiting_state(db, row.organization_id)
    pick = pick_of(row)
    filing = buyer(pick, state.order(pick))
    if filing is None:
        return 0
    return None if filing.state == SAVED else state.holds[filing.id]


async def short_purchases_cents(db: AsyncSession, org: UUID) -> int:
    """The credits the workspace's approved purchases still wait for: those
    refused for credits (``offer["short"]``, set by the buy pass). The top-up
    their reminder asked for goes to them, before a saved registration."""
    rows = (
        await db.scalars(
            select(NumberOffer)
            .where(
                NumberOffer.organization_id == org,
                waiting_clause(),
                NumberOffer.offer["short"].astext == "true",
            )
            .order_by(NumberOffer.buy_when_approved_at)
        )
    ).all()
    if not rows:
        return 0
    state = await waiting_state(db, org)
    holds = dict(state.holds)
    # The plan pays toward the next number only: the first of them.
    plan_cap = await plan_number_cap_cents(db, org)
    cents = 0
    for row in rows:
        pick = pick_of(row)
        order = state.order(pick, holds)
        if not buys_now(order):
            continue
        # A hold pays for one purchase only.
        filing = buyer(pick, order)
        held, holds[filing.id] = holds[filing.id], 0
        monthly = row.offer["monthly_cents"]
        need = row.offer["setup_cents"] + monthly
        need -= min(monthly, plan_cap)
        plan_cap = 0
        cents += max(0, need - held)
    return cents


async def purchase_filings(db: AsyncSession, org: UUID) -> Sequence:
    """What ``buy_order`` reads, newest first: the workspace's number
    verifications in ``FILED_STATES``, and the ended ones that name the
    number they were filed for."""
    return (
        await db.execute(
            select(
                CarrierVerification.id,
                CarrierVerification.state,
                CarrierVerification.rejection_reason,
                CarrierVerification.provider,
                CarrierVerification.country_code,
                CarrierVerification.number_type,
                CarrierVerification.subject_type,
                CarrierVerification.subject_name,
                CarrierVerification.created_at,
                CarrierVerification.filed_quote_id,
                CarrierVerification.filed_e164,
            )
            .where(
                CarrierVerification.organization_id == org,
                CarrierVerification.purpose == "number",
                CarrierVerification.state.in_(FILED_STATES)
                | CarrierVerification.filed_quote_id.is_not(None)
                | CarrierVerification.filed_e164.is_not(None),
            )
            .order_by(CarrierVerification.created_at.desc(), CarrierVerification.id)
        )
    ).all()


def waiting_clause():
    """SQL: a purchase that waits for an approval."""
    return (
        NumberOffer.buy_when_approved_at.is_not(None)
        & NumberOffer.buy_stopped_at.is_(None)
        & NumberOffer.number_id.is_(None)
    )


def picked_e164():
    """SQL: the number the workspace picked on a quote (``pick_of``)."""
    return func.coalesce(
        NumberOffer.offer["picked"]["e164"].astext, NumberOffer.offer["e164"].astext
    )


def _number_of_purchase():
    """SQL, for a ``PhoneNumber`` of the query: the number a purchase on
    approval bought, or the one it still waits for and the workspace got
    itself."""
    return and_(
        NumberOffer.organization_id == PhoneNumber.organization_id,
        NumberOffer.buy_when_approved_at.is_not(None),
        NumberOffer.buy_stopped_at.is_(None),
        or_(
            NumberOffer.number_id == PhoneNumber.id,
            NumberOffer.number_id.is_(None) & (picked_e164() == PhoneNumber.e164),
        ),
    )


def pick_of(row: NumberOffer) -> Pick:
    """The waiting purchase on this quote. A pass keeps the number the
    workspace picked under ``picked``, beside the live offer."""
    offer = row.offer or {}
    picked = offer.get("picked") or offer
    return Pick(
        row.id,
        picked.get("e164"),
        picked["provider"],
        picked["country_code"],
        picked["number_type"],
        row.buy_subject_type,
        row.buy_when_approved_at,
        UUID(offer["buys_with"]) if offer.get("buys_with") else None,
    )


async def waiting_picks(db: AsyncSession, org: UUID) -> list[Pick]:
    """Each waiting purchase of the workspace, in the order Hail buys them."""
    rows = await db.scalars(
        select(NumberOffer)
        .where(NumberOffer.organization_id == org, waiting_clause())
        .order_by(NumberOffer.buy_when_approved_at)
    )
    return [pick_of(row) for row in rows]


async def claim_filings(db: AsyncSession, row: NumberOffer) -> None:
    """The papers on hold or in review for the number, sent from another
    quote before the purchase on ``row`` was asked for, are this purchase's
    from now on, whatever becomes of them. The caller holds the org lock and
    commits."""
    pick = pick_of(row)
    await db.execute(
        update(CarrierVerification)
        .where(
            CarrierVerification.organization_id == row.organization_id,
            CarrierVerification.purpose == "number",
            CarrierVerification.provider == pick.provider,
            CarrierVerification.country_code == pick.country_code,
            CarrierVerification.number_type == pick.number_type,
            CarrierVerification.subject_type == pick.subject_type,
            CarrierVerification.filed_e164 == pick.e164,
            CarrierVerification.state.in_(FILED_STATES),
            CarrierVerification.state != "approved",
        )
        .values(filed_quote_id=row.id)
    )


async def purchase_of(db: AsyncSession, filing: CarrierVerification) -> UUID | None:
    """The waiting purchase the verification was made for, by its quote id."""
    picks = await waiting_picks(db, filing.organization_id)
    return next((p.quote_id for p in picks if made_for(filing, p)), None)


def _picked_caps(row: NumberOffer) -> list[str]:
    """What the number a pending purchase buys can do."""
    offer = row.offer or {}
    picked = offer.get("picked") or offer
    return (
        picked.get("requested_capabilities")
        or picked.get("capabilities")
        or offer.get("capabilities")
        or []
    )


def _candidates(setup: OnboardingSetup, since: datetime | None = None):
    """The numbers the setup may go to, oldest first: the workspace's own,
    bought (not connected from a phone system, not a pool number), not
    released or failed, bought after onboarding began, able to take a part
    of it (``_serves``), and not the number of a purchase that names an
    agent or a call flow. The setup goes to the first one only."""
    return (
        select(PhoneNumber)
        .where(
            PhoneNumber.organization_id == setup.organization_id,
            PhoneNumber.provisioning_state.not_in(("released", "failed")),
            PhoneNumber.is_pool.is_(False),
            PhoneNumber.provider != "pbx",
            PhoneNumber.created_at
            >= (max(since, setup.created_at) if since else setup.created_at),
            _serves_clause(setup),
            # The quote is kept while the setup waits (purge_expired_quotes).
            ~exists().where(
                NumberOffer.buy_agent_owes.is_not(None), _number_of_purchase()
            ),
        )
        .order_by(PhoneNumber.created_at, PhoneNumber.id)
        .limit(1)
    )


async def _may_be_bought(db: AsyncSession, row: NumberOffer) -> bool:
    """A verification may buy the purchase, now, once it is approved, or
    once ``PAPERS_COME_WITHIN`` is over (``buy_order``)."""
    state = await waiting_state(db, row.organization_id)
    pick = pick_of(row)
    return bool(buy_order(pick, state.filings, state.picks, state.holds, later=True))


async def _first(db: AsyncSession, setup: OnboardingSetup) -> PhoneNumber | None:
    """The number the setup is for. While a number Hail buys on approval
    (hailhq.api.pending_purchases) was asked for since the setup began, it
    is the first such number once bought (None until then: the setup waits
    for it while a verification may buy it, at most until it stops).
    Otherwise, or when that number cannot take the setup, the first of
    ``_candidates``. A purchase that names an agent or a call flow never
    counts."""
    purchases = (
        await db.scalars(
            select(NumberOffer).where(
                NumberOffer.organization_id == setup.organization_id,
                NumberOffer.buy_when_approved_at.is_not(None),
                NumberOffer.buy_stopped_at.is_(None),
                NumberOffer.buy_when_approved_at >= setup.created_at,
                NumberOffer.buy_agent_owes.is_(None),
            )
            # A purchase that bought its number already comes first: its
            # number is the setup's, never skipped while an older one waits.
            .order_by(NumberOffer.number_id.is_(None), NumberOffer.buy_when_approved_at)
        )
    ).all()
    # The first one whose number can take the setup (an SMS-only pick never
    # holds back a call flow). A bought number that is gone is skipped, and so
    # is a purchase nothing may buy now; one that still waits holds the setup.
    for purchase in purchases:
        if not _serves_caps(setup, _picked_caps(purchase)):
            continue
        if purchase.number_id is None:
            if await _may_be_bought(db, purchase):
                return None
            continue
        bought = await db.get(PhoneNumber, purchase.number_id)
        if (
            bought is not None
            and bought.provisioning_state not in ("released", "failed")
            and _serves(setup, bought)
        ):
            return bought
    # A purchase it waited for ended (bought, or stopped: the stop email asks
    # for the next number): numbers from then on, not one bought meanwhile.
    # The website saves the setup row before it asks for a purchase, so a
    # purchase from onboarding counts as asked since the setup began.
    return await db.scalar(_candidates(setup, setup.number_not_before))


async def note_purchase_ended(db: AsyncSession, row: NumberOffer, at: datetime) -> None:
    """A purchase Hail buys on approval ended (bought at ``at``, or stopped):
    a setup that waited for it (asked since the setup began, ordered or with
    a verification that may buy it, and its number can take a part of the
    setup, as ``_first`` picks) counts numbers from then on. Another purchase
    ending, also one that names an agent or a call flow, moves no setup. The
    caller commits."""
    if row.buy_when_approved_at is None or row.buy_agent_owes is not None:
        return
    if row.number_id is None and not await _may_be_bought(db, row):
        return
    setups = (
        await db.scalars(
            select(OnboardingSetup).where(
                OnboardingSetup.organization_id == row.organization_id,
                OnboardingSetup.applied_at.is_(None),
                OnboardingSetup.created_at <= row.buy_when_approved_at,
            )
        )
    ).all()
    for setup in setups:
        if _serves_caps(setup, _picked_caps(row)):
            setup.number_not_before = max(setup.number_not_before or at, at)


def _serves_clause(setup: OnboardingSetup):
    voice = literal("voice").op("=")(any_(PhoneNumber.capabilities))
    sms = literal("sms").op("=")(any_(PhoneNumber.capabilities))
    if setup.number_flow is not None and setup.number_sms_agent_id is not None:
        return voice | sms
    return voice if setup.number_flow is not None else sms


def _takes_setup(setup: OnboardingSetup, number: PhoneNumber, has_flow: bool) -> bool:
    """The number is one the setup may go to: the workspace's own, bought
    (not connected from a phone system, not a pool number), active, bought
    after onboarding began, with no call flow and no agents yet, and able to
    take a part of it (``_serves``)."""
    return (
        _serves(setup, number)
        and setup.applied_at is None
        and setup.applied_number_id is None
        and (setup.number_flow is not None or setup.number_sms_agent_id is not None)
        and number.organization_id == setup.organization_id
        and number.provisioning_state == "active"
        and not number.is_pool
        and number.provider != "pbx"
        and number.created_at >= setup.created_at
        and not has_flow
        and number.voice_agent_id is None
        and number.sms_agent_id is None
    )


# How long a call flow is tried again when the number cannot be registered
# for inbound calls, from the number's purchase. After that the rest of the
# setup goes on without the flow.
_RETRY_FLOW_FOR = timedelta(days=7)


def _active_since(number: PhoneNumber) -> datetime:
    """When the number turned active (an order can take days): the retries
    of its call flow count from then."""
    return number.acquired_at or number.created_at


def parse_flow(saved: dict) -> FlowIn | None:
    """A call flow saved before its number was bought. None (logged) when it
    is no flow any more."""
    try:
        return FlowIn.model_validate(saved)
    except ValidationError as exc:
        # The fields only: a value can name a person of the workspace.
        fields = [".".join(map(str, e["loc"])) for e in exc.errors()]
        logger.warning("saved call flow does not parse: %s", ", ".join(fields))
        return None


async def _flow_for(
    db: AsyncSession, saved: dict | None, number: PhoneNumber
) -> FlowIn | None:
    """The call flow ``saved`` for this number before it was bought, without
    the agents and people that left the workspace since. None (logged) when it
    cannot be saved on the number: the texts agent goes on without it."""
    if saved is None or "voice" not in number.capabilities:
        return None
    # Imported here: hailhq.api.routes.call_flows imports the numbers
    # routes, which import hailhq.api.number_orders, which imports this
    # module.
    from hailhq.api.routes.call_flows import flow_save_errors

    flow = parse_flow(saved)
    if flow is None:
        return None
    [flow] = await fitting_flows(db, number.organization_id, [flow])
    if flow is None:
        logger.warning(
            "saved call flow of %s: its agents and people are gone", number.id
        )
        return None
    # A person's phone that changed since is no reason to drop the flow: each
    # ring checks it before it dials, as on a flow saved before the change.
    errors = check_graph(flow) + [
        e for e in await flow_save_errors(db, number, flow) if e.field != "targets"
    ]
    if not errors:
        return flow
    # The kind of step only: a message can name a person of the workspace.
    kinds = {n.key: n.kind for n in flow.nodes}
    reasons = ", ".join(f"{kinds.get(e.key, 'flow')} step" for e in errors)
    logger.warning(
        "saved call flow not put on %s: %s",
        number.id,
        reasons,
    )
    return None


async def _texts_agent(
    db: AsyncSession, setup: OnboardingSetup, number: PhoneNumber
) -> UUID | None:
    """The setup's texts agent when the number texts and the agent is still
    in the workspace."""
    if setup.number_sms_agent_id is None or "sms" not in number.capabilities:
        return None
    agent = await db.get(Agent, setup.number_sms_agent_id)
    if agent is None or agent.organization_id != number.organization_id:
        return None
    return agent.id


async def apply_setup(
    db: AsyncSession, number_id: UUID, lk: LiveKitClient | None = None
) -> bool:
    """Put the workspace's waiting onboarding setup on this number, when it
    is the number the setup is for (``_takes_setup``). True when the setup
    was used up by this number (applied, or no part of it fits and it was
    marked done). Never raises; commits or rolls back its own work. After a
    failure the session's rows are expired: refresh before reading them."""
    try:
        return await _apply(db, number_id, lk)
    except (InboundNotConfigured, inbound_routing.InboundRoutingError):
        await db.rollback()
        logger.warning(
            "onboarding setup on %s: inbound registration failed",
            number_id,
            exc_info=True,
        )
    except Exception:
        await db.rollback()
        logger.exception("onboarding setup on %s failed", number_id)
        return False
    # The background pass tries again, for ``_RETRY_FLOW_FOR``; after that
    # the rest of the setup goes on without the call flow.
    number = await db.get(PhoneNumber, number_id)
    if (
        number is None
        or _active_since(number) > datetime.now(timezone.utc) - _RETRY_FLOW_FOR
    ):
        await db.rollback()
        return False
    try:
        return await _apply(db, number_id, lk, with_flow=False)
    except Exception:
        await db.rollback()
        logger.exception("onboarding setup on %s failed", number_id)
        return False


async def _apply(
    db: AsyncSession,
    number_id: UUID,
    lk: LiveKitClient | None,
    with_flow: bool = True,
) -> bool:
    number = await db.get(PhoneNumber, number_id)
    if number is None or number.organization_id is None:
        return False
    org = number.organization_id
    if await org_is_closed(db, org):
        await db.commit()
        return False
    # The same lock a flow save, a routing change and a release take.
    await org_lock(db, org)
    await db.refresh(number)
    setup = (
        await db.execute(
            select(OnboardingSetup)
            .where(OnboardingSetup.organization_id == org)
            .with_for_update()
        )
    ).scalar_one_or_none()
    has_flow = (
        await db.execute(select(exists().where(CallFlow.phone_number_id == number.id)))
    ).scalar_one()
    if setup is not None and setup.applied_at is None and _serves(setup, number):
        first = await _first(db, setup)
        if first is None or first.id != number.id:
            # The setup is for another number: the one Hail buys on
            # approval, or an older one still on its way or routed by hand.
            await db.commit()
            return False
        if first.provisioning_state == "active" and (
            has_flow or number.voice_agent_id or number.sms_agent_id
        ):
            # The workspace routed its first number itself: the setup is
            # not for any later number.
            now = datetime.now(timezone.utc)
            setup.applied_at = now
            setup.updated_at = now
            await db.commit()
            logger.info(
                "onboarding setup of %s retired: %s was routed by hand", org, number_id
            )
            return True
    if setup is None or not _takes_setup(setup, number, has_flow):
        # A commit, not a rollback: a rollback would expire the caller's
        # rows (finish_order goes on with the number).
        await db.commit()
        return False
    flow = await _flow_for(db, setup.number_flow, number) if with_flow else None
    texts_agent = await _texts_agent(db, setup, number)
    was_registered = number.inbound_registered_at is not None
    if flow is not None:
        try:
            await replace_flow(db, number, flow)
        except FlowSaveError as exc:
            # A ring target gone since (a contact or member removed): the
            # flow no longer fits, the rest of the setup still goes on.
            logger.warning(
                "onboarding setup of %s: call flow not saved on %s: %s",
                org,
                number_id,
                exc,
            )
            flow = None
    if flow is not None:
        # LiveKit only when a flow is saved: most purchases have no setup.
        # The same client undoes the registration if the commit fails.
        lk = lk or await get_livekit_optional()
        await refresh_registration(db, lk, number)
    async with undo_registration_on_error(
        db, lk, number, was_registered=was_registered
    ):
        if texts_agent is not None:
            # The carrier's SMS setup follows in finish_order, and the SMS
            # setup pass retries it.
            number.sms_agent_id = texts_agent
        now = datetime.now(timezone.utc)
        number.updated_at = now
        setup.applied_number_id = number.id
        setup.applied_at = now
        setup.updated_at = now
        turned_on = await turn_on_channels(
            db,
            org,
            {
                "voice_enabled": [
                    n.agent_id for n in (flow.nodes if flow else []) if n.agent_id
                ],
                "sms_enabled": [texts_agent] if texts_agent else [],
            },
        )
        await db.commit()
    await audit_turned_on_by_hail(org, turned_on)
    logger.info(
        "onboarding setup applied to %s (call flow: %s, texts agent: %s)",
        number_id,
        flow is not None,
        texts_agent is not None,
    )
    return True


def name_answer(row: NumberOffer, fields: Mapping[str, object]) -> None:
    """Save who answers the number of the waiting purchase on ``row``: the
    ``connect_agent_id`` and the ``call_flow`` in ``fields``, None to remove
    it. One not in ``fields`` stays. The caller holds the org lock and
    commits."""
    changed = set(fields)
    if row.buy_call_flow is None and fields.get("call_flow") is None:
        # No flow to remove. A purchase whose agent was deleted stays outside
        # the onboarding setup.
        changed.discard("call_flow")
    if not changed:
        return
    agent_id = fields.get("connect_agent_id", row.buy_connect_agent_id)
    flow = fields.get("call_flow", row.buy_call_flow)
    owes = CHANNELS if agent_id else ("voice",) if flow else ()
    row.buy_connect_agent_id = agent_id
    row.buy_call_flow = flow
    row.buy_agent_owes = list(owes) or None


async def _named_purchase(db: AsyncSession, number: PhoneNumber) -> NumberOffer | None:
    """The purchase on approval that named who answers this number. One
    that still waits for the number ends here as bought when the workspace
    got it itself and it is active. The caller holds the org lock and
    commits."""
    row = await db.scalar(
        select(NumberOffer)
        .join(PhoneNumber, _number_of_purchase())
        .where(PhoneNumber.id == number.id, NumberOffer.buy_agent_owes.is_not(None))
        .order_by(NumberOffer.number_id.is_(None), NumberOffer.buy_when_approved_at)
        .limit(1)
        # The caller may hold the row as it was before the lock.
        .execution_options(populate_existing=True)
    )
    if row is None or row.number_id is not None:
        return row
    if number.provisioning_state != "active":
        return None  # its order can still fail
    row.number_id = number.id
    # Used now, as a bought quote is: an old quote stays listed as bought for
    # CONSUMED_QUOTE_RETENTION, not purged in this pass.
    row.expires_at = datetime.now(timezone.utc)
    # No top-up reminder for a number Hail no longer buys.
    row.short_of_funds_at = None
    return row


def _settle(purchase: NumberOffer, number: PhoneNumber, *channels: str) -> None:
    """The number owes the named agent or call flow these channels no more,
    nor one it does not have. The flow goes with the calls, and the agent once
    nothing is left for it."""
    left = [
        c
        for c in purchase.buy_agent_owes or []
        if c in number.capabilities and c not in channels
    ]
    purchase.buy_agent_owes = left
    if "sms" not in left and (not left or purchase.buy_call_flow is not None):
        purchase.buy_connect_agent_id = None
    if "voice" not in left:
        purchase.buy_call_flow = None


async def end_named_agent(
    db: AsyncSession, number: PhoneNumber, *channels: str
) -> None:
    """The workspace routed these channels of the number itself, or gave the
    number up: the agent or call flow its purchase named does not get them any
    more. The caller holds the org lock and commits."""
    purchase = await _named_purchase(db, number)
    if purchase is not None:
        _settle(purchase, number, *channels)


def owes_texts():
    """SQL, for a ``PhoneNumber`` of the query: its texts still go to the
    agent its purchase named."""
    return exists().where(
        _number_of_purchase(),
        NumberOffer.buy_connect_agent_id.is_not(None),
        literal("sms").op("=")(any_(NumberOffer.buy_agent_owes)),
    )


async def connect_named_agent(
    db: AsyncSession, number_id: UUID, lk: LiveKitClient | None = None
) -> None:
    """Put the agent and the call flow the number's purchase named on each
    channel the number still owes them. Texts first, on their own: they need
    no registration. Never raises; commits or rolls back its own work. After
    a failure the session's rows are expired: refresh before reading them."""
    for channel in ("sms", "voice"):
        try:
            await _connect_channel(db, number_id, channel, lk)
        except (InboundNotConfigured, inbound_routing.InboundRoutingError):
            await db.rollback()
            logger.warning(
                "named agent on %s: inbound registration failed",
                number_id,
                exc_info=True,
            )
            await _give_up_calls(db, number_id)
        except Exception:
            await db.rollback()
            logger.exception("named agent on %s: %s not connected", number_id, channel)


async def _connect_channel(
    db: AsyncSession, number_id: UUID, channel: str, lk: LiveKitClient | None
) -> None:
    number = await db.get(PhoneNumber, number_id)
    if number is None or number.organization_id is None:
        return
    org = number.organization_id
    closed = await org_is_closed(db, org)
    # The same lock a flow save, a routing change and a release take.
    await org_lock(db, org)
    await db.refresh(number)
    purchase = await _named_purchase(db, number)
    agent_id = purchase.buy_connect_agent_id if purchase is not None else None
    saved = purchase.buy_call_flow if purchase is not None else None
    if (agent_id is None and saved is None) or number.provisioning_state == "pending":
        await db.commit()
        return
    if closed or number.provisioning_state != "active":
        _settle(purchase, number, *CHANNELS)
        await db.commit()
        return
    owed = channel in purchase.buy_agent_owes
    _settle(purchase, number, channel)
    if channel == "sms":
        free = number.sms_agent_id is None
        # Its agent was deleted, and the call flow is still owed.
        owed = owed and agent_id is not None
    else:
        free = number.voice_agent_id is None and not await db.scalar(
            select(exists().where(CallFlow.phone_number_id == number.id))
        )
    if not owed or channel not in number.capabilities or not free:
        await db.commit()
        return
    was_registered = number.inbound_registered_at is not None
    agents = [agent_id]
    if channel == "voice":
        # Without a flow, as PATCH /numbers/{id} does for this agent.
        flow = agent_flow(agent_id) if saved is None else None
        if saved is not None:
            flow = await _flow_for(db, saved, number)
        if flow is None:
            await db.commit()
            return
        try:
            await replace_flow(db, number, flow)
        except FlowSaveError as exc:
            # Refused before anything is written, and so on every try.
            logger.warning("call flow not put on %s: %s", number_id, exc.msg)
            await db.commit()
            return
        agents = [n.agent_id for n in flow.nodes if n.agent_id]
        lk = lk or await get_livekit_optional()
        await refresh_registration(db, lk, number)
    async with undo_registration_on_error(
        db, lk, number, was_registered=was_registered
    ):
        if channel == "sms":
            # The carrier's SMS setup follows in finish_order, and the SMS
            # setup pass retries it.
            number.sms_agent_id = agent_id
        number.updated_at = datetime.now(timezone.utc)
        field = "voice_enabled" if channel == "voice" else "sms_enabled"
        turned_on = await turn_on_channels(db, org, {field: agents})
        await db.commit()
    await audit_turned_on_by_hail(org, turned_on)
    logger.info("named agent connected to %s (%s)", number_id, channel)


async def _give_up_calls(db: AsyncSession, number_id: UUID) -> None:
    """Calls are tried again for ``_RETRY_FLOW_FOR``, then no more."""
    try:
        number = await db.get(PhoneNumber, number_id)
        if (
            number is None
            or _active_since(number) > datetime.now(timezone.utc) - _RETRY_FLOW_FOR
        ):
            await db.rollback()
            return
        await org_lock(db, number.organization_id)
        await db.refresh(number)
        await end_named_agent(db, number, "voice")
        await db.commit()
    except Exception:
        await db.rollback()
        logger.exception("named agent on %s: retries not ended", number_id)
        return
    logger.warning(
        "named agent on %s: calls were not connected, no more tries", number_id
    )


async def apply_waiting_setups(lk: LiveKitClient | None) -> None:
    """Background pass: each waiting setup goes to its workspace's first
    number (``_candidates``) once that number is active, or retires when
    that number was routed by hand. Then each number that still owes the
    agent or call flow its purchase named gets it. Fresh session per
    workspace or number, so one failure never stalls the others."""
    async with session_scope() as db:
        setups = list(
            (
                await db.execute(
                    select(OnboardingSetup).where(
                        OnboardingSetup.applied_number_id.is_(None),
                        OnboardingSetup.applied_at.is_(None),
                        (OnboardingSetup.number_flow.is_not(None))
                        | (OnboardingSetup.number_sms_agent_id.is_not(None)),
                        # Only workspaces with an active number bought since
                        # (every number ``_first`` can return is one).
                        exists().where(
                            PhoneNumber.organization_id
                            == OnboardingSetup.organization_id,
                            PhoneNumber.created_at >= OnboardingSetup.created_at,
                            PhoneNumber.provisioning_state == "active",
                        ),
                    )
                )
            )
            .scalars()
            .all()
        )
        orgs = [setup.organization_id for setup in setups]
    for org in orgs:
        try:
            async with session_scope() as db:
                setup = await db.get(OnboardingSetup, org)
                first = await _first(db, setup) if setup is not None else None
                if first is None or first.provisioning_state != "active":
                    continue
                await apply_setup(db, first.id, lk)
        except Exception:
            # One workspace's fault never stops the pass for the others.
            logger.exception("onboarding setup for org %s not applied", org)
    async with session_scope() as db:
        owing = (
            await db.scalars(
                select(PhoneNumber.id)
                .join(NumberOffer, NumberOffer.number_id == PhoneNumber.id)
                .where(
                    NumberOffer.buy_connect_agent_id.is_not(None)
                    | NumberOffer.buy_call_flow.is_not(None),
                    NumberOffer.buy_stopped_at.is_(None),
                    PhoneNumber.provisioning_state != "pending",
                )
            )
        ).all()
    for number_id in owing:
        async with session_scope() as db:
            await connect_named_agent(db, number_id, lk)
