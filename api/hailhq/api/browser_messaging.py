"""Browser messaging capabilities, using the normal sender and policy gates.

The website supplies contacts from its authenticated account and an explicit
SMS consent control. The model never chooses a destination or sender.
"""

from fastapi import HTTPException
from hailhq.api.numbers import pending_sms_number, resolve_org_number
from hailhq.api.routes.emails import resolve_hail_mail_sender
from hailhq.core.browser_voice import browser_sms_number
from hailhq.core.call_trial import in_sold_country
from hailhq.core.carrier_routing import sms_route_configured
from hailhq.core.compliance_gate import check_email_allowed, check_sms_allowed
from hailhq.core.config import settings
from hailhq.core.email_attachment_limits import AGENT_ATTACHMENT_READ_TYPES
from hailhq.core.email_sender import from_address_for
from hailhq.core.models import OrganizationMember, PhoneNumber, User
from hailhq.core.pool import CALL_POOL, claim_pool_number, phone_proved_by_code
from hailhq.core.providers.email.ses import credentials_ready
from hailhq.core.sms_reach import can_text_clause, number_can_text
from hailhq.core.sms_registration_gate import is_us, us_registration_block
from sqlalchemy import func, select

_NEEDS_OWN_NUMBER = "Get a number that can text this phone. You can try email instead."
# A pool number could text this phone once the workspace proves it.
_VERIFY_OR_NUMBER = (
    "Verify this phone with a code, or get a number that can text it. "
    "You can try email instead."
)


async def email_provider_ready():
    return await credentials_ready()


def sms_provider_ready(provider):
    return sms_route_configured(provider)


async def verified_email(db, org, address):
    if not address:
        return None
    return (
        await db.execute(
            select(User.email)
            .join(OrganizationMember, OrganizationMember.user_id == User.id)
            .where(
                OrganizationMember.organization_id == org,
                User.email_verified.is_(True),
                func.lower(User.email) == address.lower(),
            )
            .limit(1)
        )
    ).scalar_one_or_none()


async def _pool_may_text(db, org, phone):
    """A pool number texts for free, so only a phone the workspace proved
    with a code, in a country Hail sells numbers in: a trial texting phone
    can be in any country, and a text there can cost many times more."""
    return in_sold_country(phone) and await phone_proved_by_code(db, org, phone)


async def sms_sender(db, org, recipient, *, claim=False, call=None):
    """Owned numbers first, then eligible available pool numbers. A pool
    number texts only a phone :func:`_pool_may_text` allows.

    claim=True locks a free pool row; lease_browser_sms sets its call FK.
    Existing calls may send only from their fixed owned or reserved number.
    Pool ownership always stays NULL.
    """
    if not recipient:
        return None
    if call is not None and not claim:
        number = await browser_sms_number(db, call)
        return (
            number
            if number is not None
            and sms_provider_ready(number.provider)
            and number_can_text(number.provider, number.country_code, recipient)
            else None
        )
    for pool in (False, True):
        if pool and not await _pool_may_text(db, org, recipient):
            return None
        if pool and claim:
            # A claim locks the row until the call commits, and other calls
            # skip locked rows: never claim one that cannot text the recipient.
            unreachable = tuple(
                (
                    await db.execute(
                        select(PhoneNumber.id).where(
                            *CALL_POOL, ~can_text_clause(recipient)
                        )
                    )
                ).scalars()
            )
            excluded = []
            while len(excluded) < 100:
                number = await claim_pool_number(
                    db,
                    capability="sms",
                    exclude_ids=unreachable + tuple(excluded),
                    preserve_voice_capacity=True,
                )
                if number is None:
                    return None
                excluded.append(number.id)
                if (
                    sms_provider_ready(number.provider)
                    and number_can_text(number.provider, number.country_code, recipient)
                    and await us_registration_block(db, org, number, recipient) is None
                ):
                    return number
            return None
        candidates = (
            await db.execute(
                select(PhoneNumber)
                .where(
                    PhoneNumber.provisioning_state == "active",
                    PhoneNumber.capabilities.any("sms"),
                    PhoneNumber.is_pool.is_(pool),
                    # Trial texting numbers are never browser senders.
                    PhoneNumber.pool_purpose.is_(None),
                    PhoneNumber.reserved_call_id.is_(None),
                    can_text_clause(recipient),
                    (
                        PhoneNumber.organization_id.is_(None)
                        if pool
                        else PhoneNumber.organization_id == org
                    ),
                )
                .order_by(PhoneNumber.created_at)
                .limit(100)
            )
        ).scalars()
        for number in candidates:
            if not sms_provider_ready(number.provider):
                continue
            if await us_registration_block(db, org, number, recipient) is None:
                return number
    return None


