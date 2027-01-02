"""Hail SDK public client.

Usage::

    from hail import Client

    async with Client(api_key="sk-...") as client:
        call = await client.calls.create(
            to="+15551234567",
            system_prompt="You are calling to confirm a reschedule.",
            recipient_consent=True,
        )
        async for event in client.events.tail(id=f"call:{call.id}"):
            print(event)

The client is async-only. There is no sync facade in v1; build one on top
with ``asyncio.run`` if you need it.
"""

from __future__ import annotations

import asyncio
import base64
import os
import warnings
from collections.abc import AsyncIterator, Mapping, Sequence
from datetime import datetime
from typing import Any, Literal, Self
from urllib.parse import quote
from uuid import UUID

import httpx

from hail._errors import (
    HailConfigError,
    HailConflictError,
    HailError,
    HailVersionConflict,
)
from hail._http import _HailHTTP, generate_idempotency_key
from hail._resource_id import parse_resource_id
from hail.models import (
    TERMINAL_CALL_STATUSES,
    AgentListResponse,
    AgentResponse,
    CallEventResponse,
    CallListResponse,
    CallResponse,
    CallSettings,
    CallStatus,
    EmailAttachmentUploadResponse,
    EmailDomainDnsCheck,
    EmailDomainListResponse,
    EmailDomainResponse,
    EmailInboxListResponse,
    EmailInboxResponse,
    EmailListResponse,
    EmailResponse,
    EmailStatus,
    EventStreamResponse,
    FlowEdge,
    FlowIn,
    FlowNodeIn,
    FlowOut,
    KnowledgeDocumentListResponse,
    KnowledgeDocumentResponse,
    KnowledgeSearchResponse,
    KnowledgeTagFindResponse,
    KnowledgeTagType,
    LLMConfig,
    NumberPlacesResponse,
    NumberQuotesResponse,
    NumberRegionsResponse,
    NumberType,
    PendingCallFlow,
    PendingPurchase,
    PendingPurchaseList,
    PhoneCheckConfirm,
    PhoneCheckCreate,
    PhoneCheckListResponse,
    PhoneCheckMethod,
    PhoneCheckResponse,
    PhoneNumberListResponse,
    PhoneNumberResponse,
    ProviderConfigEntry,
    ProviderConfigListResponse,
    ProviderLayer,
    ProviderValidateResult,
    SenderIdResponse,
    SmsListResponse,
    SmsResponse,
    SmsStatus,
    SuppressionListResponse,
    WhoamiResponse,
    fold_prefix,
)

_DEFAULT_BASE_URL = "https://api.hail.so"
_TAIL_PAGE_SIZE = 1000


def _encode_event_cursor(occurred_at: datetime, event_id: UUID) -> str:
    """Base64-urlsafe (no padding) of ``"<isoformat>|<uuid>"``.

    Mirrors ``hailhq.core.schemas.encode_cursor`` byte-for-byte; the SDK
    can't import core, so the logic is duplicated. Used to synthesize the
    next polling cursor when the server didn't hand one back.
    """
    raw = f"{occurred_at.isoformat()}|{event_id}".encode()
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


class _CallsResource:
    """``client.calls.*`` — POST/GET/LIST against ``/calls``."""

    def __init__(self, http: _HailHTTP) -> None:
        self._http = http

    async def create(
        self,
        *,
        to: str,
        recipient_consent: bool,
        system_prompt: str | None = None,
        llm: LLMConfig | dict[str, Any] | None = None,
        from_: str | None = None,
        first_message: str | None = None,
        language: str | None = None,
        ai_disclosure: bool = True,
        recording_enabled: bool | None = None,
        leave_voicemail: bool | None = None,
        follow_caller_language: bool | None = None,
        metadata: dict[str, Any] | None = None,
        consent_source: str | None = None,
        consent_obtained_at: datetime | None = None,
        message_type: Literal["marketing", "informational"] | None = None,
        tools: list[str] | None = None,
        idempotency_key: str | None = None,
        agent_id: str | UUID | None = None,
        context: str | None = None,
    ) -> CallResponse:
        """Originate an outbound call.

        At least one of ``system_prompt`` (mode A) or a fully-populated
        ``llm`` block (mode B) must be provided — server enforces this with
        a 422; we don't pre-validate so SDK and API stay in lockstep on the
        rule. The two combine: pass both to run your own prompt on your own
        endpoint — the endpoint receives Hail's voice preamble plus your
        prompt as the leading system message. ``recipient_consent`` is
        required — the server 422s without
        it. ``language`` is the call's spoken language for both STT and TTS
        as a lowercase ISO 639-1 code (e.g. ``"fr"``). Omitted: the saved
        agent's language when ``agent_id`` is set, then the workspace
        text-to-speech language, then English. With ``agent_id``, the
        agent's other voice settings stay; a language other than the agent's
        uses that language's default voice.
        STT provider selection is console-BYO-only (no per-call override) —
        configure it on the organization to pin a provider.
        ``ai_disclosure=False`` skips the spoken AI self-disclosure line —
        disabling is your responsibility (US artificial-voice calls and
        several AI bot-disclosure laws require it).
        ``leave_voicemail`` says whether a call that reaches voicemail leaves
        a short message. Omitted: the saved agent's setting, else on.
        ``False``: Hail hangs up without a message.
        ``follow_caller_language`` answers in the caller's language when
        they switch to another one the call can hear and speak (see
        https://hail.so/docs/languages); ``False`` keeps the call in
        ``language``. Omitted: the saved agent's setting, else the
        workspace's (off unless turned on).
        ``context`` carries details for this call only (who you call and
        why, such as a lead's name and request); it goes after the
        instructions and never replaces them. ``system_prompt`` with
        ``agent_id`` replaces the agent's saved instructions for this call:
        to keep them and add details, send ``context`` instead.
        With no ``from_``, the call goes out from the org's oldest active
        number with voice. An org with none can place a few free trial calls
        from a Hail number to its own phone, once that phone is verified with
        a code; the server 422s other calls, with where to get a number.
        ``idempotency_key`` defaults to a fresh UUIDv4.
        """
        body: dict[str, Any] = {"to": to, "recipient_consent": recipient_consent}
        if from_ is not None:
            body["from"] = from_
        if system_prompt is not None:
            body["system_prompt"] = system_prompt
        if first_message is not None:
            body["first_message"] = first_message
        if recording_enabled is not None:
            body["recording_enabled"] = recording_enabled
        if not ai_disclosure:
            body["ai_disclosure"] = False
        if leave_voicemail is not None:
            body["leave_voicemail"] = leave_voicemail
        if follow_caller_language is not None:
            body["follow_caller_language"] = follow_caller_language
        if language is not None:
            body["voice_config"] = {"language": language}
        if metadata is not None:
            body["metadata"] = metadata
        if llm is not None:
            body["llm"] = llm.model_dump() if isinstance(llm, LLMConfig) else llm
        if consent_source is not None:
            body["consent_source"] = consent_source
        if consent_obtained_at is not None:
            body["consent_obtained_at"] = consent_obtained_at.isoformat()
        if message_type is not None:
            body["message_type"] = message_type
        # tools=[] is meaningful (only the tools every call keeps), so include the
        # key for [] too — only omit when the caller left it None.
        if tools is not None:
            body["tools"] = tools
        # A saved agent (client.agents) fills the fields left out above.
        if agent_id is not None:
            body["agent_id"] = str(agent_id)
        if context is not None:
            body["context"] = context

        key = idempotency_key or generate_idempotency_key()
        data = await self._http.request(
            "POST",
            "/calls",
            json=body,
            headers={"Idempotency-Key": key},
        )
        return CallResponse.model_validate(data)

    async def get(self, call_id: str | UUID) -> CallResponse:
        """Fetch a single call by id."""
        cid = str(call_id)
        data = await self._http.request("GET", f"/calls/{cid}")
        return CallResponse.model_validate(data)

    async def list(
        self,
        *,
        cursor: str | None = None,
        limit: int = 50,
        status: CallStatus | None = None,
        to: str | None = None,
    ) -> CallListResponse:
        """Cursor-paginated list, scoped to the caller's organization."""
        params = {"limit": limit, "cursor": cursor, "status": status, "to": to}
        data = await self._http.request("GET", "/calls", params=params)
        return CallListResponse.model_validate(data)

    async def list_suppressions(
        self, *, cursor: str | None = None, limit: int = 50
    ) -> SuppressionListResponse:
        """List numbers your calls may not reach (the person asked on a call
        not to be called again), cursor-paginated."""
        params = {"limit": limit, "cursor": cursor}
        data = await self._http.request("GET", "/calls/suppressions", params=params)
        return SuppressionListResponse.model_validate(data)

    async def delete_suppression(self, number: str) -> None:
        """Remove a number from the call suppression list, to fix a mistake."""
        # Percent-encoded like sms.delete_suppression: '+' stays literal.
        await self._http.request(
            "DELETE", f"/calls/suppressions/{quote(number, safe='+')}"
        )


