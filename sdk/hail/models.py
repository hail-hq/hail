"""Pydantic models for the Hail v1 API.

Mirror of ``core/hailhq/core/schemas.py`` — duplicated by hand because
the SDK ships standalone (``pip install hail-sdk`` must not pull any
``hailhq.*`` packages). Keep this file in lockstep with core's schemas
when fields change. A future task will codegen these from
``openapi/openapi.yaml``; until then the duplication is intentional and
audited by hand.

One intentional deviation from core:

1. ``CallCreate`` is configured with ``populate_by_name=True`` so
   ``CallCreate(from_="+1...")`` works at the Python boundary while
   ``model_dump(by_alias=True)`` still emits ``"from"`` on the wire.
"""

from __future__ import annotations

import re
import warnings
from datetime import datetime
from typing import Any, Literal
from uuid import UUID

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    ValidationInfo,
    field_validator,
    model_validator,
)

E164 = re.compile(r"^\+[1-9][0-9]{1,14}$", re.ASCII)


def _e164_or_error(v: str | None) -> str | None:
    """Shared to/from validator for the phone-channel create schemas
    (``CallCreate``, ``SmsCreate``) — one place to tighten the rule or
    reword the error. Mirrors ``core.schemas._e164_or_error``."""
    if v is not None and not E164.fullmatch(v):
        raise ValueError("must be E.164 (e.g. +14155551234)")
    return v


class LLMConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    base_url: str
    api_key: str
    model: str


class VoiceConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    tts: Literal["cartesia"] = "cartesia"
    vad: Literal["silero"] = "silero"
    turn_detection: Literal["livekit"] = "livekit"
    # Spoken language for the call (lowercase ISO 639-1, e.g. "da").
    # The *server* enforces the supported set (39 codes, see
    # docs/public/languages.md and the OpenAPI enum); the SDK deliberately stays
    # permissive (shape-only) so existing SDK releases keep working when
    # languages are added server-side. None -> the workspace TTS language,
    # then English. With agent_id, the server merges a sent voice_config over
    # the agent's key by key; a new language drops the agent's voice.
    language: str | None = Field(default=None, pattern=r"^[a-z]{2}$")


CallStatus = Literal[
    "queued",
    "dialing",
    "ringing",
    "in_progress",
    "completed",
    "failed",
    "busy",
    "no_answer",
    "canceled",
]


TERMINAL_CALL_STATUSES: frozenset[str] = frozenset(
    {"completed", "failed", "busy", "no_answer", "canceled"}
)


NumberType = Literal["local", "mobile", "toll_free", "national"]


class CallCreate(BaseModel):
    """Body shape for ``POST /calls``.

    Mode A: pass ``system_prompt``. Mode B: pass a full ``llm`` block. At
    least one is required; both together is allowed and means "run this
    prompt on my own endpoint" (mirrors the CLI's ``--prompt`` /
    ``--llm-*`` rule).
    """

    model_config = ConfigDict(extra="forbid", populate_by_name=True)

    to: str
    from_: str | None = Field(default=None, alias="from")
    system_prompt: str | None = None
    llm: LLMConfig | None = None
    first_message: str | None = None
    # Speak the AI self-disclosure line first on the call (default True).
    # Disabling is the caller's responsibility — see the API schema notes
    # on 47 CFR 64.1200(b)(1) and state AI bot-disclosure laws.
    recording_enabled: bool | None = None
    ai_disclosure: bool = True
    # Answer in the caller's language when they speak another one. None:
    # the saved agent's setting, else the workspace's (off unless turned on).
    follow_caller_language: bool | None = None
    voice_config: VoiceConfig = Field(default_factory=VoiceConfig)
    metadata: dict[str, Any] = Field(default_factory=dict)
    # Agent tools opt-out. Omitted (None): every tool the org's configured
    # channels support; []: only the tools every call keeps (a saved agent's
    # HTTP tools and integration tools stay on with any list). Names are validated server-side
    # against the registry (unknown names 422).
    tools: list[str] | None = None
    recipient_consent: bool
    consent_source: str | None = None
    consent_obtained_at: datetime | None = None
    message_type: Literal["marketing", "informational"] = "informational"
    # A saved agent supplies prompt, first message, AI line, voice and
    # tools; explicit fields win.
    agent_id: UUID | None = None
    # Details for this call only (who is called and why); added after the
    # instructions as facts, never in their place.
    context: str | None = None

    _validate_e164 = field_validator("to", "from_")(_e164_or_error)

    @model_validator(mode="after")
    def _prompt_or_llm(self) -> CallCreate:
        """Mirrors ``hailhq.core.schemas.CallCreate._prompt_or_llm``: at
        least one of system_prompt, llm or agent_id."""
        has_prompt = self.system_prompt is not None and self.system_prompt != ""
        has_llm = self.llm is not None
        if not has_prompt and not has_llm and self.agent_id is None:
            raise ValueError(
                "must provide either system_prompt, a full llm block or agent_id"
            )
        return self


class CallTranscriptTurn(BaseModel):
    """One spoken turn of a call. ``role`` is ``assistant`` for the Hail
    agent and ``user`` for the other side."""

    role: Literal["user", "assistant"]
    text: str
    at: datetime


class CallResponse(BaseModel):
    """Shape returned by ``POST /calls`` and ``GET /calls/{id}``."""

    model_config = ConfigDict(from_attributes=True)

    id: UUID
    organization_id: UUID
    from_e164: str
    to_e164: str
    # Why Hail recorded an inbound caller as "anonymous", e.g.
    # "phone_system_sent_own_number". None when the caller was kept as sent.
    caller_hidden_reason: str | None = None
    direction: Literal["outbound", "inbound"]
    agent_id: UUID | None = None
    status: CallStatus
    end_reason: str | None = None
    provider_call_sid: str | None = None
    livekit_room: str | None = None
    initial_prompt: str | None = None
    recording_enabled: bool = False
    recording_status: str = "disabled"
    recording_duration_ms: int | None = None
    recording_s3_key: str | None = None
    requested_at: datetime
    started_at: datetime | None = None
    answered_at: datetime | None = None
    ended_at: datetime | None = None
    failure_message: str | None = None
    # Set only by ``GET /calls/{id}`` (``get_call``); None in lists and
    # create responses.
    transcript: list[CallTranscriptTurn] | None = None


