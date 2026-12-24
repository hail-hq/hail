"""Carrier offer model shared by discovery adapters and the purchase flow."""

from __future__ import annotations

from datetime import datetime
from decimal import ROUND_HALF_UP, Decimal
from typing import Literal
from uuid import UUID

import phonenumbers
from hailhq.core.schemas import Capability, NumberType
from pydantic import BaseModel, ConfigDict, Field, field_validator

SubjectType = Literal["person", "business"]


class OfferVerification(BaseModel):
    id: UUID = Field(
        description="Hail verification id. Read it with GET /v1/verifications/{verification_id}."
    )
    state: str = Field(
        description="State of that verification, such as draft, submitted or approved."
    )
    subject_type: SubjectType = Field(
        description="Who that verification is for: 'person' (you) or 'business' (your company)."
    )
    subject_name: str | None = Field(
        default=None,
        description="Name of the person or company that verification is for, as typed in the verification form. Null when unknown.",
    )
    held_cents: int = Field(
        default=0,
        description="Credit, in USD cents, set aside from your balance for this verification: setup and the first month of the offer it was started for. A purchase with this verification counts it toward the price. 0 when nothing is set aside.",
    )


class Approval(BaseModel):
    """One approved Hail verification as the purchase uses it. Internal: it
    holds the carrier's own ids and is never returned by the public API."""

    row_id: UUID = Field(description="Hail verification id.")
    subject_type: SubjectType | None = Field(
        default=None, description="Who that verification is for."
    )
    subject_name: str | None = Field(
        default=None, description="Name of that person or company, when known."
    )
    verification_id: str | None = Field(
        default=None, description="Carrier id passed with the purchase."
    )
    address_id: str | None = Field(
        default=None, description="Carrier address id passed with the purchase."
    )


class PaperworkItem(BaseModel):
    key: str = Field(description="Fixed paper category key, such as id_document.")
    label: str = Field(description="Short text to show for that category.")


class QuoteOffer(BaseModel):
    """One number offer as the public API shows it. It never names the
    carrier or carries a carrier-issued id: Hail picks the carrier."""

    e164: str | None = Field(
        description="Available phone number in E.164 format. Null for a by-request offer: support picks the number when it orders it."
    )
    country_code: str = Field(description="ISO alpha-2 country code of the number.")
    number_type: NumberType = Field(
        description="Local, mobile, national, or toll-free number type."
    )
    capabilities: list[str] = Field(
        description="Voice/SMS capabilities reported by live carrier inventory; SMS registration may still be required."
    )
    monthly_cents: int = Field(
        ge=1,
        description="Monthly number rental in USD cents, charged from organization credits.",
    )
    setup_cents: int = Field(
        ge=0,
        description="One-time setup charge in USD cents, payable with the first month.",
    )
    plan_cents: int = Field(
        default=0,
        ge=0,
        description="Part of the first month's rental in USD cents that this organization's plan pays. Credits pay the setup and the rest. 0 when the plan pays none.",
    )
    currency: Literal["USD"] = Field(
        default="USD", description="Currency of the quoted rental and setup amounts."
    )
    readiness: Literal["ready", "verification_required"] = Field(
        description="Whether regulatory preflight permits purchase for this organization; rechecked at purchase."
    )
    regulatory_friction: Literal["none", "information", "documents", "unknown"] = Field(
        default="unknown",
        description="Remaining verification effort derived from live requirements: none, information/address entry, document uploads, or unknown. This does not establish legal eligibility.",
    )
    requirements: list[str] = Field(
        default_factory=list,
        description="Carrier regulatory requirement labels associated with this offer.",
    )
    locality: str | None = Field(
        default=None,
        description="City or area the carrier lists for this number, such as Phoenix or London; null when unknown.",
    )
    region: str | None = Field(
        default=None,
        description="State, province or region the carrier lists, such as AZ or England; null when unknown.",
    )
    quote_id: UUID | None = Field(
        default=None,
        description="Organization-bound quote identifier to pass to POST /numbers before expiry.",
    )
    subject_types: list[SubjectType] = Field(
        default_factory=list,
        description="Who can verify for this number: 'person' (you), 'business' (your company), or both. Empty when no verification is needed.",
    )
    verifications: list[OfferVerification] = Field(
        default_factory=list,
        description="The verifications you can buy this offer with, approved first, then newest first: yours of a subject type in `subject_types` that are under review, and the approved ones the carrier still accepts for this offer. Once one is approved, pass its `id` as `verification_id` to POST /numbers to buy with it.",
    )
    verification: OfferVerification | None = Field(
        default=None,
        description="Deprecated: read `verifications`. The verification a purchase without verification_id would use: the one approved verification in `verifications`, else the newest one there; null when there is none.",
    )
    by_request: bool = Field(
        default=False,
        description="True when support orders this number by hand: it cannot be bought with POST /numbers. Ask support for it. Its quote_id still works for verification.",
    )
    reverification: bool = Field(
        default=False,
        description="True when you already have an approved verification for this country and number type, but this number needs another one. Offers with `readiness: ready` and `reverification: false` need no new verification. With a `subject_type`, both can be true: the offer is then ready only through a verification of the other subject type.",
    )
    paperwork: list[PaperworkItem] | None = Field(
        default=None,
        description="The papers the chosen `subject_type` must give for this offer, from the catalog. Null when the request had no `subject_type`. An empty list means no papers are needed.",
    )