class _SenderIdResource:
    """``client.sms.sender_id.*`` — read/set the org's custom SMS sender ID."""

    def __init__(self, http: _HailHTTP) -> None:
        self._http = http

    async def get(self) -> SenderIdResponse:
        """Fetch the org's custom sender ID (``None`` when unset)."""
        data = await self._http.request("GET", "/sms/sender-id")
        return SenderIdResponse.model_validate(data)

    async def set(self, value: str | None) -> SenderIdResponse:
        """Set the org's custom sender ID (2-11 alphanumeric chars).

        Pass ``None`` (or an empty string) to clear it: texts with no
        ``from_`` then go out from the org's number. Validation is deferred to the server so SDK and
        API stay in lockstep on the rule.
        """
        body = {"custom_sender_id": value or None}
        data = await self._http.request("PATCH", "/sms/sender-id", json=body)
        return SenderIdResponse.model_validate(data)


class _SmsResource:
    """``client.sms.*`` — POST/GET/LIST against ``/sms``."""

    def __init__(self, http: _HailHTTP) -> None:
        self._http = http
        self.sender_id = _SenderIdResource(http)

    async def create(
        self,
        *,
        to: str,
        body: str,
        recipient_consent: bool,
        from_: str | None = None,
        metadata: dict[str, Any] | None = None,
        consent_source: str | None = None,
        consent_obtained_at: datetime | None = None,
        message_type: Literal["marketing", "informational"] | None = None,
        idempotency_key: str | None = None,
    ) -> SmsResponse:
        """Send an outbound SMS.

        With no ``from_``: destinations where the sender-ID carrier delivers
        a dynamic alphanumeric sender ID unchanged (about 110 countries,
        one table per carrier in core/hailhq/core/sender_id_corridors.py)
        use the org's own sender ID when it set one. Everywhere else, and
        with no sender ID set, the text uses the org's oldest active
        SMS-capable number that can text that country, and the server 422s
        when there is none, with the next step.

        ``recipient_consent`` is required — the server 422s without it.
        ``idempotency_key`` defaults to a fresh UUIDv4.
        """
        fields: dict[str, Any] = {
            "to": to,
            "body": body,
            "recipient_consent": recipient_consent,
        }
        if from_ is not None:
            fields["from"] = from_
        if metadata is not None:
            fields["metadata"] = metadata
        if consent_source is not None:
            fields["consent_source"] = consent_source
        if consent_obtained_at is not None:
            fields["consent_obtained_at"] = consent_obtained_at.isoformat()
        if message_type is not None:
            fields["message_type"] = message_type

        key = idempotency_key or generate_idempotency_key()
        data = await self._http.request(
            "POST", "/sms", json=fields, headers={"Idempotency-Key": key}
        )
        return SmsResponse.model_validate(data)

    async def get(self, sms_id: str | UUID) -> SmsResponse:
        """Fetch a single SMS by id."""
        sid = str(sms_id)
        data = await self._http.request("GET", f"/sms/{sid}")
        return SmsResponse.model_validate(data)

    async def list(
        self,
        *,
        cursor: str | None = None,
        limit: int = 50,
        status: SmsStatus | None = None,
        to: str | None = None,
    ) -> SmsListResponse:
        """Cursor-paginated list, scoped to the caller's organization."""
        params = {"limit": limit, "cursor": cursor, "status": status, "to": to}
        data = await self._http.request("GET", "/sms", params=params)
        return SmsListResponse.model_validate(data)

    async def list_suppressions(
        self, *, cursor: str | None = None, limit: int = 50
    ) -> SuppressionListResponse:
        """List opted-out (STOP/START) numbers, cursor-paginated."""
        params = {"limit": limit, "cursor": cursor}
        data = await self._http.request("GET", "/sms/suppressions", params=params)
        return SuppressionListResponse.model_validate(data)

    async def delete_suppression(self, number: str) -> None:
        """Remove a number from the opt-out list (manual correction only)."""
        # Percent-encode the number so reserved delimiters ('#', '?', space)
        # land in the path instead of being parsed as a fragment/query; '+'
        # is path-legal and kept literal so E.164 numbers pass through as-is.
        await self._http.request(
            "DELETE", f"/sms/suppressions/{quote(number, safe='+')}"
        )


class _EmailsResource:
    """``client.emails.*`` — POST/GET/LIST against ``/emails``."""

    def __init__(self, http: _HailHTTP) -> None:
        self._http = http

    async def create(
        self,
        *,
        to: list[str],
        subject: str,
        recipient_consent: bool,
        body_text: str | None = None,
        body_html: str | None = None,
        from_: str | None = None,
        from_name: str | None = None,
        cc: list[str] | None = None,
        bcc: list[str] | None = None,
        reply_to: str | None = None,
        metadata: dict[str, Any] | None = None,
        consent_source: str | None = None,
        consent_obtained_at: datetime | None = None,
        message_type: Literal["marketing", "informational"] | None = None,
        attachment_ids: list[str | UUID] | None = None,
        idempotency_key: str | None = None,
    ) -> EmailResponse:
        """Send an outbound email.

        At least one of ``body_text`` / ``body_html`` is required; the
        server returns 422 if neither is supplied. Prefer including
        ``body_html``: open and click tracking only works for emails
        with an HTML body. A plain-text-only email still gets sent,
        delivered, and bounce events, but opens and clicks are never
        tracked. ``recipient_consent``
        is required — the server 422s without it. ``from_`` is optional
        while the org has one verified custom domain, which wins over the
        hail-mail address, or only a hail-mail address. With several
        verified custom domains the server 422s and you must name one (read
        ``default_from`` from :meth:`Client.email_domains.list`). With no
        verified sender it auto-mints a hail-mail address
        (operator-configured).
        ``idempotency_key`` defaults to a fresh UUIDv4.
        """
        # Build the body with the wire-side ``"from"`` alias. We don't
        # construct EmailCreate then dump it — caller might pass values
        # the server-side validator accepts but the SDK one rejects (e.g.
        # a recipient with an unusual TLD); keeping pre-validation off
        # mirrors how _CallsResource defers to the server.
        body: dict[str, Any] = {
            "to": list(to),
            "subject": subject,
            "recipient_consent": recipient_consent,
        }
        if from_ is not None:
            body["from"] = from_
        if from_name is not None:
            body["from_name"] = from_name
        if body_text is not None:
            body["body_text"] = body_text
        if body_html is not None:
            body["body_html"] = body_html
        if cc:
            body["cc"] = list(cc)
        if bcc:
            body["bcc"] = list(bcc)
        if reply_to is not None:
            body["reply_to"] = reply_to
        if metadata is not None:
            body["metadata"] = metadata
        if consent_source is not None:
            body["consent_source"] = consent_source
        if consent_obtained_at is not None:
            body["consent_obtained_at"] = consent_obtained_at.isoformat()
        if message_type is not None:
            body["message_type"] = message_type
        if attachment_ids:
            body["attachment_ids"] = [str(a) for a in attachment_ids]

        key = idempotency_key or generate_idempotency_key()
        data = await self._http.request(
            "POST",
            "/emails",
            json=body,
            headers={"Idempotency-Key": key},
        )
        return EmailResponse.model_validate(data)

    async def get(self, email_id: str | UUID) -> EmailResponse:
        """Fetch a single email by id."""
        eid = str(email_id)
        data = await self._http.request("GET", f"/emails/{eid}")
        return EmailResponse.model_validate(data)

    async def list(
        self,
        *,
        cursor: str | None = None,
        limit: int = 50,
        status: EmailStatus | None = None,
        direction: Literal["outbound", "inbound"] | None = None,
    ) -> EmailListResponse:
        """Cursor-paginated list, scoped to the caller's organization."""
        params = {
            "limit": limit,
            "cursor": cursor,
            "status": status,
            "direction": direction,
        }
        data = await self._http.request("GET", "/emails", params=params)
        return EmailListResponse.model_validate(data)

    async def events(
        self,
        email_id: str | UUID,
        *,
        cursor: str | None = None,
        limit: int | None = None,
    ) -> dict[str, Any]:
        """Delivery/engagement timeline for one email.

        Cursor-paginated: pass ``cursor`` from a previous response's
        ``next_cursor`` to fetch the next page.
        """
        eid = str(email_id)
        params: dict[str, Any] = {}
        if cursor is not None:
            params["cursor"] = cursor
        if limit is not None:
            params["limit"] = limit
        return await self._http.request(
            "GET", f"/emails/{eid}/events", params=params or None
        )

    async def stats(
        self,
        *,
        from_: str | datetime | None = None,
        to: str | datetime | None = None,
        bucket: str = "day",
    ) -> dict[str, Any]:
        """Account-level deliverability stats for a time window."""
        params: dict[str, Any] = {"bucket": bucket}
        if from_ is not None:
            params["from"] = from_.isoformat() if isinstance(from_, datetime) else from_
        if to is not None:
            params["to"] = to.isoformat() if isinstance(to, datetime) else to
        return await self._http.request("GET", "/emails/stats", params=params)

    async def list_suppressions(
        self, *, cursor: str | None = None, limit: int = 50
    ) -> SuppressionListResponse:
        """List suppressed addresses (bounce, complaint, unsubscribe), cursor-paginated."""
        params = {"limit": limit, "cursor": cursor}
        data = await self._http.request("GET", "/emails/suppressions", params=params)
        return SuppressionListResponse.model_validate(data)

    async def delete_suppression(self, address: str) -> None:
        """Remove an address from the suppression list (manual correction only)."""
        # Percent-encode reserved characters ('/', '#', '?', '+') so the
        # address stays one path segment.
        await self._http.request(
            "DELETE", f"/emails/suppressions/{quote(address, safe='@')}"
        )


