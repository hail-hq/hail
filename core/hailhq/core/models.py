import uuid
from datetime import datetime
from decimal import Decimal

from hailhq.core.call_end_reasons import CallEndReasonDB
from hailhq.core.call_failures import call_failure_message
from hailhq.core.file_uploads import LINK_SWEEP_GRACE
from hailhq.core.hail_mail import ROLE_MAILBOXES
from hailhq.core.schemas import TERMINAL_CALL_STATUSES, caller_hidden_reason
from hailhq.core.sms_failures import sms_failure_message, sms_failure_reason
from sqlalchemy import (
    ARRAY,
    DDL,
    BigInteger,
    Boolean,
    CheckConstraint,
    DateTime,
    ForeignKey,
    ForeignKeyConstraint,
    Index,
    Integer,
    Numeric,
    PrimaryKeyConstraint,
    SmallInteger,
    Text,
    UniqueConstraint,
    event,
    func,
    or_,
    text,
)
from sqlalchemy.dialects.postgresql import INET, JSONB, TSVECTOR, UUID
from sqlalchemy.orm import (
    DeclarativeBase,
    Mapped,
    mapped_column,
)
from sqlalchemy.types import UserDefinedType


class Base(DeclarativeBase):
    pass


TS = DateTime(timezone=True)


# The website owns `organizations`, `members`, `api_keys`. hail/api only reads
# from them. Cross-history columns (organization_id, api_key_id) carry no FK
# so the two migration tools don't need to coordinate.


class OrganizationCallSettings(Base):
    __tablename__ = "organization_call_settings"

    organization_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True
    )
    # NULL = the service default (HAIL_VOICE_MAX_DURATION_SECONDS).
    max_duration_seconds: Mapped[int | None] = mapped_column(Integer, nullable=True)
    recording_enabled: Mapped[bool | None] = mapped_column(Boolean, nullable=True)
    # Days a recording is kept. NULL = while the account is open. A row
    # saved without it gets 30 days.
    recording_retention_days: Mapped[int | None] = mapped_column(
        Integer, server_default=text("30"), nullable=True
    )
    # Whether a call's transcript and summary are kept after it ends
    # (hailhq.core.transcripts). Off = cleared when the call ends.
    transcript_enabled: Mapped[bool] = mapped_column(
        Boolean, server_default=text("TRUE"), nullable=False
    )
    # Days they are kept, while kept at all. NULL = while the account is
    # open.
    transcript_retention_days: Mapped[int | None] = mapped_column(
        Integer, nullable=True
    )
    # When an owner saved the recording choice. NULL = still the default the
    # row was created with, so onboarding asks once.
    recording_confirmed_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    # Workspace AI line template; ``{org}`` is the workspace name. NULL = the
    # built-in line for the call's direction (hailhq.core.disclosure).
    ai_disclosure_line: Mapped[str | None] = mapped_column(Text, nullable=True)
    # The save check found that the line says the call is recorded
    # (hailhq.core.ai_line_check): the voicebot then skips its own notice.
    # NULL = a line saved before that check: read once on its next save.
    ai_disclosure_line_tells_recording: Mapped[bool | None] = mapped_column(
        Boolean, nullable=True
    )
    # Calls without an agent answer in the caller's language when they speak
    # another one (the voicebot's call_languages). Off by default; a call's
    # own value wins, and an agent's calls use the agent's setting.
    follow_caller_language: Mapped[bool] = mapped_column(
        Boolean, server_default=text("FALSE"), nullable=False
    )
    __table_args__ = (
        CheckConstraint(
            "max_duration_seconds IS NULL OR max_duration_seconds BETWEEN 60 AND 3600"
        ),
        CheckConstraint(
            "recording_retention_days IS NULL OR recording_retention_days IN (7, 30, 365)",
            name="organization_recording_retention_days_check",
        ),
        CheckConstraint(
            "transcript_retention_days IS NULL "
            "OR transcript_retention_days IN (7, 30, 365)",
            name="organization_transcript_retention_days_check",
        ),
    )


class OrganizationMember(Base):
    """Read-only mirror of the website's ``members`` table.

    Used by deps.py to map ``api_keys.reference_id`` → ``organization_id``.
    """

    __tablename__ = "members"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True)
    user_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), nullable=False, index=True
    )
    organization_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), nullable=False, index=True
    )
    role: Mapped[str] = mapped_column(Text, nullable=False)
    created_at: Mapped[datetime] = mapped_column(TS, nullable=False)


class User(Base):
    """Read-only mirror of the website's ``users`` table (better-auth).

    Same posture as :class:`OrganizationMember`: the website owns the
    schema; hail only reads it. Columns verified 2026-07-11 against
    hail-website's better-auth migrations (users: id / name / email /
    email_verified / image / timestamps); only the columns hail reads
    are mapped. ``phone_number`` is the one exception — it's the only
    column this codebase writes (migration 0035), named for a
    migration-free upgrade to better-auth's phone-number plugin.
    """

    __tablename__ = "users"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True)
    name: Mapped[str] = mapped_column(Text, nullable=False)
    email: Mapped[str] = mapped_column(Text, nullable=False)
    # better-auth's flag. Read by forward-target verification: only a
    # verified login email auto-verifies as a forward target — an attacker
    # can register a victim's address and never click the verify link.
    email_verified: Mapped[bool] = mapped_column(
        Boolean, server_default=text("false"), nullable=False
    )
    created_at: Mapped[datetime] = mapped_column(TS, nullable=False)
    phone_number: Mapped[str | None] = mapped_column(Text, nullable=True)


class Contact(Base):
    """Manual org contact: phone, email and/or a PBX extension (CHECK enforces at least one).

    organization_id carries no FK: organizations lives in the website DB (see
    the module docstring convention on OrganizationMember / migration 0001).
    """

    __tablename__ = "contacts"

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, server_default=text("gen_random_uuid()")
    )
    organization_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), nullable=False
    )
    name: Mapped[str] = mapped_column(Text, nullable=False)
    phone_e164: Mapped[str | None] = mapped_column(Text, nullable=True)
    email: Mapped[str | None] = mapped_column(Text, nullable=True)
    # A number inside a customer's PBX: digits, ``*`` or ``#``, 1 to 6.
    extension: Mapped[str | None] = mapped_column(Text, nullable=True)
    # created_by intentionally has no FK — users is website-owned (see 0001/0029);
    # keys and rows may outlive their creator.
    created_by: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), nullable=True
    )
    created_at: Mapped[datetime] = mapped_column(
        TS, server_default=text("now()"), nullable=False
    )
    updated_at: Mapped[datetime] = mapped_column(
        TS, server_default=text("now()"), onupdate=func.now(), nullable=False
    )

    __table_args__ = (
        CheckConstraint(
            "phone_e164 IS NOT NULL OR email IS NOT NULL OR extension IS NOT NULL",
            name="contacts_phone_email_or_extension",
        ),
        CheckConstraint(
            "extension ~ '^[0-9*#]{1,6}$'", name="contacts_extension_format"
        ),
        Index(
            "contacts_org_phone_key",
            "organization_id",
            "phone_e164",
            unique=True,
            postgresql_where=text("phone_e164 IS NOT NULL"),
        ),
        # Case-sensitive index; correctness relies on write-time full
        # lowercasing in schemas.py's ``_normalize_contact_email`` (used by
        # ContactCreate/ContactPatch) so this dedupes "Bob@x.com" against
        # "bob@x.com" instead of admitting both.
        Index(
            "contacts_org_email_key",
            "organization_id",
            "email",
            unique=True,
            postgresql_where=text("email IS NOT NULL"),
        ),
        Index("contacts_org_idx", "organization_id"),
    )


class AccountCredit(Base):
    """Append-only ledger; balance = SUM(amount_cents) per org.

    ``ref`` is unique per organization (``account_credits_org_ref_uq``).

    Aggregate per-batch for high-volume channels: one row per email blast
    (qty=N), not per send, otherwise the table grows linearly with traffic.
    """

    __tablename__ = "account_credits"

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, server_default=text("gen_random_uuid()")
    )
    organization_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), nullable=False
    )
    kind: Mapped[str] = mapped_column(Text, nullable=False)
    channel: Mapped[str] = mapped_column(Text, nullable=False)
    amount_cents: Mapped[Decimal] = mapped_column(Numeric(14, 1), nullable=False)
    qty: Mapped[int | None] = mapped_column(Integer, nullable=True)
    ref: Mapped[str | None] = mapped_column(Text, nullable=True)
    source: Mapped[str] = mapped_column(Text, nullable=False)
    # A ``kind = 'plan'`` row: what the plan paid for (plan minutes, texts,
    # emails or numbers; negative gives units back). 0 cents: the balance
    # does not move (hailhq.core.plans).
    plan_units: Mapped[Decimal | None] = mapped_column(Numeric(14, 3), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        TS, server_default=text("now()"), nullable=False
    )

    __table_args__ = (
        CheckConstraint(
            "kind IN ('credit', 'debit', 'plan')",
            name="account_credits_kind_check",
        ),
        CheckConstraint(
            "channel IN ('voice','sms','email','credit')",
            name="account_credits_channel_check",
        ),
        CheckConstraint(
            "(kind = 'credit' AND amount_cents > 0) OR "
            "(kind = 'debit' AND amount_cents < 0) OR "
            "(kind = 'plan' AND amount_cents = 0)",
            name="account_credits_amount_sign_check",
        ),
        CheckConstraint(
            "(kind = 'plan') = (plan_units IS NOT NULL) AND "
            "(plan_units IS NULL OR plan_units <> 0)",
            name="account_credits_plan_units_check",
        ),
        # One row per ref: a replayed charge or credit is refused, and
        # writers can use ON CONFLICT (organization_id, ref) DO NOTHING.
        # Not partial, so that clause needs no WHERE; NULL refs stay distinct.
        Index("account_credits_org_ref_uq", "organization_id", "ref", unique=True),
    )


class UsageEvent(Base):
    """Raw, channel-typed unit counts written by voicebot / SMS / email senders.

    No money math at this layer — units are bare consumption counts:
      * voice: ``units`` = ``duration_ms``
      * sms:   ``units`` = segment count
      * email: ``units`` = recipient count

    The website's private rater reads ``WHERE priced_at IS NULL``, applies
    its private cents-per-unit rates, writes the matching dollar debit row
    to ``account_credits``, then stamps ``priced_at`` here. Self-host
    operators never run the rater — this table accumulates as a raw
    analytics primitive they can query directly.

    ``ref`` formats (the rater's parsing contract):
      * voice: bare call UUID. Rows from before recording was included
               in the call price may end in ``:recording-v1``; the rater
               prices them like the bare UUID.
      * sms:   ``sms:{uuid}:{tier}`` where tier is us/ca/row
               (rows written before the tiered rates shipped are bare
               ``sms:{uuid}``; the rater must treat those as ``us``).
               Phone check code texts and calls are free: they write no row.
      * email: ``email:{uuid}``; forwards use ``email-forward:{id}``
    """

    __tablename__ = "usage_events"

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, server_default=text("gen_random_uuid()")
    )
    organization_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), nullable=False
    )
    channel: Mapped[str] = mapped_column(Text, nullable=False)
    units: Mapped[int] = mapped_column(Integer, nullable=False)
    ref: Mapped[str | None] = mapped_column(Text, nullable=True)
    occurred_at: Mapped[datetime] = mapped_column(
        TS, server_default=text("now()"), nullable=False
    )
    priced_at: Mapped[datetime | None] = mapped_column(TS, nullable=True)

    __table_args__ = (
        CheckConstraint(
            "channel IN ('voice','sms','email')",
            name="usage_events_channel_check",
        ),
        CheckConstraint(
            "units >= 0",
            name="usage_events_units_nonneg_check",
        ),
        # A call's usage row, for the balance hold check (call_allowance).
        Index(
            "usage_events_voice_ref_idx",
            "organization_id",
            text("split_part(ref, ':', 1)"),
            postgresql_where=text("channel = 'voice'"),
        ),
    )


class Suppression(Base):
    """Do-not-contact entry — org-scoped, or global when ``organization_id``
    is NULL.

    Backs the pre-send compliance gate (``hailhq.core.compliance_gate``):
    a send is blocked when a row matches ``(recipient, channel)`` or
    ``(recipient, 'all')``, scoped to the sending org OR a NULL (platform-
    wide) row. ``recipient`` is normalized — E.164 for voice, lowercased
    for email — so lookups are a plain equality match.

    A voice row IS an internal DNC entry; there is no separate DNC table.
    Populated by the unsubscribe link (``GET /unsubscribe``,
    ``source='unsubscribe_link'``), an SMS STOP reply
    (``hailhq.core.sms_ingest``, ``source='stop_keyword'``, or
    ``'trial_stop_keyword'`` for a STOP to a trial texting number), and a hard
    bounce or spam complaint on an outbound email
    (``hailhq.core.email_delivery_events``, ``source='bounce'``), and a
    person on a call asking not to be called again (the opt_out_of_calls
    tool, ``source='call_request'``, channel ``voice``).
    ``'manual'`` (ops action) is reserved; nothing writes it yet.

    Channel ``'shared_sms'``: a STOP to Hail's shared texting number
    (``source='shared_stop_keyword'``), always platform-wide. Only texts
    from that number check it (phone check and trial phone codes); a
    workspace's own texts never match it.
    """

    __tablename__ = "suppressions"

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, server_default=text("gen_random_uuid()")
    )
    organization_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), nullable=True
    )
    recipient: Mapped[str] = mapped_column(Text, nullable=False)
    channel: Mapped[str] = mapped_column(Text, nullable=False)
    reason: Mapped[str] = mapped_column(Text, nullable=False)
    source: Mapped[str] = mapped_column(Text, nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        TS, server_default=text("now()"), nullable=False
    )

    __table_args__ = (
        CheckConstraint(
            "channel IN ('voice','email','sms','all','shared_sms')",
            name="suppressions_channel_check",
        ),
        Index("suppressions_recipient_channel_idx", "recipient", "channel"),
        # One row per (org, recipient, channel). NULLs are distinct in a
        # plain unique index, so platform-wide rows get their own.
        Index(
            "suppressions_org_recipient_channel_uniq",
            "organization_id",
            "recipient",
            "channel",
            unique=True,
            postgresql_where=text("organization_id IS NOT NULL"),
        ),
        Index(
            "suppressions_platform_recipient_channel_uniq",
            "recipient",
            "channel",
            unique=True,
            postgresql_where=text("organization_id IS NULL"),
        ),
    )


class ChannelSuspension(Base):
    """A targeted per-org, per-channel sending pause — distinct from
    ``OrgClosure`` (whole-account closure) and from ``Suppression``
    (per-recipient opt-out). Backs the abuse-monitoring guardrail: when an
    org's opt-out rate on a channel crosses a threshold, a row here blocks
    further sends on that channel until an operator lifts it (or, later,
    an automated cooldown expires).
    """

    __tablename__ = "channel_suspensions"

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, server_default=text("gen_random_uuid()")
    )
    organization_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), nullable=False
    )
    channel: Mapped[str] = mapped_column(Text, nullable=False)
    reason: Mapped[str] = mapped_column(Text, nullable=False)
    suspended_at: Mapped[datetime] = mapped_column(
        TS, server_default=text("now()"), nullable=False
    )

    __table_args__ = (
        CheckConstraint(
            "channel IN ('sms','voice','email')",
            name="channel_suspensions_channel_check",
        ),
        UniqueConstraint(
            "organization_id", "channel", name="channel_suspensions_org_channel_uniq"
        ),
    )


class OrgClosure(Base):
    """Local record that an org's account was closed/deleted on hail-website.

    hail does not own account/org lifecycle: hail-website owns the
    ``organizations`` table (better-auth schema) in the same database, and
    hail's tables reference it only by a bare ``organization_id`` with no FK
    (same posture as ``OrganizationMember``/``ApiKey`` above). The org row
    is deleted with the account, so without this table hail has no way to
    tell whether/when an org closed.

    hail-website's account deletion inserts the row inside its own deletion
    transaction (upsert on ``organization_id``), then calls
    ``POST /internal/org-closures`` (see
    ``api/hailhq/api/routes/internal/org_closures.py``), which upserts the
    same row. Read by ``hailhq.core.retention`` (answer clearing, retention
    sweep) and ``hailhq.api.org_close`` (number release and registration
    cancel at close).
    """

    __tablename__ = "org_closures"

    organization_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True
    )
    closed_at: Mapped[datetime] = mapped_column(TS, nullable=False)
    # Free-form provenance of the closure notification, e.g. "hail_website".
    source: Mapped[str] = mapped_column(Text, nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        TS, server_default=text("now()"), nullable=False
    )


class NumberDunning(Base):
    """Release warnings: owners were told numbers go on ``release_after``.

    Two kinds, set by ``reason``:

    - ``balance``: one row per org whose balance does not cover next month's
      number fees. ``phone_number_id`` is NULL (all the org's numbers).
    - ``idle``: one row per dedicated number with no calls or texts for the
      idle window. ``phone_number_id`` is that number.

    ``release_after`` is fixed at warn time so a later settings change never
    moves an announced date. hail-website's billing job owns the lifecycle
    (lib/number-dunning.ts, lib/idle-number-release.ts): it inserts on
    warning, releases via ``POST /internal/numbers/release`` once
    ``release_after`` passes, and deletes the row when the org tops up, the
    number is used again, or the numbers are gone.
    """

    __tablename__ = "number_dunning"
    __table_args__ = (
        CheckConstraint(
            "(reason = 'balance' AND phone_number_id IS NULL)"
            " OR (reason = 'idle' AND phone_number_id IS NOT NULL)",
            name="number_dunning_reason",
        ),
        Index(
            "number_dunning_balance_org_key",
            "organization_id",
            unique=True,
            postgresql_where=text("reason = 'balance'"),
        ),
        Index(
            "number_dunning_idle_number_key",
            "phone_number_id",
            unique=True,
            postgresql_where=text("reason = 'idle'"),
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, server_default=text("gen_random_uuid()")
    )
    organization_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), nullable=False
    )
    reason: Mapped[str] = mapped_column(Text, server_default="balance", nullable=False)
    phone_number_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("phone_numbers.id", ondelete="CASCADE"),
        nullable=True,
    )
    warned_at: Mapped[datetime] = mapped_column(TS, nullable=False)
    release_after: Mapped[datetime] = mapped_column(TS, nullable=False)
    # Set once the 3-day / 1-day reminder reached at least one owner
    # (``balance`` only).
    reminder_3d_sent_at: Mapped[datetime | None] = mapped_column(TS, nullable=True)
    reminder_1d_sent_at: Mapped[datetime | None] = mapped_column(TS, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        TS, server_default=text("now()"), nullable=False
    )