class CallListResponse(BaseModel):
    items: list[CallResponse]
    next_cursor: str | None = None


class SmsCreate(BaseModel):
    """Body shape for ``POST /sms``."""

    model_config = ConfigDict(extra="forbid", populate_by_name=True)

    to: str
    from_: str | None = Field(default=None, alias="from")
    body: str = Field(min_length=1, max_length=1600)
    metadata: dict[str, Any] = Field(default_factory=dict)
    recipient_consent: bool
    consent_source: str | None = None
    consent_obtained_at: datetime | None = None
    message_type: Literal["marketing", "informational"] = "informational"

    _validate_e164 = field_validator("to", "from_")(_e164_or_error)

    @field_validator("metadata")
    @classmethod
    def _metadata_has_no_reserved_keys(cls, v: dict[str, Any]) -> dict[str, Any]:
        """Mirrors ``core.schemas.SmsCreate``: ``sms_trial`` is reserved."""
        if "sms_trial" in v:
            raise ValueError("metadata keys are reserved: sms_trial")
        return v


SmsStatus = Literal["queued", "sent", "delivered", "failed", "undelivered", "received"]


class SmsResponse(BaseModel):
    """Shape returned by ``POST /sms`` and ``GET /sms/{id}``."""

    model_config = ConfigDict(from_attributes=True)

    id: UUID
    organization_id: UUID
    from_e164: str
    to_e164: str
    direction: Literal["outbound", "inbound"]
    status: SmsStatus
    body: str
    provider_message_sid: str | None = None
    segment_count: int
    error_code: str | None = None
    # Why the carrier could not route the text, when error_code says so
    # (``sender_cannot_reach_destination``, ...). A plain string, so a reason
    # the server adds later still parses.
    failure_reason: str | None = None
    failure_message: str | None = None
    requested_at: datetime
    sent_at: datetime | None = None


class SmsListResponse(BaseModel):
    items: list[SmsResponse]
    next_cursor: str | None = None


class SuppressionResponse(BaseModel):
    """Shape returned by ``GET /calls/suppressions``, ``GET /sms/suppressions``
    and ``GET /emails/suppressions`` items — one suppressed recipient.
    Mirrors ``core/hailhq/core/schemas.py:SuppressionResponse``.
    """

    model_config = ConfigDict(from_attributes=True)

    id: UUID
    recipient: str
    channel: str
    reason: str
    source: str
    created_at: datetime


class SuppressionListResponse(BaseModel):
    items: list[SuppressionResponse]
    next_cursor: str | None = None


# --------------------------------------------------------------------------- #
# Number + sender-id models — mirror hailhq.core.schemas. A dedicated
# PhoneNumber is cross-channel (voice + SMS); sender-id is the org's custom
# alphanumeric "from" label for SMS.
# --------------------------------------------------------------------------- #


class OfferVerification(BaseModel):
    """Your organization's Hail verification that applies to an offer."""

    id: UUID
    state: str
    # "person" or "business". Default for an API that predates the field.
    subject_type: Literal["person", "business"] | None = None
    # Name of the person or company, from the verification form.
    subject_name: str | None = None


class PaperworkItem(BaseModel):
    """One paper a subject must give for an offer."""

    key: str
    label: str


class NumberOffer(BaseModel):
    """One live number offer. Mirrors ``QuoteOffer`` in openapi/openapi.yaml.
    ``by_request`` offers have no ``e164`` and cannot be bought: ask support."""

    e164: str | None
    country_code: str
    number_type: NumberType
    capabilities: list[str]
    monthly_cents: int
    setup_cents: int
    # The part of the first month's fee your plan pays. Credits pay the
    # setup and the rest. 0 when the plan pays none.
    plan_cents: int = 0
    currency: Literal["USD"] = "USD"
    readiness: Literal["ready", "verification_required"]
    regulatory_friction: Literal["none", "information", "documents", "unknown"] = (
        "unknown"
    )
    requirements: list[str] = Field(default_factory=list)
    locality: str | None = None
    region: str | None = None
    quote_id: UUID | None = None
    # Who may verify for this number: "person", "business", or both. Empty
    # when no verification is needed.
    subject_types: list[Literal["person", "business"]] = Field(default_factory=list)
    # All your live verifications for this offer: approved first, then
    # newest. Pass one's ``id`` as ``verification_id`` to ``acquire``.
    verifications: list[OfferVerification] = Field(default_factory=list)
    # Deprecated: read ``verifications``. The one a purchase without
    # verification_id would use.
    verification: OfferVerification | None = None
    by_request: bool = False
    # You are already approved for this country and number type, but this
    # number needs another verification. With a ``subject_type``, a ``ready``
    # offer can have this too: it is ready only for the other subject type.
    reverification: bool = False
    # Papers the request's ``subject_type`` must give. None when the request
    # had no ``subject_type``.
    paperwork: list[PaperworkItem] | None = None


class NumberRegion(BaseModel):
    country_code: str
    code: str
    name: str


class NumberRegionsResponse(BaseModel):
    regions: list[NumberRegion]


class NumberPlace(BaseModel):
    # Send ``city`` and ``region`` as they are to ``numbers.quotes()``.
    city: str
    region: str | None = None
    label: str


class NumberPlacesResponse(BaseModel):
    places: list[NumberPlace]
    # True when the place lookup or a carrier did not answer, or a place
    # could not be checked in time: the list may be short, so try again in a
    # moment.
    incomplete: bool = False


class NumberQuotesResponse(BaseModel):
    offers: list[NumberOffer]
    recommended_quote_id: UUID | None
    # Default for an API that predates the field.
    incomplete: bool = False
    expires_at: datetime