class _EmailAttachmentsResource:
    """``client.email_attachments.*`` — upload files to attach to outbound email."""

    def __init__(self, http: _HailHTTP) -> None:
        self._http = http

    async def create(
        self, *, filename: str, content: bytes, content_type: str
    ) -> EmailAttachmentUploadResponse:
        """Upload a file; returns a reusable id for ``emails.create(attachment_ids=...)``."""
        data = await self._http.request_multipart(
            "POST",
            "/email-attachments",
            files={"file": (filename, content, content_type)},
        )
        return EmailAttachmentUploadResponse.model_validate(data)


def _prefix_fields(
    workspace: str | None,
    name: str | None,
    user: str | None,
    org: str | None,
) -> dict[str, str]:
    """Body keys for the two hail-mail prefixes.

    ``local_prefix_user`` and ``local_prefix_org`` are the deprecated names of
    ``local_prefix_workspace`` and ``local_prefix_name``. A value passed under
    a deprecated name is sent under that name, so a server from before the
    rename still accepts it. New names are sent as new names.
    """
    body: dict[str, str] = {}
    for new, value, old, old_value in (
        ("local_prefix_workspace", workspace, "local_prefix_user", user),
        ("local_prefix_name", name, "local_prefix_org", org),
    ):
        if old_value is not None:
            warnings.warn(
                f"{old} is deprecated; use {new}", DeprecationWarning, stacklevel=3
            )
            if value is not None and fold_prefix(value) != fold_prefix(old_value):
                raise ValueError(
                    f"{old} is the deprecated name of {new}, and the two values "
                    f"differ; pass only {new}"
                )
            if value is None:
                body[old] = old_value
                continue
        if value is not None:
            body[new] = value
    return body


class _EmailDomainsResource:
    """``client.email_domains.*`` — manage SES identities."""

    def __init__(self, http: _HailHTTP) -> None:
        self._http = http

    async def create(
        self,
        *,
        kind: str,
        domain: str | None = None,
        local_prefix_workspace: str | None = None,
        local_prefix_name: str | None = None,
        local_prefix_user: str | None = None,
        local_prefix_org: str | None = None,
        idempotency_key: str | None = None,
    ) -> EmailDomainResponse:
        """Register an email domain.

        ``kind`` is ``'hail_mail'`` (server composes
        ``<local_prefix_workspace>+<local_prefix_name>@<base>``, or
        ``<local_prefix_workspace>@<base>`` for ``local_prefix_name=""``) or
        ``'custom'`` (tenant DNS — server returns DKIM CNAMEs to publish).
        Leaving ``local_prefix_name`` out lets the server pick a name.
        ``local_prefix_user`` / ``local_prefix_org`` are deprecated names of
        the two prefixes. Validation is deferred to the server so SDK and
        API stay in lockstep on the rule set.
        """
        body: dict[str, Any] = {"kind": kind}
        if domain is not None:
            body["domain"] = domain
        body.update(
            _prefix_fields(
                local_prefix_workspace,
                local_prefix_name,
                local_prefix_user,
                local_prefix_org,
            )
        )

        key = idempotency_key or generate_idempotency_key()
        data = await self._http.request(
            "POST",
            "/email-domains",
            json=body,
            headers={"Idempotency-Key": key},
        )
        return EmailDomainResponse.model_validate(data)

    async def get(self, domain_id: str | UUID) -> EmailDomainResponse:
        """Fetch a single email domain by id."""
        did = str(domain_id)
        data = await self._http.request("GET", f"/email-domains/{did}")
        return EmailDomainResponse.model_validate(data)

    async def list(
        self,
        *,
        cursor: str | None = None,
        limit: int = 50,
    ) -> EmailDomainListResponse:
        """Cursor-paginated list, scoped to the caller's organization."""
        params = {"limit": limit, "cursor": cursor}
        data = await self._http.request("GET", "/email-domains", params=params)
        return EmailDomainListResponse.model_validate(data)

    async def verify(self, domain_id: str | UUID) -> EmailDomainResponse:
        """Re-poll the email provider for a custom row's DKIM status.

        No-op on hail-mail rows (they're verified by construction);
        returns the row's current shape so callers can treat both kinds
        uniformly.
        """
        did = str(domain_id)
        data = await self._http.request("POST", f"/email-domains/{did}/verify")
        return EmailDomainResponse.model_validate(data)

    async def dns_check(self, domain_id: str | UUID) -> EmailDomainDnsCheck:
        """Guided DNS check: detect the tenant's DNS host and confirm published records.

        Read-only — runs live lookups against public DNS and never touches
        ``verification_status``; SES stays the authority for that (see
        :meth:`verify`). ``kind='hail_mail'`` rows do no DNS lookups at all —
        the shared hail-mail domain has nothing for the tenant to publish.

        Example::

            check = await client.email_domains.dns_check(domain_id)
            if check.dns_provider:
                print(check.dns_provider.name, check.dns_provider.dns_url)
            for record in check.records:
                print(record.type, record.name, "seen" if record.observed else "missing")
            if not check.dmarc.present:
                print("suggested DMARC:", check.dmarc.suggested)
        """
        did = str(domain_id)
        data = await self._http.request("GET", f"/email-domains/{did}/dns-check")
        return EmailDomainDnsCheck.model_validate(data)

    async def patch(
        self,
        domain_id: str | UUID,
        *,
        local_prefix_workspace: str | None = None,
        local_prefix_name: str | None = None,
        local_prefix_user: str | None = None,
        local_prefix_org: str | None = None,
        inbound_enabled: bool | None = None,
        forward_to: list[str] | None = None,
        webhook_url: str | None = None,
        forward_rate_per_hour: int | None = None,
        sends_enabled: bool | None = None,
        email_agent_id: str | UUID | None = None,
        email_agent_scope: str | None = None,
        clear_email_agent: bool = False,
        clear_local_prefix_name: bool = False,
    ) -> EmailDomainResponse:
        """Edit hail-mail prefixes, inbound action settings, and the agent route.

        Prefix edits (``local_prefix_workspace``/``local_prefix_name``; the
        deprecated names ``local_prefix_user``/``local_prefix_org`` still
        work) only apply to hail_mail rows. ``clear_local_prefix_name=True``
        removes the name, so the address becomes ``<workspace>@<base>``;
        passing it with a name raises ``ValueError``. Inbound action fields (``inbound_enabled``,
        ``forward_to``, ``webhook_url``, ``forward_rate_per_hour``) apply
        to any kind. Setting ``webhook_url`` mints a fresh secret and
        returns it once in the response's ``webhook_secret``.

        ``sends_enabled=False`` turns a custom domain off: it is skipped as a
        default sender, a send naming it is refused, and its agent stops
        replying. ``True`` turns it back on. Only custom rows take it.

        ``email_agent_id`` makes an agent answer mail to this address;
        ``clear_email_agent=True`` stops that, and passing both raises
        ``ValueError``. ``email_agent_scope`` is ``"members"`` (verified org
        members) or ``"anyone"``. A new agent starts at ``"members"`` unless
        the same call names a scope.
        """
        if clear_email_agent and email_agent_id is not None:
            raise ValueError("use email_agent_id or clear_email_agent, not both")
        if clear_local_prefix_name and (
            local_prefix_name is not None or local_prefix_org is not None
        ):
            raise ValueError(
                "use local_prefix_name or clear_local_prefix_name, not both"
            )
        body: dict[str, Any] = _prefix_fields(
            local_prefix_workspace,
            local_prefix_name,
            local_prefix_user,
            local_prefix_org,
        )
        if clear_local_prefix_name:
            body["local_prefix_name"] = None
        if inbound_enabled is not None:
            body["inbound_enabled"] = inbound_enabled
        if forward_to is not None:
            body["forward_to"] = list(forward_to)
        if webhook_url is not None:
            body["webhook_url"] = webhook_url
        if forward_rate_per_hour is not None:
            body["forward_rate_per_hour"] = forward_rate_per_hour
        if sends_enabled is not None:
            body["sends_enabled"] = sends_enabled
        if clear_email_agent:
            body["email_agent_id"] = None
        elif email_agent_id is not None:
            body["email_agent_id"] = str(email_agent_id)
        if email_agent_scope is not None:
            body["email_agent_scope"] = email_agent_scope
        did = str(domain_id)
        data = await self._http.request("PATCH", f"/email-domains/{did}", json=body)
        return EmailDomainResponse.model_validate(data)

    async def rotate_webhook_secret(self, domain_id: str | UUID) -> str:
        """Rotate the per-domain webhook secret; returns the new plaintext."""
        did = str(domain_id)
        data = await self._http.request(
            "POST", f"/email-domains/{did}/rotate-webhook-secret"
        )
        return data["webhook_secret"]

    async def delete(self, domain_id: str | UUID) -> None:
        """Remove an email domain. SES identity is deleted for custom rows."""
        did = str(domain_id)
        await self._http.request("DELETE", f"/email-domains/{did}")