class ApiKey(Base):
    """Read-only mirror of the auth backend's ``api_keys`` table.

    The table is owned and migrated by the website's auth backend; hail/api
    only reads from it during request authentication. Most fields are nullable
    in the DB because the backend fills defaults at write-time rather than via
    DB defaults — so a NULL ``enabled`` means "use the backend default (true)",
    not "disabled".
    """

    __tablename__ = "api_keys"

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, server_default=text("gen_random_uuid()")
    )
    name: Mapped[str | None] = mapped_column(Text, nullable=True)
    start: Mapped[str | None] = mapped_column(Text, nullable=True)
    reference_id: Mapped[str] = mapped_column(Text, nullable=False, index=True)
    prefix: Mapped[str | None] = mapped_column(Text, nullable=True)
    key: Mapped[str] = mapped_column(Text, nullable=False, index=True)
    enabled: Mapped[bool | None] = mapped_column(nullable=True)
    request_count: Mapped[int | None] = mapped_column(Integer, nullable=True)
    last_request: Mapped[datetime | None] = mapped_column(TS, nullable=True)
    expires_at: Mapped[datetime | None] = mapped_column(TS, nullable=True)
    created_at: Mapped[datetime] = mapped_column(TS, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(TS, nullable=False)
    permissions: Mapped[str | None] = mapped_column(Text, nullable=True)


class Agent(Base):
    """A saved brain: what a number answers with, and what POST /calls can
    place calls with (``agent_id``). Numbers point at an agent for calls
    (``voice_agent_id``) and for texts (``sms_agent_id``); an email address
    points at one with ``email_domains.email_agent_id``."""

    __tablename__ = "agents"

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, server_default=text("gen_random_uuid()")
    )
    organization_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), nullable=False
    )
    name: Mapped[str] = mapped_column(Text, nullable=False)
    system_prompt: Mapped[str] = mapped_column(Text, nullable=False)
    # NULL = the agent waits on calls it answers; on calls it places, its
    # model usually writes a short opening.
    first_message: Mapped[str | None] = mapped_column(Text, nullable=True)
    recording_enabled: Mapped[bool | None] = mapped_column(Boolean, nullable=True)
    ai_disclosure: Mapped[bool] = mapped_column(
        Boolean, server_default=text("TRUE"), nullable=False
    )
    # NULL = the workspace line (organization_call_settings) or the built-in.
    ai_disclosure_line: Mapped[str | None] = mapped_column(Text, nullable=True)
    # As on organization_call_settings: the line says the call is recorded.
    ai_disclosure_line_tells_recording: Mapped[bool | None] = mapped_column(
        Boolean, nullable=True
    )
    # Calls answer in the caller's language when they speak another one
    # (the voicebot's call_languages). Off by default: calls stay in the
    # language in voice_config.
    follow_caller_language: Mapped[bool] = mapped_column(
        Boolean, server_default=text("FALSE"), nullable=False
    )
    # Same shape as schemas.VoiceConfig.
    voice_config: Mapped[dict] = mapped_column(
        JSONB, server_default=text("'{}'::jsonb"), nullable=False
    )
    # NULL = every tool the workspace supports; [] = no built-in tools (HTTP
    # tools and integration_tools stay on with any list). Tools with
    # ToolSpec.on_every_call stay on every call.
    tools: Mapped[list[str] | None] = mapped_column(ARRAY(Text), nullable=True)
    # NULL = the workspace limit.
    max_duration_seconds: Mapped[int | None] = mapped_column(Integer, nullable=True)
    # Limit once a handover contact answers, counted from the answer.
    # NULL = handover.HANDOVER_DEFAULT_MAX_SECONDS (30 min).
    handover_max_duration_seconds: Mapped[int | None] = mapped_column(
        Integer, nullable=True
    )
    # Which channels the agent answers. Both default on; a number can only
    # route a channel to an agent that answers it.
    voice_enabled: Mapped[bool] = mapped_column(
        Boolean, server_default=text("TRUE"), nullable=False
    )
    sms_enabled: Mapped[bool] = mapped_column(
        Boolean, server_default=text("TRUE"), nullable=False
    )
    email_enabled: Mapped[bool] = mapped_column(
        Boolean, server_default=text("TRUE"), nullable=False
    )
    status: Mapped[str] = mapped_column(Text, server_default="live", nullable=False)
    # Answer from the workspace's knowledge base (knowledge_documents). Works
    # only while the workspace has an organization_knowledge row and a
    # document. On unless someone turns it off.
    knowledge: Mapped[bool] = mapped_column(
        Boolean, server_default=text("TRUE"), nullable=False
    )
    # Tools of the workspace's connected tools (agent_tools.registry.
    # integration_tools()) this agent uses. Apart from ``tools`` so an agent
    # with every built-in tool (NULL) keeps getting new ones.
    integration_tools: Mapped[list[str]] = mapped_column(
        ARRAY(Text), server_default=text("'{}'"), nullable=False
    )
    # People emailed a summary after each call the agent takes: contact wire
    # ids (a contact's id or ``member:<user id>``, hailhq.core.contact_ids).
    # Checked again when each email is sent (hailhq.core.call_summary_email).
    call_summary_to: Mapped[list[str]] = mapped_column(
        ARRAY(Text), server_default=text("'{}'"), nullable=False
    )
    # When call_summary_to was last turned on (went from empty to not empty):
    # calls that ended before it get no email, so turning the emails on never
    # sends them for older calls.
    call_summary_since: Mapped[datetime | None] = mapped_column(TS, nullable=True)
    # Signs this agent's HTTP tool requests (AgentHttpTool). Fernet ciphertext
    # under HAIL_PROVIDER_SECRET_KEY; NULL until the agent gets its first one.
    http_tool_secret_encrypted: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        TS, server_default=text("now()"), nullable=False
    )
    updated_at: Mapped[datetime] = mapped_column(
        TS, server_default=text("now()"), nullable=False
    )

    __table_args__ = (
        UniqueConstraint("organization_id", "name", name="agents_org_name_uq"),
        CheckConstraint("status IN ('live','paused')", name="agents_status_check"),
        CheckConstraint(
            "max_duration_seconds IS NULL OR max_duration_seconds BETWEEN 60 AND 3600",
            name="agents_max_duration_check",
        ),
        CheckConstraint(
            "handover_max_duration_seconds IS NULL "
            "OR handover_max_duration_seconds BETWEEN 60 AND 3600",
            name="agents_handover_max_duration_check",
        ),
        CheckConstraint(
            "cardinality(call_summary_to) <= 10", name="agents_call_summary_to_len"
        ),
    )


class AgentHandoverContact(Base):
    """A person the agent may hand a live call over to (spec:
    docs/superpowers/specs/2026-10-08-human-handover-design.md): a manual
    contact (``contact_id``) or an org member (``user_id``), exactly one.

    ``user_id`` carries no FK: ``users`` is website-owned (see
    :class:`OrganizationMember`). Membership is checked when the list is
    loaded and before every dial, so a member who left the org is skipped.
    """

    __tablename__ = "agent_handover_contacts"

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        primary_key=True,
        server_default=text("gen_random_uuid()"),
    )
    agent_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("agents.id", ondelete="CASCADE"),
        nullable=False,
    )
    contact_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("contacts.id", ondelete="CASCADE"),
        nullable=True,
    )
    user_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), nullable=True)
    note: Mapped[str] = mapped_column(Text, nullable=False)
    position: Mapped[int] = mapped_column(SmallInteger, nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        TS, server_default=text("now()"), nullable=False
    )

    __table_args__ = (
        CheckConstraint(
            "char_length(note) BETWEEN 1 AND 200", name="agent_handover_note_len"
        ),
        CheckConstraint(
            "num_nonnulls(contact_id, user_id) = 1",
            name="agent_handover_one_target",
        ),
        Index("agent_handover_contacts_agent_idx", "agent_id"),
        Index("agent_handover_contacts_contact_idx", "contact_id"),
        Index(
            "agent_handover_contacts_agent_contact_uq",
            "agent_id",
            "contact_id",
            unique=True,
            postgresql_where=text("contact_id IS NOT NULL"),
        ),
        Index(
            "agent_handover_contacts_agent_user_uq",
            "agent_id",
            "user_id",
            unique=True,
            postgresql_where=text("user_id IS NOT NULL"),
        ),
    )


class CallFlow(Base):
    """One call flow per phone number (spec:
    docs/superpowers/specs/2026-12-01-call-routing-design.md). The graph is
    in :class:`CallFlowNode` and :class:`CallFlowEdge`. ``organization_id``
    carries no FK: organizations live in the website DB.
    """

    __tablename__ = "call_flows"

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, server_default=text("gen_random_uuid()")
    )
    organization_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), nullable=False
    )
    phone_number_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("phone_numbers.id", ondelete="CASCADE"),
        nullable=False,
        unique=True,
    )
    # Node positions for the editor; hail does not read it.
    layout: Mapped[dict] = mapped_column(
        JSONB, server_default=text("'{}'::jsonb"), nullable=False
    )
    show_caller_number: Mapped[bool] = mapped_column(
        Boolean, server_default=text("true"), nullable=False
    )
    recording_enabled: Mapped[bool] = mapped_column(
        Boolean, server_default=text("false"), nullable=False
    )
    language: Mapped[str] = mapped_column(Text, server_default="en", nullable=False)
    version: Mapped[int] = mapped_column(Integer, server_default="1", nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        TS, server_default=text("now()"), nullable=False
    )
    updated_at: Mapped[datetime] = mapped_column(
        TS, server_default=text("now()"), onupdate=func.now(), nullable=False
    )


class CallFlowNode(Base):
    """A step of a call flow: ``start``, ``agent``, ``ring`` or ``end``."""

    __tablename__ = "call_flow_nodes"

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, server_default=text("gen_random_uuid()")
    )
    flow_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("call_flows.id", ondelete="CASCADE"),
        nullable=False,
    )
    # The editor's node id, unique inside the flow.
    key: Mapped[str] = mapped_column(Text, nullable=False)
    kind: Mapped[str] = mapped_column(Text, nullable=False)
    agent_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("agents.id", ondelete="SET NULL"),
        nullable=True,
    )
    ring_seconds: Mapped[int | None] = mapped_column(SmallInteger, nullable=True)
    answer_check: Mapped[str | None] = mapped_column(Text, nullable=True)

    __table_args__ = (
        UniqueConstraint("flow_id", "key", name="call_flow_nodes_flow_key_uq"),
        # Lets an edge point at a node of its own flow only.
        UniqueConstraint("flow_id", "id", name="call_flow_nodes_flow_id_uq"),
        CheckConstraint(
            "kind IN ('start','agent','ring','end')", name="call_flow_nodes_kind_check"
        ),
        CheckConstraint(
            "ring_seconds BETWEEN 10 AND 60",
            name="call_flow_nodes_ring_seconds_check",
        ),
        CheckConstraint(
            "answer_check IN ('press_1','detect')",
            name="call_flow_nodes_answer_check_check",
        ),
        CheckConstraint(
            "(agent_id IS NULL OR kind = 'agent')"
            " AND ((ring_seconds IS NOT NULL AND answer_check IS NOT NULL)"
            " = (kind = 'ring'))"
            " AND ((ring_seconds IS NULL AND answer_check IS NULL)"
            " = (kind <> 'ring'))",
            name="call_flow_nodes_settings_check",
        ),
        Index(
            "call_flow_nodes_one_start",
            "flow_id",
            unique=True,
            postgresql_where=text("kind = 'start'"),
        ),
        Index("call_flow_nodes_agent_idx", "agent_id"),
    )


class CallFlowEdge(Base):
    """A link between two nodes of one flow. One edge of each kind per node."""

    __tablename__ = "call_flow_edges"

    flow_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("call_flows.id", ondelete="CASCADE"),
        nullable=False,
    )
    from_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    to_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    kind: Mapped[str] = mapped_column(Text, nullable=False)

    __table_args__ = (
        PrimaryKeyConstraint("from_id", "kind", name="call_flow_edges_pkey"),
        ForeignKeyConstraint(
            ["flow_id", "from_id"],
            ["call_flow_nodes.flow_id", "call_flow_nodes.id"],
            name="call_flow_edges_from_fk",
            ondelete="CASCADE",
        ),
        ForeignKeyConstraint(
            ["flow_id", "to_id"],
            ["call_flow_nodes.flow_id", "call_flow_nodes.id"],
            name="call_flow_edges_to_fk",
            ondelete="CASCADE",
        ),
        CheckConstraint(
            "kind IN ('next','handover','no_answer','failed')",
            name="call_flow_edges_kind_check",
        ),
        Index("call_flow_edges_to_idx", "to_id"),
    )


class CallFlowTarget(Base):
    """A phone a ``ring`` node dials: a contact or an org member, exactly
    one. ``user_id`` carries no FK, as on :class:`AgentHandoverContact`.
    """

    __tablename__ = "call_flow_targets"

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, server_default=text("gen_random_uuid()")
    )
    node_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("call_flow_nodes.id", ondelete="CASCADE"),
        nullable=False,
    )
    contact_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("contacts.id", ondelete="CASCADE"),
        nullable=True,
    )
    user_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), nullable=True)
    position: Mapped[int] = mapped_column(SmallInteger, nullable=False)

    __table_args__ = (
        CheckConstraint(
            "num_nonnulls(contact_id, user_id) = 1",
            name="call_flow_targets_one_target",
        ),
        Index("call_flow_targets_node_idx", "node_id"),
        Index("call_flow_targets_contact_idx", "contact_id"),
        # A ring step rings each person once.
        Index(
            "call_flow_targets_node_contact_key",
            "node_id",
            "contact_id",
            unique=True,
            postgresql_where=text("contact_id IS NOT NULL"),
        ),
        Index(
            "call_flow_targets_node_user_key",
            "node_id",
            "user_id",
            unique=True,
            postgresql_where=text("user_id IS NOT NULL"),
        ),
    )


class PhoneCheck(Base):
    """Proof a workspace can answer a phone it forwards or hands calls to.

    Only a hash of the code is stored. No route finds a row by its code.
    """

    __tablename__ = "phone_checks"

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, server_default=text("gen_random_uuid()")
    )
    organization_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), nullable=False
    )
    phone_e164: Mapped[str] = mapped_column(Text, nullable=False)
    # The last method used.
    method: Mapped[str] = mapped_column(Text, nullable=False)
    code_hash: Mapped[str | None] = mapped_column(Text, nullable=True)
    code_expires_at: Mapped[datetime | None] = mapped_column(TS, nullable=True)
    code_attempts: Mapped[int] = mapped_column(
        SmallInteger, server_default="0", nullable=False
    )
    send_log: Mapped[list] = mapped_column(
        JSONB, server_default=text("'[]'::jsonb"), nullable=False
    )
    verified_at: Mapped[datetime | None] = mapped_column(TS, nullable=True)
    stopped_at: Mapped[datetime | None] = mapped_column(TS, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        TS, server_default=text("now()"), nullable=False
    )
    updated_at: Mapped[datetime] = mapped_column(
        TS, server_default=text("now()"), onupdate=func.now(), nullable=False
    )

    __table_args__ = (
        UniqueConstraint(
            "organization_id", "phone_e164", name="phone_checks_org_phone_uq"
        ),
        CheckConstraint(
            "method IN ('sms','call','existing')", name="phone_checks_method_check"
        ),
        CheckConstraint(
            r"phone_e164 ~ '^\+[1-9][0-9]{6,14}$'", name="phone_checks_e164_check"
        ),
        # The per-phone code counts filter by phone, across workspaces.
        Index("phone_checks_phone_idx", "phone_e164"),
    )


class FreeCodeSend(Base):
    """One phone check code Hail sent. Every code is free; the rate limits
    on codes count these rows (hailhq.core.free_codes): per phone, per
    workspace, per person and across every workspace, per hour and per day.

    Apart from the rows it counts: ``phone_checks`` keeps one row per
    workspace and phone and goes with its workspace, and a person could
    reset a count by deleting a workspace or leaving it. So ``user_id`` is
    the person who asked (never read through ``members``), and nothing here
    has an FK. Rows past the longest window are dropped as codes are sent.
    A data request about the phone clears ``phone_e164`` (hailhq.core.dsar).
    ``sent_at`` is the send's ``send_log`` time, which ``undo_code``
    matches to drop a send that never went out.
    """

    __tablename__ = "free_code_sends"

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, server_default=text("gen_random_uuid()")
    )
    kind: Mapped[str] = mapped_column(Text, nullable=False)
    organization_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), nullable=False
    )
    user_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True))
    phone_e164: Mapped[str | None] = mapped_column(Text)
    sent_at: Mapped[datetime] = mapped_column(TS, nullable=False)

    __table_args__ = (
        CheckConstraint(
            "kind IN ('trial','number')", name="free_code_sends_kind_check"
        ),
        Index("free_code_sends_org_idx", "organization_id", "sent_at"),
        Index("free_code_sends_user_idx", "user_id", "sent_at"),
        Index("free_code_sends_phone_idx", "phone_e164", "sent_at"),
        Index("free_code_sends_kind_sent_idx", "kind", "sent_at"),
        Index("free_code_sends_sent_idx", "sent_at"),
    )


