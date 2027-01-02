"""Thin async httpx wrapper around the Hail API.

The MCP service talks to the same public ``POST /calls`` / ``POST /emails``
/ ``GET /calls`` / ``GET /events`` surface external clients use. Request
bodies are built from the *shared* ``hailhq.core.schemas`` models the API
itself uses, and 2xx responses are parsed through the matching response
model — so the wire contract (field names, aliases, validation) lives in
exactly one place and cannot drift from the API.

* ``Authorization: Bearer <hail_api_key>`` is auto-injected on every request.
* ``Idempotency-Key`` is auto-injected on ``place_call`` / ``send_email``
  (a fresh UUID per invocation unless the caller passed one).
* Non-2xx responses map to :class:`HailAPIError`; the tool layer turns that
  into a structured ``{"error": ...}`` payload. A request model that fails
  validation raises ``pydantic.ValidationError`` *before* any HTTP call —
  the tool layer maps that too.

Configuration reads from :data:`hailhq.core.config.settings`; constructor
kwargs override for tests.
"""

from __future__ import annotations

import re
import uuid
from typing import Any
from urllib.parse import quote

import httpx
from hailhq.core.carrier_offer import NumberQuotesResponse
from hailhq.core.config import settings
from hailhq.core.regions import NumberRegionsResponse
from hailhq.core.schemas import (
    AgentCreate,
    AgentResponse,
    AgentUpdate,
    CallCreate,
    CallListResponse,
    CallResponse,
    CallSettingsResponse,
    CallSettingsUpdate,
    ContactCreate,
    ContactEntry,
    ContactListResponse,
    DomainCheckResponse,
    EmailCreate,
    EmailDomainCreate,
    EmailDomainDnsCheck,
    EmailDomainListResponse,
    EmailDomainPatch,
    EmailDomainResponse,
    EmailEventListResponse,
    EmailInboxCreate,
    EmailInboxListResponse,
    EmailInboxPatch,
    EmailInboxResponse,
    EmailListResponse,
    EmailResponse,
    EmailStatsResponse,
    EventStreamResponse,
    FileUploadCreate,
    FileUploadLinkResponse,
    FlowIn,
    FlowOut,
    HttpToolOut,
    KnowledgeDocumentCreate,
    KnowledgeDocumentListResponse,
    KnowledgeDocumentResponse,
    KnowledgeDocumentTagUpdate,
    KnowledgeSearchRequest,
    KnowledgeSearchResponse,
    KnowledgeTagFindResponse,
    NumberAcquireRequest,
    NumberPlacesResponse,
    NumberQuoteRequest,
    PendingPurchase,
    PendingPurchaseCreate,
    PendingPurchaseList,
    PendingPurchaseUpdate,
    PhoneNumberListResponse,
    PhoneNumberResponse,
    PhoneNumberRoutingUpdate,
    SmsCreate,
    SmsListResponse,
    SmsResponse,
    VerificationResponse,
    WhoamiResponse,
)
from pydantic import BaseModel, Field
from typing_extensions import Self


class AgentView(AgentResponse):
    """An agent as MCP returns it, without its tool permissions.

    The agent's built-in, integration and HTTP tools are set in the console,
    API, CLI and SDK. MCP results leave them out, so no MCP tool lists the
    names of tools the call agent runs, and no result carries a credential.
    """

    tools: list[str] | None = Field(default=None, exclude=True)
    integration_tools: list[str] = Field(default_factory=list, exclude=True)
    http_tools: list[HttpToolOut] = Field(default_factory=list, exclude=True)
    http_tool_secret: str | None = Field(default=None, exclude=True)
    max_duration_seconds: int | None = Field(
        description=(
            "Soft cap per call; null means the workspace limit. "
            "The agent can ask for more time when a task needs it."
        )
    )


class AgentListView(BaseModel):
    items: list[AgentView] = Field(description="Agents, newest first.")


class HailAPIError(Exception):
    """Non-2xx response from the Hail API.

    ``status`` is the HTTP status code; ``detail`` is the parsed ``detail``
    field from the JSON body when present, otherwise the raw response text.
    ``retry_after`` is the raw ``Retry-After`` header (delta-seconds) when the
    response carried one — set on 429s so the tool layer can tell the agent
    how long to wait; the agent cannot read response headers itself.
    The MCP tool layer converts this to an agent-facing error dict.
    """

    def __init__(
        self,
        status: int,
        detail: str,
        retry_after: str | None = None,
    ) -> None:
        super().__init__(f"hail api error {status}: {detail}")
        self.status = status
        self.detail = detail
        self.retry_after = retry_after