class _EmailInboxesResource:
    """``client.email_inboxes.*`` — named email inboxes on an email domain.

    An email inbox is ``<workspace>+<name>@<base>`` on the hail-mail address,
    or ``<name>@<domain>`` on a custom domain. Mail to it goes to its own
    agent; with none, the domain's agent answers."""

    def __init__(self, http: _HailHTTP) -> None:
        self._http = http

    async def list(self, domain_id: str | UUID) -> EmailInboxListResponse:
        """The email inboxes of one email domain, oldest first."""
        data = await self._http.request("GET", f"/email-domains/{domain_id}/inboxes")
        return EmailInboxListResponse.model_validate(data)

    async def create(
        self,
        domain_id: str | UUID,
        *,
        name: str,
        agent_id: str | UUID | None = None,
        agent_scope: str | None = None,
    ) -> EmailInboxResponse:
        """Create an email inbox. ``agent_id`` answers its mail (None: the
        domain's agent); ``agent_scope`` is ``"members"`` (default) or
        ``"anyone"``."""
        body: dict[str, Any] = {"name": name}
        if agent_id is not None:
            body["agent_id"] = str(agent_id)
        if agent_scope is not None:
            body["agent_scope"] = agent_scope
        data = await self._http.request(
            "POST", f"/email-domains/{domain_id}/inboxes", json=body
        )
        return EmailInboxResponse.model_validate(data)

    async def update(
        self,
        inbox_id: str | UUID,
        *,
        name: str | None = None,
        agent_id: str | UUID | None = None,
        agent_scope: str | None = None,
        clear_agent: bool = False,
    ) -> EmailInboxResponse:
        """Rename an email inbox, or change its agent or scope.
        ``clear_agent=True`` hands its mail back to the domain's agent;
        passing it with ``agent_id`` raises ``ValueError``. A new agent starts
        at ``"members"`` unless the same call names a scope."""
        if clear_agent and agent_id is not None:
            raise ValueError("use agent_id or clear_agent, not both")
        body: dict[str, Any] = {}
        if name is not None:
            body["name"] = name
        if clear_agent:
            body["agent_id"] = None
        elif agent_id is not None:
            body["agent_id"] = str(agent_id)
        if agent_scope is not None:
            body["agent_scope"] = agent_scope
        data = await self._http.request(
            "PATCH", f"/email-inboxes/{inbox_id}", json=body
        )
        return EmailInboxResponse.model_validate(data)

    async def delete(self, inbox_id: str | UUID) -> None:
        """Delete an email inbox. Cannot be undone; its mail then goes to the
        domain's agent."""
        await self._http.request("DELETE", f"/email-inboxes/{inbox_id}")