class WelcomeCall(Base):
    """Hail's one signup welcome call to a new user (hailhq.core.welcome_calls).

    One row per user and one per phone: the unique keys are the "one
    welcome call" rule, so rows are never deleted to allow a second call.
    Only an erasure request or the closed-workspace purge deletes them, and
    never a row whose person opted out: that one keeps its phone.
    ``user_id`` and ``organization_id`` carry no FK: ``users`` and
    ``organizations`` are website-owned. Name, email and workspace are the
    signup form's, for the summary email to Hail's team.
    """

    __tablename__ = "welcome_calls"

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, server_default=text("gen_random_uuid()")
    )
    user_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    organization_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), nullable=False
    )
    phone_e164: Mapped[str] = mapped_column(Text, nullable=False)
    first_name: Mapped[str] = mapped_column(Text, nullable=False)
    workspace_name: Mapped[str] = mapped_column(Text, nullable=False)
    email: Mapped[str] = mapped_column(Text, nullable=False)
    status: Mapped[str] = mapped_column(
        Text, server_default="scheduled", nullable=False
    )
    # When the next dial may start (status 'scheduled').
    due_at: Mapped[datetime] = mapped_column(TS, nullable=False)
    # Dials placed so far.
    attempts: Mapped[int] = mapped_column(
        SmallInteger, server_default="0", nullable=False
    )
    last_call_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("calls.id", ondelete="SET NULL"),
        nullable=True,
    )
    # The person said on the call they do not want calls from Hail.
    opted_out_at: Mapped[datetime | None] = mapped_column(TS, nullable=True)
    # 'welcome' (Hail's own voice agent) or 'sample' (the person's own setup,
    # before they pay). hailhq.core.welcome_calls KINDS.
    kind: Mapped[str] = mapped_column(Text, server_default="welcome", nullable=False)
    # A sample's agent: the workspace's own, built before payment.
    agent_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("agents.id", ondelete="SET NULL"),
        nullable=True,
    )
    # A sample's call steps in ring order (STEPS), and the one now due.
    steps: Mapped[list[str]] = mapped_column(
        ARRAY(Text), server_default=text("'{}'"), nullable=False
    )
    step: Mapped[int] = mapped_column(SmallInteger, server_default="0", nullable=False)
    # A sample's text and email (MESSAGE_STATUSES); null when it sends none.
    text_status: Mapped[str | None] = mapped_column(Text, nullable=True)
    email_status: Mapped[str | None] = mapped_column(Text, nullable=True)
    # When the sample text was claimed: it counts toward the daily cost
    # limit of texts Hail pays for (hailhq.core.sms_trial).
    text_sent_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    # Carrier segments the sample text reserved against that limit.
    text_segments: Mapped[int] = mapped_column(
        SmallInteger, server_default="0", nullable=False
    )
    # When the sample email was claimed.
    email_sent_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    # The person's consent to test texts, ticked on the test run page: the
    # wording's version the website showed, and when Hail got the request.
    text_consent_version: Mapped[str | None] = mapped_column(Text, nullable=True)
    text_consent_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    # "Call me again" restarts of a sample that ended with no answer.
    restarts: Mapped[int] = mapped_column(
        SmallInteger, server_default="0", nullable=False
    )
    # When the current step could first ring: the request, a sample's next
    # step, or a restart. The waits for a proved phone and a free pool line
    # count from here, so a later step never ends at once.
    step_started_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )
    # The summary email: a worker's claim (a lease), then the send.
    summary_claimed_at: Mapped[datetime | None] = mapped_column(TS, nullable=True)
    summary_sent_at: Mapped[datetime | None] = mapped_column(TS, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        TS, server_default=text("now()"), nullable=False
    )
    updated_at: Mapped[datetime] = mapped_column(
        TS, server_default=text("now()"), onupdate=func.now(), nullable=False
    )

    __table_args__ = (
        # One welcome call per user and per phone; one sample per user, per
        # phone and per workspace. Each kind counts on its own.
        Index(
            "welcome_calls_user_id_key",
            "user_id",
            unique=True,
            postgresql_where=text("kind = 'welcome'"),
        ),
        Index(
            "welcome_calls_phone_e164_key",
            "phone_e164",
            unique=True,
            postgresql_where=text("kind = 'welcome'"),
        ),
        Index(
            "welcome_calls_sample_user_key",
            "user_id",
            unique=True,
            postgresql_where=text("kind = 'sample'"),
        ),
        Index(
            "welcome_calls_sample_phone_key",
            "phone_e164",
            unique=True,
            postgresql_where=text("kind = 'sample'"),
        ),
        Index(
            "welcome_calls_sample_org_key",
            "organization_id",
            unique=True,
            postgresql_where=text("kind = 'sample'"),
        ),
        CheckConstraint(
            "kind IN ('welcome','sample')", name="welcome_calls_kind_check"
        ),
        CheckConstraint(
            "steps <@ ARRAY['agent','passed','caller']::text[] "
            "AND cardinality(steps) <= 2",
            name="welcome_calls_steps_check",
        ),
        CheckConstraint("step BETWEEN 0 AND 1", name="welcome_calls_step_check"),
        CheckConstraint(
            "text_status IN ('scheduled','sending','sent','skipped','failed')",
            name="welcome_calls_text_status_check",
        ),
        CheckConstraint(
            "email_status IN ('scheduled','sending','sent','skipped','failed')",
            name="welcome_calls_email_status_check",
        ),
        CheckConstraint(
            "restarts BETWEEN 0 AND 1", name="welcome_calls_restarts_check"
        ),
        # A welcome call is one call from Hail's own agent: nothing else.
        CheckConstraint(
            "kind = 'sample' OR (cardinality(steps) = 0 AND agent_id IS NULL "
            "AND text_status IS NULL AND email_status IS NULL AND restarts = 0 "
            "AND text_consent_version IS NULL)",
            name="welcome_calls_welcome_shape_check",
        ),
        CheckConstraint(
            "(text_consent_version IS NULL) = (text_consent_at IS NULL)",
            name="welcome_calls_text_consent_check",
        ),
        Index("welcome_calls_agent_id_idx", "agent_id"),
        # hailhq.core.welcome_calls STATUSES and MAX_ATTEMPTS
        # (core/tests/test_welcome_calls.py keeps them equal).
        CheckConstraint(
            "status IN ('scheduled','calling','answered','unanswered','refused')",
            name="welcome_calls_status_check",
        ),
        CheckConstraint(
            "attempts BETWEEN 0 AND 2", name="welcome_calls_attempts_check"
        ),
        CheckConstraint(
            r"phone_e164 ~ '^\+[1-9][0-9]{6,14}$'", name="welcome_calls_e164_check"
        ),
        Index(
            "welcome_calls_due_idx",
            "due_at",
            postgresql_where=text("status = 'scheduled'"),
        ),
        Index("welcome_calls_last_call_id_idx", "last_call_id"),
    )


class AgentHttpTool(Base):
    """A customer API the agent may call mid-conversation (``agent_tools.
    http_tool``). Hail sends the model's arguments, signed with the agent's
    ``http_tool_secret_encrypted``, and gives the answer back to the model.
    ``body_mode`` says what the request carries: Hail's envelope, or the
    arguments alone (the query string of a GET).

    ``headers_encrypted`` is one Fernet token (HAIL_PROVIDER_SECRET_KEY) over
    a JSON object of static headers; ``header_names`` is what responses show.
    """

    __tablename__ = "agent_http_tools"

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        primary_key=True,
        server_default=text("gen_random_uuid()"),
    )
    agent_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("agents.id", ondelete="CASCADE"),
        nullable=False,
    )
    position: Mapped[int] = mapped_column(SmallInteger, nullable=False)
    name: Mapped[str] = mapped_column(Text, nullable=False)
    description: Mapped[str] = mapped_column(Text, nullable=False)
    url: Mapped[str] = mapped_column(Text, nullable=False)
    method: Mapped[str] = mapped_column(
        Text, server_default=text("'POST'"), nullable=False
    )
    body_mode: Mapped[str] = mapped_column(
        Text, server_default=text("'envelope'"), nullable=False
    )
    parameters: Mapped[dict] = mapped_column(JSONB, nullable=False)
    headers_encrypted: Mapped[str | None] = mapped_column(Text, nullable=True)
    header_names: Mapped[list[str]] = mapped_column(
        ARRAY(Text), server_default=text("'{}'"), nullable=False
    )
    timeout_seconds: Mapped[int] = mapped_column(SmallInteger, nullable=False)
    wait_message: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        TS, server_default=text("now()"), nullable=False
    )

    __table_args__ = (
        UniqueConstraint("agent_id", "name", name="agent_http_tools_agent_name_uq"),
        CheckConstraint(
            "timeout_seconds BETWEEN 1 AND 10", name="agent_http_tools_timeout_check"
        ),
        CheckConstraint("url LIKE 'https://%'", name="agent_http_tools_https_check"),
        CheckConstraint(
            "method IN ('GET', 'POST', 'PUT', 'PATCH')",
            name="agent_http_tools_method_check",
        ),
        CheckConstraint(
            "body_mode = 'arguments' OR (body_mode = 'envelope' AND method <> 'GET')",
            name="agent_http_tools_body_mode_check",
        ),
    )


class PhoneNumber(Base):
    __tablename__ = "phone_numbers"

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, server_default=text("gen_random_uuid()")
    )
    # Nullable: pool numbers (is_pool=TRUE) have no owner.
    organization_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), nullable=True
    )
    # Uniqueness is partial (see __table_args__): released and failed rows are
    # tombstones (a failed order never owned the number) and must not block re-acquiring a number Twilio later recycles — with a
    # full UNIQUE, that re-acquire would buy the number at the carrier and
    # then 500 on the INSERT, orphaning a paid number (migration 0041).
    e164: Mapped[str] = mapped_column(Text, nullable=False)
    country_code: Mapped[str] = mapped_column(Text, nullable=False)
    number_type: Mapped[str] = mapped_column(Text, nullable=False)
    capabilities: Mapped[list[str]] = mapped_column(
        ARRAY(Text), server_default=text("ARRAY['voice','sms']"), nullable=False
    )
    provider: Mapped[str] = mapped_column(Text, server_default="twilio", nullable=False)
    # NULL until the carrier confirms the order (pending / failed rows).
    provider_resource_id: Mapped[str | None] = mapped_column(Text, nullable=True)
    provisioning_state: Mapped[str] = mapped_column(
        Text, server_default="pending", nullable=False
    )
    provisioning_metadata: Mapped[dict] = mapped_column(
        JSONB, server_default=text("'{}'::jsonb"), nullable=False
    )
    messaging_service_sid: Mapped[str | None] = mapped_column(Text, nullable=True)
    # The US SMS registration (carrier_verifications, purpose='sms') whose
    # campaign holds this number. US-to-US texts need it approved.
    sms_registration_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey(
            "carrier_verifications.id",
            ondelete="SET NULL",
            use_alter=True,
            name="phone_numbers_sms_registration_id_fkey",
        ),
        nullable=True,
    )
    acquired_at: Mapped[datetime | None] = mapped_column(TS, nullable=True)
    released_at: Mapped[datetime | None] = mapped_column(TS, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        TS, server_default=text("now()"), nullable=False
    )
    updated_at: Mapped[datetime] = mapped_column(
        TS, server_default=text("now()"), nullable=False
    )
    # Pool fields — TRUE iff this number is shared across orgs; reserved_call_id
    # is the single source of truth for "currently in use".
    is_pool: Mapped[bool] = mapped_column(
        Boolean, server_default=text("FALSE"), nullable=False
    )
    # Pool numbers only. NULL: the shared call pool. 'sms_trial': sends US
    # trial texts only (hailhq.core.sms_trial), never claimed for a call.
    pool_purpose: Mapped[str | None] = mapped_column(Text, nullable=True)
    # use_alter=True so the circular FK (calls.from_number_id ↔
    # phone_numbers.reserved_call_id) can be created/dropped via ALTER TABLE
    # rather than inline — required for Base.metadata.create_all/drop_all in
    # tests, and harmless in production where the migration creates the FK
    # explicitly.
    reserved_call_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey(
            "calls.id",
            ondelete="SET NULL",
            use_alter=True,
            name="phone_numbers_reserved_call_id_fkey",
        ),
        nullable=True,
    )
    # Who answers. NULL = calls ring out / texts only reach webhooks.
    voice_agent_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("agents.id", ondelete="SET NULL"),
        nullable=True,
    )
    sms_agent_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("agents.id", ondelete="SET NULL"),
        nullable=True,
    )
    # Set while the number is on its carrier's LiveKit inbound trunk and
    # attached for inbound at the carrier (hailhq.core.inbound_routing).
    inbound_registered_at: Mapped[datetime | None] = mapped_column(TS, nullable=True)
    # Set exactly when ``provider = 'pbx'``: the customer's PBX connection
    # this number arrives through.
    sip_connection_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("sip_connections.id", ondelete="RESTRICT"),
        nullable=True,
    )

    @classmethod
    def answered_by(cls, agent_id: uuid.UUID):
        """SQL: the number's calls or texts go to ``agent_id``."""
        return or_(cls.voice_agent_id == agent_id, cls.sms_agent_id == agent_id)

    __table_args__ = (
        CheckConstraint(
            "number_type IN ('local','mobile','toll_free','national')",
            name="phone_numbers_number_type_check",
        ),
        CheckConstraint(
            "provisioning_state IN ('pending','active','failed','released','unverified')",
            name="phone_numbers_state_check",
        ),
        CheckConstraint(
            "(provider = 'pbx') = (sip_connection_id IS NOT NULL)",
            name="phone_numbers_pbx_connection_check",
        ),
        Index(
            "phone_numbers_sip_connection_idx",
            "sip_connection_id",
            postgresql_where=text("sip_connection_id IS NOT NULL"),
        ),
        CheckConstraint(
            "(is_pool = TRUE AND organization_id IS NULL)"
            " OR (is_pool = FALSE AND organization_id IS NOT NULL)",
            name="phone_numbers_pool_owner_xor",
        ),
        CheckConstraint(
            "pool_purpose IS NULL OR (pool_purpose = 'sms_trial' AND is_pool"
            " AND reserved_call_id IS NULL AND number_type = 'toll_free')",
            name="phone_numbers_pool_purpose_check",
        ),
        Index(
            "phone_numbers_e164_live_uniq",
            "e164",
            unique=True,
            postgresql_where=text("provisioning_state NOT IN ('released', 'failed')"),
        ),
    )

    @property
    def is_dedicated(self) -> bool:
        """A dedicated number is org-owned — the inverse of a shared pool number.

        Exposed under this friendlier name for API responses; reading it (rather
        than an inverting alias on the schema) keeps ``PhoneNumberResponse``
        round-trippable through ``model_dump``/``model_validate``.
        """
        return not self.is_pool

    @property
    def inbound_registered(self) -> bool:
        """Read by ``PhoneNumberResponse``: on the LiveKit inbound trunk and
        attached at the carrier (``inbound_routing.register``)."""
        return self.inbound_registered_at is not None

    @property
    def source(self) -> str:
        """Read by ``PhoneNumberResponse``: ``connected`` for a number on the
        customer's own phone system, ``purchased`` for one bought at a
        carrier."""
        return "connected" if self.provider == "pbx" else "purchased"

    @property
    def subject_type(self) -> str | None:
        """Read by ``PhoneNumberResponse``: subject type of the verification
        the purchase used, from the stored offer. None when none was used."""
        offer = (self.provisioning_metadata or {}).get("offer") or {}
        return offer.get("subject_type")

    @property
    def verification_id(self) -> str | None:
        """Read by ``PhoneNumberResponse``: Hail's id of the verification the
        purchase used (``verification_row_id`` in the stored offer; the
        offer's ``verification_id`` is the carrier's own id)."""
        offer = (self.provisioning_metadata or {}).get("offer") or {}
        return offer.get("verification_row_id")

    @property
    def subject_name(self) -> str | None:
        """Read by ``PhoneNumberResponse``: name on the verification the
        purchase used, from the stored offer."""
        offer = (self.provisioning_metadata or {}).get("offer") or {}
        return offer.get("subject_name")


class IntegrationConnection(Base):
    """A workspace's sign-in to one of its own tools, kept in
    Nango (``hailhq.core.integrations``). Hail stores only Nango's ids and
    the account name; the credentials stay in Nango. At most one per
    workspace and tool. ``organization_id`` carries no FK: organizations
    lives in the website DB.
    """

    __tablename__ = "integration_connections"

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, server_default=text("gen_random_uuid()")
    )
    organization_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), nullable=False
    )
    provider: Mapped[str] = mapped_column(Text, nullable=False)
    auth_method: Mapped[str] = mapped_column(Text, nullable=False)
    # Nango's integration id (unique key) and connection id.
    nango_integration: Mapped[str] = mapped_column(Text, nullable=False)
    nango_connection_id: Mapped[str] = mapped_column(Text, nullable=False)
    # The tool's account, as the customer knows it (a subdomain or an
    # email address).
    account: Mapped[str] = mapped_column(Text, nullable=False)
    # The tool's own id for that account, for a tool whose sign-in can cover
    # several (``catalog.Integration.many_accounts``). NULL there: none
    # picked yet, so its tools do not run.
    account_id: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(
        TS, server_default=text("now()"), nullable=False
    )
    updated_at: Mapped[datetime] = mapped_column(
        TS, server_default=text("now()"), nullable=False
    )

    __table_args__ = (
        UniqueConstraint(
            "organization_id",
            "provider",
            name="integration_connections_org_provider_uq",
        ),
        UniqueConstraint(
            "nango_integration",
            "nango_connection_id",
            name="integration_connections_nango_uq",
        ),
        CheckConstraint(
            "provider IN ('zendesk', 'google_calendar', 'outlook_calendar', "
            "'highlevel')",
            name="integration_connections_provider_check",
        ),
        CheckConstraint(
            "auth_method IN ('oauth', 'api_token')",
            name="integration_connections_auth_method_check",
        ),
        CheckConstraint(
            "account_id <> ''", name="integration_connections_account_id_check"
        ),
    )


class SipConnection(Base):
    """A customer's phone system (PBX) connected to Hail.

    Holds the credentials Hail's inbound trunk asks the PBX for, and where
    Hail dials the PBX for outbound calls and handovers. Both passwords are
    Fernet tokens under ``HAIL_PROVIDER_SECRET_KEY`` (``str``, as
    ``OrgProviderConfig.encrypted_api_key``). ``organization_id`` carries no
    FK: organizations lives in the website DB.
    """

    __tablename__ = "sip_connections"

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, server_default=text("gen_random_uuid()")
    )
    organization_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), nullable=False
    )
    label: Mapped[str] = mapped_column(Text, nullable=False)
    inbound_username: Mapped[str] = mapped_column(Text, nullable=False)
    # None once the connection is deleted.
    encrypted_inbound_password: Mapped[str | None] = mapped_column(Text, nullable=True)
    # NULL: answer only, Hail never dials this PBX.
    pbx_host: Mapped[str | None] = mapped_column(Text, nullable=True)
    pbx_port: Mapped[int] = mapped_column(
        Integer, server_default=text("5060"), nullable=False
    )
    pbx_transport: Mapped[str] = mapped_column(
        Text, server_default="auto", nullable=False
    )
    pbx_username: Mapped[str | None] = mapped_column(Text, nullable=True)
    encrypted_pbx_password: Mapped[str | None] = mapped_column(Text, nullable=True)
    # Optional phone system country, tried first to read callers
    # (inbound_calls._caller_of); NULL: the called number's country.
    default_region: Mapped[str | None] = mapped_column(Text, nullable=True)
    livekit_inbound_trunk_id: Mapped[str | None] = mapped_column(Text, nullable=True)
    livekit_outbound_trunk_id: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        TS, server_default=text("now()"), nullable=False
    )
    updated_at: Mapped[datetime] = mapped_column(
        TS, server_default=text("now()"), onupdate=func.now(), nullable=False
    )
    deleted_at: Mapped[datetime | None] = mapped_column(TS, nullable=True)

    __table_args__ = (
        CheckConstraint(
            "char_length(label) BETWEEN 1 AND 80", name="sip_connections_label_len"
        ),
        CheckConstraint(
            "pbx_transport IN ('auto','udp','tcp','tls')",
            name="sip_connections_transport_check",
        ),
        CheckConstraint(
            "pbx_port BETWEEN 1 AND 65535", name="sip_connections_port_check"
        ),
        UniqueConstraint(
            "inbound_username", name="sip_connections_inbound_username_key"
        ),
        Index(
            "sip_connections_org_idx",
            "organization_id",
            postgresql_where=text("deleted_at IS NULL"),
        ),
    )