async def capabilities(
    db, org, *, email_recipient=None, sms_recipient=None, recipient_consent=False
):
    email = await verified_email(db, org, email_recipient)
    sender = None
    email_reason = "Verify your account email before testing email."
    try:
        sender = await resolve_hail_mail_sender(db, org)
    except HTTPException:
        email_reason = "Your workspace email is not ready yet."
    provider_ready = await email_provider_ready()
    email_ready = bool(
        sender and email and settings.hail_internal_secret and provider_ready
    )
    if sender and not provider_ready:
        email_reason = "Email sending is not configured for this test."
    if email_ready:
        email_ready = (await check_email_allowed(db, org, [email])).allowed
        email_reason = (
            None
            if email_ready
            else "Email is not available for this contact right now."
        )
    sms = sms_recipient if recipient_consent else None
    number = await sms_sender(db, org, sms)
    # No sender, the phone is not proved, and the workspace has no number of
    # its own that could text it: a proof (when a pool number can reach the
    # phone) or a new number of its own. A workspace number that is only
    # held back (a U.S. registration) keeps the reason below, so nobody buys
    # a second number that is held back too.
    needs_own_number = bool(
        sms
        and number is None
        and not await _pool_may_text(db, org, sms)
        and await resolve_org_number(db, org, None, capability="sms", to_e164=sms)
        is None
        # A number still being set up: the generic reason below, not a
        # second purchase.
        and await pending_sms_number(db, org, sms) is None
    )
    # A U.S. phone also needs an approved registration the pool may not have:
    # a proof alone may not unlock it, so the reason asks for a number.
    pool_reaches = (
        needs_own_number
        and not is_us(sms)
        and in_sold_country(sms)
        and (
            await db.execute(
                select(PhoneNumber.id)
                .where(
                    *CALL_POOL,
                    PhoneNumber.provisioning_state == "active",
                    PhoneNumber.capabilities.any("sms"),
                    can_text_clause(sms),
                )
                .limit(1)
            )
        ).first()
        is not None
    )
    sms_ready = bool(
        number and settings.hail_internal_secret and sms_provider_ready(number.provider)
    )
    if sms_ready:
        sms_ready = (await check_sms_allowed(db, org, sms)).allowed
    return {
        "inboxAddress": from_address_for(sender, None) if sender else None,
        "inboundEmailReady": bool(
            sender
            and settings.hail_inbound_enabled
            and settings.hail_inbound_hmac_secret
            and settings.hail_mail_bucket
            and (sender.kind == "hail_mail" or sender.inbound_enabled)
        ),
        "emailSendReady": email_ready,
        "smsSendReady": sms_ready,
        "smsReceiveReady": bool(number and not number.is_pool),
        "smsNumberTemporary": bool(number and number.is_pool),
        "inboundNumber": number.e164 if number and not number.is_pool else None,
        "outboundSender": (
            number.e164 if number and sms_ready and not number.is_pool else None
        ),
        "emailRecipient": email,
        "smsRecipient": sms,
        "emailReason": email_reason,
        "smsReason": (
            None
            if sms_ready
            else (
                "Enter your mobile number and agree to receive test texts."
                if not sms
                else (
                    (_VERIFY_OR_NUMBER if pool_reaches else _NEEDS_OWN_NUMBER)
                    if needs_own_number
                    else (
                        "Texting this U.S. mobile needs an approved sender. You can try email instead."
                        if is_us(sms) and number is None
                        else "Texts are not available for this number yet. You can try email instead."
                    )
                )
            )
        ),
        "attachmentReadTypes": list(AGENT_ATTACHMENT_READ_TYPES),
    }


async def lease_browser_sms(db, call):
    """Claim after Call.flush; only this call may use a pooled sender."""

    caps = dict(call.metadata_.get("browser_capabilities", {}))
    recipient = call.metadata_.get("browser_contacts", {}).get("sms")
    if not caps.get("smsSendReady"):
        return None
    number = await sms_sender(db, call.organization_id, recipient, claim=True)
    if number is not None:
        if number.is_pool:
            number.reserved_call_id = call.id
        call.metadata_ = {**call.metadata_, "browser_sms_number_id": str(number.id)}
        caps.update(
            smsSendReady=True,
            smsReceiveReady=True,
            smsNumberTemporary=number.is_pool,
            inboundNumber=number.e164,
            outboundSender=number.e164,
            smsReason=None,
        )
    else:
        caps.update(
            smsSendReady=False,
            smsReceiveReady=False,
            smsNumberTemporary=False,
            inboundNumber=None,
            outboundSender=None,
        )
        if recipient:
            caps["smsReason"] = "No eligible text number is free. Try again shortly."
    call.metadata_ = {**call.metadata_, "browser_capabilities": caps}
    await db.flush()
    return await browser_sms_number(db, call)


async def live_browser_capabilities(db, call):
    caps = dict(call.metadata_.get("browser_capabilities", {}))
    number = await browser_sms_number(db, call)
    live = call.status == "in_progress" and number is not None
    caps.update(
        smsReceiveReady=live,
        smsNumberTemporary=bool(live and number.is_pool),
        inboundNumber=number.e164 if number else None,
        outboundSender=number.e164 if number else None,
        smsSendReady=bool(
            number
            and sms_provider_ready(number.provider)
            and call.status == "in_progress"
            and caps.get("smsSendReady")
        ),
    )
    return caps