class _NumbersResource:
    """``client.numbers.*`` — acquire/list/get dedicated phone numbers.

    A dedicated PhoneNumber is a cross-channel resource (voice + SMS), not
    SMS-specific. Capabilities are fixed by the carrier at purchase time.
    """

    def __init__(self, http: _HailHTTP) -> None:
        self._http = http

    async def acquire(
        self,
        *,
        country: str,
        number_type: NumberType | None = None,
        capabilities: list[Literal["voice", "sms"]] | None = None,
        quote_id: str | UUID | None = None,
        expected_total_cents: int | None = None,
        idempotency_key: str | None = None,
        area_code: str | None = None,
        city: str | None = None,
        region: str | None = None,
        contains: str | None = None,
        ends_with: str | None = None,
        e164: str | None = None,
        subject_type: Literal["person", "business"] | None = None,
        verification_id: str | UUID | None = None,
    ) -> PhoneNumberResponse:
        """Buy a dedicated number from a live quote.

        ``country`` is an ISO 3166-1 alpha-2 code (e.g. ``"US"``). With a
        ``quote_id`` (from :meth:`quotes`) that exact offer is bought; its type
        comes from the quote unless you pass ``number_type`` (a different one
        is a 422). Without one, this calls :meth:`quotes` for ``number_type``
        (default ``"local"``) and ``capabilities`` (default voice and SMS),
        then buys the cheapest ready offer (monthly plus setup). It raises
        ``HailError`` if no offer is ready to buy. ``area_code``, ``city``,
        ``contains``, ``ends_with`` and ``e164`` restrict the quote as in
        :meth:`quotes`; they cannot be passed with ``quote_id``. ``expected_total_cents`` is the monthly plus setup price you
        expect to pay now; the order is refused with 409 if the quote differs.
        ``idempotency_key`` defaults to a fresh UUIDv4 and covers the
        purchase only. ``verification_id`` picks which approved
        verification buys a number that needs one: the ``id`` of one of the
        offer's ``verifications`` (each has the person's or company's
        ``subject_name``). It is needed only when more than one is approved
        (422 without it). ``subject_type`` (``"person"`` or ``"business"``)
        keeps only that kind.
        """
        if quote_id is not None and any(
            v is not None for v in (contains, ends_with, e164)
        ):
            raise HailError(
                "quote_id buys that one offer: leave out contains, ends_with "
                "and e164"
            )
        if quote_id is None:
            offers = await self.quotes(
                country=country,
                capabilities=capabilities or ["voice", "sms"],
                number_type=number_type or "local",
                area_code=area_code,
                city=city,
                region=region,
                contains=contains,
                ends_with=ends_with,
                e164=e164,
            )
            # A by_request offer is never bought here: support orders it.
            ready = [
                o
                for o in offers.offers
                if o.readiness == "ready" and o.quote_id and not o.by_request
                # A verification belongs to one carrier's offers.
                and (
                    verification_id is None
                    or any(
                        str(v.id) == str(verification_id) and v.state == "approved"
                        for v in o.verifications
                    )
                )
            ]
            if not ready and offers.offers and all(o.by_request for o in offers.offers):
                raise HailError(
                    f"numbers in {country.upper()} ({number_type or 'local'}) are "
                    "set up by our team, not bought through the API; ask support "
                    "for one"
                )
            if not offers.offers and e164 is not None:
                raise HailError(
                    f"no {number_type or 'local'} offer for {e164}: it is no "
                    "longer available, or number_type and capabilities differ "
                    "from its first quote"
                )
            if not offers.offers and (contains is not None or ends_with is not None):
                raise HailError(
                    f"no free number in {country.upper()} has those digits now; "
                    "try other digits"
                )
            if not ready and e164 is not None:
                raise HailError(
                    f"{e164} needs an approved verification before you can buy "
                    "it; see its offer with quotes(e164=...)"
                )
            if not ready:
                raise HailError(
                    f"no number ready to buy in {country.upper()}; complete "
                    "regulatory verification or try another number_type"
                )
            quote_id = min(
                ready, key=lambda o: o.monthly_cents + o.setup_cents
            ).quote_id
        body: dict[str, Any] = {"country_code": country, "quote_id": str(quote_id)}
        if number_type is not None:
            body["number_type"] = number_type
        if expected_total_cents is not None:
            body["expected_total_cents"] = expected_total_cents
        if subject_type is not None:
            body["subject_type"] = subject_type
        if verification_id is not None:
            body["verification_id"] = str(verification_id)
        key = idempotency_key or generate_idempotency_key()
        data = await self._http.request(
            "POST",
            "/numbers",
            json=body,
            headers={"Idempotency-Key": key},
        )
        return PhoneNumberResponse.model_validate(data)

    async def quotes(
        self,
        *,
        country: str,
        capabilities: list[Literal["voice", "sms"]],
        number_type: NumberType | None = None,
        area_code: str | None = None,
        city: str | None = None,
        region: str | None = None,
        contains: str | None = None,
        ends_with: str | None = None,
        e164: str | None = None,
    ) -> NumberQuotesResponse:
        """Compare live inventory, rental/setup costs and regulatory readiness.

        ``area_code`` is an area code or the first digits of the number, as
        dialed in the country (``"020"`` London, ``"480"`` Arizona).
        ``city`` (such as ``"London"``) limits offers to that city; each
        offer's ``locality`` and ``region`` tell same-named cities apart.
        ``region`` (US/CA state code, with ``city``) is optional.

        ``contains`` (such as ``"777"``) or ``ends_with`` (such as
        ``"2026"``) finds numbers by their digits: 2 to 10 digits after the
        country code, one of the two. They work alone, with ``city``, and in
        the US and Canada with a 3-digit ``area_code``. A search returns a
        longer list; no offers means no free number has those digits now.

        ``e164`` (such as ``"+14155550123"``) quotes one exact number again,
        for example after its quote expired. Pass it alone, with the same
        ``capabilities`` and ``number_type`` as the first quote. No offers
        means the number is no longer available.

        Hail compares every carrier and does not say which one backs an
        offer. Pass the selected quote_id to acquire (or call acquire without one to buy the cheapest ready offer). A quote is organization-scoped
        and expires; acquisition rechecks it before reserving credits.
        """
        body: dict[str, Any] = {
            "country_code": country.upper(),
            "capabilities": capabilities,
            "number_type": number_type,
        }
        if area_code is not None:
            body["area_code"] = area_code
        if city is not None:
            body["city"] = city
        if region is not None:
            body["region"] = region
        if contains is not None:
            body["contains"] = contains
        if ends_with is not None:
            body["ends_with"] = ends_with
        if e164 is not None:
            body["e164"] = e164
        data = await self._http.request("POST", "/numbers/quotes", json=body)
        return NumberQuotesResponse.model_validate(data)

    async def create_pending_purchase(
        self,
        *,
        quote_id: str | UUID,
        subject_type: Literal["person", "business"],
        expected_total_cents: int | None = None,
        connect_agent_id: str | UUID | None = None,
        call_flow: FlowIn | PendingCallFlow | Mapping[str, Any] | None = None,
    ) -> PendingPurchase:
        """Let Hail buy a quoted number once its documents are approved.

        For an offer whose ``readiness`` is ``"verification_required"``; the
        quote may have expired. Hail buys it when a verification of
        ``subject_type`` for its country and type is approved: that number,
        or the closest one of the same type at the quoted setup plus first
        month or less. With no documents sent for this number, an approval
        you already have buys it after 24 hours. Credits pay it then. Asking again for the same number
        returns the same purchase. ``expected_total_cents`` is the monthly
        plus setup price you agree to; a different quoted price is a 409.
        ``connect_agent_id`` is the agent that answers the number's calls and
        texts once Hail buys it. ``call_flow`` is what happens when someone
        calls it, with the fields of :meth:`set_call_flow` (its ``version`` is
        not used): the agent then answers the texts only. Asking again with
        another agent or flow changes it, and so does
        :meth:`update_pending_purchase`, which can also remove one. Raises
        :class:`HailValidationError` on 422, with every broken rule in
        ``detail``.
        """
        body: dict[str, Any] = {
            "quote_id": str(quote_id),
            "subject_type": subject_type,
        }
        if expected_total_cents is not None:
            body["expected_total_cents"] = expected_total_cents
        if connect_agent_id is not None:
            body["connect_agent_id"] = str(connect_agent_id)
        if call_flow is not None:
            body["call_flow"] = self._flow_body(call_flow)
        data = await self._http.request("POST", "/numbers/pending-purchases", json=body)
        return PendingPurchase.model_validate(data)

    _KEEP = object()

    @staticmethod
    def _flow_body(
        flow: FlowIn | PendingCallFlow | Mapping[str, Any],
    ) -> dict[str, Any]:
        if isinstance(flow, PendingCallFlow):
            flow = flow.model_dump()
        return FlowIn.model_validate(flow).model_dump(mode="json", exclude_none=True)

    async def update_pending_purchase(
        self,
        purchase_id: str | UUID,
        *,
        connect_agent_id: str | UUID | None | object = _KEEP,
        call_flow: FlowIn | PendingCallFlow | Mapping[str, Any] | None | object = _KEEP,
    ) -> PendingPurchase:
        """Change who answers a number while Hail waits to buy it.

        Both mean what they do in :meth:`create_pending_purchase`. ``None``
        removes one, and an argument left out keeps what is saved. This never
        starts a stopped purchase again: that is a 404. A bought one is a 409:
        use :meth:`route` and :meth:`set_call_flow` with its number.
        """
        body: dict[str, Any] = {}
        if connect_agent_id is not self._KEEP:
            body["connect_agent_id"] = (
                None if connect_agent_id is None else str(connect_agent_id)
            )
        if call_flow is not self._KEEP:
            body["call_flow"] = (
                None if call_flow is None else self._flow_body(call_flow)
            )
        data = await self._http.request(
            "PATCH", f"/numbers/pending-purchases/{purchase_id}", json=body
        )
        return PendingPurchase.model_validate(data)

    async def list_pending_purchases(self) -> PendingPurchaseList:
        """Numbers Hail buys on approval, waiting ones first, with the ones it
        bought or stopped on in the last days."""
        data = await self._http.request("GET", "/numbers/pending-purchases")
        return PendingPurchaseList.model_validate(data)

    async def cancel_pending_purchase(self, purchase_id: str | UUID) -> None:
        """Stop one: Hail does not buy the number. 409 if it is bought. The
        verification you filed stays."""
        await self._http.request("DELETE", f"/numbers/pending-purchases/{purchase_id}")

    async def get(self, number_id: str | UUID) -> PhoneNumberResponse:
        """Fetch a single dedicated number by id."""
        nid = str(number_id)
        data = await self._http.request("GET", f"/numbers/{nid}")
        return PhoneNumberResponse.model_validate(data)

    async def list(
        self,
        *,
        cursor: str | None = None,
        limit: int = 50,
    ) -> PhoneNumberListResponse:
        """Cursor-paginated list, scoped to the caller's organization."""
        params = {"limit": limit, "cursor": cursor}
        data = await self._http.request("GET", "/numbers", params=params)
        return PhoneNumberListResponse.model_validate(data)

    async def places(
        self,
        country_code: str,
        query: str,
        *,
        capabilities: list[Literal["voice", "sms"]] | None = None,
    ) -> NumberPlacesResponse:
        """Places with local numbers in stock for what a person typed.

        ``query`` (2 to 64 characters) is a city, a nickname (``"nyc"``) or
        a part of a city (``"Brooklyn"``). Returns up to 5 places, best
        match first, each with a local number that has ``capabilities``
        (default ``["voice", "sms"]``) in stock now. Pass a place's ``city``
        and ``region`` to :meth:`quotes` with ``number_type="local"`` and the
        same ``capabilities``. No match is an empty ``places`` list.
        ``incomplete`` is True when the place lookup or a carrier did not
        answer, so the list may be short: try again in a moment. An empty
        ``capabilities`` list raises ``ValueError``: leave it out for the
        default.
        """
        if capabilities is not None and not capabilities:
            raise ValueError(
                "capabilities needs voice, sms or both; leave it out for both"
            )
        params: dict[str, Any] = {
            "country_code": country_code.upper(),
            "query": query,
        }
        if capabilities is not None:
            params["capabilities"] = list(dict.fromkeys(capabilities))
        data = await self._http.request("GET", "/numbers/places", params=params)
        return NumberPlacesResponse.model_validate(data)

    async def regions(self) -> NumberRegionsResponse:
        """US state and Canadian province codes that :meth:`quotes` accepts
        as ``region`` (optional, with ``city``)."""
        data = await self._http.request("GET", "/numbers/regions")
        return NumberRegionsResponse.model_validate(data)

    async def enable_sms(self, number_id: str | UUID) -> PhoneNumberResponse:
        """Attach a Messaging Service so the number can send SMS.

        422s if the number lacks the ``sms`` capability (fixed at purchase
        time) — acquire an SMS-capable number instead.
        """
        nid = str(number_id)
        data = await self._http.request("POST", f"/numbers/{nid}/enable-sms")
        return PhoneNumberResponse.model_validate(data)

    async def route(
        self,
        number_id: str | UUID,
        *,
        voice_agent_id: str | UUID | None | object = _KEEP,
        sms_agent_id: str | UUID | None | object = _KEEP,
    ) -> PhoneNumberResponse:
        """Choose which agent answers this number (``PATCH /numbers/{id}``).

        ``voice_agent_id`` registers the number for inbound calls at the
        carrier and on Hail's LiveKit inbound trunk; pass ``None`` to stop
        answering calls. ``sms_agent_id`` makes the agent reply to texts;
        ``None`` sends texts to your webhooks only. An argument left out
        keeps its value.

        ``voice_agent_id`` works on a number with no call flow, or one where
        a single agent answers. On any other call flow, the flow's first
        agent (``None`` for a flow that rings a phone first) keeps the flow,
        so that phone keeps ringing, and any other value is a 409. Use
        :meth:`set_call_flow` to change that flow, or
        :meth:`delete_call_flow` to stop the calls.
        """
        body: dict[str, Any] = {}
        if voice_agent_id is not self._KEEP:
            body["voice_agent_id"] = (
                None if voice_agent_id is None else str(voice_agent_id)
            )
        if sms_agent_id is not self._KEEP:
            body["sms_agent_id"] = None if sms_agent_id is None else str(sms_agent_id)
        data = await self._http.request("PATCH", f"/numbers/{number_id}", json=body)
        return PhoneNumberResponse.model_validate(data)

    async def get_call_flow(self, number_id: str | UUID) -> FlowOut:
        """The number's call flow: steps, arrows, people to ring, settings.

        404s if the number has no flow. Send ``version`` back with your next
        :meth:`set_call_flow`.
        """
        data = await self._http.request("GET", f"/numbers/{number_id}/call-flow")
        return FlowOut.model_validate(data)

    async def set_call_flow(
        self,
        number_id: str | UUID,
        *,
        nodes: Sequence[FlowNodeIn | Mapping[str, Any]],
        edges: Sequence[FlowEdge | Mapping[str, Any]],
        version: int | None = None,
        layout: Mapping[str, Any] | None = None,
        show_caller_number: bool = True,
        recording_enabled: bool = False,
        language: str = "en",
    ) -> FlowOut:
        """Replace the number's whole call flow (``PUT``).

        Pass ``version`` as you last read it; leave it out for the first flow.
        A setting left out goes back to its default and an empty ``layout``
        clears the console's drawing, so an edit of a read flow passes its
        ``layout``, ``show_caller_number``, ``recording_enabled`` and
        ``language`` back too.
        Example, "AI agent answers": ``nodes=[{"key": "start", "kind":
        "start"}, {"key": "agent", "kind": "agent", "agent_id": agent_id}]``
        and ``edges=[{"from_key": "start", "to_key": "agent", "kind":
        "next"}]``. A ring step lists ``targets``: contact ids or
        ``member:<id>``, whose phones a phone check has verified.

        Raises :class:`HailVersionConflict` on 409 (the flow changed since
        ``version``: read it again) and :class:`HailValidationError` on 422
        (``detail`` lists every broken rule, each with the step key in
        ``loc``, then the field when the rule is about one field).
        """
        flow = FlowIn.model_validate(
            {
                "nodes": nodes,
                "edges": edges,
                "layout": layout,
                "show_caller_number": show_caller_number,
                "recording_enabled": recording_enabled,
                "language": language,
                "version": version,
            }
        )
        try:
            data = await self._http.request(
                "PUT",
                f"/numbers/{number_id}/call-flow",
                json=flow.model_dump(mode="json", exclude_none=True),
                # A 5xx may come after the save: a retry with the same
                # version would report a conflict, and a failed number
                # registration would run again.
                retry=False,
            )
        except HailConflictError as exc:
            # This route has no Idempotency-Key: a 409 means a stale version.
            raise HailVersionConflict(
                str(exc),
                status_code=exc.status_code,
                detail=exc.detail,
                response_text=exc.response_text,
            ) from exc
        return FlowOut.model_validate(data)

    async def delete_call_flow(self, number_id: str | UUID) -> None:
        """Remove the number's call flow. The number stops answering calls."""
        await self._http.request("DELETE", f"/numbers/{number_id}/call-flow")