class Call(Base):
    __tablename__ = "calls"

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, server_default=text("gen_random_uuid()")
    )
    organization_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), nullable=False
    )
    # Outbound: the org (or pool) number Hail dialed from. NULL on inbound
    # rows, where the caller has no PhoneNumber row.
    from_number_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("phone_numbers.id"), nullable=True
    )
    # Inbound: the org number that was dialed. NULL on outbound rows.
    to_number_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("phone_numbers.id"), nullable=True
    )
    # The agent that answered (inbound) or was placed with (outbound).
    agent_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("agents.id", ondelete="SET NULL"),
        nullable=True,
    )
    from_e164: Mapped[str | None] = mapped_column(Text, nullable=True)
    to_e164: Mapped[str | None] = mapped_column(Text, nullable=True)
    transport: Mapped[str] = mapped_column(Text, server_default="phone", nullable=False)
    direction: Mapped[str] = mapped_column(
        Text, server_default="outbound", nullable=False
    )
    status: Mapped[str] = mapped_column(Text, server_default="queued", nullable=False)
    # Backed by the `call_end_reason` Postgres ENUM. See
    # hailhq.core.call_end_reasons for the canonical value list. Stays
    # nullable because non-terminal rows have no reason yet; the DB CHECK
    # added in migration 0003 enforces non-null for terminal statuses.
    end_reason: Mapped[str | None] = mapped_column(CallEndReasonDB, nullable=True)
    provider: Mapped[str] = mapped_column(Text, server_default="twilio", nullable=False)
    provider_call_sid: Mapped[str | None] = mapped_column(
        Text, unique=True, nullable=True
    )
    livekit_room: Mapped[str | None] = mapped_column(Text, nullable=True)
    voice_config: Mapped[dict] = mapped_column(JSONB, nullable=False)
    # Snapshot of the effective max-call-duration at insert time. Pool-number
    # sweeper backstop uses this (now() > requested_at + max_duration + grace);
    # snapshotting prevents a runtime config tweak from retroactively shortening
    # a live call's reservation window. Nullable for back-compat with pre-0002 rows.
    max_duration_seconds: Mapped[int | None] = mapped_column(Integer, nullable=True)
    initial_prompt: Mapped[str | None] = mapped_column(Text, nullable=True)
    transcript: Mapped[dict | None] = mapped_column(JSONB, nullable=True)
    recording_s3_key: Mapped[str | None] = mapped_column(Text, nullable=True)
    recording_duration_ms: Mapped[int | None] = mapped_column(Integer, nullable=True)
    cost_cents: Mapped[int | None] = mapped_column(Integer, nullable=True)
    requested_at: Mapped[datetime] = mapped_column(
        TS, server_default=text("now()"), nullable=False
    )
    started_at: Mapped[datetime | None] = mapped_column(TS, nullable=True)
    answered_at: Mapped[datetime | None] = mapped_column(TS, nullable=True)
    ended_at: Mapped[datetime | None] = mapped_column(TS, nullable=True)
    metadata_: Mapped[dict] = mapped_column(
        "metadata", JSONB, server_default=text("'{}'::jsonb"), nullable=False
    )
    created_at: Mapped[datetime] = mapped_column(
        TS, server_default=text("now()"), nullable=False
    )
    updated_at: Mapped[datetime] = mapped_column(
        TS, server_default=text("now()"), nullable=False
    )

    __table_args__ = (
        # Mirrors migration 0003 — every terminal row must carry an
        # end_reason. Defined here too so Base.metadata.create_all (tests)
        # produces the same shape as the alembic-managed schema.
        CheckConstraint(
            "status NOT IN ("
            + ",".join(f"'{s}'" for s in sorted(TERMINAL_CALL_STATUSES))
            + ") OR end_reason IS NOT NULL",
            name="calls_end_reason_when_terminal",
        ),
        CheckConstraint(
            "(transport = 'browser' AND from_number_id IS NULL AND to_number_id IS NULL "
            "AND from_e164 IS NULL AND to_e164 IS NULL) OR "
            "(transport = 'phone' AND from_e164 IS NOT NULL AND to_e164 IS NOT NULL AND "
            "((direction = 'outbound' AND from_number_id IS NOT NULL)"
            " OR (direction = 'inbound' AND to_number_id IS NOT NULL)))",
            name="calls_number_for_direction",
        ),
        CheckConstraint(
            "transport IN ('phone', 'browser')", name="calls_transport_check"
        ),
        Index("calls_thread_from_idx", "organization_id", "agent_id", "from_e164"),
        Index("calls_thread_to_idx", "organization_id", "agent_id", "to_e164"),
        # Counts free trial calls to a phone across workspaces
        # (hailhq.core.call_trial); mirrors the migration so
        # Base.metadata.create_all (tests) builds the same index.
        Index(
            "calls_trial_to_idx",
            "to_e164",
            postgresql_where=text("metadata ? 'call_trial'"),
        ),
        # The calls whose transcript is still to be cleared
        # (hailhq.core.transcripts), by the days each carries, then by its
        # end: the sweep reads one choice at a time and stops at the calls
        # whose days have passed. Mirrors migration 0132.
        Index(
            "calls_transcript_due_idx",
            text("(metadata -> 'transcript_retention_days')"),
            "ended_at",
            postgresql_where=text(
                "metadata ? 'transcript_retention_days' "
                "AND NOT (metadata ? 'transcript_erased_at')"
            ),
        ),
    )

    @property
    def failure_message(self) -> str | None:
        return call_failure_message(self.status, self.metadata_ or {}, self.end_reason)

    @property
    def recording_enabled(self) -> bool:
        return (self.metadata_ or {}).get("recording_enabled") is True

    @property
    def recording_status(self) -> str:
        value = (self.metadata_ or {}).get("recording_status")
        return value if isinstance(value, str) else "disabled"

    @property
    def caller_hidden_reason(self) -> str | None:
        return caller_hidden_reason(self.direction, self.metadata_)


class CallBalanceHold(Base):
    """Money a live call sets aside from the balance (migration 0079). One
    row per call; the amount and the end time only grow. See
    hailhq.core.call_allowance."""

    __tablename__ = "call_balance_holds"

    call_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("calls.id", ondelete="CASCADE"), primary_key=True
    )
    cents: Mapped[Decimal] = mapped_column(Numeric(14, 1), nullable=False)
    hold_until: Mapped[datetime] = mapped_column(TS, nullable=False)
    # The highest prices held for the call: once it ends, the hold counts
    # its real minutes at these (hailhq.core.call_allowance). NULL: a line
    # ran at a price Hail does not know, so the full hold counts.
    cents_per_minute: Mapped[Decimal | None] = mapped_column(Numeric)
    cents_per_call: Mapped[Decimal | None] = mapped_column(Numeric)
    # Handover dials approved for the call; each may bill the second line.
    dials: Mapped[int] = mapped_column(Integer, server_default="0", nullable=False)
    # Plan minutes the call sets aside from the workspace's plan
    # (hailhq.core.plans). 0 when the plan pays for none of it.
    plan_minutes: Mapped[Decimal] = mapped_column(
        Numeric(14, 3), server_default="0", nullable=False
    )
    created_at: Mapped[datetime] = mapped_column(
        TS, server_default=text("now()"), nullable=False
    )

    __table_args__ = (
        CheckConstraint("cents >= 0", name="call_balance_holds_cents_check"),
        CheckConstraint("dials >= 0", name="call_balance_holds_dials_check"),
        CheckConstraint(
            "plan_minutes >= 0", name="call_balance_holds_plan_minutes_check"
        ),
        CheckConstraint(
            "cents_per_minute >= 0 AND cents_per_call >= 0"
            " AND (cents_per_minute IS NULL) = (cents_per_call IS NULL)",
            name="call_balance_holds_prices_check",
        ),
        Index("call_balance_holds_until_idx", "hold_until"),
    )


class CallEvent(Base):
    __tablename__ = "call_events"
    __table_args__ = (
        # One call.summarized marker per call (hailhq.core.call_analysis).
        Index(
            "call_events_summarized_uniq",
            "call_id",
            unique=True,
            postgresql_where=text("kind = 'summarized'"),
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, server_default=text("gen_random_uuid()")
    )
    call_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("calls.id", ondelete="CASCADE"), nullable=False
    )
    kind: Mapped[str] = mapped_column(Text, nullable=False)
    payload: Mapped[dict] = mapped_column(JSONB, nullable=False)
    occurred_at: Mapped[datetime] = mapped_column(
        TS, server_default=text("now()"), nullable=False
    )


class CallLeg(Base):
    """One carrier leg of a call, and what the carrier charged for it.

    A call has one leg per phone line it used: the caller's (or the person
    Hail dialed), plus one per handover dial. The voicebot writes the rows
    when the call ends; ``hailhq.core.call_legs.fetch_leg_costs`` fills in
    the cost from the carrier's call record later. Internal only: carrier
    costs never reach a customer API.

    ``cost_status``: ``pending`` until the carrier's record is read,
    ``found`` with the cost, or ``missing`` when no record turned up within
    ``call_legs.GIVE_UP_AFTER``.
    """

    __tablename__ = "call_legs"

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, server_default=text("gen_random_uuid()")
    )
    call_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("calls.id", ondelete="CASCADE"), nullable=False
    )
    # ``call``: the caller's leg, or the person Hail dialed. ``handover``:
    # a leg the agent dialed to hand the call to a person.
    role: Mapped[str] = mapped_column(Text, nullable=False)
    provider: Mapped[str] = mapped_column(Text, nullable=False)
    # Seen from the carrier: ``inbound`` reached Hail, ``outbound`` Hail placed.
    direction: Mapped[str] = mapped_column(Text, nullable=False)
    # The trunk provider's SIP Call-ID (LiveKit ``sip.callIDFull``).
    sip_call_id: Mapped[str | None] = mapped_column(Text, nullable=True)
    # Twilio's CallSid (LiveKit ``sip.twilio.callSid``); NULL elsewhere.
    carrier_call_id: Mapped[str | None] = mapped_column(Text, nullable=True)
    to_e164: Mapped[str | None] = mapped_column(Text, nullable=True)
    # Joined: the leg entered the LiveKit room (an outbound leg joins while
    # it rings). Answered: NULL for a leg nobody picked up.
    joined_at: Mapped[datetime] = mapped_column(TS, nullable=False)
    answered_at: Mapped[datetime | None] = mapped_column(TS, nullable=True)
    left_at: Mapped[datetime | None] = mapped_column(TS, nullable=True)
    cost_status: Mapped[str] = mapped_column(
        Text, server_default="pending", nullable=False
    )
    cost_usd: Mapped[Decimal | None] = mapped_column(Numeric(14, 6), nullable=True)
    billed_seconds: Mapped[int | None] = mapped_column(Integer, nullable=True)
    usd_per_minute: Mapped[Decimal | None] = mapped_column(
        Numeric(14, 6), nullable=True
    )
    cost_checked_at: Mapped[datetime | None] = mapped_column(TS, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        TS, server_default=text("now()"), nullable=False
    )

    __table_args__ = (
        CheckConstraint(
            "role IN ('call','handover','forward')", name="call_legs_role_check"
        ),
        CheckConstraint(
            "direction IN ('inbound','outbound')", name="call_legs_direction_check"
        ),
        CheckConstraint(
            "provider IN ('twilio','telnyx','didww','pbx')",
            name="call_legs_provider_check",
        ),
        CheckConstraint(
            "cost_status IN ('pending','found','missing')",
            name="call_legs_cost_status_check",
        ),
        CheckConstraint(
            "(cost_status = 'found') = (cost_usd IS NOT NULL)",
            name="call_legs_cost_when_found",
        ),
        Index(
            "call_legs_call_sip_uq",
            "call_id",
            "sip_call_id",
            unique=True,
            postgresql_where=text("sip_call_id IS NOT NULL"),
        ),
        Index(
            "call_legs_pending_idx",
            text("cost_checked_at NULLS FIRST"),
            "joined_at",
            postgresql_where=text("cost_status = 'pending'"),
        ),
        # The loop check before each forward dial looks up open forward
        # legs by phone.
        Index(
            "call_legs_live_forward_idx",
            "to_e164",
            postgresql_where=text("role = 'forward' AND left_at IS NULL"),
        ),
    )


class Sms(Base):
    __tablename__ = "sms"

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, server_default=text("gen_random_uuid()")
    )
    organization_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), nullable=False
    )
    from_number_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("phone_numbers.id"), nullable=True
    )
    to_number_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("phone_numbers.id"), nullable=True
    )
    from_e164: Mapped[str] = mapped_column(Text, nullable=False)
    to_e164: Mapped[str] = mapped_column(Text, nullable=False)
    direction: Mapped[str] = mapped_column(
        Text, server_default="outbound", nullable=False
    )
    status: Mapped[str] = mapped_column(Text, server_default="queued", nullable=False)
    body: Mapped[str] = mapped_column(Text, nullable=False)
    provider: Mapped[str] = mapped_column(Text, server_default="twilio", nullable=False)
    provider_message_sid: Mapped[str | None] = mapped_column(
        Text, unique=True, nullable=True
    )
    segment_count: Mapped[int] = mapped_column(
        Integer, server_default="1", nullable=False
    )
    error_code: Mapped[str | None] = mapped_column(Text, nullable=True)
    requested_at: Mapped[datetime] = mapped_column(
        TS, server_default=text("now()"), nullable=False
    )
    sent_at: Mapped[datetime | None] = mapped_column(TS, nullable=True)
    metadata_: Mapped[dict] = mapped_column(
        "metadata", JSONB, server_default=text("'{}'::jsonb"), nullable=False
    )

    @property
    def failure_reason(self) -> str | None:
        return sms_failure_reason(self.provider, self.error_code)

    @property
    def failure_message(self) -> str | None:
        return sms_failure_message(self.provider, self.error_code)

    created_at: Mapped[datetime] = mapped_column(
        TS, server_default=text("now()"), nullable=False
    )

    # The agent this text belongs to: the number's text agent on inbound rows,
    # the agent that wrote it on outbound rows. NULL when no agent is involved.
    agent_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("agents.id", ondelete="SET NULL"),
        nullable=True,
    )
    # Inbound rows routed to a text agent:
    # pending | processing | done | skipped | failed.
    agent_reply_state: Mapped[str | None] = mapped_column(Text, nullable=True)
    # Claims so far. A claim counts even if the worker crashed, so a text that
    # kills its worker is retried a bounded number of times.
    agent_reply_attempts: Mapped[int] = mapped_column(
        Integer, server_default=text("0"), nullable=False
    )
    # pending: do not claim before this time (retry backoff; NULL = now).
    # processing: the lease; past it the claim is dead and the row is reclaimed.
    agent_reply_available_at: Mapped[datetime | None] = mapped_column(TS, nullable=True)

    __table_args__ = (
        CheckConstraint(
            "direction IN ('outbound','inbound')",
            name="sms_direction_check",
        ),
        CheckConstraint(
            "agent_reply_state IS NULL OR agent_reply_state IN "
            "('pending','processing','done','skipped','failed')",
            name="sms_agent_reply_state_check",
        ),
        CheckConstraint(
            "status IN ('queued','sent','delivered','failed','undelivered','received')",
            name="sms_status_check",
        ),
        Index(
            "sms_thread_from_idx",
            "organization_id",
            "agent_id",
            "from_e164",
            "requested_at",
        ),
        Index(
            "sms_thread_to_idx",
            "organization_id",
            "agent_id",
            "to_e164",
            "requested_at",
        ),
        # Counts a workspace's trial texts; mirrors the migration so
        # Base.metadata.create_all (tests) builds the same index.
        Index(
            "sms_trial_org_idx",
            "organization_id",
            postgresql_where=text("metadata ? 'sms_trial'"),
        ),
    )


class SmsEvent(Base):
    """Append-only SMS lifecycle event (mirrors CallEvent/EmailEvent).

    ``organization_id`` is denormalized from the parent sms row so the
    org-wide ``GET /events`` stream filters without a join. The
    (sms_id, kind, occurred_at) unique constraint is sized for the
    planned Twilio status-callback ingest (at-least-once redelivery,
    same absorption strategy as ``EmailEvent``).
    """

    __tablename__ = "sms_events"

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, server_default=text("gen_random_uuid()")
    )
    sms_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("sms.id", ondelete="CASCADE"), nullable=False
    )
    organization_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), nullable=False
    )
    kind: Mapped[str] = mapped_column(Text, nullable=False)
    payload: Mapped[dict] = mapped_column(JSONB, nullable=False)
    occurred_at: Mapped[datetime] = mapped_column(
        TS, server_default=text("now()"), nullable=False
    )
    created_at: Mapped[datetime] = mapped_column(
        TS, server_default=text("now()"), nullable=False
    )

    __table_args__ = (
        UniqueConstraint("sms_id", "kind", "occurred_at", name="sms_events_dedup_uq"),
        Index("sms_events_sms_occurred_idx", "sms_id", "occurred_at"),
        Index(
            "sms_events_org_occurred_kind_idx",
            "organization_id",
            "occurred_at",
            "kind",
        ),
    )


class SmsSenderIdentity(Base):
    """One row per org with a custom Sender ID set. With no row, the org's
    texts go out from one of its own numbers: Hail's own name ("HAIL") is
    only for phone check codes. Keyed by
    organization_id with no FK, matching OrgClosure's convention (hail's
    DB doesn't own the Organization table)."""

    __tablename__ = "sms_sender_identities"

    organization_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True
    )
    custom_sender_id: Mapped[str] = mapped_column(Text, nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        TS, server_default=text("now()"), nullable=False
    )
    updated_at: Mapped[datetime] = mapped_column(
        TS, server_default=text("now()"), nullable=False
    )


class SmsTrialPhone(Base):
    """The one phone a workspace proved to receive trial texts.

    ``organization_id`` has no FK, matching SmsSenderIdentity (hail's DB does
    not own the Organization table). The code is stored hashed. A phone can be
    pending in many workspaces but verified in only one.

    A verified workspace that asks for a code to a new phone keeps
    ``phone_e164`` verified and stores the new one in ``pending_phone_e164``;
    the confirm moves it into ``phone_e164``.
    """

    __tablename__ = "sms_trial_phones"

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, server_default=text("gen_random_uuid()")
    )
    organization_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), nullable=False
    )
    phone_e164: Mapped[str] = mapped_column(Text, nullable=False)
    # The phone the open code went to, while ``phone_e164`` stays verified.
    pending_phone_e164: Mapped[str | None] = mapped_column(Text)
    status: Mapped[str] = mapped_column(
        Text, server_default=text("'pending'"), nullable=False
    )
    code_hash: Mapped[str | None] = mapped_column(Text)
    code_expires_at: Mapped[datetime | None] = mapped_column(TS)
    code_attempts: Mapped[int] = mapped_column(
        Integer, server_default=text("0"), nullable=False
    )
    # One {"phone", "at"} entry per code text, pruned to the last 24 hours. A
    # new phone beside a verified one adds its "consent", which moves to the
    # consent columns when that phone confirms.
    # Kept per phone so switching phones cannot reset a phone's send count.
    code_send_log: Mapped[list] = mapped_column(
        JSONB, server_default=text("'[]'::jsonb"), nullable=False
    )
    consent_version: Mapped[str] = mapped_column(Text, nullable=False)
    consent_at: Mapped[datetime] = mapped_column(TS, nullable=False)
    consent_user_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True))
    verified_at: Mapped[datetime | None] = mapped_column(TS)
    created_at: Mapped[datetime] = mapped_column(
        TS, server_default=text("now()"), nullable=False
    )
    updated_at: Mapped[datetime] = mapped_column(
        TS, server_default=text("now()"), nullable=False
    )

    __table_args__ = (
        UniqueConstraint("organization_id", name="sms_trial_phones_org_uq"),
        CheckConstraint(
            "status IN ('pending','verified')",
            name="sms_trial_phones_status_check",
        ),
        CheckConstraint(
            r"phone_e164 ~ '^\+[1-9][0-9]{6,14}$'",
            name="sms_trial_phones_phone_e164_check",
        ),
        CheckConstraint(
            r"pending_phone_e164 ~ '^\+[1-9][0-9]{6,14}$'",
            name="sms_trial_phones_pending_phone_e164_check",
        ),
        Index(
            "sms_trial_phones_verified_phone_uq",
            "phone_e164",
            unique=True,
            postgresql_where=text("status = 'verified'"),
        ),
        # Narrows the per-phone code count to rows holding that phone.
        Index(
            "sms_trial_phones_code_send_log_idx",
            "code_send_log",
            postgresql_using="gin",
            postgresql_ops={"code_send_log": "jsonb_path_ops"},
        ),
    )