class HailClient:
    """Async httpx client for the Hail API."""

    def __init__(
        self,
        *,
        base_url: str | None = None,
        api_key: str | None = None,
        timeout: float = 30.0,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self._base_url = (base_url or settings.hail_api_url).rstrip("/")
        self._api_key = api_key if api_key is not None else settings.hail_api_key
        self._client = httpx.AsyncClient(
            base_url=self._base_url,
            timeout=timeout,
            transport=transport,
            headers={"Authorization": f"Bearer {self._api_key}"},
        )

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(self, *_exc: object) -> None:
        await self.aclose()

    async def aclose(self) -> None:
        await self._client.aclose()

    # ------------------------------------------------------------------ #
    # POST /calls
    # ------------------------------------------------------------------ #

    async def place_call(
        self,
        *,
        to: str,
        recipient_consent: bool,
        system_prompt: str | None = None,
        from_: str | None = None,
        first_message: str | None = None,
        language: str | None = None,
        ai_disclosure: bool = True,
        recording_enabled: bool | None = None,
        leave_voicemail: bool | None = None,
        follow_caller_language: bool | None = None,
        metadata: dict[str, Any] | None = None,
        idempotency_key: str | None = None,
        consent_source: str | None = None,
        consent_obtained_at: str | None = None,
        message_type: str = "informational",
        agent_id: str | None = None,
        context: str | None = None,
    ) -> dict[str, Any]:
        """POST /calls — originate an outbound call.

        Builds the body from :class:`CallCreate` (which enforces E.164,
        a prompt or agent being given, and consent
        attestation). Construction raises ``pydantic.ValidationError``
        before any HTTP on bad input.
        """
        fields: dict[str, Any] = {
            "to": to,
            "recipient_consent": recipient_consent,
            "message_type": message_type,
        }
        if from_ is not None:
            fields["from"] = from_  # alias key — CallCreate has no populate_by_name
        if system_prompt is not None:
            fields["system_prompt"] = system_prompt
        if first_message is not None:
            fields["first_message"] = first_message
        if language is not None:
            fields["voice_config"] = {"language": language}
        if recording_enabled is not None:
            fields["recording_enabled"] = recording_enabled
        if not ai_disclosure:
            fields["ai_disclosure"] = False
        if leave_voicemail is not None:
            fields["leave_voicemail"] = leave_voicemail
        if follow_caller_language is not None:
            fields["follow_caller_language"] = follow_caller_language
        if metadata is not None:
            fields["metadata"] = metadata
        if consent_source is not None:
            fields["consent_source"] = consent_source
        if consent_obtained_at is not None:
            fields["consent_obtained_at"] = consent_obtained_at
        if agent_id is not None:
            fields["agent_id"] = agent_id
        if context is not None:
            fields["context"] = context

        body = CallCreate.model_validate(fields).model_dump(
            mode="json", by_alias=True, exclude_unset=True
        )
        headers = {"Idempotency-Key": idempotency_key or str(uuid.uuid4())}
        resp = await self._client.post("/calls", json=body, headers=headers)
        return CallResponse.model_validate(_decode(resp)).model_dump(mode="json")

    # ------------------------------------------------------------------ #
    # GET /calls/{id}
    # ------------------------------------------------------------------ #

    async def get_call(self, call_id: str) -> dict[str, Any]:
        call_id_ = _path_id(call_id, name="call_id")
        resp = await self._client.get(f"/calls/{call_id_}")
        return CallResponse.model_validate(_decode(resp)).model_dump(mode="json")

    # ------------------------------------------------------------------ #
    # GET /calls
    # ------------------------------------------------------------------ #

    async def list_calls(
        self,
        *,
        cursor: str | None = None,
        limit: int | None = None,
        status: str | None = None,
        to: str | None = None,
    ) -> dict[str, Any]:
        params: dict[str, Any] = {}
        if cursor is not None:
            params["cursor"] = cursor
        if limit is not None:
            params["limit"] = limit
        if status is not None:
            params["status"] = status
        if to is not None:
            params["to"] = to
        resp = await self._client.get("/calls", params=params)
        return CallListResponse.model_validate(_decode(resp)).model_dump(mode="json")

    # ------------------------------------------------------------------ #
    # GET /contacts
    # ------------------------------------------------------------------ #

    async def list_contacts(
        self,
        *,
        q: str | None = None,
        limit: int | None = None,
    ) -> dict[str, Any]:
        params: dict[str, Any] = {}
        if q is not None:
            params["q"] = q
        if limit is not None:
            params["limit"] = limit
        resp = await self._client.get("/contacts", params=params)
        return ContactListResponse.model_validate(_decode(resp)).model_dump(mode="json")

    # ------------------------------------------------------------------ #
    # POST /contacts
    # ------------------------------------------------------------------ #

    async def create_contact(
        self,
        *,
        name: str,
        phone_e164: str | None = None,
        email: str | None = None,
        extension: str | None = None,
    ) -> dict[str, Any]:
        """POST /contacts — save a manual contact.

        Builds the body from :class:`ContactCreate` (which enforces a
        non-empty name and one of phone_e164, email or extension). Construction raises
        ``pydantic.ValidationError`` before any HTTP on bad input.
        """
        fields: dict[str, Any] = {"name": name}
        if phone_e164 is not None:
            fields["phone_e164"] = phone_e164
        if email is not None:
            fields["email"] = email
        if extension is not None:
            fields["extension"] = extension
        body = ContactCreate.model_validate(fields).model_dump(
            mode="json", exclude_unset=True
        )
        resp = await self._client.post("/contacts", json=body)
        return ContactEntry.model_validate(_decode(resp)).model_dump(mode="json")

    # ------------------------------------------------------------------ #
    # /agents and PATCH /numbers/{id}
    # ------------------------------------------------------------------ #

    async def list_agents(self) -> dict[str, Any]:
        resp = await self._client.get("/agents")
        return AgentListView.model_validate(_decode(resp)).model_dump(mode="json")

    async def create_agent(self, **fields: Any) -> dict[str, Any]:
        """POST /agents — body validated by :class:`AgentCreate` first."""
        body = AgentCreate.model_validate(fields).model_dump(
            mode="json", exclude_unset=True
        )
        resp = await self._client.post("/agents", json=body)
        return AgentView.model_validate(_decode(resp)).model_dump(mode="json")

    async def route_number(
        self,
        number_id: str,
        *,
        voice_agent_id: str | None = None,
        sms_agent_id: str | None = None,
        clear_voice: bool = False,
        clear_sms: bool = False,
    ) -> dict[str, Any]:
        """PATCH /numbers/{id} — which agent answers. ``clear_*`` sends null."""
        body: dict[str, Any] = {}
        if voice_agent_id is not None or clear_voice:
            body["voice_agent_id"] = voice_agent_id
        if sms_agent_id is not None or clear_sms:
            body["sms_agent_id"] = sms_agent_id
        PhoneNumberRoutingUpdate.model_validate(body)
        number_id_ = _path_id(number_id, name="number_id")
        resp = await self._client.patch(f"/numbers/{number_id_}", json=body)
        return PhoneNumberResponse.model_validate(_decode(resp)).model_dump(mode="json")

    async def route_email_domain(
        self,
        domain_id: str,
        *,
        email_agent_id: str | None = None,
        email_agent_scope: str | None = None,
        clear_agent: bool = False,
    ) -> dict[str, Any]:
        """PATCH /email-domains/{id} — which agent answers mail, and whom."""
        body: dict[str, Any] = {}
        if clear_agent:
            body["email_agent_id"] = None
        elif email_agent_id is not None:
            body["email_agent_id"] = email_agent_id
        if email_agent_scope is not None:
            body["email_agent_scope"] = email_agent_scope
        EmailDomainPatch.model_validate(body)
        domain_id_ = _path_id(domain_id, name="domain_id")
        resp = await self._client.patch(f"/email-domains/{domain_id_}", json=body)
        return EmailDomainResponse.model_validate(_decode(resp)).model_dump(mode="json")

    async def set_email_domain_sending(
        self, domain_id: str, *, sends_enabled: bool
    ) -> dict[str, Any]:
        """PATCH /email-domains/{id} — turn sending from a custom domain on or off."""
        body: dict[str, Any] = {"sends_enabled": sends_enabled}
        EmailDomainPatch.model_validate(body)
        domain_id_ = _path_id(domain_id, name="domain_id")
        resp = await self._client.patch(f"/email-domains/{domain_id_}", json=body)
        return EmailDomainResponse.model_validate(_decode(resp)).model_dump(mode="json")

    async def set_hail_mail_address(
        self,
        domain_id: str,
        *,
        workspace_prefix: str | None = None,
        name_prefix: str | None = None,
        remove_name: bool = False,
    ) -> dict[str, Any]:
        """PATCH /email-domains/{id} — change the hail-mail address prefixes."""
        body: dict[str, Any] = {}
        if workspace_prefix is not None:
            body["local_prefix_workspace"] = workspace_prefix
        if remove_name:
            body["local_prefix_name"] = None
        elif name_prefix is not None:
            body["local_prefix_name"] = name_prefix
        EmailDomainPatch.model_validate(body)
        domain_id_ = _path_id(domain_id, name="domain_id")
        resp = await self._client.patch(f"/email-domains/{domain_id_}", json=body)
        return EmailDomainResponse.model_validate(_decode(resp)).model_dump(mode="json")

    async def get_agent(self, agent_id: str) -> dict[str, Any]:
        agent_id_ = _path_id(agent_id, name="agent_id")
        resp = await self._client.get(f"/agents/{agent_id_}")
        return AgentView.model_validate(_decode(resp)).model_dump(mode="json")

    async def update_agent(self, agent_id: str, **fields: Any) -> dict[str, Any]:
        """PATCH /agents/{id} — body validated by :class:`AgentUpdate` first.

        Only the keys in ``fields`` are sent. A key whose value is ``None``
        goes out as an explicit JSON null (the API's clear convention), so
        the caller decides which Nones to pass.
        """
        body = AgentUpdate.model_validate(fields).model_dump(
            mode="json", exclude_unset=True
        )
        agent_id_ = _path_id(agent_id, name="agent_id")
        resp = await self._client.patch(f"/agents/{agent_id_}", json=body)
        return AgentView.model_validate(_decode(resp)).model_dump(mode="json")

    async def delete_agent(self, agent_id: str) -> None:
        """DELETE /agents/{id} — 204; the API clears routing on its numbers."""
        agent_id_ = _path_id(agent_id, name="agent_id")
        _decode_empty(await self._client.delete(f"/agents/{agent_id_}"))

    async def check_email_domain(self, domain: str) -> dict[str, Any]:
        """GET /email-domains/check-domain — does the domain already receive mail?"""
        resp = await self._client.get(
            "/email-domains/check-domain", params={"domain": domain}
        )
        return DomainCheckResponse.model_validate(_decode(resp)).model_dump(mode="json")

    async def add_email_domain(self, domain: str) -> dict[str, Any]:
        """POST /email-domains with kind=custom — returns the DNS records to publish."""
        body = EmailDomainCreate.model_validate(
            {"kind": "custom", "domain": domain}
        ).model_dump(mode="json", exclude_none=True)
        resp = await self._client.post("/email-domains", json=body)
        return EmailDomainResponse.model_validate(_decode(resp)).model_dump(mode="json")

    async def get_email_domain(self, domain_id: str) -> dict[str, Any]:
        domain_id_ = _path_id(domain_id, name="domain_id")
        resp = await self._client.get(f"/email-domains/{domain_id_}")
        return EmailDomainResponse.model_validate(_decode(resp)).model_dump(mode="json")

    async def verify_email_domain(self, domain_id: str) -> dict[str, Any]:
        """POST /email-domains/{id}/verify — re-reads the domain's DNS status."""
        domain_id_ = _path_id(domain_id, name="domain_id")
        resp = await self._client.post(f"/email-domains/{domain_id_}/verify")
        return EmailDomainResponse.model_validate(_decode(resp)).model_dump(mode="json")

    async def check_email_domain_dns(self, domain_id: str) -> dict[str, Any]:
        """GET /email-domains/{id}/dns-check — the DNS host and each record's state."""
        domain_id_ = _path_id(domain_id, name="domain_id")
        resp = await self._client.get(f"/email-domains/{domain_id_}/dns-check")
        return EmailDomainDnsCheck.model_validate(_decode(resp)).model_dump(mode="json")

    async def delete_email_domain(self, domain_id: str) -> None:
        """DELETE /email-domains/{id} — 204; 409 once the domain has sent email."""
        domain_id_ = _path_id(domain_id, name="domain_id")
        _decode_empty(await self._client.delete(f"/email-domains/{domain_id_}"))

    # ------------------------------------------------------------------ #
    # /email-domains/{id}/inboxes and /email-inboxes
    # ------------------------------------------------------------------ #

    async def list_email_inboxes(self, domain_id: str) -> dict[str, Any]:
        """GET /email-domains/{id}/inboxes — the domain's email inboxes."""
        domain_id_ = _path_id(domain_id, name="domain_id")
        resp = await self._client.get(f"/email-domains/{domain_id_}/inboxes")
        return EmailInboxListResponse.model_validate(_decode(resp)).model_dump(
            mode="json"
        )

    async def create_email_inbox(
        self,
        domain_id: str,
        *,
        name: str,
        agent_id: str | None = None,
        agent_scope: str | None = None,
    ) -> dict[str, Any]:
        """POST /email-domains/{id}/inboxes — validated by the shared model first."""
        body: dict[str, Any] = {"name": name, "agent_id": agent_id}
        if agent_scope is not None:
            body["agent_scope"] = agent_scope
        body = EmailInboxCreate.model_validate(body).model_dump(mode="json")
        domain_id_ = _path_id(domain_id, name="domain_id")
        resp = await self._client.post(
            f"/email-domains/{domain_id_}/inboxes", json=body
        )
        return EmailInboxResponse.model_validate(_decode(resp)).model_dump(mode="json")

    async def update_email_inbox(
        self,
        inbox_id: str,
        *,
        name: str | None = None,
        agent_id: str | None = None,
        agent_scope: str | None = None,
        clear_agent: bool = False,
    ) -> dict[str, Any]:
        """PATCH /email-inboxes/{id} — rename it, or change its agent or scope."""
        body: dict[str, Any] = {}
        if name is not None:
            body["name"] = name
        if clear_agent:
            body["agent_id"] = None
        elif agent_id is not None:
            body["agent_id"] = agent_id
        if agent_scope is not None:
            body["agent_scope"] = agent_scope
        EmailInboxPatch.model_validate(body)
        inbox_id_ = _path_id(inbox_id, name="inbox_id")
        resp = await self._client.patch(f"/email-inboxes/{inbox_id_}", json=body)
        return EmailInboxResponse.model_validate(_decode(resp)).model_dump(mode="json")

    async def delete_email_inbox(self, inbox_id: str) -> None:
        """DELETE /email-inboxes/{id} — 204."""
        inbox_id_ = _path_id(inbox_id, name="inbox_id")
        _decode_empty(await self._client.delete(f"/email-inboxes/{inbox_id_}"))

    # ------------------------------------------------------------------ #
    # /knowledge
    # ------------------------------------------------------------------ #

    async def add_knowledge_document(
        self, *, upload_id: str, name: str | None = None
    ) -> dict[str, Any]:
        """POST /knowledge/documents — validated by the shared model first."""
        body = KnowledgeDocumentCreate.model_validate(
            {"upload_id": upload_id, "name": name}
        ).model_dump(mode="json", exclude_none=True)
        resp = await self._client.post("/knowledge/documents", json=body)
        return KnowledgeDocumentResponse.model_validate(_decode(resp)).model_dump(
            mode="json"
        )

    async def list_knowledge_documents(
        self,
        *,
        cursor: str | None = None,
        limit: int | None = None,
        tag_type: str | None = None,
        tag_value: str | None = None,
    ) -> dict[str, Any]:
        params = {
            k: v
            for k, v in (
                ("cursor", cursor),
                ("limit", limit),
                ("tag_type", tag_type),
                ("tag_value", tag_value),
            )
            if v is not None
        }
        resp = await self._client.get("/knowledge/documents", params=params)
        return KnowledgeDocumentListResponse.model_validate(_decode(resp)).model_dump(
            mode="json"
        )

    async def get_knowledge_document(self, document_id: str) -> dict[str, Any]:
        doc_id = _path_id(document_id, name="document_id")
        resp = await self._client.get(f"/knowledge/documents/{doc_id}")
        return KnowledgeDocumentResponse.model_validate(_decode(resp)).model_dump(
            mode="json"
        )

    async def set_knowledge_document_tags(
        self, document_id: str, *, type: str, values: list[str]
    ) -> dict[str, Any]:
        """PATCH /knowledge/documents/{id}/tags — validated by the shared
        model first."""
        doc_id = _path_id(document_id, name="document_id")
        body = KnowledgeDocumentTagUpdate.model_validate(
            {"type": type, "values": values}
        ).model_dump(mode="json", include={"type", "values"})
        resp = await self._client.patch(
            f"/knowledge/documents/{doc_id}/tags", json=body
        )
        return KnowledgeDocumentResponse.model_validate(_decode(resp)).model_dump(
            mode="json"
        )

    async def find_knowledge_document_tags(self, document_id: str) -> dict[str, Any]:
        """POST /knowledge/documents/{id}/tags/find — 202, Hail reads in the
        background."""
        doc_id = _path_id(document_id, name="document_id")
        resp = await self._client.post(
            f"/knowledge/documents/{doc_id}/tags/find",
            # Hail reads the whole file before it answers: two child
            # processes of up to 5 minutes each, and the waits before them.
            timeout=780.0,
        )
        return KnowledgeTagFindResponse.model_validate(_decode(resp)).model_dump(
            mode="json"
        )

    async def delete_knowledge_document(self, document_id: str) -> None:
        doc_id = _path_id(document_id, name="document_id")
        _decode_empty(await self._client.delete(f"/knowledge/documents/{doc_id}"))

    async def search_knowledge(self, *, query: str, limit: int = 5) -> dict[str, Any]:
        body = KnowledgeSearchRequest(query=query, limit=limit).model_dump(mode="json")
        resp = await self._client.post("/knowledge/search", json=body)
        return KnowledgeSearchResponse.model_validate(_decode(resp)).model_dump(
            mode="json"
        )

    # ------------------------------------------------------------------ #
    # /numbers
    # ------------------------------------------------------------------ #

    async def quote_numbers(self, **fields: Any) -> dict[str, Any]:
        """POST /numbers/quotes — body validated by :class:`NumberQuoteRequest`."""
        body = NumberQuoteRequest.model_validate(fields).model_dump(
            mode="json", exclude_none=True
        )
        resp = await self._client.post("/numbers/quotes", json=body)
        return NumberQuotesResponse.model_validate(_decode(resp)).model_dump(
            mode="json"
        )

    async def acquire_number(
        self, *, idempotency_key: str | None = None, **fields: Any
    ) -> dict[str, Any]:
        """POST /numbers — buy a quoted number.

        Body validated by :class:`NumberAcquireRequest` before any HTTP.
        Spends money: the API refuses it (409) when ``expected_total_cents``
        differs from the quoted total.
        """
        body = NumberAcquireRequest.model_validate(fields).model_dump(
            mode="json", exclude_none=True
        )
        headers = {"Idempotency-Key": idempotency_key or str(uuid.uuid4())}
        resp = await self._client.post("/numbers", json=body, headers=headers)
        return PhoneNumberResponse.model_validate(_decode(resp)).model_dump(mode="json")

    async def create_pending_purchase(self, **fields: Any) -> dict[str, Any]:
        """POST /numbers/pending-purchases: buy a quoted number once its
        registration is approved. Asking again returns the same purchase."""
        body = PendingPurchaseCreate.model_validate(fields).model_dump(
            mode="json", exclude_none=True
        )
        resp = await self._client.post("/numbers/pending-purchases", json=body)
        return PendingPurchase.model_validate(_decode(resp)).model_dump(mode="json")

    async def list_pending_purchases(self) -> dict[str, Any]:
        resp = await self._client.get("/numbers/pending-purchases")
        return PendingPurchaseList.model_validate(_decode(resp)).model_dump(mode="json")

    async def update_pending_purchase(
        self,
        purchase_id: str,
        *,
        connect_agent_id: str | None = None,
        call_flow: dict[str, Any] | None = None,
        clear_agent: bool = False,
        clear_call_flow: bool = False,
    ) -> dict[str, Any]:
        """PATCH /numbers/pending-purchases/{id}: who answers the number once
        it is bought. ``clear_*`` sends null."""
        fields: dict[str, Any] = {}
        if connect_agent_id is not None or clear_agent:
            fields["connect_agent_id"] = connect_agent_id
        if call_flow is not None or clear_call_flow:
            fields["call_flow"] = call_flow
        body = PendingPurchaseUpdate.model_validate(fields).model_dump(
            mode="json", exclude_unset=True
        )
        purchase_id_ = _path_id(purchase_id, name="purchase_id")
        resp = await self._client.patch(
            f"/numbers/pending-purchases/{purchase_id_}", json=body
        )
        return PendingPurchase.model_validate(_decode(resp)).model_dump(mode="json")

    async def cancel_pending_purchase(self, purchase_id: str) -> None:
        purchase_id_ = _path_id(purchase_id, name="purchase_id")
        _decode_empty(
            await self._client.delete(f"/numbers/pending-purchases/{purchase_id_}")
        )

    async def list_numbers(
        self, *, limit: int = 50, cursor: str | None = None
    ) -> dict[str, Any]:
        params: dict[str, Any] = {"limit": limit}
        if cursor is not None:
            params["cursor"] = cursor
        resp = await self._client.get("/numbers", params=params)
        return PhoneNumberListResponse.model_validate(_decode(resp)).model_dump(
            mode="json"
        )

    async def find_number_places(
        self,
        *,
        country_code: str,
        query: str,
        capabilities: list[str] | None = None,
    ) -> dict[str, Any]:
        params: dict[str, Any] = {"country_code": country_code, "query": query}
        if capabilities:
            params["capabilities"] = list(dict.fromkeys(capabilities))
        resp = await self._client.get("/numbers/places", params=params)
        return NumberPlacesResponse.model_validate(_decode(resp)).model_dump(
            mode="json"
        )

    async def list_number_regions(self) -> dict[str, Any]:
        resp = await self._client.get("/numbers/regions")
        return NumberRegionsResponse.model_validate(_decode(resp)).model_dump(
            mode="json"
        )

    async def get_number(self, number_id: str) -> dict[str, Any]:
        number_id_ = _path_id(number_id, name="number_id")
        resp = await self._client.get(f"/numbers/{number_id_}")
        return PhoneNumberResponse.model_validate(_decode(resp)).model_dump(mode="json")

    async def delete_number(self, number_id: str) -> None:
        """DELETE /numbers/{id} — 204; releases the number at the carrier."""
        number_id_ = _path_id(number_id, name="number_id")
        _decode_empty(await self._client.delete(f"/numbers/{number_id_}"))

    # ------------------------------------------------------------------ #
    # /numbers/{id}/call-flow
    # ------------------------------------------------------------------ #

    async def get_call_flow(self, number_id: str) -> dict[str, Any]:
        number_id_ = _path_id(number_id, name="number_id")
        resp = await self._client.get(f"/numbers/{number_id_}/call-flow")
        return FlowOut.model_validate(_decode(resp)).model_dump(mode="json")

    async def set_call_flow(self, number_id: str, **fields: Any) -> dict[str, Any]:
        """PUT /numbers/{id}/call-flow — replaces the whole flow.

        The body is validated by :class:`FlowIn` first. Only the keys in
        ``fields`` are sent, so a missing ``version`` creates the first flow.
        """
        body = FlowIn.model_validate(fields).model_dump(mode="json", exclude_unset=True)
        number_id_ = _path_id(number_id, name="number_id")
        resp = await self._client.put(f"/numbers/{number_id_}/call-flow", json=body)
        return FlowOut.model_validate(_decode(resp)).model_dump(mode="json")

    async def delete_call_flow(self, number_id: str) -> None:
        """DELETE /numbers/{id}/call-flow — 204; the number stops taking calls."""
        number_id_ = _path_id(number_id, name="number_id")
        _decode_empty(await self._client.delete(f"/numbers/{number_id_}/call-flow"))

    # ------------------------------------------------------------------ #
    # POST /sms
    # ------------------------------------------------------------------ #

    async def send_sms(
        self,
        *,
        to: str,
        body: str,
        recipient_consent: bool,
        from_: str | None = None,
        metadata: dict[str, Any] | None = None,
        idempotency_key: str | None = None,
        consent_source: str | None = None,
        consent_obtained_at: str | None = None,
        message_type: str = "informational",
    ) -> dict[str, Any]:
        """POST /sms — send an outbound SMS.

        Builds the body from :class:`SmsCreate` (E.164 + consent
        attestation). Construction raises ``pydantic.ValidationError``
        before any HTTP on bad input.
        """
        fields: dict[str, Any] = {
            "to": to,
            "body": body,
            "recipient_consent": recipient_consent,
            "message_type": message_type,
        }
        if from_ is not None:
            fields["from"] = from_
        if metadata is not None:
            fields["metadata"] = metadata
        if consent_source is not None:
            fields["consent_source"] = consent_source
        if consent_obtained_at is not None:
            fields["consent_obtained_at"] = consent_obtained_at

        body_dict = SmsCreate.model_validate(fields).model_dump(
            mode="json", by_alias=True, exclude_unset=True
        )
        headers = {"Idempotency-Key": idempotency_key or str(uuid.uuid4())}
        resp = await self._client.post("/sms", json=body_dict, headers=headers)
        return SmsResponse.model_validate(_decode(resp)).model_dump(mode="json")

    # ------------------------------------------------------------------ #
    # GET /sms/{id}
    # ------------------------------------------------------------------ #

    async def get_sms(self, sms_id: str) -> dict[str, Any]:
        sms_id_ = _path_id(sms_id, name="sms_id")
        resp = await self._client.get(f"/sms/{sms_id_}")
        return SmsResponse.model_validate(_decode(resp)).model_dump(mode="json")

    # ------------------------------------------------------------------ #
    # GET /sms
    # ------------------------------------------------------------------ #

    async def list_sms(
        self,
        *,
        cursor: str | None = None,
        limit: int | None = None,
        status: str | None = None,
        to: str | None = None,
    ) -> dict[str, Any]:
        params: dict[str, Any] = {}
        if cursor is not None:
            params["cursor"] = cursor
        if limit is not None:
            params["limit"] = limit
        if status is not None:
            params["status"] = status
        if to is not None:
            params["to"] = to
        resp = await self._client.get("/sms", params=params)
        return SmsListResponse.model_validate(_decode(resp)).model_dump(mode="json")

    # ------------------------------------------------------------------ #
    # POST /emails
    # ------------------------------------------------------------------ #

    async def send_email(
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
        idempotency_key: str | None = None,
        consent_source: str | None = None,
        consent_obtained_at: str | None = None,
        message_type: str = "informational",
        attachment_ids: list[str] | None = None,
    ) -> dict[str, Any]:
        """POST /emails — send an outbound message.

        Builds the body from :class:`EmailCreate` (which enforces ≥1
        recipient, a non-empty subject, body-required, email formats, and
        consent attestation).
        """
        fields: dict[str, Any] = {
            "to": list(to),
            "subject": subject,
            "recipient_consent": recipient_consent,
            "message_type": message_type,
        }
        if from_ is not None:
            fields["from"] = from_
        if from_name is not None:
            fields["from_name"] = from_name
        if body_text is not None:
            fields["body_text"] = body_text
        if body_html is not None:
            fields["body_html"] = body_html
        if cc:
            fields["cc"] = list(cc)
        if bcc:
            fields["bcc"] = list(bcc)
        if reply_to is not None:
            fields["reply_to"] = reply_to
        if metadata is not None:
            fields["metadata"] = metadata
        if consent_source is not None:
            fields["consent_source"] = consent_source
        if consent_obtained_at is not None:
            fields["consent_obtained_at"] = consent_obtained_at
        if attachment_ids:
            fields["attachment_ids"] = list(attachment_ids)

        body = EmailCreate.model_validate(fields).model_dump(
            mode="json", by_alias=True, exclude_unset=True
        )
        headers = {"Idempotency-Key": idempotency_key or str(uuid.uuid4())}
        resp = await self._client.post("/emails", json=body, headers=headers)
        return EmailResponse.model_validate(_decode(resp)).model_dump(mode="json")

    # ------------------------------------------------------------------ #
    # POST /email-attachments
    # ------------------------------------------------------------------ #

    async def upload_email_attachment(
        self, *, filename: str, content: bytes, content_type: str
    ) -> dict[str, Any]:
        """POST /email-attachments — upload a file for outbound attachment.

        Returns ``{"id": ..., "filename": ..., "content_type": ...,
        "size_bytes": ...}``; the ``id`` is reusable via
        ``send_email(attachment_ids=[...])``.
        """
        resp = await self._client.post(
            "/email-attachments",
            files={"file": (filename, content, content_type)},
        )
        return _decode(resp)

    # ------------------------------------------------------------------ #
    # /verifications
    # ------------------------------------------------------------------ #

    async def list_verifications(self, *, purpose: str | None = None) -> dict[str, Any]:
        params = {"purpose": purpose} if purpose is not None else None
        resp = await self._client.get("/verifications", params=params)
        items = [VerificationResponse.model_validate(r) for r in _decode(resp)]
        return {"items": [i.model_dump(mode="json") for i in items]}

    async def get_verification(self, verification_id: str) -> dict[str, Any]:
        verification_id_ = _path_id(verification_id, name="verification_id")
        resp = await self._client.get(f"/verifications/{verification_id_}")
        return VerificationResponse.model_validate(_decode(resp)).model_dump(
            mode="json"
        )

    async def cancel_verification(self, verification_id: str) -> dict[str, Any]:
        verification_id_ = _path_id(verification_id, name="verification_id")
        resp = await self._client.delete(f"/verifications/{verification_id_}")
        return VerificationResponse.model_validate(_decode(resp)).model_dump(
            mode="json"
        )

    async def create_file_upload(
        self, *, purpose: str, filename: str, content_type: str
    ) -> dict[str, Any]:
        """POST /uploads: a one-time link to PUT a file to, with no key.
        The request is validated by the shared model before any call."""
        body = FileUploadCreate(
            purpose=purpose, filename=filename, content_type=content_type
        )
        resp = await self._client.post("/uploads", json=body.model_dump(mode="json"))
        return FileUploadLinkResponse.model_validate(_decode(resp)).model_dump(
            mode="json"
        )

    # ------------------------------------------------------------------ #
    # GET /emails/{id}
    # ------------------------------------------------------------------ #

    async def get_email(self, email_id: str) -> dict[str, Any]:
        email_id_ = _path_id(email_id, name="email_id")
        resp = await self._client.get(f"/emails/{email_id_}")
        return EmailResponse.model_validate(_decode(resp)).model_dump(mode="json")

    # ------------------------------------------------------------------ #
    # GET /emails
    # ------------------------------------------------------------------ #

    async def list_emails(
        self,
        *,
        cursor: str | None = None,
        limit: int | None = None,
        status: str | None = None,
        direction: str | None = None,
    ) -> dict[str, Any]:
        params: dict[str, Any] = {}
        if cursor is not None:
            params["cursor"] = cursor
        if limit is not None:
            params["limit"] = limit
        if status is not None:
            params["status"] = status
        if direction is not None:
            params["direction"] = direction
        resp = await self._client.get("/emails", params=params)
        return EmailListResponse.model_validate(_decode(resp)).model_dump(mode="json")

    # ------------------------------------------------------------------ #
    # GET /emails/{id}/raw — 302 → presigned S3 URL
    # ------------------------------------------------------------------ #

    async def get_email_raw(self, email_id: str) -> dict[str, Any]:
        email_id_ = _path_id(email_id, name="email_id")
        resp = await self._client.get(
            f"/emails/{email_id_}/raw", follow_redirects=False
        )
        return {"url": _location(resp)}

    # ------------------------------------------------------------------ #
    # GET /emails/{id}/attachments/{aid} — 302 → presigned S3 URL
    # ------------------------------------------------------------------ #

    async def get_email_attachment(
        self, email_id: str, attachment_id: str
    ) -> dict[str, Any]:
        email_id_ = _path_id(email_id, name="email_id")
        attachment_id_ = _path_id(attachment_id, name="attachment_id")
        resp = await self._client.get(
            f"/emails/{email_id_}/attachments/{attachment_id_}",
            follow_redirects=False,
        )
        return {"url": _location(resp)}

    # ------------------------------------------------------------------ #
    # GET /events
    # ------------------------------------------------------------------ #

    async def get_events(
        self,
        *,
        id: str | None = None,
        kind: str | None = None,
        cursor: str | None = None,
        limit: int | None = None,
    ) -> dict[str, Any]:
        params: dict[str, Any] = {}
        if id is not None:
            params["id"] = id
        if kind is not None:
            params["kind"] = kind
        if cursor is not None:
            params["cursor"] = cursor
        if limit is not None:
            params["limit"] = limit
        resp = await self._client.get("/events", params=params)
        return EventStreamResponse.model_validate(_decode(resp)).model_dump(mode="json")

    # ------------------------------------------------------------------ #
    # GET /emails/{id}/events
    # ------------------------------------------------------------------ #

    async def get_email_events(
        self,
        email_id: str,
        *,
        cursor: str | None = None,
        limit: int | None = None,
    ) -> dict[str, Any]:
        params: dict[str, Any] = {}
        if cursor is not None:
            params["cursor"] = cursor
        if limit is not None:
            params["limit"] = limit
        email_id_ = _path_id(email_id, name="email_id")
        resp = await self._client.get(f"/emails/{email_id_}/events", params=params)
        return EmailEventListResponse.model_validate(_decode(resp)).model_dump(
            mode="json"
        )

    # ------------------------------------------------------------------ #
    # GET /emails/stats
    # ------------------------------------------------------------------ #

    async def get_email_stats(
        self,
        *,
        from_: str | None = None,
        to: str | None = None,
        bucket: str = "day",
    ) -> dict[str, Any]:
        """GET /emails/stats — account-level deliverability aggregates."""
        params: dict[str, str] = {"bucket": bucket}
        if from_:
            params["from"] = from_
        if to:
            params["to"] = to
        resp = await self._client.get("/emails/stats", params=params)
        # by_alias keeps the wire-shaped ``from``/``to`` keys on the way out.
        return EmailStatsResponse.model_validate(_decode(resp)).model_dump(
            mode="json", by_alias=True
        )

    # ------------------------------------------------------------------ #
    # GET /email-domains
    # ------------------------------------------------------------------ #

    async def list_email_domains(
        self, *, cursor: str | None = None, limit: int | None = None
    ) -> dict[str, Any]:
        """GET /email-domains — the identities this org can send from."""
        params: dict[str, Any] = {}
        if cursor is not None:
            params["cursor"] = cursor
        if limit is not None:
            params["limit"] = limit
        resp = await self._client.get("/email-domains", params=params)
        return EmailDomainListResponse.model_validate(_decode(resp)).model_dump(
            mode="json"
        )

    # ------------------------------------------------------------------ #
    # GET / PATCH /call-settings
    # ------------------------------------------------------------------ #

    async def get_call_settings(self) -> dict[str, Any]:
        """GET /call-settings — the workspace's call settings."""
        resp = await self._client.get("/call-settings")
        return CallSettingsResponse.model_validate(_decode(resp)).model_dump(
            mode="json"
        )

    async def update_call_settings(self, **fields: Any) -> dict[str, Any]:
        """PATCH /call-settings — only the given fields; ``None`` is sent as
        null (back to the default)."""
        CallSettingsUpdate.model_validate(fields)
        resp = await self._client.patch("/call-settings", json=fields)
        return CallSettingsResponse.model_validate(_decode(resp)).model_dump(
            mode="json"
        )

    # ------------------------------------------------------------------ #
    # GET /whoami
    # ------------------------------------------------------------------ #

    async def whoami(self) -> dict[str, Any]:
        """GET /whoami — the caller's identity behind this bearer token."""
        resp = await self._client.get("/whoami")
        return WhoamiResponse.model_validate(_decode(resp)).model_dump(mode="json")


_PATH_ID_BAD = re.compile(r"[/\\?#%\s\x00-\x1f\x7f]")


class InvalidPathIdError(ValueError):
    """An id that cannot go into a URL path."""


def _path_id(value: str, *, name: str = "id") -> str:
    """Return ``value`` quoted for one URL path segment, or raise.

    httpx resolves dot segments, so ``../numbers/x`` would reach another
    route. The message names the parameter and never echoes the value.
    """
    if (
        not isinstance(value, str)
        or value in {"", ".", ".."}
        or _PATH_ID_BAD.search(value)
    ):
        raise InvalidPathIdError(f"{name} is not a valid id")
    return quote(value, safe="")


def _decode(resp: httpx.Response) -> Any:
    """Return the JSON body on 2xx, raise :class:`HailAPIError` otherwise."""
    if 200 <= resp.status_code < 300:
        return resp.json()
    raise HailAPIError(
        status=resp.status_code,
        detail=_error_detail(resp),
        retry_after=resp.headers.get("retry-after"),
    )


def _decode_empty(resp: httpx.Response) -> None:
    """Return on 2xx (a 204 has no body), raise :class:`HailAPIError` otherwise."""
    if 200 <= resp.status_code < 300:
        return
    raise HailAPIError(
        status=resp.status_code,
        detail=_error_detail(resp),
        retry_after=resp.headers.get("retry-after"),
    )


def _location(resp: httpx.Response) -> str:
    """Return the ``Location`` header of a 3xx, raise on anything else.

    The /raw and /attachments endpoints 302-redirect to a short-lived
    presigned S3 URL. We capture that URL rather than follow it — the
    bytes are large/binary and belong in the agent's fetch, not the
    JSON tool response. A non-3xx (e.g. 404 outbound) maps through the
    same ``HailAPIError`` path as every other tool.
    """
    if 300 <= resp.status_code < 400:
        loc = resp.headers.get("location")
        if loc:
            return loc
        raise HailAPIError(status=resp.status_code, detail="redirect without Location")
    raise HailAPIError(status=resp.status_code, detail=_error_detail(resp))


def _validation_message(entry: dict) -> str:
    """One 422 entry as text: its field, then its sentence, so the agent
    knows which argument to fix."""
    msg = str(entry["msg"])
    loc = entry.get("loc")
    field = (
        ".".join(str(p) for p in loc[1:])
        if isinstance(loc, list) and len(loc) > 1
        else ""
    )
    if not field:
        return msg
    return f"{field}: {msg}"


def _error_detail(resp: httpx.Response) -> str:
    """Extract a ``detail`` string from a non-success response body."""
    try:
        payload = resp.json()
    except ValueError:
        return resp.text or resp.reason_phrase
    if isinstance(payload, dict) and "detail" in payload:
        d = payload["detail"]
        if isinstance(d, str):
            return d
        # A 422 lists {loc, msg, type}: each becomes "field: sentence".
        if isinstance(d, list):
            msgs = [
                _validation_message(e) for e in d if isinstance(e, dict) and "msg" in e
            ]
            if msgs:
                return "; ".join(msgs)
        return str(d)
    return str(payload)


__all__ = ["HailAPIError", "HailClient"]