class _PhoneChecksResource:
    """``client.phone_checks.*`` — prove a phone is yours before a call flow
    rings it. Hail sends a 6-digit code; :meth:`confirm` checks it."""

    def __init__(self, http: _HailHTTP) -> None:
        self._http = http

    async def start(
        self,
        *,
        phone_e164: str,
        method: PhoneCheckMethod,
        language: str = "en",
    ) -> PhoneCheckResponse:
        """Send a code to ``phone_e164`` by ``"sms"`` or ``"call"``.

        ``language`` is what a code call speaks. Code texts and calls are
        free and need no credits or plan. Past a limit, the API answers
        ``429`` with when to try again, and ``Retry-After``
        gives the wait in seconds. A ``429`` also comes while a code call is
        still ringing.
        """
        body = PhoneCheckCreate(phone_e164=phone_e164, method=method, language=language)
        data = await self._http.request(
            "POST", "/phone-checks", json=body.model_dump(mode="json")
        )
        return PhoneCheckResponse.model_validate(data)

    async def get(self, check_id: str | UUID) -> PhoneCheckResponse:
        """One phone check. After a code by call, ``last_call`` says how the
        call ended; ``methods`` says how to offer a new code."""
        data = await self._http.request("GET", f"/phone-checks/{check_id}")
        return PhoneCheckResponse.model_validate(data)

    async def confirm(self, check_id: str | UUID, *, code: str) -> PhoneCheckResponse:
        """Confirm the 6-digit code the phone received."""
        body = PhoneCheckConfirm(code=code)
        data = await self._http.request(
            "POST",
            f"/phone-checks/{check_id}/confirm",
            json=body.model_dump(mode="json"),
        )
        return PhoneCheckResponse.model_validate(data)

    async def stop(self, check_id: str | UUID) -> PhoneCheckResponse:
        """Stop a phone: call flows do not ring it until a new code is
        confirmed. Any open code ends."""
        data = await self._http.request("DELETE", f"/phone-checks/{check_id}")
        return PhoneCheckResponse.model_validate(data)

    async def list(
        self, *, cursor: str | None = None, limit: int | None = None
    ) -> PhoneCheckListResponse:
        """Phone checks, newest first. Pass ``next_cursor`` as ``cursor``."""
        data = await self._http.request(
            "GET", "/phone-checks", params={"cursor": cursor, "limit": limit}
        )
        return PhoneCheckListResponse.model_validate(data)


class _AgentsResource:
    """``client.agents.*`` — the saved brains numbers answer with."""

    def __init__(self, http: _HailHTTP) -> None:
        self._http = http

    async def create(
        self,
        *,
        name: str,
        system_prompt: str,
        first_message: str | None = None,
        ai_disclosure: bool = True,
        follow_caller_language: bool | None = None,
        recording_enabled: bool | None = None,
        ai_disclosure_line: str | None = None,
        language: str | None = None,
        voice_id: str | None = None,
        tools: list[str] | None = None,
        max_duration_seconds: int | None = None,
        voice_enabled: bool = True,
        sms_enabled: bool = True,
        email_enabled: bool = True,
        knowledge: bool | None = None,
        leave_voicemail: bool | None = None,
        status: str = "live",
        http_tools: list[dict[str, Any]] | None = None,
        call_summary_to: list[str] | None = None,
    ) -> AgentResponse:
        """Save an agent. Route a number to it with ``client.numbers.route``
        or place calls with ``client.calls.create(agent_id=...)``.
        ``ai_disclosure_line`` is a template; ``{org}`` becomes the
        organization name. ``max_duration_seconds`` is 60..3600.
        ``http_tools`` lists your APIs the agent may call (name, description,
        method, url, body_mode, parameters, headers, timeout_seconds,
        wait_message). For an API not written for Hail, set ``body_mode`` to
        ``"arguments"``; for your own, leave it out. The response's ``http_tool_secret`` signs their requests and is shown
        only once. ``knowledge`` makes the agent answer from the
        workspace's knowledge base once it is on and has a document; left
        out, the server's default applies (on); ``False`` turns it off.
        ``leave_voicemail``: a call the agent places that reaches voicemail
        leaves a short message; left out, the server's default applies (on);
        ``False`` hangs up without one.
        ``follow_caller_language`` answers in the caller's language when they
        switch to another one the call can hear and speak (see
        https://hail.so/docs/languages); left out, the server's default
        applies (off: a call changes language when the person asks).
        ``call_summary_to`` lists people emailed a summary after each call:
        contact ids (with an email address) or ``member:<user id>``. Off by
        default. You can also get call results with the ``call.summarized``
        webhook, or have the agent add notes to your CRM or help desk."""
        body: dict[str, Any] = {
            "name": name,
            "system_prompt": system_prompt,
            "ai_disclosure": ai_disclosure,
            "recording_enabled": recording_enabled,
            "voice_enabled": voice_enabled,
            "sms_enabled": sms_enabled,
            "email_enabled": email_enabled,
            "status": status,
        }
        if knowledge is not None:
            body["knowledge"] = knowledge
        if leave_voicemail is not None:
            # Left out unless given: an API that does not know the field yet
            # refuses a body that holds it.
            body["leave_voicemail"] = leave_voicemail
        if follow_caller_language is not None:
            body["follow_caller_language"] = follow_caller_language
        if first_message is not None:
            body["first_message"] = first_message
        if ai_disclosure_line is not None:
            body["ai_disclosure_line"] = ai_disclosure_line
        voice_config = {
            k: v for k, v in (("language", language), ("voice_id", voice_id)) if v
        }
        if voice_config:
            body["voice_config"] = voice_config
        if tools is not None:
            body["tools"] = tools
        if max_duration_seconds is not None:
            body["max_duration_seconds"] = max_duration_seconds
        if http_tools is not None:
            body["http_tools"] = http_tools
        if call_summary_to is not None:
            body["call_summary_to"] = call_summary_to
        data = await self._http.request("POST", "/agents", json=body)
        return AgentResponse.model_validate(data)

    async def list(self) -> AgentListResponse:
        data = await self._http.request("GET", "/agents")
        return AgentListResponse.model_validate(data)

    async def get(self, agent_id: str | UUID) -> AgentResponse:
        data = await self._http.request("GET", f"/agents/{agent_id}")
        return AgentResponse.model_validate(data)

    async def update(self, agent_id: str | UUID, **fields: Any) -> AgentResponse:
        """``PATCH /agents/{id}``: pass only the fields to change; ``None``
        clears first_message, ai_disclosure_line, tools or
        max_duration_seconds. ``http_tools`` replaces the list; a tool sent
        without ``headers`` keeps the saved headers of the same name."""
        data = await self._http.request("PATCH", f"/agents/{agent_id}", json=fields)
        return AgentResponse.model_validate(data)

    async def delete(self, agent_id: str | UUID) -> None:
        """Delete an agent; its numbers ring out again."""
        await self._http.request("DELETE", f"/agents/{agent_id}")

    async def rotate_tool_secret(self, agent_id: str | UUID) -> AgentResponse:
        """New secret for the agent's HTTP tool requests. The response's
        ``http_tool_secret`` is the only time it is shown."""
        data = await self._http.request(
            "POST", f"/agents/{agent_id}/rotate-tool-secret"
        )
        return AgentResponse.model_validate(data)