class EmailEvent(Base):
    """Append-only email lifecycle event (mirrors CallEvent).

    ``organization_id`` is denormalized from the parent email so stats
    queries aggregate without a join. The (email_id, kind, occurred_at)
    unique constraint absorbs SNS at-least-once redelivery — inserts use
    ON CONFLICT DO NOTHING and skip fanout when nothing was inserted.
    """

    __tablename__ = "email_events"

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, server_default=text("gen_random_uuid()")
    )
    email_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("emails.id", ondelete="CASCADE"), nullable=False
    )
    organization_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), nullable=False
    )
    kind: Mapped[str] = mapped_column(Text, nullable=False)
    payload: Mapped[dict] = mapped_column(JSONB, nullable=False)
    occurred_at: Mapped[datetime] = mapped_column(TS, nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        TS, server_default=text("now()"), nullable=False
    )

    __table_args__ = (
        # Tradeoff: two distinct events sharing (email_id, kind, occurred_at)
        # — e.g. two clicks in the same millisecond — collapse to one row.
        # Accepted because absorbing SNS at-least-once redelivery matters more.
        UniqueConstraint(
            "email_id", "kind", "occurred_at", name="email_events_dedup_uq"
        ),
        Index("email_events_email_occurred_idx", "email_id", "occurred_at"),
        Index(
            "email_events_org_occurred_kind_idx",
            "organization_id",
            "occurred_at",
            "kind",
        ),
    )


class IdempotencyKey(Base):
    __tablename__ = "idempotency_keys"

    key: Mapped[str] = mapped_column(Text, primary_key=True)
    organization_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), nullable=False
    )
    request_hash: Mapped[str] = mapped_column(Text, nullable=False)
    response_status: Mapped[int] = mapped_column(Integer, nullable=False)
    response_body: Mapped[dict] = mapped_column(JSONB, nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        TS, server_default=text("now()"), nullable=False
    )
    expires_at: Mapped[datetime] = mapped_column(TS, nullable=False)


class EmailDomain(Base):
    """A sending-domain identity registered with the email provider.

    Two flavors of row:

    * ``kind = 'hail_mail'`` — a per-org sending address of the form
      ``<local_prefix_workspace>+<local_prefix_name>@<HAIL_MAIL_BASE_DOMAIN>``
      (e.g. ``acme+amber@mail.hail.so``), or the bare
      ``<local_prefix_workspace>@<HAIL_MAIL_BASE_DOMAIN>`` when
      ``local_prefix_name`` is NULL. The two prefix columns are the
      source of truth; ``domain`` is the computed full address kept in
      sync at write time. The parent base domain is pre-verified by the
      operator out-of-band, so these rows land at ``verified`` immediately
      and ``dns_records`` stays empty. ``local_prefix_workspace`` names the
      workspace and is the mailbox; ``local_prefix_name`` is an optional
      free name inside the workspace (an alias): inbound mail routes on the
      workspace prefix alone.
    * ``kind = 'custom'`` — a tenant-controlled bare DNS name (e.g.
      ``acme.com``). The prefix columns are both NULL.
      ``verification_status`` starts at ``pending`` and ``dns_records``
      carries the three CNAMEs the tenant must publish before SES will
      flip the identity to ``verified``.

    Dual-purpose ``domain`` column (intentional for v1):

    * For ``custom`` rows it's the bare DNS identity SES verifies.
    * For ``hail_mail`` rows it's the full ``<workspace>[+<name>]@<base>``
      address used as the wire ``From:``.

    A future refactor could split into ``dns_domain`` (always the
    registrable parent) + an optional ``local_part`` so the columns
    don't mean different things per ``kind``. For v1 the denormalized
    materialization is the right trade — it keeps the unique constraint
    ``(organization_id, domain)`` working for both flavors with one
    index and lets the API serialize the visible address from a single
    column.
    """

    __tablename__ = "email_domains"

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, server_default=text("gen_random_uuid()")
    )
    organization_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), nullable=False
    )
    kind: Mapped[str] = mapped_column(Text, nullable=False)
    domain: Mapped[str] = mapped_column(Text, nullable=False)
    # Both NULL for kind='custom'. kind='hail_mail' needs the workspace
    # prefix; a NULL name prefix means the bare address. The
    # full sending address (`domain`) is computed from these at write time
    # and kept in sync — these two are the source of truth, `domain` is the
    # convenience materialization other callers can read without re-parsing.
    local_prefix_workspace: Mapped[str | None] = mapped_column(Text, nullable=True)
    local_prefix_name: Mapped[str | None] = mapped_column(Text, nullable=True)
    verification_status: Mapped[str] = mapped_column(
        Text, server_default="pending", nullable=False
    )
    # JSON array of {name, value, type, priority} entries (DKIM CNAMEs + the
    # custom MAIL FROM MX/SPF) — surfaced in the response so the tenant can
    # paste them straight into their DNS console.
    dns_records: Mapped[list[dict]] = mapped_column(
        "dns_records",
        JSONB,
        server_default=text("'[]'::jsonb"),
        nullable=False,
    )
    mail_from_domain: Mapped[str | None] = mapped_column(Text, nullable=True)
    # SES MAIL FROM verification status (pending/verified/failed); NULL until a
    # custom MAIL FROM is configured. Secondary to verification_status.
    mail_from_status: Mapped[str | None] = mapped_column(Text, nullable=True)
    provider: Mapped[str] = mapped_column(Text, server_default="ses", nullable=False)
    provider_resource_id: Mapped[str | None] = mapped_column(Text, nullable=True)
    verified_at: Mapped[datetime | None] = mapped_column(TS, nullable=True)
    # Send switch. False means this identity must not send at all: it is
    # skipped by verified_senders (so from-less sends fall back to hail-mail
    # or resolveSender's remaining cases), and a send that names it
    # explicitly is refused with 422. Hail-mail rows may not be switched off
    # (see email_domains_sends_enabled_check) — they are the fallback
    # identity a from-less send resolves to. Inbound mail is unaffected.
    # Mirrors migration 0076.
    sends_enabled: Mapped[bool] = mapped_column(
        Boolean, server_default=text("true"), nullable=False
    )
    inbound_enabled: Mapped[bool] = mapped_column(
        Boolean, server_default=text("false"), nullable=False
    )
    forward_to: Mapped[list[str] | None] = mapped_column(ARRAY(Text), nullable=True)
    forward_rate_per_hour: Mapped[int | None] = mapped_column(Integer, nullable=True)
    # The agent that answers mail to this address, as phone_numbers.sms_agent_id
    # does for texts. NULL: no agent replies.
    email_agent_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("agents.id", ondelete="SET NULL"),
        nullable=True,
    )
    # members: verified org members only. anyone: every sender that passes the
    # spam and header rules.
    email_agent_scope: Mapped[str] = mapped_column(
        Text, server_default="members", nullable=False
    )
    created_at: Mapped[datetime] = mapped_column(
        TS, server_default=text("now()"), nullable=False
    )
    updated_at: Mapped[datetime] = mapped_column(
        TS, server_default=text("now()"), nullable=False
    )

    __table_args__ = (
        CheckConstraint(
            "email_agent_scope IN ('members','anyone')",
            name="email_domains_email_agent_scope_check",
        ),
        CheckConstraint(
            "kind IN ('hail_mail','custom')",
            name="email_domains_kind_check",
        ),
        CheckConstraint(
            "verification_status IN ('pending','verified','failed')",
            name="email_domains_verification_status_check",
        ),
        # Hail-mail rows may not stop sending: they are the fallback a
        # from-less send resolves to, and system mail (forward confirmations)
        # names their address. Mirrors migration 0076.
        CheckConstraint(
            "kind <> 'hail_mail' OR sends_enabled",
            name="email_domains_sends_enabled_check",
        ),
        # Hail-mail rows need the workspace prefix; the name prefix is NULL
        # (a bare address) or not empty. Custom rows leave both NULL.
        # Mirrors the migration (0104) so Base.metadata.create_all (tests)
        # produces the same shape.
        CheckConstraint(
            "(kind = 'hail_mail' AND local_prefix_workspace IS NOT NULL "
            "AND (local_prefix_name IS NULL OR local_prefix_name <> '')) "
            "OR (kind = 'custom' AND local_prefix_workspace IS NULL "
            "AND local_prefix_name IS NULL)",
            name="email_domains_prefix_kind_consistency",
        ),
        # Mirrors the migrations (0056, moved to the new column by 0090):
        # ``noreply+<org>@`` is Hail's own sender.
        CheckConstraint(
            "local_prefix_workspace IS NULL "
            "OR local_prefix_workspace NOT IN ('noreply','forwarder')",
            name="email_domains_workspace_prefix_not_reserved",
        ),
        # An org can't register the same domain twice.  Custom domains are
        # globally unique (one org per domain) — see the partial index below.
        # hail_mail rows are org-scoped by this constraint only (their global
        # uniqueness is enforced on the workspace prefix, not the domain column).
        UniqueConstraint(
            "organization_id", "domain", name="email_domains_org_domain_unique"
        ),
        # Custom sender domains must be globally unique across all orgs:
        # Hail uses a single shared SES account, so a second org claiming
        # the same domain could ride the real owner's SES verification and
        # (with inbound enabled) intercept their mail.
        Index(
            "email_domains_custom_domain_global_uq",
            "domain",
            unique=True,
            postgresql_where=text("kind = 'custom'"),
        ),
        # Hail-mail addresses route inbound mail by the workspace prefix alone,
        # with no org scoping at lookup time (email_ingest does not match the
        # domain column) — the prefix must be globally unique or org B could
        # register org A's prefix and intercept mail, even if
        # HAIL_MAIL_BASE_DOMAIN changed between the two registrations.
        Index(
            "email_domains_hail_mail_head_uq",
            "local_prefix_workspace",
            unique=True,
            postgresql_where=text("kind = 'hail_mail'"),
        ),
        # One hail-mail address per org.
        Index(
            "email_domains_hail_mail_org_uq",
            "organization_id",
            unique=True,
            postgresql_where=text("kind = 'hail_mail'"),
        ),
        # Target of email_inboxes' (organization_id, email_domain_id) key, so
        # an email inbox is always in its domain's organization.
        UniqueConstraint("organization_id", "id", name="email_domains_org_id_uq"),
    )


class EmailInbox(Base):
    """A named email inbox on one email domain, answered by its own agent.

    Hail-mail: ``<workspace>+<local_part>@<base>``. Custom domain:
    ``<local_part>@<domain>``. Mail to it goes to ``email_agent_id`` under
    ``email_agent_scope``; with no agent (NULL, or the agent was deleted) the
    domain's own agent answers, as for any other address on the domain.
    Forwarding and the send switch stay on the domain.
    """

    __tablename__ = "email_inboxes"

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, server_default=text("gen_random_uuid()")
    )
    organization_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), nullable=False
    )
    email_domain_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), nullable=False
    )
    # The name: lowercase, same pattern as a hail-mail name prefix.
    local_part: Mapped[str] = mapped_column(Text, nullable=False)
    email_agent_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("agents.id", ondelete="SET NULL"),
        nullable=True,
    )
    # Same values and meaning as email_domains.email_agent_scope.
    email_agent_scope: Mapped[str] = mapped_column(
        Text, server_default="members", nullable=False
    )
    created_at: Mapped[datetime] = mapped_column(
        TS, server_default=text("now()"), nullable=False
    )
    updated_at: Mapped[datetime] = mapped_column(
        TS, server_default=text("now()"), nullable=False
    )

    __table_args__ = (
        # Mirrors migration 0108.
        ForeignKeyConstraint(
            ["organization_id", "email_domain_id"],
            ["email_domains.organization_id", "email_domains.id"],
            name="email_inboxes_email_domain_fkey",
            ondelete="CASCADE",
        ),
        CheckConstraint(
            "local_part ~ '^[a-z0-9]([a-z0-9-]{0,18}[a-z0-9])?$'",
            name="email_inboxes_local_part_check",
        ),
        CheckConstraint(
            "email_agent_scope IN ('members','anyone')",
            name="email_inboxes_email_agent_scope_check",
        ),
        UniqueConstraint(
            "email_domain_id", "local_part", name="email_inboxes_domain_local_part_uq"
        ),
        Index("email_inboxes_organization_idx", "organization_id"),
        Index(
            "email_inboxes_agent_idx",
            "email_agent_id",
            postgresql_where=text("email_agent_id IS NOT NULL"),
        ),
    )


class RetiredHailMailAddress(Base):
    """A hail-mail address an org no longer holds.

    The ``email_domains`` triggers below write these rows, so every writer is
    covered: another org must never take a head and receive the mail still
    sent to the old address. No FK to the org: the row must outlive it.
    A bare address (no name prefix) is stored with ``local_prefix_name = ''``:
    the column is part of the primary key, so it cannot be NULL.
    """

    __tablename__ = "retired_hail_mail_addresses"

    local_prefix_workspace: Mapped[str] = mapped_column(Text, primary_key=True)
    local_prefix_name: Mapped[str] = mapped_column(Text, primary_key=True)
    organization_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True
    )
    retired_at: Mapped[datetime] = mapped_column(
        TS, server_default=text("now()"), nullable=False
    )


# Rules on a NEW head or tail only, so an older row with a role-name head keeps
# working when its other columns change. A CHECK would run on every update of that row.
# Error codes are the ones callers already handle: 23505 means "taken".
_ROLE_MAILBOXES_SQL = ", ".join(f"'{name}'" for name in sorted(ROLE_MAILBOXES))
EMAIL_DOMAINS_GUARD_FUNCTION = f"""
CREATE OR REPLACE FUNCTION email_domains_guard_hail_mail_head() RETURNS trigger AS $$
DECLARE
    newest_org uuid;
    head_changed boolean;
BEGIN
    -- Claiming a head and releasing it must run one after the other. Otherwise
    -- a claim can read no retirement record, then commit just after the release
    -- and take the head. The lock is taken here, before the row changes: taken
    -- only after the change, a release and a claim would deadlock on the unique
    -- index. Heads are locked in sorted order for the same reason.
    IF TG_OP = 'DELETE' THEN
        IF OLD.kind = 'hail_mail' THEN
            PERFORM pg_advisory_xact_lock(hashtext(OLD.local_prefix_workspace));
        END IF;
        RETURN OLD;
    END IF;
    IF NEW.kind <> 'hail_mail'
       OR (TG_OP = 'UPDATE'
           AND NEW.local_prefix_workspace IS NOT DISTINCT FROM OLD.local_prefix_workspace
           AND NEW.local_prefix_name IS NOT DISTINCT FROM OLD.local_prefix_name) THEN
        RETURN NEW;
    END IF;
    head_changed := TG_OP = 'INSERT'
        OR NEW.local_prefix_workspace IS DISTINCT FROM OLD.local_prefix_workspace;
    IF head_changed AND NEW.local_prefix_workspace = ANY (ARRAY[{_ROLE_MAILBOXES_SQL}]) THEN
        RAISE EXCEPTION USING ERRCODE = '23514',
            MESSAGE = 'hail-mail workspace prefix ' || NEW.local_prefix_workspace || ' is reserved';
    END IF;
    -- An older row with a role-name head keeps its name: the bare role address
    -- belongs to the operator of the base domain.
    IF NEW.local_prefix_name IS NULL
       AND NEW.local_prefix_workspace = ANY (ARRAY[{_ROLE_MAILBOXES_SQL}]) THEN
        RAISE EXCEPTION USING ERRCODE = '23514',
            MESSAGE = 'hail-mail address ' || NEW.local_prefix_workspace || ' is reserved';
    END IF;
    PERFORM pg_advisory_xact_lock(hashtext(head))
       FROM (SELECT DISTINCT head
               FROM unnest(ARRAY[OLD.local_prefix_workspace, NEW.local_prefix_workspace]) AS head
              WHERE head IS NOT NULL
              ORDER BY head) AS heads;
    -- Only the org that gave the head up last may take it back.
    IF head_changed THEN
        SELECT r.organization_id INTO newest_org
          FROM retired_hail_mail_addresses r
         WHERE r.local_prefix_workspace = NEW.local_prefix_workspace
         ORDER BY r.retired_at DESC, r.organization_id
         LIMIT 1;
        IF FOUND AND newest_org <> NEW.organization_id THEN
            RAISE EXCEPTION USING ERRCODE = '23505',
                MESSAGE = 'hail-mail workspace prefix ' || NEW.local_prefix_workspace || ' is retired';
        END IF;
    END IF;
    -- A new tail must not claim the exact address another org gave up: ingest
    -- would then hold mail that was meant for that org. A bare address is
    -- recorded with an empty tail.
    IF EXISTS (
           SELECT 1 FROM retired_hail_mail_addresses r
            WHERE r.local_prefix_workspace = NEW.local_prefix_workspace
              AND r.local_prefix_name = COALESCE(NEW.local_prefix_name, '')
              AND r.organization_id <> NEW.organization_id) THEN
        RAISE EXCEPTION USING ERRCODE = '23505',
            MESSAGE = 'hail-mail address ' || NEW.local_prefix_workspace
                || COALESCE('+' || NEW.local_prefix_name, '') || ' is retired';
    END IF;
    RETURN NEW;
END
$$ LANGUAGE plpgsql
"""
EMAIL_DOMAINS_GUARD_TRIGGER = """
CREATE OR REPLACE TRIGGER email_domains_guard_hail_mail_head
BEFORE INSERT OR UPDATE OR DELETE ON email_domains
FOR EACH ROW EXECUTE FUNCTION email_domains_guard_hail_mail_head()
"""
EMAIL_DOMAINS_RETIRE_FUNCTION = """
CREATE OR REPLACE FUNCTION email_domains_retire_hail_mail() RETURNS trigger AS $$
BEGIN
    IF OLD.kind = 'hail_mail'
       AND (TG_OP = 'DELETE'
            OR NEW.local_prefix_workspace IS DISTINCT FROM OLD.local_prefix_workspace) THEN
        -- The guard already holds this lock on any normal path. It stays here
        -- so a release can never run unserialized, even with the guard disabled.
        PERFORM pg_advisory_xact_lock(hashtext(OLD.local_prefix_workspace));
        -- clock_timestamp, not now(): two rewrites in one transaction need an
        -- order, and the newest record decides who may take the head back.
        -- A bare address is recorded with an empty tail (part of the key).
        INSERT INTO retired_hail_mail_addresses
            (local_prefix_workspace, local_prefix_name, organization_id, retired_at)
        VALUES (OLD.local_prefix_workspace, COALESCE(OLD.local_prefix_name, ''),
                OLD.organization_id, clock_timestamp())
        ON CONFLICT (local_prefix_workspace, local_prefix_name, organization_id)
        DO UPDATE SET retired_at = EXCLUDED.retired_at;
    END IF;
    RETURN NULL;
END
$$ LANGUAGE plpgsql
"""
EMAIL_DOMAINS_RETIRE_TRIGGER = """
CREATE OR REPLACE TRIGGER email_domains_retire_hail_mail
AFTER UPDATE OR DELETE ON email_domains
FOR EACH ROW EXECUTE FUNCTION email_domains_retire_hail_mail()
"""
# Base.metadata.create_all (tests) must produce the same shape as the migration.
for _statement in (
    EMAIL_DOMAINS_GUARD_FUNCTION,
    EMAIL_DOMAINS_GUARD_TRIGGER,
    EMAIL_DOMAINS_RETIRE_FUNCTION,
    EMAIL_DOMAINS_RETIRE_TRIGGER,
):
    event.listen(Base.metadata, "after_create", DDL(_statement))