class PhoneNumberResponse(BaseModel):
    """Shape returned by the ``/numbers`` endpoints.

    ``is_dedicated`` is the server-side inversion of the internal ``is_pool``
    flag: dedicated numbers belong to one org, pool numbers are shared.
    ``capabilities`` are fixed by the carrier at purchase time.
    """

    model_config = ConfigDict(from_attributes=True)

    id: UUID
    e164: str
    country_code: str
    number_type: str
    capabilities: list[str]
    provisioning_state: str
    # 'purchased' (bought through Hail) or 'connected' (on your own phone
    # system, through a SIP connection). Older servers send neither.
    source: str = "purchased"
    sip_connection_id: UUID | None = None
    is_dedicated: bool
    # Who answers. None: calls ring out / texts reach webhooks only.
    voice_agent_id: UUID | None = None
    sms_agent_id: UUID | None = None
    # That agent is paused: it answers nothing until its status is live.
    voice_agent_paused: bool = False
    sms_agent_paused: bool = False
    inbound_registered: bool = False
    # Who the verification used to buy it is for. None when none was used.
    subject_type: Literal["person", "business"] | None = None
    # Hail id of that verification, and the person's or company's name.
    verification_id: UUID | None = None
    subject_name: str | None = None


class PhoneNumberListResponse(BaseModel):
    items: list[PhoneNumberResponse]
    next_cursor: str | None = None


FlowNodeKind = Literal["start", "agent", "ring", "end"]
FlowEdgeKind = Literal["next", "handover", "no_answer", "failed"]


_FLOW_NODE_READ_ONLY = frozenset({"needs_targets", "skipped_targets", "agent_paused"})


class FlowNodeIn(BaseModel):
    """One step of a call flow you send. ``agent`` steps need ``agent_id``.
    ``ring`` steps need ``targets``: contact ids or ``member:<id>``."""

    model_config = ConfigDict(extra="forbid")

    @model_validator(mode="before")
    @classmethod
    def _drop_read_only(cls, data: Any) -> Any:
        # A read-back step can be sent back as is: a FlowNodeOut, or its
        # dict. Its read-only fields are dropped.
        if isinstance(data, BaseModel) and not isinstance(data, cls):
            data = data.model_dump()
        if isinstance(data, dict):
            data = {k: v for k, v in data.items() if k not in _FLOW_NODE_READ_ONLY}
        return data

    key: str = Field(min_length=1, max_length=64)
    kind: FlowNodeKind
    agent_id: UUID | None = None
    ring_seconds: int | None = None
    answer_check: Literal["press_1"] | None = None
    targets: list[str] | None = Field(default=None, max_length=32)


class FlowNodeOut(BaseModel):
    """One step of a call flow as read back."""

    key: str
    kind: FlowNodeKind
    agent_id: UUID | None = None
    ring_seconds: int | None = None
    answer_check: str | None = None
    targets: list[str] | None = None
    # True on a ring step with no one Hail can ring.
    needs_targets: bool = False
    # The ``targets`` Hail skips now: their phone is missing or not
    # confirmed, or they left the workspace.
    skipped_targets: list[str] = Field(default_factory=list)
    # True on an agent step whose agent is paused: it answers no calls.
    agent_paused: bool = False


class FlowEdge(BaseModel):
    """An arrow between two steps. ``next`` leaves ``start``, ``handover``
    leaves an ``agent`` to a ``ring``, ``no_answer`` and ``failed`` leave a
    ring that forwards the call."""

    model_config = ConfigDict(extra="forbid")

    from_key: str = Field(max_length=64)
    to_key: str = Field(max_length=64)
    kind: FlowEdgeKind


class FlowEdgeOut(FlowEdge):
    """An arrow as read back. A field a newer API adds is ignored, so a read
    keeps working; it is still a :class:`FlowEdge`, so it saves back as is."""

    model_config = ConfigDict(extra="ignore")


class FlowIn(BaseModel):
    """Body of ``PUT /numbers/{id}/call-flow``. Send ``version`` as you last
    read it; leave it out to create the first flow."""

    model_config = ConfigDict(extra="forbid")

    nodes: list[FlowNodeIn] = Field(max_length=64)
    edges: list[FlowEdge] = Field(max_length=256)
    layout: dict[str, Any] | None = None
    show_caller_number: bool = True
    recording_enabled: bool = False
    # Lowercase ISO 639-1; the server owns the supported list.
    language: str = Field(default="en", pattern=r"^[a-z]{2}$")
    version: int | None = None


class FlowOut(BaseModel):
    """A number's call flow. Send ``version`` back with your next save."""

    nodes: list[FlowNodeOut]
    edges: list[FlowEdgeOut]
    layout: dict[str, Any] = Field(default_factory=dict)
    show_caller_number: bool = True
    recording_enabled: bool = False
    language: str = "en"
    version: int


class PendingCallFlow(BaseModel):
    """The call flow saved for a number Hail buys later. Send it back as
    ``call_flow``."""

    nodes: list[FlowNodeOut]
    edges: list[FlowEdgeOut]
    layout: dict[str, Any] | None = None
    show_caller_number: bool = True
    recording_enabled: bool = False
    language: str = "en"
    # None: the flow gets a version once it is on the number.
    version: int | None = None


class PendingPurchase(BaseModel):
    """A number Hail buys once its verification is approved."""

    # The quote_id it was made from.
    id: UUID
    # The number picked. When it is gone by approval, Hail buys the closest
    # one of the same type at no more than ``agreed_cents``.
    e164: str | None = None
    country_code: str
    number_type: str
    # Channels: "voice", "sms" or both. One without "voice" takes no call flow.
    capabilities: list[str] = []
    locality: str | None = None
    region: str | None = None
    subject_type: Literal["person", "business"]
    # Setup and first month as quoted: the most Hail pays.
    agreed_cents: int
    # Plain strings: a newer server may add a value.
    state: str
    stopped_reason: str | None = None
    # Credit a filed verification already set aside for it.
    set_aside_cents: int = 0
    # The verification that buys it while it waits, also one another waiting
    # number uses first, or the rejected one sent for it that can be sent
    # again. A waiting one needs documents when this is None or the state
    # is "rejected".
    verification_id: UUID | None = None
    # "draft" is saved on hold until a plan or credit covers it.
    verification_state: str | None = None
    # Set while Hail still waits for documents of its own: the earliest time
    # that verification buys it, once approved (a draft waits for a plan or
    # credit first).
    buys_after: datetime | None = None
    # The number, once bought.
    number_id: UUID | None = None
    # The agent that answers it once bought: its texts only, with a
    # ``call_flow``. None: none named, or done.
    connect_agent_id: UUID | None = None
    # What happens when someone calls it once bought. None: none saved, nobody
    # in it is left, or done.
    call_flow: PendingCallFlow | None = None
    created_at: datetime