class CarrierOffer(QuoteOffer):
    """Internal offer: the public fields plus the carrier and its ids. Stored
    in ``number_offers.offer`` and read back by the purchase flow. Never
    returned by the public API (see ``QuoteOffer``)."""

    # Decided for the organization on each quote and again at purchase
    # (hailhq.core.plans.plan_number_cents): never stored with the offer.
    plan_cents: int = Field(default=0, ge=0, exclude=True)

    monthly_price_version: Literal[1, 2] = 1
    base_monthly_cents: int | None = Field(default=None, ge=1)
    capability_monthly_cents: int = Field(default=0, ge=0)

    provider: Literal["twilio", "telnyx", "didww"] = Field(
        description="Carrier supplying this exact number."
    )
    verification_id: str | None = Field(
        default=None,
        description="Server-selected organization-bound approved bundle or requirement-group identifier, if any.",
    )
    address_id: str | None = Field(
        default=None,
        description="Server-selected verified address identifier, when supported; null otherwise.",
    )
    approvals: list[Approval] = Field(
        default_factory=list,
        description="The org's approved verifications that the carrier still accepts for this number, newest first.",
    )
    subject_type: SubjectType | None = Field(
        default=None,
        description="Subject type of the verification the purchase used; set at purchase.",
    )
    verification_row_id: UUID | None = Field(
        default=None,
        description="Hail verification the purchase used; set at purchase.",
    )
    subject_name: str | None = Field(
        default=None,
        description="Name on the verification the purchase used; set at purchase.",
    )

    @field_validator("approvals", mode="before")
    @classmethod
    def _approvals_list(cls, value):
        """Offers stored before approvals became a list held one approval
        per subject type: {"person": {...}}. Read them as a list."""
        if isinstance(value, dict):
            return [{**a, "subject_type": k} for k, a in value.items()]
        return value


def number_prefix(country: str, area_code: str) -> str:
    """E.164 start of every number in ``area_code``: ("GB", "20") -> "+4420"."""
    return f"+{phonenumbers.country_code_for_region(country)}{area_code}"