class EmailForwardTarget(Base):
    """One forward address per organization, with proof it wants the mail.

    ``email_domains.forward_to`` is the configured list; this table says
    whether each address may actually receive forwards. Inbound ingest
    forwards only to ``status='verified'`` rows. See
    ``hailhq.core.forward_targets`` for the state machine.
    """

    __tablename__ = "email_forward_targets"

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, server_default=text("gen_random_uuid()")
    )
    organization_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), nullable=False
    )
    # Lower-cased, trimmed. Matching against forward_to normalizes the same way.
    address: Mapped[str] = mapped_column(Text, nullable=False)
    status: Mapped[str] = mapped_column(Text, server_default="pending", nullable=False)
    # sha256 of the raw confirm token; the raw token only ever lives in the
    # confirm email. NULL once the row is verified.
    token_hash: Mapped[str | None] = mapped_column(Text, nullable=True)
    token_expires_at: Mapped[datetime | None] = mapped_column(TS, nullable=True)
    token_sent_at: Mapped[datetime | None] = mapped_column(TS, nullable=True)
    verified_at: Mapped[datetime | None] = mapped_column(TS, nullable=True)
    stopped_at: Mapped[datetime | None] = mapped_column(TS, nullable=True)
    stopped_reason: Mapped[str | None] = mapped_column(Text, nullable=True)
    # The forward row whose complaint stopped this address (no FK: emails
    # may be purged independently).
    stopped_email_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), nullable=True
    )
    created_at: Mapped[datetime] = mapped_column(
        TS, server_default=text("now()"), nullable=False
    )
    updated_at: Mapped[datetime] = mapped_column(
        TS, server_default=text("now()"), nullable=False
    )

    __table_args__ = (
        CheckConstraint(
            "status IN ('pending','verified','stopped')",
            name="email_forward_targets_status_check",
        ),
        UniqueConstraint(
            "organization_id", "address", name="email_forward_targets_org_address_uq"
        ),
        Index(
            "email_forward_targets_token_hash_idx",
            "token_hash",
            unique=True,
            postgresql_where=text("token_hash IS NOT NULL"),
        ),
    )


class Email(Base):
    """A single email message, outbound or inbound.

    Outbound mirrors the ``Call`` shape: requested → sent / failed /
    bounced / complained, with provider_message_id surfaced for
    downstream correlation (SES delivery webhooks land here in v1.5).
    Inbound rows carry ``direction='inbound'`` and status ``received``.
    """

    __tablename__ = "emails"

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, server_default=text("gen_random_uuid()")
    )
    organization_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), nullable=False
    )
    email_domain_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("email_domains.id", ondelete="RESTRICT"),
        nullable=True,
    )
    from_address: Mapped[str] = mapped_column(Text, nullable=False)
    # Display name for the From: header ("Acme Billing <billing@acme.com>").
    # NULL on inbound rows and on sends that didn't supply one.
    from_name: Mapped[str | None] = mapped_column(Text, nullable=True)
    to_addresses: Mapped[list[str]] = mapped_column(ARRAY(Text), nullable=False)
    cc_addresses: Mapped[list[str] | None] = mapped_column(ARRAY(Text), nullable=True)
    bcc_addresses: Mapped[list[str] | None] = mapped_column(ARRAY(Text), nullable=True)
    reply_to: Mapped[str | None] = mapped_column(Text, nullable=True)
    subject: Mapped[str] = mapped_column(Text, nullable=False)
    body_text: Mapped[str | None] = mapped_column(Text, nullable=True)
    body_html: Mapped[str | None] = mapped_column(Text, nullable=True)
    status: Mapped[str] = mapped_column(Text, server_default="queued", nullable=False)
    # Populated on terminal rows. For send failures we store a short opaque
    # provider-error code (e.g. SES ``MessageRejected``); free-form because
    # the SES surface is wider than calls and we don't want a v2 migration
    # every time AWS adds a new error.
    end_reason: Mapped[str | None] = mapped_column(Text, nullable=True)
    provider: Mapped[str] = mapped_column(Text, server_default="ses", nullable=False)
    provider_message_id: Mapped[str | None] = mapped_column(Text, nullable=True)
    requested_at: Mapped[datetime] = mapped_column(
        TS, server_default=text("now()"), nullable=False
    )
    sent_at: Mapped[datetime | None] = mapped_column(TS, nullable=True)
    failed_at: Mapped[datetime | None] = mapped_column(TS, nullable=True)
    metadata_: Mapped[dict] = mapped_column(
        "metadata", JSONB, server_default=text("'{}'::jsonb"), nullable=False
    )
    direction: Mapped[str] = mapped_column(
        Text, server_default="outbound", nullable=False
    )
    provider_received_at: Mapped[datetime | None] = mapped_column(TS, nullable=True)
    message_id: Mapped[str | None] = mapped_column(Text, nullable=True)
    in_reply_to: Mapped[str | None] = mapped_column(Text, nullable=True)
    references_ids: Mapped[list[str] | None] = mapped_column(ARRAY(Text), nullable=True)
    raw_s3_key: Mapped[str | None] = mapped_column(Text, nullable=True)
    spam_verdict: Mapped[str | None] = mapped_column(Text, nullable=True)
    virus_verdict: Mapped[str | None] = mapped_column(Text, nullable=True)
    dkim_verdict: Mapped[str | None] = mapped_column(Text, nullable=True)
    spf_verdict: Mapped[str | None] = mapped_column(Text, nullable=True)
    dmarc_verdict: Mapped[str | None] = mapped_column(Text, nullable=True)
    # Denormalised from email_domains.kind so the inbound dedup indexes can
    # branch on it without a join. NULL for outbound rows (kind is not
    # meaningful there) and for legacy inbound rows created before this column.
    email_domain_kind: Mapped[str | None] = mapped_column(Text, nullable=True)
    # The agent this email belongs to: the address's agent on inbound rows, the
    # agent that wrote it on outbound rows. NULL when no agent is involved.
    agent_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("agents.id", ondelete="SET NULL"),
        nullable=True,
    )
    # Inbound rows: the email inbox the mail came to (the first one named in
    # To, then Cc). Its agent answers; with no agent there, the address's
    # default agent does. NULL: mail to the address itself.
    email_inbox_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("email_inboxes.id", ondelete="SET NULL"),
        nullable=True,
    )
    # True only when ingest saw one From address and a DMARC PASS. The one proof
    # of a sender: tools and thread history need it.
    from_verified: Mapped[bool] = mapped_column(
        Boolean, server_default=text("FALSE"), nullable=False
    )
    # Inbound rows routed to an agent, as on ``sms``:
    # pending | processing | done | skipped | failed.
    agent_reply_state: Mapped[str | None] = mapped_column(Text, nullable=True)
    agent_reply_attempts: Mapped[int] = mapped_column(
        Integer, server_default=text("0"), nullable=False
    )
    # Claim lease, or retry backoff when pending.
    agent_reply_available_at: Mapped[datetime | None] = mapped_column(TS, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        TS, server_default=text("now()"), nullable=False
    )

    __table_args__ = (
        CheckConstraint(
            "agent_reply_state IS NULL OR agent_reply_state IN "
            "('pending','processing','done','skipped','failed')",
            name="emails_agent_reply_state_check",
        ),
        Index(
            "emails_agent_reply_pending_idx",
            "requested_at",
            postgresql_where=text("agent_reply_state IN ('pending','processing')"),
        ),
        Index(
            "emails_agent_reply_queued_idx",
            "requested_at",
            postgresql_where=text(
                "direction = 'outbound' AND status = 'queued' AND agent_id IS NOT NULL"
            ),
        ),
        Index(
            "emails_agent_thread_idx",
            "organization_id",
            "requested_at",
            postgresql_where=text("agent_id IS NOT NULL"),
        ),
        Index(
            "emails_agent_idx",
            "agent_id",
            postgresql_where=text("agent_id IS NOT NULL"),
        ),
        # Deleting an email inbox clears this column on its mail.
        Index(
            "emails_email_inbox_idx",
            "email_inbox_id",
            postgresql_where=text("email_inbox_id IS NOT NULL"),
        ),
        CheckConstraint(
            "status IN ('queued','sent','delivered','failed','bounced',"
            "'complained','received')",
            name="emails_status_check",
        ),
        CheckConstraint(
            "array_length(to_addresses, 1) >= 1",
            name="emails_to_addresses_nonempty",
        ),
        CheckConstraint(
            "body_text IS NOT NULL OR body_html IS NOT NULL",
            name="emails_body_required",
        ),
        CheckConstraint(
            "direction IN ('outbound','inbound')",
            name="emails_direction_check",
        ),
        CheckConstraint(
            "direction = 'inbound' OR email_domain_id IS NOT NULL",
            name="emails_outbound_has_domain",
        ),
        Index(
            "emails_provider_message_id_outbound_uq",
            "provider_message_id",
            unique=True,
            postgresql_where=text(
                "direction = 'outbound' AND provider_message_id IS NOT NULL"
            ),
        ),
        # Inbound dedup — split by email_domain_kind so hail_mail deduplicates
        # per-org (one row regardless of how many recipients share the same
        # org) while custom deduplicates per-domain (one row per receiving
        # domain, even within the same org).
        Index(
            "emails_hailmail_inbound_message_id_uq",
            "organization_id",
            "message_id",
            unique=True,
            postgresql_where=text(
                "direction = 'inbound' AND message_id IS NOT NULL"
                " AND email_domain_kind = 'hail_mail'"
            ),
        ),
        Index(
            "emails_custom_inbound_message_id_uq",
            "email_domain_id",
            "message_id",
            unique=True,
            postgresql_where=text(
                "direction = 'inbound' AND message_id IS NOT NULL"
                " AND email_domain_kind = 'custom'"
            ),
        ),
        # Provider-message-id fallback for mail without a Message-ID header.
        Index(
            "emails_hailmail_inbound_pmid_uq",
            "organization_id",
            "provider_message_id",
            unique=True,
            postgresql_where=text(
                "direction = 'inbound' AND provider_message_id IS NOT NULL"
                " AND email_domain_kind = 'hail_mail'"
            ),
        ),
        Index(
            "emails_custom_inbound_pmid_uq",
            "email_domain_id",
            "provider_message_id",
            unique=True,
            postgresql_where=text(
                "direction = 'inbound' AND provider_message_id IS NOT NULL"
                " AND email_domain_kind = 'custom'"
            ),
        ),
        Index(
            "emails_org_direction_created_idx",
            "organization_id",
            "direction",
            text("created_at DESC"),
        ),
        Index("emails_message_id_idx", "message_id"),
        # The console asks "does this domain have mail?" (EXISTS), and
        # DELETE /email-domains checks the same. Mirrors migration 0077.
        Index("emails_email_domain_id_idx", "email_domain_id"),
        # The forward worker polls this every second; keep it index-only.
        # Direct-send rows pass through 'queued' only momentarily, so the
        # partial index stays tiny.
        Index(
            "emails_forward_queue_idx",
            "created_at",
            postgresql_where=text("status = 'queued' AND direction = 'outbound'"),
        ),
    )


class EmailAttachment(Base):
    __tablename__ = "email_attachments"

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        primary_key=True,
        server_default=text("gen_random_uuid()"),
    )
    email_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("emails.id", ondelete="CASCADE"),
        nullable=False,
    )
    filename: Mapped[str] = mapped_column(Text, nullable=False)
    content_type: Mapped[str] = mapped_column(Text, nullable=False)
    size_bytes: Mapped[int] = mapped_column(Integer, nullable=False)
    s3_key: Mapped[str] = mapped_column(Text, nullable=False)
    content_id: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        TS, server_default=text("now()"), nullable=False
    )


class FileUpload(Base):
    """A file an organization uploaded, kept until it is used or expires.

    ``purpose`` says what it is for:

    * ``email_attachment``: an outbound email attachment, reusable across
      many sends. Distinct from ``EmailAttachment`` (one file on one email).
      A forwarded received file uses an outbound upload to preserve its bytes
      beyond inbound retention. Rows still unused 24h after upload are
      deleted; used rows are kept.
    * ``verification_document``: a document for one carrier verification.
      ``POST /verifications`` reads it and deletes it; rows left over are
      deleted 1 hour after upload.
    * ``knowledge_document``: a file for the knowledge base. ``POST
      /knowledge/documents`` turns it into a ``KnowledgeDocument`` (and sets
      ``first_used_at``); deleting the upload row deletes the document and
      its pieces. Rows never turned into a document are deleted 24h after
      upload. A knowledge base delete also sets ``first_used_at`` (so none
      becomes a document) and removes those rows itself.
    * ``verification_kept``: Hail's own encrypted copy of a file a number
      registration was filed with, for ``verification_id`` and ``slot``,
      kept for a resubmit. Deleted 30 days after submit, or when the
      registration is approved or cancelled or the account closes
      (``hailhq.api.routes.verifications.forget_kept_registrations``).
      ``uploaded_at`` is set once the object is written.
    * ``sms_evidence``: an upload link for a US texting consent screenshot.
      The row lives only while the link is unused: the PUT that uses it
      stores the file in the evidence folder (``hailhq.core.sms_evidence``)
      and deletes the row in the same statement.

    An upload link (``POST /uploads``) makes the row first with
    ``uploaded_at`` null and ``token_hash`` set; the ``PUT`` that sends the
    bytes clears the hash and sets ``uploaded_at``, ``size_bytes`` and
    ``sha256``. A direct upload (``POST /email-attachments``) sets all of
    them at once. See ``hailhq.core.email_attachment_gc`` for the sweeps.
    """

    __tablename__ = "file_uploads"

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        primary_key=True,
        server_default=text("gen_random_uuid()"),
    )
    organization_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), nullable=False
    )
    purpose: Mapped[str] = mapped_column(
        Text, nullable=False, server_default=text("'email_attachment'")
    )
    filename: Mapped[str] = mapped_column(Text, nullable=False)
    content_type: Mapped[str] = mapped_column(Text, nullable=False)
    size_bytes: Mapped[int | None] = mapped_column(Integer, nullable=True)
    s3_key: Mapped[str] = mapped_column(Text, nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        TS, server_default=text("now()"), nullable=False
    )
    first_used_at: Mapped[datetime | None] = mapped_column(TS, nullable=True)
    # sha256 hex of the upload link's token; null once used, or for a
    # direct upload.
    token_hash: Mapped[str | None] = mapped_column(Text, nullable=True)
    link_expires_at: Mapped[datetime | None] = mapped_column(TS, nullable=True)
    uploaded_at: Mapped[datetime | None] = mapped_column(TS, nullable=True)
    sha256: Mapped[str | None] = mapped_column(Text, nullable=True)
    # A kept registration file: the verification it was filed with, and the
    # document slot. Set for ``verification_kept`` only.
    verification_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey(
            "carrier_verifications.id",
            name="file_uploads_verification_id_fkey",
            ondelete="CASCADE",
        ),
        nullable=True,
    )
    slot: Mapped[str | None] = mapped_column(Text, nullable=True)

    # The link rules, on the database clock (``statement_timestamp()``, the
    # time of each statement), so they hold on any number of API hosts.
    @classmethod
    def link_open(cls):
        """SQL: the link has not expired."""
        return cls.link_expires_at > func.statement_timestamp()

    @classmethod
    def link_storable(cls):
        """SQL: a PUT may still mark this link used. The exact opposite of
        ``link_sweepable``, so a PUT and the sweep never both take a row."""
        return cls.link_expires_at >= func.statement_timestamp() - LINK_SWEEP_GRACE

    @classmethod
    def link_sweepable(cls):
        """SQL: the link sweep may delete this unused link."""
        return cls.link_expires_at < func.statement_timestamp() - LINK_SWEEP_GRACE

    __table_args__ = (
        CheckConstraint(
            "purpose IN ('email_attachment', 'verification_document', "
            "'verification_kept', 'sms_evidence', 'knowledge_document')",
            name="file_uploads_purpose_check",
        ),
        # A kept file always names its verification and slot; no other
        # upload does.
        CheckConstraint(
            "(purpose = 'verification_kept') = "
            "(verification_id IS NOT NULL AND slot IS NOT NULL)",
            name="file_uploads_kept_link_check",
        ),
        Index(
            "file_uploads_verification_slot_uniq",
            "verification_id",
            "slot",
            unique=True,
            postgresql_where=text("verification_id IS NOT NULL"),
        ),
        CheckConstraint(
            "uploaded_at IS NULL OR size_bytes IS NOT NULL",
            name="file_uploads_uploaded_has_size",
        ),
        Index(
            "file_uploads_gc_idx",
            "purpose",
            "uploaded_at",
            postgresql_where=text("uploaded_at IS NOT NULL AND first_used_at IS NULL"),
        ),
        Index(
            "file_uploads_link_expiry_idx",
            "link_expires_at",
            postgresql_where=text("uploaded_at IS NULL"),
        ),
        Index(
            "file_uploads_org_idx",
            "organization_id",
        ),
    )


class AuditLog(Base):
    __tablename__ = "audit_log"

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, server_default=text("gen_random_uuid()")
    )
    organization_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), nullable=False
    )
    # ``api_keys.id`` of the caller, or NULL for self-host ``HAIL_API_KEY``
    # requests (no row in ``api_keys``). No FK; ``api_keys`` is owned by the
    # website's auth backend.
    api_key_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), nullable=True
    )
    actor_user_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), nullable=True
    )
    # api_key | user | superadmin | system — who acted, beyond which key was used.
    actor_kind: Mapped[str | None] = mapped_column(Text, nullable=True)
    action: Mapped[str] = mapped_column(Text, nullable=False)
    resource_type: Mapped[str | None] = mapped_column(Text, nullable=True)
    resource_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), nullable=True
    )
    ip_address: Mapped[str | None] = mapped_column(INET, nullable=True)
    user_agent: Mapped[str | None] = mapped_column(Text, nullable=True)
    payload: Mapped[dict | None] = mapped_column(JSONB, nullable=True)
    occurred_at: Mapped[datetime] = mapped_column(
        TS, server_default=text("now()"), nullable=False
    )


class WebhookSubscription(Base):
    """Org-wide outbound webhook subscription.

    Mirrors Stripe's surface: tenants register a target_url + event_types
    + a generated secret (Fernet-encrypted at rest, see
    ``hailhq.core.secret_cipher``), and the delivery worker POSTs
    matching events with an HMAC signature header. ``consecutive_failures``
    auto-disables the subscription after 50; an admin re-enables via PATCH.
    """

    __tablename__ = "webhook_subscriptions"

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, server_default=text("gen_random_uuid()")
    )
    organization_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), nullable=False
    )
    target_url: Mapped[str] = mapped_column(Text, nullable=False)
    secret_encrypted: Mapped[str] = mapped_column(Text, nullable=False)
    authorization_encrypted: Mapped[str | None] = mapped_column(Text, nullable=True)
    event_types: Mapped[list[str]] = mapped_column(ARRAY(Text), nullable=False)
    status: Mapped[str] = mapped_column(Text, server_default="active", nullable=False)
    consecutive_failures: Mapped[int] = mapped_column(
        Integer, server_default="0", nullable=False
    )
    last_success_at: Mapped[datetime | None] = mapped_column(TS, nullable=True)
    last_failure_at: Mapped[datetime | None] = mapped_column(TS, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        TS, server_default=text("now()"), nullable=False
    )
    updated_at: Mapped[datetime] = mapped_column(
        TS, server_default=text("now()"), nullable=False
    )

    __table_args__ = (
        CheckConstraint(
            "status IN ('active','disabled')",
            name="webhook_subscriptions_status_check",
        ),
        CheckConstraint(
            "cardinality(event_types) >= 1",
            name="webhook_subscriptions_event_types_nonempty",
        ),
    )

    @property
    def has_authorization(self) -> bool:
        return self.authorization_encrypted is not None