class PendingPurchaseList(BaseModel):
    items: list[PendingPurchase]


PhoneCheckMethod = Literal["sms", "call"]
PhoneCheckStatus = Literal["pending", "verified", "stopped"]


class PhoneCheckCreate(BaseModel):
    """Body of ``POST /phone-checks``. Hail sends a 6-digit code to the phone."""

    model_config = ConfigDict(extra="forbid")

    phone_e164: str
    method: PhoneCheckMethod
    # Lowercase ISO 639-1; the language a code call speaks.
    language: str = Field(default="en", pattern=r"^[a-z]{2}$")

    @field_validator("phone_e164")
    @classmethod
    def _phone_e164(cls, v: str) -> str:
        result = _e164_or_error(v)
        assert result is not None
        return result


class PhoneCheckConfirm(BaseModel):
    model_config = ConfigDict(extra="forbid")

    code: str = Field(pattern=r"^[0-9]{6}$")


class PhoneCheckResponse(BaseModel):
    id: UUID
    phone_e164: str
    # 'existing': the phone was a handover contact before phone checks.
    method: Literal["sms", "call", "existing"]
    status: PhoneCheckStatus
    verified_at: datetime | None = None
    # 'unconfirmed': the carrier did not answer in time, the code may still arrive.
    last_send: Literal["sent", "unconfirmed"] | None = None
    # How to offer the next code, and how the last code call of the past day
    # ended. Set by ``start`` and ``get`` only.
    methods: list[PhoneCheckMethod] | None = None
    last_call: Literal["ringing", "answered", "not_answered", "failed"] | None = None
    created_at: datetime


class PhoneCheckListResponse(BaseModel):
    items: list[PhoneCheckResponse]
    next_cursor: str | None = None


AgentStatus = Literal["live", "paused"]


class AgentEmailInbox(BaseModel):
    """An email inbox an agent answers."""

    id: str
    address: str
    # "members" or "anyone": who the agent answers at this address.
    agent_scope: str = "members"


class AgentHttpTool(BaseModel):
    """One of your APIs an agent may call (``http_tools`` on an agent).
    Header values are never returned, only their names."""

    name: str
    description: str
    url: str
    method: str = "POST"
    # "envelope": Hail's JSON object around the arguments. "arguments": the
    # arguments alone (the query string of a GET).
    body_mode: str = "envelope"
    parameters: dict[str, Any] = Field(default_factory=dict)
    header_names: list[str] = Field(default_factory=list)
    timeout_seconds: int = 5
    wait_message: str | None = None


class AgentResponse(BaseModel):
    """Shape returned by the ``/agents`` endpoints: a saved brain a number
    answers with, and that ``calls.create(agent_id=...)`` can use."""

    model_config = ConfigDict(from_attributes=True)

    id: UUID
    organization_id: UUID
    name: str
    system_prompt: str
    first_message: str | None = None
    recording_enabled: bool | None = None
    ai_disclosure: bool = True
    follow_caller_language: bool = False
    ai_disclosure_line: str | None = None
    voice_config: dict[str, Any] = Field(default_factory=dict)
    tools: list[str] | None = None
    max_duration_seconds: int | None = None
    voice_enabled: bool = True
    sms_enabled: bool = True
    email_enabled: bool = True
    # The email inboxes this agent answers, oldest first.
    email_inboxes: list[AgentEmailInbox] = Field(default_factory=list)
    # Only on the agent ``create_agent`` returns, when it got no email inbox
    # of its own: "email_off", "plan_limit" or "unavailable".
    no_email_inbox_reason: str | None = None
    knowledge: bool = True
    status: AgentStatus = "live"
    # People emailed a summary after each call: contact ids and
    # ``member:<user id>`` ids.
    call_summary_to: list[str] = Field(default_factory=list)
    http_tools: list[AgentHttpTool] = Field(default_factory=list)
    # Signs HTTP tool requests. Set only on the response that created or
    # rotated it; store it then.
    http_tool_secret: str | None = None
    created_at: datetime
    updated_at: datetime


class AgentListResponse(BaseModel):
    items: list[AgentResponse]


class SenderIdResponse(BaseModel):
    """Shape returned by ``GET`` / ``PATCH /sms/sender-id``.

    ``custom_sender_id`` is null when the org hasn't set one;
    ``effective_default`` is deprecated: texts never use it. With no
    custom sender ID, texts go out from the org's number.
    """

    model_config = ConfigDict(from_attributes=True)

    custom_sender_id: str | None = None
    effective_default: str = "HAIL"


class CallEventResponse(BaseModel):
    """One event on the unified ``GET /events`` stream (mirrors the API's
    ``EventResponse``). The name predates the unified stream — it carries
    call, email, and SMS events; kept for backwards compatibility. The
    server sets exactly one of ``call_id`` / ``email_id`` / ``sms_id``.
    """

    model_config = ConfigDict(from_attributes=True)

    id: UUID
    source: Literal["call", "email", "sms"]
    call_id: UUID | None = None
    email_id: UUID | None = None
    sms_id: UUID | None = None
    kind: str
    payload: dict[str, Any]
    occurred_at: datetime


class EventStreamResponse(BaseModel):
    items: list[CallEventResponse]
    next_cursor: str | None = None
    # Only populated when the ``id`` filter resolves to a single call. Org-wide
    # tails leave this null — there's no single "the" status.
    call_status: CallStatus | None = None


# --------------------------------------------------------------------------- #
# Email models — mirror hailhq.core.schemas. Lockstep maintenance, audited
# by hand; codegen will replace this once openapi → SDK is wired.
# --------------------------------------------------------------------------- #

EMAIL_ADDR = re.compile(r"^[^\s@]+@[^\s@]+\.[^\s@]+$")


def _normalize_domain(addr: str) -> str:
    """Lowercase the domain portion of an email address.

    Domains are case-insensitive (RFC 5321); local parts are preserved
    verbatim. Matches ``hailhq.core.schemas._normalize_domain`` so the
    SDK and the server agree on what's stored.
    """
    local, _, domain = addr.partition("@")
    if not domain:
        return addr
    return f"{local}@{domain.lower()}"