class _KnowledgeResource:
    """``client.knowledge.*`` — documents your agents answer calls, texts
    and email from. Comes with the Pro, Business and Enterprise plans on
    Hail's cloud; a self-hosted Hail's operator turns it on (403 without)."""

    def __init__(self, http: _HailHTTP) -> None:
        self._http = http

    async def add_document(
        self,
        *,
        filename: str,
        content: bytes,
        content_type: str,
        name: str | None = None,
    ) -> KnowledgeDocumentResponse:
        """Upload a file and add it to the knowledge base. Three requests:
        an upload link (``POST /uploads``), the PUT of the bytes, then
        ``POST /knowledge/documents``. PDF with text, DOCX, TXT, Markdown,
        CSV and XLSX start ``pending``. Poll :meth:`get_document` until
        ``ready`` or ``failed``. A workspace without the knowledge base
        gets ``held``: the file is read once the knowledge base is on."""
        link = await self._http.request(
            "POST",
            "/uploads",
            json={
                "purpose": "knowledge_document",
                "filename": filename,
                "content_type": content_type,
            },
        )
        await self._http.put_upload(link["upload_url"], content)
        body: dict[str, Any] = {"upload_id": link["id"]}
        if name is not None:
            body["name"] = name
        data = await self._http.request("POST", "/knowledge/documents", json=body)
        return KnowledgeDocumentResponse.model_validate(data)

    async def list_documents(
        self,
        *,
        cursor: str | None = None,
        limit: int | None = None,
        tag_type: KnowledgeTagType | None = None,
        tag_value: str | None = None,
    ) -> KnowledgeDocumentListResponse:
        """The workspace's documents, newest first, one page. With
        ``tag_type`` and ``tag_value`` (send both): only the documents with
        that tag: a brand in any case, a serial ID in any spelling ("nx 3600"
        finds "NX-3600")."""
        data = await self._http.request(
            "GET",
            "/knowledge/documents",
            params={
                "cursor": cursor,
                "limit": limit,
                "tag_type": tag_type,
                "tag_value": tag_value,
            },
        )
        return KnowledgeDocumentListResponse.model_validate(data)

    async def set_document_tags(
        self,
        document_id: str | UUID,
        type: KnowledgeTagType,
        values: list[str],
    ) -> KnowledgeDocumentResponse:
        """Set every value of one tag type on a document (``brand`` or
        ``serial_id``); an empty list clears it. Its other types stay. From
        then on Hail never changes that type on this document by itself.
        Needs a workspace owner or admin. Raises ``ValueError`` for an id
        that is not a UUID, and ``TypeError`` when ``values`` is one string
        (it would become one tag per character)."""
        if isinstance(values, (str, bytes)):
            raise TypeError("values must be a list of strings, not one string")
        doc_id = UUID(str(document_id))
        data = await self._http.request(
            "PATCH",
            f"/knowledge/documents/{doc_id}/tags",
            json={"type": type, "values": list(values)},
        )
        return KnowledgeDocumentResponse.model_validate(data)

    async def find_document_tags(
        self, document_id: str | UUID
    ) -> KnowledgeTagFindResponse:
        """Find tags in the whole file: Hail reads every part of the
        document, not only its start, and replaces its automatic tags in
        the background. For very large files. Poll :meth:`get_document` for
        the new tags. Needs a workspace owner or admin. Raises
        ``ValueError`` for an id that is not a UUID."""
        doc_id = UUID(str(document_id))
        data = await self._http.request(
            "POST",
            f"/knowledge/documents/{doc_id}/tags/find",
            # Hail reads the whole file before it answers.
            timeout=780.0,
        )
        return KnowledgeTagFindResponse.model_validate(data)

    async def get_document(self, document_id: str | UUID) -> KnowledgeDocumentResponse:
        """One document. Raises ``ValueError`` for an id that is not a UUID."""
        # Parsed, so an id from user input can never reach another path.
        doc_id = UUID(str(document_id))
        data = await self._http.request("GET", f"/knowledge/documents/{doc_id}")
        return KnowledgeDocumentResponse.model_validate(data)

    async def delete_document(self, document_id: str | UUID) -> None:
        """Delete a document, its stored file and its pieces. Raises
        ``ValueError`` for an id that is not a UUID."""
        doc_id = UUID(str(document_id))
        await self._http.request("DELETE", f"/knowledge/documents/{doc_id}")

    async def search(self, query: str, *, limit: int = 5) -> KnowledgeSearchResponse:
        """The pieces a text or email agent reads for ``query`` (any
        language), in that order: code pieces take the first of ``limit``
        search hits, and the text around the best hit comes on top."""
        data = await self._http.request(
            "POST", "/knowledge/search", json={"query": query, "limit": limit}
        )
        return KnowledgeSearchResponse.model_validate(data)


class _WebhooksResource:
    """``client.webhooks.*`` — manage outbound webhook subscriptions."""

    def __init__(self, http: _HailHTTP) -> None:
        self._http = http

    async def create(
        self,
        *,
        target_url: str,
        event_types: list[str],
        authorization: str | None = None,
    ) -> dict[str, Any]:
        """Create a subscription; returns the response including the plaintext secret once.

        ``authorization`` is an optional write-only Authorization header Hail
        sends to your receiver, e.g. ``"Bearer <receiver key>"``.
        """
        body: dict[str, Any] = {
            "target_url": target_url,
            "event_types": list(event_types),
        }
        if authorization is not None:
            body["authorization"] = authorization
        return await self._http.request("POST", "/webhooks", json=body)

    async def list(self) -> dict[str, Any]:
        return await self._http.request("GET", "/webhooks")

    async def get(self, sub_id: str | UUID) -> dict[str, Any]:
        return await self._http.request("GET", f"/webhooks/{sub_id}")

    async def patch(
        self,
        sub_id: str | UUID,
        *,
        target_url: str | None = None,
        event_types: list[str] | None = None,
        status: str | None = None,
        authorization: str | None = None,
    ) -> dict[str, Any]:
        """Update a subscription. ``authorization=None`` keeps the saved
        header; ``""`` removes it. A changed ``target_url`` needs a new
        header or ``""`` when one is saved."""
        body: dict[str, Any] = {}
        if target_url is not None:
            body["target_url"] = target_url
        if event_types is not None:
            body["event_types"] = list(event_types)
        if status is not None:
            body["status"] = status
        if authorization is not None:
            body["authorization"] = authorization
        return await self._http.request("PATCH", f"/webhooks/{sub_id}", json=body)

    async def delete(self, sub_id: str | UUID) -> None:
        await self._http.request("DELETE", f"/webhooks/{sub_id}")

    async def rotate_secret(self, sub_id: str | UUID) -> str:
        data = await self._http.request("POST", f"/webhooks/{sub_id}/rotate-secret")
        return data["secret"]

    async def deliveries(self, sub_id: str | UUID) -> dict[str, Any]:
        return await self._http.request("GET", f"/webhooks/{sub_id}/deliveries")

    async def redeliver(
        self, sub_id: str | UUID, delivery_id: str | UUID
    ) -> dict[str, Any]:
        return await self._http.request(
            "POST", f"/webhooks/{sub_id}/deliveries/{delivery_id}/redeliver"
        )