class WebhookDelivery(Base):
    """Per-attempt audit + retry queue for outbound webhook events.

    A delivery is owned by an org-wide ``WebhookSubscription``;
    ``email_domain_id`` records the informational source domain of the
    event (surfaced as the ``X-Hail-Email-Domain`` header), not a routing
    target. The background worker polls ``status='pending' AND
    next_attempt_at <= now()`` with SKIP LOCKED, POSTs, and updates the row.
    """

    __tablename__ = "webhook_deliveries"

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, server_default=text("gen_random_uuid()")
    )
    subscription_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("webhook_subscriptions.id", ondelete="CASCADE"),
        nullable=False,
    )
    email_domain_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("email_domains.id", ondelete="SET NULL"),
        nullable=True,
    )
    event_type: Mapped[str] = mapped_column(Text, nullable=False)
    event_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    payload: Mapped[dict] = mapped_column(JSONB, nullable=False)
    attempt: Mapped[int] = mapped_column(Integer, server_default="0", nullable=False)
    status: Mapped[str] = mapped_column(Text, server_default="pending", nullable=False)
    response_status: Mapped[int | None] = mapped_column(Integer, nullable=True)
    response_body: Mapped[str | None] = mapped_column(Text, nullable=True)
    next_attempt_at: Mapped[datetime] = mapped_column(
        TS, server_default=text("now()"), nullable=False
    )
    succeeded_at: Mapped[datetime | None] = mapped_column(TS, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        TS, server_default=text("now()"), nullable=False
    )

    __table_args__ = (
        CheckConstraint(
            "status IN ('pending','succeeded','failed','dead')",
            name="webhook_deliveries_status_check",
        ),
        # A call's ``call.summarized`` deliveries, read by the call when its
        # transcript is cleared (hailhq.core.transcripts); mirrors migration
        # 0133.
        Index(
            "webhook_deliveries_call_summarized_idx",
            "event_id",
            postgresql_where=text("event_type = 'call.summarized'"),
        ),
    )


class OrgProviderConfig(Base):
    """Per-org BYO provider config for a voice-pipeline layer.

    Cloud-console feature (managed via ``routes/internal/provider_config``,
    never the public API). An org may hold multiple saved configs per layer
    (one per provider — unique on org+layer+provider), with at most one
    marked ``is_active`` per (org, layer); the voicebot uses the active row.
    ``encrypted_api_key`` is Fernet ciphertext under
    ``HAIL_PROVIDER_SECRET_KEY`` (see ``hailhq.core.secret_cipher``) — same
    at-rest posture as ``WebhookSubscription.secret_encrypted``. A row with
    ``encrypted_api_key IS NULL`` is a params-only override (e.g. a custom
    voice_id spoken through Hail's own TTS key). ``params`` shape is
    validated per layer by ``hailhq.core.provider_config``.
    """

    __tablename__ = "org_provider_config"

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, server_default=text("gen_random_uuid()")
    )
    organization_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), nullable=False
    )
    layer: Mapped[str] = mapped_column(Text, nullable=False)
    provider: Mapped[str] = mapped_column(Text, nullable=False)
    encrypted_api_key: Mapped[str | None] = mapped_column(Text, nullable=True)
    key_last4: Mapped[str | None] = mapped_column(Text, nullable=True)
    key_set_at: Mapped[datetime | None] = mapped_column(TS, nullable=True)
    params: Mapped[dict] = mapped_column(
        JSONB, server_default=text("'{}'::jsonb"), nullable=False
    )
    fallback_enabled: Mapped[bool] = mapped_column(
        Boolean, server_default=text("false"), nullable=False
    )
    is_active: Mapped[bool] = mapped_column(
        Boolean, server_default=text("false"), nullable=False
    )
    created_at: Mapped[datetime] = mapped_column(
        TS, server_default=text("now()"), nullable=False
    )
    updated_at: Mapped[datetime] = mapped_column(
        TS, server_default=text("now()"), onupdate=func.now(), nullable=False
    )

    __table_args__ = (
        CheckConstraint(
            "layer IN ('llm','tts','stt')", name="org_provider_config_layer_check"
        ),
        UniqueConstraint(
            "organization_id",
            "layer",
            "provider",
            name="org_provider_config_org_layer_provider_key",
        ),
        Index(
            "org_provider_config_one_active_idx",
            "organization_id",
            "layer",
            unique=True,
            postgresql_where=text("is_active"),
        ),
        Index("org_provider_config_org_idx", "organization_id"),
    )


class Organization(Base):
    """Read-only mapping of the website-owned ``organizations`` table.

    hail-website's better-auth migrations own the schema (same posture as
    ``members``/``OrganizationMember``); telemetry reads ``name`` and the API reads ``origin`` to
    decide whether agent velocity caps apply. Never written from Python.
    """

    __tablename__ = "organizations"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True)
    name: Mapped[str] = mapped_column(Text, nullable=False, server_default="")
    origin: Mapped[str] = mapped_column(Text, nullable=False, server_default="human")


class OrganizationPlan(Base):
    """A workspace's subscription (Pro, Business or Enterprise). Written by
    the billing site from Stripe; hail only reads it (hailhq.core.plans).
    At most one open row (``ended_at IS NULL``) per workspace. The plan is
    on only while ``status`` is ``active``."""

    __tablename__ = "organization_plans"

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, server_default=text("gen_random_uuid()")
    )
    organization_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), nullable=False
    )
    tier: Mapped[str] = mapped_column(Text, nullable=False)
    step_hours: Mapped[int] = mapped_column(Integer, nullable=False)
    billing_interval: Mapped[str] = mapped_column(Text, nullable=False)
    status: Mapped[str] = mapped_column(Text, nullable=False)
    stripe_customer_id: Mapped[str] = mapped_column(Text, nullable=False)
    stripe_subscription_id: Mapped[str] = mapped_column(Text, nullable=False)
    started_at: Mapped[datetime] = mapped_column(TS, nullable=False)
    current_period_end: Mapped[datetime] = mapped_column(TS, nullable=False)
    cancel_at_period_end: Mapped[bool] = mapped_column(
        Boolean, server_default=text("false"), nullable=False
    )
    ended_at: Mapped[datetime | None] = mapped_column(TS, nullable=True)
    # Why Stripe ended the subscription (its cancellation_details.reason),
    # written by the billing site with ended_at. NULL: not ended, or a
    # reason Stripe did not give. 'payment_failed' (every card retry failed)
    # keeps the knowledge files longer, so a customer who pays gets them
    # back (hailhq.core.knowledge.access.PLAN_END_PAYMENT_HOLD).
    end_reason: Mapped[str | None] = mapped_column(Text, nullable=True)
    # The most live phone calls at once, set by staff on a contract. NULL:
    # the tier's default (hailhq.core.plans.CONCURRENT_CALLS). The billing
    # site never writes it.
    concurrent_calls: Mapped[int | None] = mapped_column(Integer, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        TS, server_default=text("now()"), nullable=False
    )
    updated_at: Mapped[datetime] = mapped_column(
        TS, server_default=text("now()"), nullable=False
    )

    __table_args__ = (
        CheckConstraint(
            "end_reason IS NULL OR end_reason IN ('cancellation_requested',"
            " 'payment_failed', 'payment_disputed', 'canceled_by_retention_policy')",
            name="organization_plans_end_reason_check",
        ),
        CheckConstraint(
            "tier IN ('pro', 'business', 'enterprise')",
            name="organization_plans_tier_check",
        ),
        CheckConstraint(
            "concurrent_calls > 0", name="organization_plans_concurrent_calls_check"
        ),
        CheckConstraint("step_hours > 0", name="organization_plans_step_hours_check"),
        CheckConstraint(
            "billing_interval IN ('month', 'year')",
            name="organization_plans_interval_check",
        ),
        CheckConstraint(
            "status IN ('incomplete', 'incomplete_expired', 'trialing', 'active',"
            " 'past_due', 'canceled', 'unpaid', 'paused')",
            name="organization_plans_status_check",
        ),
        CheckConstraint(
            "ended_at IS NOT NULL OR status NOT IN ('canceled', 'incomplete_expired')",
            name="organization_plans_ended_check",
        ),
        UniqueConstraint(
            "stripe_subscription_id", name="organization_plans_subscription_uq"
        ),
        Index(
            "organization_plans_open_uq",
            "organization_id",
            unique=True,
            postgresql_where=text("ended_at IS NULL"),
        ),
    )


class PlanAllowance(Base):
    """One plan month of a workspace: what it includes and what it used.
    Written by the billing site (included amounts at each period start, used
    amounts by its raters, the usage warnings it emailed); hail reads it
    (hailhq.core.plans). The plan pays
    the monthly fees of the ``included_numbers`` oldest numbers, so numbers
    have no used counter."""

    __tablename__ = "plan_allowances"

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, server_default=text("gen_random_uuid()")
    )
    organization_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), nullable=False
    )
    plan_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey(
            "organization_plans.id",
            name="plan_allowances_plan_id_fkey",
            ondelete="CASCADE",
        ),
        nullable=False,
    )
    period_start: Mapped[datetime] = mapped_column(TS, nullable=False)
    period_end: Mapped[datetime] = mapped_column(TS, nullable=False)
    included_minutes: Mapped[Decimal] = mapped_column(Numeric(14, 3), nullable=False)
    used_minutes: Mapped[Decimal] = mapped_column(
        Numeric(14, 3), server_default="0", nullable=False
    )
    included_texts: Mapped[int] = mapped_column(Integer, nullable=False)
    used_texts: Mapped[int] = mapped_column(Integer, server_default="0", nullable=False)
    included_emails: Mapped[int] = mapped_column(Integer, nullable=False)
    used_emails: Mapped[int] = mapped_column(
        Integer, server_default="0", nullable=False
    )
    included_numbers: Mapped[int] = mapped_column(Integer, nullable=False)
    # Destination countries (ISO 3166-1 alpha-2) whose texts use included
    # texts; texts elsewhere are paid from credits.
    text_countries: Mapped[list[str]] = mapped_column(
        ARRAY(Text), server_default=text("'{}'"), nullable=False
    )
    # The most the plan pays toward one included number's monthly fee.
    number_fee_cap_cents: Mapped[Decimal] = mapped_column(
        Numeric(14, 1), server_default="0", nullable=False
    )
    # The last usage warning the billing site emailed for this month, per
    # use: 0 (none), 80 or 100 (% of the included amount used). A plan
    # change keeps it only while still true of the new amount; a month
    # carried into a new billing date carries it.
    warned_minutes_pct: Mapped[int] = mapped_column(
        SmallInteger, server_default="0", nullable=False
    )
    warned_texts_pct: Mapped[int] = mapped_column(
        SmallInteger, server_default="0", nullable=False
    )
    warned_emails_pct: Mapped[int] = mapped_column(
        SmallInteger, server_default="0", nullable=False
    )
    created_at: Mapped[datetime] = mapped_column(
        TS, server_default=text("now()"), nullable=False
    )
    updated_at: Mapped[datetime] = mapped_column(
        TS, server_default=text("now()"), nullable=False
    )

    __table_args__ = (
        CheckConstraint(
            "period_end > period_start", name="plan_allowances_period_check"
        ),
        CheckConstraint(
            "included_minutes >= 0 AND used_minutes >= 0"
            " AND included_texts >= 0 AND used_texts >= 0"
            " AND included_emails >= 0 AND used_emails >= 0"
            " AND included_numbers >= 0"
            " AND number_fee_cap_cents >= 0",
            name="plan_allowances_amounts_check",
        ),
        CheckConstraint(
            "warned_minutes_pct IN (0, 80, 100)",
            name="plan_allowances_warned_minutes_pct_check",
        ),
        CheckConstraint(
            "warned_texts_pct IN (0, 80, 100)",
            name="plan_allowances_warned_texts_pct_check",
        ),
        CheckConstraint(
            "warned_emails_pct IN (0, 80, 100)",
            name="plan_allowances_warned_emails_pct_check",
        ),
        UniqueConstraint(
            "organization_id", "period_start", name="plan_allowances_org_period_uq"
        ),
        Index("plan_allowances_org_period_idx", "organization_id", "period_end"),
        Index("plan_allowances_plan_idx", "plan_id"),
    )


class AgentSendLog(Base):
    """One row per allowed agent-origin send attempt — the counter behind
    the velocity caps in agent_caps.py. Written by the gate itself at
    check time (counts attempts, uniform across channels).

    ``channel = 'document_read'`` rows count AI reads of verification
    documents instead (document_reads.py, the daily cap), with the slot
    name as ``recipient``. ``channel = 'knowledge_tag'`` rows count model
    calls of automatic document tags (knowledge/tagger.py, the daily
    count), with the document id as ``recipient``. ``channel = 'http_tool'``
    rows note a change an HTTP tool made for a text or an email
    (agent_tools/http_tool.py), so a retried reply does not make it twice.
    Every query here filters by channel, so those rows never count as agent
    sends; a new query must do the same."""

    __tablename__ = "agent_send_log"

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, server_default=text("gen_random_uuid()")
    )
    organization_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), nullable=False
    )
    channel: Mapped[str] = mapped_column(
        Text, nullable=False
    )  # 'email' | 'sms' | 'voice' | 'document_read' | 'knowledge_tag' | 'http_tool'
    recipient: Mapped[str] = mapped_column(Text, nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        TS, nullable=False, server_default=text("now()")
    )

    __table_args__ = (
        Index(
            "agent_send_log_org_channel_created_idx",
            "organization_id",
            "channel",
            "created_at",
        ),
        Index("agent_send_log_channel_created_idx", "channel", "created_at"),
    )


class PlatformFlag(Base):
    """Platform-wide runtime flags. v1 has exactly one consumer:
    ``agent_outbound_disabled`` — the agent-traffic kill switch
    (see agent_caps.py). Toggled via psql; see docs runbook."""

    __tablename__ = "platform_flags"

    key: Mapped[str] = mapped_column(Text, primary_key=True)
    value: Mapped[str] = mapped_column(Text, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(
        TS, nullable=False, server_default=text("now()")
    )


class NumberOffer(Base):
    """Short-lived, server-priced offer; consuming it is serialized by row lock."""

    __tablename__ = "number_offers"
    __table_args__ = (
        # The top-up reminder pass reads only quotes still waiting for one.
        Index(
            "ix_number_offers_awaiting_reminder",
            "short_of_funds_at",
            postgresql_where=text(
                "short_of_funds_at IS NOT NULL AND reminded_at IS NULL"
            ),
        ),
        # The purchase pass reads only purchases still waiting.
        Index(
            "ix_number_offers_buy_waiting",
            "organization_id",
            postgresql_where=text(
                "buy_when_approved_at IS NOT NULL AND buy_stopped_at IS NULL"
                " AND number_id IS NULL"
            ),
        ),
        CheckConstraint(
            "(buy_when_approved_at IS NULL) = (buy_subject_type IS NULL)"
            " AND (buy_when_approved_at IS NULL) = (buy_agreed_cents IS NULL)"
            " AND (buy_subject_type IS NULL OR buy_subject_type IN ('person','business'))"
            " AND (buy_agreed_cents IS NULL OR buy_agreed_cents >= 0)"
            " AND (buy_stopped_at IS NULL) = (buy_stopped_reason IS NULL)"
            " AND (buy_stopped_at IS NULL OR buy_when_approved_at IS NOT NULL)"
            " AND (buy_stopped_reason IS NULL"
            " OR buy_stopped_reason IN ('unavailable','credits','expired','owned','failed'))",
            name="number_offers_buy_check",
        ),
        CheckConstraint(
            "(buy_connect_agent_id IS NULL"
            " OR COALESCE(cardinality(buy_agent_owes), 0) > 0)"
            " AND (buy_agent_owes IS NULL OR (buy_when_approved_at IS NOT NULL"
            " AND buy_agent_owes <@ ARRAY['voice','sms']::text[]))",
            name="number_offers_buy_connect_agent_check",
        ),
        CheckConstraint(
            "buy_call_flow IS NULL OR (jsonb_typeof(buy_call_flow) = 'object'"
            " AND COALESCE('voice' = ANY (buy_agent_owes), FALSE))",
            name="number_offers_buy_call_flow_check",
        ),
        Index(
            "ix_number_offers_buy_connect_agent",
            "buy_connect_agent_id",
            postgresql_where=text("buy_connect_agent_id IS NOT NULL"),
        ),
        Index(
            "ix_number_offers_buy_call_flow",
            "number_id",
            postgresql_where=text("buy_call_flow IS NOT NULL"),
        ),
    )
    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, default=uuid.uuid4
    )
    organization_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), nullable=False, index=True
    )
    offer: Mapped[dict] = mapped_column(JSONB, nullable=False)
    expires_at: Mapped[datetime] = mapped_column(TS, nullable=False)
    number_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), nullable=True
    )
    # First Buy click on this quote that was short of credits (a 402), and
    # when the top-up reminder for it was sent (hailhq.api.number_orders).
    short_of_funds_at: Mapped[datetime | None] = mapped_column(TS, nullable=True)
    reminded_at: Mapped[datetime | None] = mapped_column(TS, nullable=True)
    # A purchase that waits for an approval (hailhq.api.pending_purchases):
    # when the workspace asked Hail to buy this number once a verification of
    # ``buy_subject_type`` is approved, and the most (setup plus first month)
    # it agreed to pay. ``number_id`` set: bought. ``buy_stopped_at``: Hail
    # gave up (``buy_stopped_reason``).
    buy_when_approved_at: Mapped[datetime | None] = mapped_column(TS, nullable=True)
    buy_subject_type: Mapped[str | None] = mapped_column(Text, nullable=True)
    buy_agreed_cents: Mapped[int | None] = mapped_column(Integer, nullable=True)
    buy_stopped_at: Mapped[datetime | None] = mapped_column(TS, nullable=True)
    buy_stopped_reason: Mapped[str | None] = mapped_column(Text, nullable=True)
    # NULL: the purchase named nobody to answer its number. Else the channels
    # ("voice", "sms") that number still owes the agent or the call flow
    # below, empty once done (hailhq.api.number_setup). Stays after that, and
    # after the agent is deleted: the onboarding setup never goes on that
    # number.
    buy_agent_owes: Mapped[list[str] | None] = mapped_column(ARRAY(Text), nullable=True)
    # The agent, until it is owed nothing. With a call flow it is owed texts
    # only.
    buy_connect_agent_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("agents.id", ondelete="SET NULL"),
        nullable=True,
    )
    # The call flow (a :class:`~hailhq.core.schemas.FlowIn` body, no version)
    # that takes the calls, while they are owed.
    buy_call_flow: Mapped[dict | None] = mapped_column(
        JSONB(none_as_null=True), nullable=True
    )