EmailStatus = Literal["queued", "sent", "failed", "bounced", "complained", "received"]

TERMINAL_EMAIL_STATUSES: frozenset[str] = frozenset(
    {"sent", "failed", "bounced", "complained"}
)


class EmailCreate(BaseModel):
    """Body shape for ``POST /emails``.

    At least one of ``body_text`` / ``body_html`` is required. Prefer
    including ``body_html``: open and click tracking only works for emails
    with an HTML body; a plain-text-only email is never tracked for opens
    or clicks. ``to`` is a
    non-empty list of recipient addresses. ``from_`` is optional while the
    org has one verified custom domain, which wins over the hail-mail
    address, or only a hail-mail address. With several verified custom
    domains the server 422s and the caller must name one. With no verified
    sender, the server auto-mints a hail-mail address per the operator's
    configuration. ``populate_by_name=True``
    so ``EmailCreate(from_="...")`` works at the Python boundary while
    ``model_dump(by_alias=True)`` still emits ``"from"`` on the wire.
    """

    model_config = ConfigDict(extra="forbid", populate_by_name=True)

    to: list[str] = Field(min_length=1)
    subject: str = Field(min_length=1, max_length=998)
    from_: str | None = Field(default=None, alias="from")
    # Display name for the From: header ("Acme Billing <billing@acme.com>").
    from_name: str | None = Field(default=None, max_length=256)
    cc: list[str] | None = None
    bcc: list[str] | None = None
    reply_to: str | None = None
    body_text: str | None = None
    body_html: str | None = None
    metadata: dict[str, Any] = Field(default_factory=dict)
    attachment_ids: list[UUID] | None = None
    recipient_consent: bool
    consent_source: str | None = None
    consent_obtained_at: datetime | None = None
    message_type: Literal["marketing", "informational"] = "informational"

    @field_validator("from_", "reply_to")
    @classmethod
    def _validate_optional_email(cls, v: str | None) -> str | None:
        if v is None:
            return v
        if not EMAIL_ADDR.match(v):
            raise ValueError("must be a valid email address (local@domain.tld)")
        return _normalize_domain(v)

    @field_validator("to", "cc", "bcc")
    @classmethod
    def _validate_email_list(cls, v: list[str] | None) -> list[str] | None:
        if v is None:
            return v
        out: list[str] = []
        for addr in v:
            if not EMAIL_ADDR.match(addr):
                raise ValueError(
                    f"invalid email address {addr!r} (expected local@domain.tld)"
                )
            out.append(_normalize_domain(addr))
        return out

    @model_validator(mode="after")
    def _body_required(self):
        if not self.body_text and not self.body_html:
            raise ValueError("either body_text or body_html must be provided")
        return self


class EmailSummary(BaseModel):
    """Trimmed view for list endpoints — drops the message bodies.

    Fetch ``GET /emails/{id}`` to get the full ``EmailResponse`` with
    ``body_text`` / ``body_html`` populated.
    """

    model_config = ConfigDict(from_attributes=True)

    id: UUID
    organization_id: UUID
    email_domain_id: UUID | None = None
    direction: Literal["outbound", "inbound"] = "outbound"
    from_address: str
    from_name: str | None = None
    to_addresses: list[str]
    cc_addresses: list[str] | None = None
    bcc_addresses: list[str] | None = None
    reply_to: str | None = None
    subject: str
    status: EmailStatus
    end_reason: str | None = None
    provider_message_id: str | None = None
    requested_at: datetime
    sent_at: datetime | None = None
    failed_at: datetime | None = None
    metadata: dict[str, Any] = Field(default_factory=dict)


class EmailAttachmentResponse(BaseModel):
    """One inbound MIME attachment as exposed to API consumers.

    ``url`` is the stable Hail API endpoint that 302-redirects to a
    presigned S3 URL on access — see GET /emails/{id}/attachments/{aid}.
    Mirrors ``core/hailhq/core/schemas.py:EmailAttachmentResponse``.
    """

    model_config = ConfigDict(from_attributes=True)

    id: UUID
    filename: str
    content_type: str
    size_bytes: int
    content_id: str | None = None
    url: str


class EmailAttachmentUploadResponse(BaseModel):
    """Returned by ``client.email_attachments.create(...)``.

    Mirrors ``core/hailhq/core/schemas.py:EmailAttachmentUploadResponse``.
    The returned ``id`` is reusable across many
    ``emails.create(attachment_ids=...)`` calls until Hail garbage-collects
    it (24h if never referenced by a send).
    """

    model_config = ConfigDict(from_attributes=True)

    id: UUID
    filename: str
    content_type: str
    size_bytes: int


class EmailInboxRef(BaseModel):
    """The email inbox an inbound email came to."""

    id: UUID
    name: str
    address: str


class EmailResponse(EmailSummary):
    body_text: str | None = None
    body_html: str | None = None
    # Inbound metadata. Outbound rows leave these null/empty, except that an
    # agent's reply carries in_reply_to and references_ids.
    # Defaults match the outbound shape so existing serializations keep
    # working. Mirrors ``core/hailhq/core/schemas.py:EmailResponse``.
    message_id: str | None = None
    in_reply_to: str | None = None
    references_ids: list[str] | None = None
    agent_id: UUID | None = None
    agent_reply_state: str | None = None
    spam_verdict: str | None = None
    virus_verdict: str | None = None
    dkim_verdict: str | None = None
    spf_verdict: str | None = None
    dmarc_verdict: str | None = None
    provider_received_at: datetime | None = None
    raw_url: str | None = None
    attachments: list[EmailAttachmentResponse] = []
    # Inbound: the email inbox the mail came to, whose agent answers it.
    email_inbox: EmailInboxRef | None = None


class EmailListResponse(BaseModel):
    items: list[EmailSummary]
    next_cursor: str | None = None


# --------------------------------------------------------------------------- #
# Sender domain models — manage SES identities (hail-mail or custom).
# --------------------------------------------------------------------------- #