class _ProvidersResource:
    """``client.providers.*`` — standing BYO provider config for the org.

    The organization is the one behind your API key; it never appears in a
    path or body. Keys are write-only — reads return ``key_last4`` and
    ``key_set_at`` only.

    ``layer`` is ``"llm"``, ``"tts"`` or ``"stt"``. ``params`` is
    layer-shaped and validated server-side (422 on a mismatch):
    ``{"base_url": ..., "model": ...}`` for ``llm``,
    ``{"voice_id": ..., "model": ...}`` for ``tts``, ``{"model": ...}``
    for ``stt``.
    """

    def __init__(self, http: _HailHTTP) -> None:
        self._http = http

    async def list(self) -> ProviderConfigListResponse:
        """Every saved provider row, all layers."""
        data = await self._http.request("GET", "/providers")
        return ProviderConfigListResponse.model_validate(data)

    async def set(
        self,
        layer: ProviderLayer,
        *,
        provider: str,
        api_key: str | None = None,
        params: dict[str, Any] | None = None,
        fallback_enabled: bool | None = None,
    ) -> ProviderConfigEntry:
        """Save a provider for ``layer`` and make it the active one.

        A partial write: anything you leave out keeps its saved value. Omit
        ``api_key`` to edit params without resending the key, pass only the
        ``params`` keys you want to change (the rest are preserved), and
        omit ``fallback_enabled`` to leave the flag as it is. The merged
        result is what the server validates, so a partial write can't leave
        an invalid config behind.

        ``fallback_enabled`` lets a failure of your provider fall through to
        Hail's own keys; it is ``False`` on a new row. Rows are keyed by
        provider, so setting a *different* provider for the same layer
        starts fresh rather than inheriting the previous one's params.
        """
        body: dict[str, Any] = {"provider": provider}
        if params is not None:
            body["params"] = params
        if fallback_enabled is not None:
            body["fallback_enabled"] = fallback_enabled
        if api_key is not None:
            body["api_key"] = api_key
        data = await self._http.request("PUT", f"/providers/{layer}", json=body)
        return ProviderConfigEntry.model_validate(data)

    async def delete(self, layer: ProviderLayer, provider: str) -> None:
        """Delete one provider row. Deleting the active row promotes the
        most-recently-updated sibling. Idempotent."""
        await self._http.request("DELETE", f"/providers/{layer}/{provider}")

    async def activate(
        self, layer: ProviderLayer, *, provider: str
    ) -> ProviderConfigEntry:
        """Switch which saved provider is active for ``layer``. 404s when
        that provider has no saved config."""
        data = await self._http.request(
            "POST", f"/providers/{layer}/activate", json={"provider": provider}
        )
        return ProviderConfigEntry.model_validate(data)

    async def test(
        self,
        layer: ProviderLayer,
        *,
        provider: str | None = None,
        api_key: str | None = None,
        params: dict[str, Any] | None = None,
    ) -> ProviderValidateResult:
        """Probe a key against the real provider.

        With no arguments beyond ``layer``, tests the layer's active
        provider with its stored key. Pass ``provider`` to test a specific
        saved row, or ``api_key`` (with ``provider``/``params``) to test a
        key before saving it.
        """
        body: dict[str, Any] = {}
        if provider is not None:
            body["provider"] = provider
        if api_key is not None:
            body["api_key"] = api_key
        if params is not None:
            body["params"] = params
        data = await self._http.request(
            "POST", f"/providers/{layer}/validate", json=body
        )
        return ProviderValidateResult.model_validate(data)


class _CallSettingsResource:
    """``client.call_settings.*``: the workspace's call settings, the ones
    the console's Call settings page saves. An agent's own setting and a
    call's own value win over each of them."""

    def __init__(self, http: _HailHTTP) -> None:
        self._http = http

    async def get(self) -> CallSettings:
        """``GET /call-settings``."""
        data = await self._http.request("GET", "/call-settings")
        return CallSettings.model_validate(data)

    async def update(self, **fields: Any) -> CallSettings:
        """``PATCH /call-settings``: pass only the fields to change.

        ``follow_caller_language`` lets calls without an agent answer in the
        caller's language when they switch to another one the call can hear
        and speak (off by default). ``recording_enabled`` and
        ``recording_retention_days`` (7, 30 or 365) set recording.
        ``max_duration_seconds`` (60..3600) is the limit for agents without
        their own; ``None`` returns to the default. ``ai_disclosure_line``
        must tell the person they are talking to an AI; ``None`` or ``""``
        returns to the built-in line. Workspace owners and admins only."""
        data = await self._http.request("PATCH", "/call-settings", json=fields)
        return CallSettings.model_validate(data)


class _EventsResource:
    """``client.events.*`` — list and tail against ``/events``."""

    def __init__(self, http: _HailHTTP) -> None:
        self._http = http

    async def list(
        self,
        *,
        id: str | None = None,
        kind: str | None = None,
        cursor: str | None = None,
        limit: int = 100,
    ) -> EventStreamResponse:
        """One-shot list (matches ``GET /events`` exactly)."""
        if id is not None:
            # Validate locally first so a typo fails before any HTTP. The wire
            # form is the original ``<type>:<uuid>`` string — we don't rebuild
            # it from the parsed pieces.
            parse_resource_id(id)
        return await self._fetch_page(id=id, kind=kind, cursor=cursor, limit=limit)

    async def tail(
        self,
        *,
        id: str | None = None,
        kind: str | None = None,
        interval_seconds: float = 0.5,
        follow: bool = True,
    ) -> AsyncIterator[CallEventResponse]:
        """Yield events as they arrive.

        Mirrors the CLI's tail loop (``cli/internal/cmd/tail.go``):
          * Drains all inner pages while the server reports ``next_cursor``.
          * After draining, synthesizes the next polling cursor from the last
            seen event's ``(occurred_at, id)`` — needed because the API only
            sets ``next_cursor`` when ``len(rows) > limit``.
          * When ``id`` resolves to a call (``call:<uuid>``), exits cleanly
            once ``call_status`` reaches a terminal value.
          * ``follow=False`` makes it stop after the first page (CLI's
            ``--no-follow``).
        """
        single_call = False
        if id is not None:
            type_str, _ = parse_resource_id(id)
            single_call = type_str == "call"

        cursor: str | None = None
        while True:
            page_resp = await self._fetch_page(
                id=id, kind=kind, cursor=cursor, limit=_TAIL_PAGE_SIZE
            )
            last_event: CallEventResponse | None = None
            page = page_resp
            while True:
                for ev in page.items:
                    last_event = ev
                    yield ev
                if page.next_cursor:
                    cursor = page.next_cursor
                    page = await self._fetch_page(
                        id=id, kind=kind, cursor=cursor, limit=_TAIL_PAGE_SIZE
                    )
                else:
                    break
            # Synthesize forward cursor for the next outer poll.
            if last_event is not None:
                cursor = _encode_event_cursor(last_event.occurred_at, last_event.id)

            if not follow:
                return
            if (
                single_call
                and page_resp.call_status is not None
                and page_resp.call_status in TERMINAL_CALL_STATUSES
            ):
                return

            await asyncio.sleep(interval_seconds)

    async def _fetch_page(
        self,
        *,
        id: str | None,
        kind: str | None,
        cursor: str | None,
        limit: int,
    ) -> EventStreamResponse:
        params = {"limit": limit, "id": id, "kind": kind, "cursor": cursor}
        data = await self._http.request("GET", "/events", params=params)
        return EventStreamResponse.model_validate(data)


class Client:
    """Hail API client.

    ``api_key`` defaults to ``$HAIL_API_KEY``; ``base_url`` defaults to
    ``$HAIL_API_URL`` and then to ``https://api.hail.so``. Construction
    raises :class:`HailConfigError` if no API key is discoverable.

    The underlying ``httpx.AsyncClient`` is built lazily on first request
    and torn down by :meth:`aclose` (or ``__aexit__``).
    """

    def __init__(
        self,
        *,
        api_key: str | None = None,
        base_url: str | None = None,
        timeout: httpx.Timeout | float | None = None,
        _transport_client: httpx.AsyncClient | None = None,
    ) -> None:
        resolved_key = (
            api_key if api_key is not None else os.environ.get("HAIL_API_KEY")
        )
        if not resolved_key:
            raise HailConfigError(
                "no api_key provided; pass api_key= or set HAIL_API_KEY"
            )
        resolved_base = (
            base_url
            if base_url is not None
            else os.environ.get("HAIL_API_URL", _DEFAULT_BASE_URL)
        )

        self._http = _HailHTTP(
            base_url=resolved_base,
            api_key=resolved_key,
            timeout=timeout,
            transport_client=_transport_client,
        )
        self.calls = _CallsResource(self._http)
        self.sms = _SmsResource(self._http)
        self.numbers = _NumbersResource(self._http)
        self.phone_checks = _PhoneChecksResource(self._http)
        self.agents = _AgentsResource(self._http)
        self.knowledge = _KnowledgeResource(self._http)
        self.emails = _EmailsResource(self._http)
        self.email_attachments = _EmailAttachmentsResource(self._http)
        self.email_domains = _EmailDomainsResource(self._http)
        self.email_inboxes = _EmailInboxesResource(self._http)
        self.webhooks = _WebhooksResource(self._http)
        self.providers = _ProvidersResource(self._http)
        self.call_settings = _CallSettingsResource(self._http)
        self.events = _EventsResource(self._http)
        self.base_url = resolved_base.rstrip("/")

    async def whoami(self) -> WhoamiResponse:
        """Identify the caller behind this API key.

        Returns the organization plus the human the key belongs to.
        ``user_id``/``email``/``name`` are ``None`` for a shared operator
        key. Useful for addressing mail as that person — pass ``email``
        as ``reply_to`` on :meth:`emails.create`.
        """
        data = await self._http.request("GET", "/whoami")
        return WhoamiResponse.model_validate(data)

    async def aclose(self) -> None:
        await self._http.aclose()

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(self, exc_type: object, exc: object, tb: object) -> None:
        await self.aclose()

    def __repr__(self) -> str:
        return f"<hail.Client base_url={self.base_url!r}>"


__all__ = ["Client"]