class NumberHold(Base):
    """The number a workspace keeps in its cart, one row per workspace
    (hailhq.core.number_holds). Until ``expires_at`` no other workspace is
    offered it or can buy it. The row stays after that, so the page can say
    the number went back on sale. ``reservation_id``: the carrier's own
    reservation, which keeps the number until ``reserved_until`` also from
    buyers outside Hail. ``organization_id`` carries no FK: organizations
    live in the website DB. No unique index on ``e164``: an ended hold keeps
    its row while another workspace holds the number. Writers take the
    number's lock instead."""

    __tablename__ = "number_holds"
    __table_args__ = (
        Index("ix_number_holds_e164", "e164"),
        CheckConstraint(
            "(reservation_id IS NULL) = (reserved_until IS NULL)",
            name="number_holds_reservation_check",
        ),
    )

    organization_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True
    )
    e164: Mapped[str] = mapped_column(Text, nullable=False)
    country_code: Mapped[str] = mapped_column(Text, nullable=False)
    number_type: Mapped[str] = mapped_column(Text, nullable=False)
    provider: Mapped[str] = mapped_column(Text, nullable=False)
    expires_at: Mapped[datetime] = mapped_column(TS, nullable=False)
    reservation_id: Mapped[str | None] = mapped_column(Text, nullable=True)
    reserved_until: Mapped[datetime | None] = mapped_column(TS, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        TS, server_default=text("now()"), nullable=False
    )


class OnboardingSetup(Base):
    """A workspace's onboarding setup, one row per workspace. ``choices`` is
    the website's own record of what was picked; Hail never reads it.
    ``number_flow`` (a :class:`~hailhq.core.schemas.FlowIn` body) and
    ``number_sms_agent_id`` are what the workspace's first number with no
    call flow gets when it becomes active (hailhq.core.number_setup), once:
    ``applied_number_id`` is the number it went to. ``organization_id``
    carries no FK: organizations live in the website DB."""

    __tablename__ = "onboarding_setups"

    organization_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True
    )
    choices: Mapped[dict] = mapped_column(
        JSONB, server_default=text("'{}'::jsonb"), nullable=False
    )
    number_flow: Mapped[dict | None] = mapped_column(JSONB, nullable=True)
    number_sms_agent_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("agents.id", ondelete="SET NULL"),
        nullable=True,
    )
    applied_number_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("phone_numbers.id", ondelete="SET NULL"),
        nullable=True,
    )
    applied_at: Mapped[datetime | None] = mapped_column(TS, nullable=True)
    # Numbers bought from this time on count (a purchase it waited for ended).
    number_not_before: Mapped[datetime | None] = mapped_column(TS, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        TS, server_default=text("now()"), nullable=False
    )
    updated_at: Mapped[datetime] = mapped_column(
        TS, server_default=text("now()"), nullable=False
    )

    __table_args__ = (
        CheckConstraint(
            "number_flow IS NULL OR jsonb_typeof(number_flow) = 'object'",
            name="onboarding_setups_number_flow_check",
        ),
    )


class CarrierVerification(Base):
    """A customer's verification with a carrier, needed before buying numbers
    in some countries. Holds state, opaque carrier IDs and the name of the
    person or company it is for (``subject_name``). ``provider_refs.application``
    keeps what the customer typed, privately, for the organization only
    (a number registration's answers encrypted when
    ``HAIL_PROVIDER_SECRET_KEY`` is set):
    for SMS until 30 days after it ends; for a number registration (fields,
    address, document options) until 30 days after submit, or sooner when it
    is approved or cancelled. Both go at account close
    (``hailhq.core.retention``). A number registration's files are kept as
    ``file_uploads`` rows (``verification_kept``), not here."""

    __tablename__ = "carrier_verifications"

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, server_default=text("gen_random_uuid()")
    )
    organization_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), nullable=False
    )
    # TFV covers one owned number; 10DLC remains organization-wide.
    number_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey(
            "phone_numbers.id",
            name="carrier_verifications_number_id_fkey",
            ondelete="RESTRICT",
            use_alter=True,
        ),
        nullable=True,
    )
    provider: Mapped[str] = mapped_column(Text, nullable=False)
    country_code: Mapped[str] = mapped_column(Text, nullable=False)
    number_type: Mapped[str] = mapped_column(Text, nullable=False)
    subject_type: Mapped[str] = mapped_column(Text, nullable=False)
    # Name of the person or company, from the verification form. Shown to the
    # customer to tell verifications apart. Never logged.
    subject_name: Mapped[str | None] = mapped_column(Text, nullable=True)
    purpose: Mapped[str] = mapped_column(Text, server_default="number", nullable=False)
    state: Mapped[str] = mapped_column(Text, nullable=False)
    provider_refs: Mapped[dict] = mapped_column(
        JSONB, server_default=text("'{}'::jsonb"), nullable=False
    )
    # The quote and number a number verification was filed for: a purchase
    # that waits for its approval buys with it (hailhq.api.pending_purchases).
    filed_quote_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True))
    filed_e164: Mapped[str | None] = mapped_column(Text)
    requirements_version: Mapped[str] = mapped_column(Text, nullable=False)
    rejection_reason: Mapped[str | None] = mapped_column(Text, nullable=True)
    approved_by: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), nullable=True
    )
    created_at: Mapped[datetime] = mapped_column(
        TS, server_default=text("now()"), nullable=False
    )
    updated_at: Mapped[datetime] = mapped_column(
        TS, server_default=text("now()"), nullable=False
    )
    submitted_at: Mapped[datetime | None] = mapped_column(TS, nullable=True)
    approved_at: Mapped[datetime | None] = mapped_column(TS, nullable=True)
    # When it was cancelled. An SMS registration's monthly fee is billed
    # through the month of this date.
    cancelled_at: Mapped[datetime | None] = mapped_column(TS, nullable=True)

    __table_args__ = (
        CheckConstraint(
            "state IN ('draft','awaiting_review','submitting','submitted',"
            "'approved','rejected','cancelled')",
            name="carrier_verifications_state_check",
        ),
        CheckConstraint(
            "subject_type IN ('person','business')",
            name="carrier_verifications_subject_type_check",
        ),
        CheckConstraint(
            "purpose IN ('number','sms')",
            name="carrier_verifications_purpose_check",
        ),
        # Several live number verifications per subject type (several people,
        # several companies), but never the same name twice for one kind.
        Index(
            "carrier_verifications_number_live_uniq",
            "organization_id",
            "provider",
            "country_code",
            "number_type",
            "subject_type",
            text("lower(subject_name)"),
            unique=True,
            postgresql_where=text(
                "purpose = 'number' AND state NOT IN ('cancelled','rejected') "
                "AND subject_name IS NOT NULL"
            ),
        ),
        # A form with no name: one live number verification per subject type.
        Index(
            "carrier_verifications_number_nameless_live_uniq",
            "organization_id",
            "provider",
            "country_code",
            "number_type",
            "subject_type",
            unique=True,
            postgresql_where=text(
                "purpose = 'number' AND state NOT IN ('cancelled','rejected') "
                "AND subject_name IS NULL"
            ),
        ),
        CheckConstraint(
            "purpose != 'sms' OR number_type != 'toll_free' OR number_id IS NOT NULL",
            name="carrier_verifications_tollfree_number_check",
        ),
        Index(
            "carrier_verifications_sms_live_uniq",
            "organization_id",
            "provider",
            "country_code",
            "number_type",
            unique=True,
            postgresql_where=text(
                "purpose = 'sms' AND number_type != 'toll_free' AND state NOT IN ('cancelled','rejected')"
            ),
        ),
        Index(
            "carrier_verifications_tollfree_live_uniq",
            "number_id",
            unique=True,
            postgresql_where=text(
                "purpose = 'sms' AND number_type = 'toll_free' AND state NOT IN ('cancelled','rejected')"
            ),
        ),
        Index("carrier_verifications_org_idx", "organization_id"),
    )


class HalfVector(UserDefinedType):
    """pgvector's ``halfvec(n)``: half-precision floats (pgvector 0.7.0 or
    later). Bound and read as its text form (``[0.1,0.2]``), so it needs no
    driver codec (asyncpg or psycopg)."""

    cache_ok = True

    def __init__(self, dims: int) -> None:
        self.dims = dims

    def get_col_spec(self, **kw) -> str:
        return f"halfvec({self.dims})"

    def bind_processor(self, dialect):
        def process(value):
            if value is None or isinstance(value, str):
                return value
            return "[" + ",".join(f"{float(x):.7g}" for x in value) + "]"

        return process

    def result_processor(self, dialect, coltype):
        def process(value):
            if value is None or not isinstance(value, str):
                return value
            return [float(x) for x in value.strip("[]").split(",") if x]

        return process


# The width of a stored embedding (hailhq.core.knowledge.embed.DIMS).
EMBEDDING_DIMS = 1536


class OrganizationKnowledge(Base):
    """The knowledge base limits of one workspace. No row: the knowledge base
    is off (every knowledge route answers 403). On Hail's cloud the billing
    site's plan sync writes ``source = 'plan'`` rows from the workspace's
    plan and deletes them when it ends; staff write ``source = 'staff'``
    rows by hand (docs/operations/knowledge-base.md). No API or console
    path writes it, so a customer can never raise its own limits. The
    column defaults are a staff row's limits."""

    __tablename__ = "organization_knowledge"

    organization_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True
    )
    max_documents: Mapped[int] = mapped_column(
        Integer, server_default=text("10"), nullable=False
    )
    max_file_bytes: Mapped[int] = mapped_column(
        Integer, server_default=text("104857600"), nullable=False
    )
    max_pieces: Mapped[int] = mapped_column(
        Integer, server_default=text("1000"), nullable=False
    )
    # The most uploaded file size the workspace may hold, the sum of its
    # knowledge_documents.size_bytes (plans sell file size). Checked when a
    # link or a document is created, never by the ingest worker. NULL: no
    # workspace cap.
    max_total_bytes: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    # Who wrote the row: 'plan' (the billing site, from the workspace's
    # plan; it also deletes it) or 'staff' (Hail by hand).
    source: Mapped[str] = mapped_column(
        Text, server_default=text("'staff'"), nullable=False
    )
    created_at: Mapped[datetime] = mapped_column(
        TS, server_default=text("now()"), nullable=False
    )
    updated_at: Mapped[datetime] = mapped_column(
        TS, server_default=text("now()"), nullable=False
    )

    __table_args__ = (
        CheckConstraint(
            "max_total_bytes IS NULL OR max_total_bytes > 0",
            name="organization_knowledge_total_bytes_check",
        ),
        CheckConstraint(
            "source IN ('plan', 'staff')",
            name="organization_knowledge_source_check",
        ),
        CheckConstraint(
            "max_documents BETWEEN 1 AND 1000",
            name="organization_knowledge_documents_check",
        ),
        # At most ``KNOWLEDGE_MAX_FILE_BYTES``.
        CheckConstraint(
            "max_file_bytes BETWEEN 1 AND 104857600",
            name="organization_knowledge_file_bytes_check",
        ),
        CheckConstraint(
            "max_pieces BETWEEN 1 AND 100000",
            name="organization_knowledge_pieces_check",
        ),
    )


class KnowledgeDocument(Base):
    """One file of a workspace's knowledge base and its ingest state.

    ``held`` while the workspace has no knowledge base (no
    ``organization_knowledge`` row): stored, never read. The ingest worker
    moves it to ``pending`` once the knowledge base is on (``released_at``).
    ``pending`` until the ingest worker (``hailhq.core.knowledge.ingest``)
    claims it, ``processing`` while it reads, cuts and embeds the file,
    then ``ready`` (its ``knowledge_pieces`` are written) or ``failed``
    (``error`` says why, in words for the customer). ``attempts`` and
    ``claimed_at`` are the worker's lease: a ``processing`` row whose claim
    is old is taken again. The bytes stay in ``file_uploads``; deleting that
    row deletes this one and its pieces."""

    __tablename__ = "knowledge_documents"

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, server_default=text("gen_random_uuid()")
    )
    organization_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), nullable=False
    )
    file_upload_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey(
            "file_uploads.id",
            name="knowledge_documents_file_upload_id_fkey",
            ondelete="CASCADE",
        ),
        nullable=False,
    )
    name: Mapped[str] = mapped_column(Text, nullable=False)
    content_type: Mapped[str] = mapped_column(Text, nullable=False)
    size_bytes: Mapped[int] = mapped_column(Integer, nullable=False)
    status: Mapped[str] = mapped_column(
        Text, server_default=text("'pending'"), nullable=False
    )
    error: Mapped[str | None] = mapped_column(Text, nullable=True)
    piece_count: Mapped[int] = mapped_column(
        Integer, server_default=text("0"), nullable=False
    )
    # The live bytes its pieces count toward the global knowledge cap
    # (hailhq.core.knowledge.access.piece_bytes), set when it is ready.
    stored_bytes: Mapped[int] = mapped_column(
        BigInteger, server_default=text("0"), nullable=False
    )
    attempts: Mapped[int] = mapped_column(
        SmallInteger, server_default=text("0"), nullable=False
    )
    claimed_at: Mapped[datetime | None] = mapped_column(TS, nullable=True)
    # When a held document went to the queue: its "not read in time" clock
    # starts here instead of at ``created_at``. NULL: never held.
    released_at: Mapped[datetime | None] = mapped_column(TS, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        TS, server_default=text("now()"), nullable=False
    )
    updated_at: Mapped[datetime] = mapped_column(
        TS, server_default=text("now()"), nullable=False
    )

    __table_args__ = (
        UniqueConstraint("file_upload_id", name="knowledge_documents_upload_uq"),
        UniqueConstraint("organization_id", "id", name="knowledge_documents_org_id_uq"),
        CheckConstraint(
            "status IN ('held', 'pending', 'processing', 'ready', 'failed')",
            name="knowledge_documents_status_check",
        ),
        Index(
            "knowledge_documents_org_created_idx",
            "organization_id",
            "created_at",
            "id",
        ),
        Index(
            "knowledge_documents_queue_idx",
            "created_at",
            postgresql_where=text("status IN ('pending', 'processing')"),
        ),
        Index(
            "knowledge_documents_held_idx",
            "organization_id",
            "created_at",
            postgresql_where=text("status = 'held'"),
        ),
    )


class KnowledgeTagValue(Base):
    """The first display spelling of a typed tag value in a workspace."""

    __tablename__ = "knowledge_tag_values"

    organization_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True
    )
    type: Mapped[str] = mapped_column(Text, primary_key=True)
    value_key: Mapped[str] = mapped_column(Text, primary_key=True)
    value: Mapped[str] = mapped_column(Text, nullable=False)

    __table_args__ = (
        CheckConstraint(
            "type ~ '^[a-z][a-z0-9_]{0,31}$'", name="knowledge_tag_values_type_check"
        ),
        CheckConstraint(
            "char_length(value) BETWEEN 1 AND 255 AND char_length(value_key) > 0",
            name="knowledge_tag_values_length_check",
        ),
    )


class KnowledgeDocumentTag(Base):
    """One tag value on a document. A document can hold several values of
    one type, each once (``knowledge_document_tags_value_uq``, which also
    serves the lookups of one document's tags).

    Two kinds of rows: a value (``value_key`` set), and a "cleared" row
    (``value_key`` null, at most one per type: ``..._cleared_uq``) that
    says a person removed every value of that type. ``is_manual`` is true
    for a type a person set; the automatic tagging step never writes a
    type that has a manual row. A cleared row and value rows of one type
    never sit on one document together: the writers delete a type's rows
    before they write it again."""

    __tablename__ = "knowledge_document_tags"

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, server_default=text("gen_random_uuid()")
    )
    organization_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), nullable=False
    )
    document_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    type: Mapped[str] = mapped_column(Text, nullable=False)
    value_key: Mapped[str | None] = mapped_column(Text, nullable=True)
    is_manual: Mapped[bool] = mapped_column(Boolean, nullable=False)

    __table_args__ = (
        ForeignKeyConstraint(
            ["organization_id", "document_id"],
            ["knowledge_documents.organization_id", "knowledge_documents.id"],
            name="knowledge_document_tags_document_fkey",
            ondelete="CASCADE",
        ),
        ForeignKeyConstraint(
            ["organization_id", "type", "value_key"],
            [
                "knowledge_tag_values.organization_id",
                "knowledge_tag_values.type",
                "knowledge_tag_values.value_key",
            ],
            name="knowledge_document_tags_value_fkey",
            ondelete="RESTRICT",
        ),
        CheckConstraint(
            "type ~ '^[a-z][a-z0-9_]{0,31}$'", name="knowledge_document_tags_type_check"
        ),
        CheckConstraint(
            "is_manual OR value_key IS NOT NULL",
            name="knowledge_document_tags_manual_clear_check",
        ),
        Index(
            "knowledge_document_tags_value_idx",
            "organization_id",
            "type",
            "value_key",
            postgresql_where=text("value_key IS NOT NULL"),
        ),
        Index(
            "knowledge_document_tags_value_uq",
            "organization_id",
            "document_id",
            "type",
            "value_key",
            unique=True,
        ),
        Index(
            "knowledge_document_tags_cleared_uq",
            "organization_id",
            "document_id",
            "type",
            unique=True,
            postgresql_where=text("value_key IS NULL"),
        ),
    )


class KnowledgePiece(Base):
    """One searchable piece of a knowledge document: a passage of about 300
    to 500 tokens, or one CSV row as a short card. ``terms`` holds the
    piece's search words from ``hailhq.core.knowledge.text.terms`` (the same
    words the in-call keyword search uses), as lexemes with no parsing, so
    keyword search works for every language. ``organization_id`` is copied
    from the document so every search filters on it directly."""

    __tablename__ = "knowledge_pieces"

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, server_default=text("gen_random_uuid()")
    )
    document_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey(
            "knowledge_documents.id",
            name="knowledge_pieces_document_id_fkey",
            ondelete="CASCADE",
        ),
        nullable=False,
    )
    organization_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), nullable=False
    )
    ordinal: Mapped[int] = mapped_column(Integer, nullable=False)
    text: Mapped[str] = mapped_column(Text, nullable=False)
    # Where the piece starts: a PDF page, or the row number where a table
    # piece starts in its CSV file or Excel sheet (pieces stored before
    # table pieces count the first data row as 1). Null for other files.
    page: Mapped[int | None] = mapped_column(Integer, nullable=True)
    csv_row: Mapped[int | None] = mapped_column(Integer, nullable=True)
    # The unit vector and the model id that made it, both set or both null.
    # Null until the ingest worker's embedding pass reaches the piece; a
    # vector of another model than the configured one is replaced by that
    # pass and ignored by search meanwhile. Keyword search finds the piece
    # either way.
    embedding: Mapped[list[float] | None] = mapped_column(
        HalfVector(EMBEDDING_DIMS), nullable=True
    )
    embedding_model: Mapped[str | None] = mapped_column(Text, nullable=True)
    # The model whose API refused this piece on its own (a 400, 413 or 422
    # while a probe text passed): the embedding pass leaves it to keyword
    # search until the configured model changes or a day passes.
    embedding_refused: Mapped[str | None] = mapped_column(Text, nullable=True)
    embedding_refused_at: Mapped[datetime | None] = mapped_column(TS, nullable=True)
    terms: Mapped[str] = mapped_column(TSVECTOR, nullable=False)

    __table_args__ = (
        UniqueConstraint(
            "document_id", "ordinal", name="knowledge_pieces_document_ordinal_uq"
        ),
        CheckConstraint(
            "page IS NULL OR csv_row IS NULL", name="knowledge_pieces_locator_check"
        ),
        CheckConstraint(
            "(embedding IS NULL) = (embedding_model IS NULL)",
            name="knowledge_pieces_embedding_check",
        ),
        Index("knowledge_pieces_org_idx", "organization_id"),
        Index("knowledge_pieces_terms_idx", "terms", postgresql_using="gin"),
        Index(
            "knowledge_pieces_embedding_idx",
            "embedding",
            postgresql_using="hnsw",
            postgresql_ops={"embedding": "halfvec_cosine_ops"},
        ),
    )