# 1-20 chars lowercase alphanumeric and hyphens, no leading/trailing hyphen.
LOCAL_PREFIX = re.compile(r"^[a-z0-9]([a-z0-9-]{0,18}[a-z0-9])?$")
DOMAIN_NAME = re.compile(
    r"^([a-zA-Z0-9]([a-zA-Z0-9\-]{0,61}[a-zA-Z0-9])?\.)+[a-zA-Z]{2,}$"
)


EmailDomainKind = Literal["hail_mail", "custom"]
EmailDomainVerificationStatus = Literal["pending", "verified", "failed"]


class DnsRecord(BaseModel):
    """One DNS record the tenant must publish for a sending domain.

    Covers DKIM CNAMEs, MAIL FROM MX, and SPF TXT records.
    ``model_config`` allows extra keys so a future provider that returns
    additional metadata round-trips without breaking SDK consumers.
    """

    model_config = ConfigDict(extra="allow")

    name: str
    value: str
    type: Literal["CNAME", "MX", "TXT"] = "CNAME"
    priority: int | None = None


# Back-compat alias.
DkimRecord = DnsRecord


# Old names of the two hail-mail prefix fields. They had the meanings swapped
# in the name: ``local_prefix_user`` held the workspace part (before the
# ``+``), ``local_prefix_org`` the name part (after it).
DEPRECATED_PREFIX_FIELDS = {
    "local_prefix_user": "local_prefix_workspace",
    "local_prefix_org": "local_prefix_name",
}


def fold_prefix(value: Any) -> Any:
    """The server strips and lowercases a prefix before it compares one."""
    return value.strip().lower() if isinstance(value, str) else value


def _validate_prefix(v: str | None, field: str | None) -> str | None:
    """Mirror of the server's prefix rule. An empty name prefix means none."""
    if v is None:
        return v
    v = v.strip().lower()
    if not v and field == "local_prefix_name":
        return None
    if not LOCAL_PREFIX.match(v):
        raise ValueError(
            "must be 1–20 chars of lowercase a–z, 0–9, or '-', "
            "with no leading or trailing '-'"
        )
    return v


def _move_deprecated_prefix_fields(data: Any) -> Any:
    """Read an old prefix field name as its new name (request models)."""
    if not isinstance(data, dict):
        return data
    data = dict(data)
    for old, new in DEPRECATED_PREFIX_FIELDS.items():
        value = data.pop(old, None)
        if value is None:
            continue
        if data.get(new) is None:
            data[new] = value
        elif fold_prefix(data[new]) != fold_prefix(value):
            raise ValueError(f"{old} is the deprecated name of {new}; send only {new}")
    return data


class EmailDomainCreate(BaseModel):
    """Body for ``POST /email-domains``.

    For ``kind='hail_mail'``, ``domain`` is omitted; the server composes
    ``<local_prefix_workspace>+<local_prefix_name>@<HAIL_MAIL_BASE_DOMAIN>``,
    or ``<local_prefix_workspace>@<HAIL_MAIL_BASE_DOMAIN>`` when
    ``local_prefix_name`` is null or empty.
    Prefixes are optional in the body — when omitted the server falls back
    to the operator's env-var defaults. For ``kind='custom'``, ``domain``
    is required and the prefix fields must be omitted.
    ``local_prefix_user`` and ``local_prefix_org`` are accepted as the
    deprecated names of ``local_prefix_workspace`` and ``local_prefix_name``.
    """

    model_config = ConfigDict(extra="forbid")

    kind: EmailDomainKind
    domain: str | None = None
    local_prefix_workspace: str | None = None
    local_prefix_name: str | None = None

    @model_validator(mode="before")
    @classmethod
    def _deprecated_names(cls, data: Any) -> Any:
        return _move_deprecated_prefix_fields(data)

    @property
    def local_prefix_user(self) -> str | None:
        """Deprecated: use ``local_prefix_workspace``."""
        warnings.warn(
            "local_prefix_user is deprecated; use local_prefix_workspace",
            DeprecationWarning,
            stacklevel=2,
        )
        return self.local_prefix_workspace

    @property
    def local_prefix_org(self) -> str | None:
        """Deprecated: use ``local_prefix_name``."""
        warnings.warn(
            "local_prefix_org is deprecated; use local_prefix_name",
            DeprecationWarning,
            stacklevel=2,
        )
        return self.local_prefix_name

    @field_validator("domain")
    @classmethod
    def _validate_domain(cls, v: str | None) -> str | None:
        if v is None:
            return v
        v = v.strip().lower()
        if not DOMAIN_NAME.match(v):
            raise ValueError(
                "must be a valid DNS domain (e.g. 'acme.com'); no schemes or paths"
            )
        return v

    @field_validator("local_prefix_workspace", "local_prefix_name")
    @classmethod
    def _validate_local_prefix(cls, v: str | None, info: ValidationInfo) -> str | None:
        return _validate_prefix(v, info.field_name)

    @model_validator(mode="after")
    def _kind_field_consistency(self):
        if self.kind == "custom":
            if not self.domain:
                raise ValueError("domain is required when kind='custom'")
            if (
                self.local_prefix_workspace is not None
                or self.local_prefix_name is not None
            ):
                raise ValueError(
                    "local_prefix_workspace/local_prefix_name are only valid "
                    "when kind='hail_mail'"
                )
        if self.kind == "hail_mail" and self.domain is not None:
            raise ValueError(
                "domain must be omitted when kind='hail_mail'; the server "
                "composes it from local_prefix_workspace + local_prefix_name"
            )
        return self


EmailAgentScope = Literal["members", "anyone"]