# Offers each carrier returns for one number type in a search (digits, area
# code, city or one number type), so people get a list to pick from. Every
# offer is stored as a NumberOffer row for 10 minutes: one search writes up to
# 4 types x 3 carriers x 10 = 120 rows, or 3 x 10 = 30 for one type. A plain
# look (none of these) passes no count: each carrier keeps its usual few
# (3, 1 and 1 today), so it stays as cheap as before. Telnyx checks rules
# once per number, so a bigger count also makes its answer slower.
SEARCH_OFFERS_PER_CARRIER = 10
# Numbers asked of a carrier when Hail must drop some itself (a carrier
# pattern can match more than asked, for example across the country code).
FILTERED_FETCH = 30


def has_digits(
    e164: str, contains: str | None = None, ends_with: str | None = None
) -> bool:
    """True when the number's national digits (after the country code) hold
    ``contains`` and end with ``ends_with``. Every carrier checks its results
    with this, so an offer always really matches the digit search."""
    if not contains and not ends_with:
        return True
    national = phonenumbers.national_significant_number(phonenumbers.parse(e164, None))
    return (not contains or contains in national) and (
        not ends_with or national.endswith(ends_with)
    )


def cents(value) -> int:
    price = Decimal(str(value))
    if not price.is_finite() or price < 0:
        raise ValueError("Invalid carrier price")
    return int((price * 100).quantize(Decimal(1), rounding=ROUND_HALF_UP))


class NumberQuotesResponse(BaseModel):
    offers: list[QuoteOffer] = Field(
        description="Live offers ordered by readiness, remaining verification effort, monthly price and setup price."
    )
    recommended_quote_id: UUID | None = Field(
        description="Recommended ready offer, or null if none qualifies."
    )
    incomplete: bool = Field(
        description="True when some carriers did not answer, so the offers may not be complete. Search again later for a full comparison.",
    )
    expires_at: datetime = Field(
        description="UTC expiry of these persisted quotes; request fresh offers afterward."
    )


class OptionVerification(BaseModel):
    id: UUID = Field(description="Hail verification id.")
    subject_type: SubjectType = Field(
        description="Who that verification is for. A by-request option can be ready through the other subject's verification, so this can differ from the subject of the option."
    )
    subject_name: str | None = Field(
        default=None, description="Name of the person or company, when known."
    )
    state: str = Field(description="State of that verification.")


class SubjectOption(BaseModel):
    """The best way for one subject (person or business) to get one type."""

    allowed: bool = Field(
        description="False when no option lets this subject have this number type. The other fields then describe the other subject's best option."
    )
    reason: Literal["company_only", "person_only"] | None = Field(
        default=None, description="Why allowed is false, else null."
    )
    how: Literal["buy", "by_request"] = Field(
        description="'buy' in the console, or 'by_request' (support orders it)."
    )
    monthly_cents: int = Field(description="Catalog monthly price in USD cents.")
    setup_cents: int = Field(description="Catalog one-time setup price in USD cents.")
    capabilities: list[Capability] = Field(description="What this option can do.")
    paperwork: list[PaperworkItem] = Field(
        description="Paper categories this subject needs. Empty when none, or when unknown."
    )
    paperwork_known: bool = Field(
        description="False when the list is not known yet. The list is then empty."
    )
    status: Literal["ready", "in_review", "needs_check"] = Field(
        description="ready: no papers needed, or a verification covers it. in_review: a verification is under review. needs_check: papers are needed."
    )
    verification: OptionVerification | None = Field(
        default=None,
        description="The verification behind ready or in_review, else null.",
    )
    more_options: int = Field(
        description="How many other options this subject has for this type."
    )


class TypeOptions(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    number_type: str = Field(description="local, mobile, national or toll_free.")
    for_: dict[Literal["person", "business"], SubjectOption] = Field(
        alias="for", description="The best option for each subject."
    )


class NumberOptionsResponse(BaseModel):
    country_code: str = Field(description="ISO alpha-2 country code.")
    needs_paperwork: bool = Field(
        description="False when no type needs papers for anyone."
    )
    types: list[TypeOptions] = Field(description="One row per number type.")