class EmailDomainPatch(BaseModel):
    """Body for ``PATCH /email-domains/{id}``.

    Two clusters of mutable fields, mirroring the server contract:

    * Hail-mail addressing — ``local_prefix_workspace`` / ``local_prefix_name``
      (``kind='hail_mail'`` rows only; the server 422s otherwise). The old
      names ``local_prefix_user`` / ``local_prefix_org`` still work.
    * Inbound action — ``inbound_enabled``, ``forward_to``,
      ``webhook_url`` (empty string clears it; the server returns the new
      plaintext secret once when set), ``forward_rate_per_hour``.
    * Send switch — ``sends_enabled`` (``kind='custom'`` rows only).
    * Agent route — ``email_agent_id`` (null stops replies) and
      ``email_agent_scope`` (``members`` or ``anyone``). A new agent starts
      at ``members`` unless the call names a scope.
    """

    model_config = ConfigDict(extra="forbid")

    local_prefix_workspace: str | None = None
    local_prefix_name: str | None = None
    inbound_enabled: bool | None = None
    forward_to: list[str] | None = None
    webhook_url: str | None = None
    forward_rate_per_hour: int | None = None
    sends_enabled: bool | None = None
    email_agent_id: UUID | None = None
    email_agent_scope: EmailAgentScope | None = None

    @field_validator("local_prefix_workspace", "local_prefix_name")
    @classmethod
    def _validate_local_prefix(cls, v: str | None, info: ValidationInfo) -> str | None:
        return _validate_prefix(v, info.field_name)

    @model_validator(mode="before")
    @classmethod
    def _deprecated_names(cls, data: Any) -> Any:
        return _move_deprecated_prefix_fields(data)

    @property
    def local_prefix_user(self) -> str | None:
        """Deprecated: use ``local_prefix_workspace``."""
        warnings.warn(
            "local_prefix_user is deprecated; use local_prefix_workspace",
            DeprecationWarning,
            stacklevel=2,
        )
        return self.local_prefix_workspace

    @property
    def local_prefix_org(self) -> str | None:
        """Deprecated: use ``local_prefix_name``."""
        warnings.warn(
            "local_prefix_org is deprecated; use local_prefix_name",
            DeprecationWarning,
            stacklevel=2,
        )
        return self.local_prefix_name

    @model_validator(mode="after")
    def _at_least_one_field(self):
        if not self.model_fields_set:
            raise ValueError("at least one field must be set")
        return self


class EmailDomainResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    @model_validator(mode="before")
    @classmethod
    def _fill_both_prefix_names(cls, data: Any) -> Any:
        # Servers before the rename send only the old names, newer ones send
        # both. Fill each pair from the other.
        if not isinstance(data, dict):
            return data
        data = dict(data)
        for old, new in DEPRECATED_PREFIX_FIELDS.items():
            if data.get(new) is None:
                data[new] = data.get(old)
            if data.get(old) is None:
                data[old] = data.get(new)
        return data

    id: UUID
    organization_id: UUID
    kind: EmailDomainKind
    domain: str
    # ``<workspace>[+<name>]@<base>`` for a hail_mail row; None for custom.
    # ``local_prefix_name`` is None for a bare ``<workspace>@<base>``.
    local_prefix_workspace: str | None = None
    local_prefix_name: str | None = None
    # Deprecated: the same values under their old names.
    local_prefix_user: str | None = None
    local_prefix_org: str | None = None
    verification_status: EmailDomainVerificationStatus
    dns_records: list[DnsRecord]
    mail_from_domain: str | None = None
    mail_from_status: str | None = None
    provider: str
    verified_at: datetime | None = None
    email_agent_id: UUID | None = None
    email_agent_scope: EmailAgentScope = "members"
    inbound_enabled: bool = False
    forward_to: list[str] | None = None
    webhook_url: str | None = None
    forward_rate_per_hour: int | None = None
    # False: a custom domain turned off for sending. Always True for hail_mail.
    sends_enabled: bool = True
    # Populated only by PATCH responses that minted or rotated a webhook
    # secret. The plaintext is returned once and never echoed on subsequent
    # GETs — the server stores only the encrypted form.
    webhook_secret: str | None = None
    created_at: datetime
    updated_at: datetime


class EmailDomainListResponse(BaseModel):
    items: list[EmailDomainResponse]
    next_cursor: str | None = None
    # The address a send with no ``from_`` goes out as. ``None`` when such
    # a send would be rejected: several verified custom domains (name one), or
    # none that can send yet. Whole-org answer, not per-page.
    default_from: str | None = None


# --------------------------------------------------------------------------- #
# Email inboxes: named addresses on one email domain, each with its own agent.
# --------------------------------------------------------------------------- #


class EmailInboxResponse(BaseModel):
    id: UUID
    email_domain_id: UUID
    name: str
    # ``<workspace>+<name>@<base>`` on hail-mail, ``<name>@<domain>`` on custom.
    address: str
    # None: the domain's own agent answers.
    agent_id: UUID | None = None
    agent_scope: EmailAgentScope = "members"
    created_at: datetime


class EmailInboxListResponse(BaseModel):
    items: list[EmailInboxResponse]


class DnsProvider(BaseModel):
    """A DNS host detected from a domain's nameservers, with its records UI."""

    id: str
    name: str
    dns_url: str
    note: str | None = None


class ObservedDnsRecord(DnsRecord):
    """One record from EmailDomainResponse.dns_records, with a live DNS observation.

    ``observed`` is ``True`` when Hail saw this record in public DNS and
    ``False`` when it looked and did not. ``None`` means the lookup for this
    record failed (or ``lookup_ok`` is ``False``): "could not check", never
    "not published". It is not the verification verdict — SES stays the
    authority for that.
    """

    observed: bool | None = None


class DmarcCheck(BaseModel):
    """Whether a DMARC record covers the domain.

    ``present`` is ``True`` when one exists at ``_dmarc.<domain>`` or at
    ``_dmarc.<organizational domain>`` — the two names a receiver checks.
    """

    present: bool
    suggested: DnsRecord | None = None


class EmailDomainDnsCheck(BaseModel):
    """Response for GET /email-domains/{id}/dns-check.

    ``lookup_ok`` is ``False`` when the zone or DMARC lookup failed or the
    check timed out — ``dns_provider`` and ``zone`` are then ``None``, every
    record's ``observed`` is ``None``, and ``dmarc`` is not reliable; none
    of it means the records are missing. A single record whose own lookup
    failed has ``observed=None`` while ``lookup_ok`` stays ``True``.

    ``kind='hail_mail'`` rows run no lookups: that domain is Hail's.
    """

    kind: EmailDomainKind
    dns_provider: DnsProvider | None = None
    zone: str | None = None
    records: list[ObservedDnsRecord]
    dmarc: DmarcCheck
    lookup_ok: bool


class WhoamiResponse(BaseModel):
    """Who the API key belongs to — the answer ``client.whoami()`` gives.

    ``user_id``/``email``/``name`` are ``None`` when the caller is a
    shared operator key (``auth_kind == "shared"``), which carries no
    human identity.
    """

    auth_kind: Literal["apikey", "jwt", "shared"]
    organization_id: UUID
    user_id: UUID | None = None
    email: str | None = None
    name: str | None = None


# --------------------------------------------------------------------------- #
# Standing (per-organization) BYO provider config — ``/providers``.
# --------------------------------------------------------------------------- #

ProviderLayer = Literal["llm", "tts", "stt"]


class ProviderConfigEntry(BaseModel):
    """One saved provider row for the caller's organization.

    Keys are write-only: the API returns ``key_last4`` and ``key_set_at``
    and never the key itself. ``params`` is layer-shaped — ``base_url`` and
    ``model`` for ``llm``, ``voice_id``/``model`` for ``tts``, ``model``
    for ``stt``.
    """

    model_config = ConfigDict(from_attributes=True)

    layer: ProviderLayer
    provider: str
    key_last4: str | None
    key_set_at: str | None
    params: dict[str, Any]
    fallback_enabled: bool
    is_active: bool


class ProviderConfigListResponse(BaseModel):
    providers: list[ProviderConfigEntry]


class CallSettings(BaseModel):
    """The workspace's call settings (``client.call_settings.get()``). An
    agent's own setting and a call's own value win over each of them."""

    follow_caller_language: bool = False
    recording_enabled: bool
    recording_available: bool
    # Days a recording is kept. None: kept while the account is open.
    recording_retention_days: int | None = None
    # False: a call's transcript and summary are cleared when it ends.
    transcript_enabled: bool = True
    # Days they are kept. None: kept while the account is open.
    transcript_retention_days: int | None = None
    # None: the default limit (default_max_duration_seconds).
    max_duration_seconds: int | None = None
    default_max_duration_seconds: int
    # None: the built-in AI line for the call's direction.
    ai_disclosure_line: str | None = None


class ProviderValidateResult(BaseModel):
    """Outcome of a live provider-key probe."""

    status: str
    message: str | None


KnowledgeDocumentStatus = Literal["held", "pending", "processing", "ready", "failed"]


KnowledgeTagType = Literal["brand", "serial_id"]


class KnowledgeDocumentTagResponse(BaseModel):
    """One tag of a document. ``type`` is ``brand`` or ``serial_id`` (a
    model or product code). ``source``: ``auto`` when Hail found it,
    ``manual`` when the type was set in the console or through the API
    (Hail never changes it then); None from an older Hail. Kept as text so
    a new value never breaks an older SDK."""

    type: str
    value: str
    source: str | None = None


class KnowledgeDocumentResponse(BaseModel):
    """A knowledge base document (``/knowledge/documents``). Poll until
    ``status`` is ``ready`` (agents answer from it) or ``failed`` (``error``
    says why); ``held`` waits for the workspace's knowledge base. ``status``
    is one of ``KnowledgeDocumentStatus``, kept as text so a new value never
    breaks an older SDK."""

    model_config = ConfigDict(from_attributes=True)

    id: UUID
    name: str
    content_type: str
    size_bytes: int
    status: str
    error: str | None = None
    piece_count: int = 0
    created_at: datetime
    updated_at: datetime
    tags: list[KnowledgeDocumentTagResponse] = Field(default_factory=list)


class KnowledgeDocumentListResponse(BaseModel):
    items: list[KnowledgeDocumentResponse]
    next_cursor: str | None = None


class KnowledgeTagFindResponse(BaseModel):
    """Hail reads ``parts`` parts of the file in the background, then
    replaces the document's automatic tags."""

    document_id: UUID
    parts: int


class KnowledgeSearchResult(BaseModel):
    document_id: UUID
    document_name: str
    text: str
    page: int | None = None
    row: int | None = None
    score: float


class KnowledgeSearchResponse(BaseModel):
    results: list[KnowledgeSearchResult]


__all__ = [
    "DOMAIN_NAME",
    "E164",
    "EMAIL_ADDR",
    "LOCAL_PREFIX",
    "TERMINAL_CALL_STATUSES",
    "TERMINAL_EMAIL_STATUSES",
    "AgentListResponse",
    "AgentResponse",
    "AgentStatus",
    "CallCreate",
    "CallEventResponse",
    "CallListResponse",
    "CallResponse",
    "CallStatus",
    "CallTranscriptTurn",
    "DkimRecord",
    "DmarcCheck",
    "DnsProvider",
    "DnsRecord",
    "EmailAttachmentResponse",
    "EmailAttachmentUploadResponse",
    "EmailCreate",
    "EmailDomainCreate",
    "EmailDomainDnsCheck",
    "EmailDomainKind",
    "EmailDomainListResponse",
    "EmailDomainPatch",
    "EmailDomainResponse",
    "EmailDomainVerificationStatus",
    "EmailListResponse",
    "EmailResponse",
    "EmailStatus",
    "EmailSummary",
    "EventStreamResponse",
    "KnowledgeDocumentListResponse",
    "KnowledgeDocumentResponse",
    "KnowledgeDocumentStatus",
    "KnowledgeDocumentTagResponse",
    "KnowledgeSearchResponse",
    "KnowledgeSearchResult",
    "KnowledgeTagFindResponse",
    "KnowledgeTagType",
    "LLMConfig",
    "NumberOffer",
    "NumberPlace",
    "NumberPlacesResponse",
    "NumberQuotesResponse",
    "NumberRegion",
    "NumberRegionsResponse",
    "NumberType",
    "ObservedDnsRecord",
    "OfferVerification",
    "PendingPurchase",
    "PendingPurchaseList",
    "PhoneNumberListResponse",
    "PhoneNumberResponse",
    "ProviderConfigEntry",
    "ProviderConfigListResponse",
    "ProviderLayer",
    "ProviderValidateResult",
    "SenderIdResponse",
    "SmsCreate",
    "SmsListResponse",
    "SmsResponse",
    "SmsStatus",
    "SuppressionListResponse",
    "SuppressionResponse",
    "VoiceConfig",
    "WhoamiResponse",
    "fold_prefix",
]
