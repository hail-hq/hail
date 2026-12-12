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

import json
import re
import uuid
from dataclasses import asdict
from dataclasses import fields as dataclass_fields
from typing import Any
from urllib.parse import quote

import httpx
from hailhq.core.carrier_offer import NumberQuotesResponse
from hailhq.core.config import settings
from hailhq.core.providers.verification import VerificationRequirements
from hailhq.core.providers.verification.sms_form import CampaignText
from hailhq.core.regions import NumberRegionsResponse
from hailhq.core.schemas import (
    AgentCreate,
    AgentListResponse,
    AgentResponse,
    AgentUpdate,
    CallCreate,
    CallListResponse,
    CallResponse,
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
    PhoneNumberListResponse,
    PhoneNumberResponse,
    PhoneNumberRoutingUpdate,
    SmsApplicationAmendRequest,
    SmsApplicationResponse,
    SmsCreate,
    SmsListResponse,
    SmsResponse,
    VerificationCheckResponse,
    VerificationDocumentCheckResponse,
    VerificationResponse,
    WhoamiResponse,
)
from pydantic import TypeAdapter, ValidationError
from typing_extensions import Self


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
        problems: list[dict[str, Any]] | None = None,
        message: str | None = None,
    ) -> None:
        super().__init__(f"hail api error {status}: {detail}")
        self.status = status
        self.detail = detail
        # The API's own sentence: set only when the JSON body's ``detail`` is
        # a plain string. Never a proxy page or a list holding submitted input.
        self.message = message
        self.retry_after = retry_after
        # Carrier problems from a 422 on POST /verifications, reduced to
        # ``loc`` and ``msg`` only. See ``HailClient.submit_verification``.
        self.problems = problems


class PreviewShapeError(Exception):
    """The preview reply does not match this MCP's CampaignText: the API and
    MCP versions differ. Retrying does not help."""


# The preview's reply shape, built once.
_CAMPAIGN_TEXT = TypeAdapter(CampaignText)
_CAMPAIGN_KEYS = frozenset(f.name for f in dataclass_fields(CampaignText))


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
        llm: dict[str, Any] | None = None,
        from_: str | None = None,
        first_message: str | None = None,
        language: str | None = None,
        ai_disclosure: bool = True,
        recording_enabled: bool | None = None,
        metadata: dict[str, Any] | None = None,
        tools: list[str] | None = None,
        idempotency_key: str | None = None,
        consent_source: str | None = None,
        consent_obtained_at: str | None = None,
        message_type: str = "informational",
        agent_id: str | None = None,
    ) -> dict[str, Any]:
        """POST /calls — originate an outbound call.

        Builds the body from :class:`CallCreate` (which enforces E.164,
        system_prompt-XOR-llm, ``LLMConfig`` completeness, and consent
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
        if llm is not None:
            fields["llm"] = llm
        if first_message is not None:
            fields["first_message"] = first_message
        if language is not None:
            fields["voice_config"] = {"language": language}
        if recording_enabled is not None:
            fields["recording_enabled"] = recording_enabled
        if not ai_disclosure:
            fields["ai_disclosure"] = False
        if metadata is not None:
            fields["metadata"] = metadata
        if tools is not None:
            fields["tools"] = tools
        if consent_source is not None:
            fields["consent_source"] = consent_source
        if consent_obtained_at is not None:
            fields["consent_obtained_at"] = consent_obtained_at
        if agent_id is not None:
            fields["agent_id"] = agent_id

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
        return AgentListResponse.model_validate(_decode(resp)).model_dump(mode="json")

    async def create_agent(self, **fields: Any) -> dict[str, Any]:
        """POST /agents — body validated by :class:`AgentCreate` first."""
        body = AgentCreate.model_validate(fields).model_dump(
            mode="json", exclude_unset=True
        )
        resp = await self._client.post("/agents", json=body)
        return AgentResponse.model_validate(_decode(resp)).model_dump(mode="json")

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
        return AgentResponse.model_validate(_decode(resp)).model_dump(mode="json")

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
        return AgentResponse.model_validate(_decode(resp)).model_dump(mode="json")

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
        resp = await self._client.post(f"/knowledge/documents/{doc_id}/tags/find")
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

    async def get_verification_requirements(
        self,
        *,
        country_code: str,
        number_type: str,
        subject_type: str,
        quote_id: str | None = None,
        number_id: str | None = None,
        purpose: str = "number",
    ) -> dict[str, Any]:
        params: dict[str, Any] = {
            "country_code": country_code,
            "number_type": number_type,
            "subject_type": subject_type,
            "purpose": purpose,
        }
        if quote_id is not None:
            params["quote_id"] = quote_id
        if number_id is not None:
            params["number_id"] = number_id
        resp = await self._client.get("/verifications/requirements", params=params)
        return VerificationRequirements.model_validate(_decode(resp)).model_dump(
            mode="json"
        )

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

    async def get_sms_application(self, verification_id: str) -> dict[str, Any]:
        verification_id_ = _path_id(verification_id, name="verification_id")
        resp = await self._client.get(f"/verifications/{verification_id_}/application")
        return SmsApplicationResponse.model_validate(_decode(resp)).model_dump(
            mode="json"
        )

    async def preview_sms_application(
        self,
        *,
        subject_type: str,
        fields: dict[str, str],
        address: dict[str, str] | None = None,
        number_id: str | None = None,
    ) -> dict[str, Any]:
        """POST /verifications/sms/preview: the campaign text a carrier
        reviews. Files nothing and charges nothing. A 422 carries the field
        problems."""
        body: dict[str, Any] = {"subject_type": subject_type, "fields": fields}
        if address is not None:
            body["address"] = address
        if number_id is not None:
            body["number_id"] = number_id
        resp = await self._client.post("/verifications/sms/preview", json=body)
        if not resp.is_success:
            _decode(resp, problems=True)  # raises the API error
        # The reply must be exactly this MCP's CampaignText: every key, no
        # other key, each of the right type. The keys are the shape; the
        # version only says how the consent flow was written (1 or higher, as
        # the carrier providers read it). Anything else means the API and MCP
        # differ, and the agent must not show partial text.
        try:
            data = resp.json()
        except ValueError as exc:
            raise PreviewShapeError from exc
        if (
            not isinstance(data, dict)
            or set(data) != _CAMPAIGN_KEYS
            or type(data.get("schema_version")) is not int
            or data["schema_version"] < 1
        ):
            raise PreviewShapeError
        try:
            return asdict(_CAMPAIGN_TEXT.validate_json(resp.content, strict=True))
        except ValidationError as exc:
            raise PreviewShapeError from exc

    async def amend_sms_application(
        self,
        verification_id: str,
        *,
        fields: dict[str, str] | None = None,
        address: dict[str, str] | None = None,
    ) -> dict[str, Any]:
        verification_id_ = _path_id(verification_id, name="verification_id")
        body = SmsApplicationAmendRequest(fields=fields, address=address)
        resp = await self._client.patch(
            f"/verifications/{verification_id_}/application",
            json=body.model_dump(mode="json"),
            timeout=120.0,
        )
        return VerificationResponse.model_validate(
            _decode(resp, problems=True)
        ).model_dump(mode="json")

    async def cancel_verification(self, verification_id: str) -> dict[str, Any]:
        verification_id_ = _path_id(verification_id, name="verification_id")
        resp = await self._client.delete(f"/verifications/{verification_id_}")
        return VerificationResponse.model_validate(_decode(resp)).model_dump(
            mode="json"
        )

    async def confirm_verification(
        self, verification_id: str, code: str = ""
    ) -> dict[str, Any]:
        verification_id_ = _path_id(verification_id, name="verification_id")
        resp = await self._client.post(
            f"/verifications/{verification_id_}/confirm", json={"code": code}
        )
        return VerificationResponse.model_validate(_decode(resp)).model_dump(
            mode="json"
        )

    async def submit_verification(
        self,
        *,
        country_code: str,
        number_type: str,
        fields: dict[str, str],
        documents: dict[str, Any],
        files: list[tuple[str, str, bytes]],
        subject_type: str,
        address: dict[str, str] | None = None,
        quote_id: str | None = None,
        number_id: str | None = None,
        purpose: str = "number",
        uploads: list[tuple[str, str]] | None = None,
    ) -> dict[str, Any]:
        """POST /verifications — multipart/form-data, personal data in transit.

        ``files`` is ``(slot, content_type, bytes)``; each goes out as the
        part ``file.<slot>`` with the fixed filename ``upload``. ``uploads``
        is ``(slot, upload_id)``; each goes out as the text part
        ``upload.<slot>`` and the API reads the file it names. No
        ``Idempotency-Key``: the route has none (a repeat returns 409).

        A non-2xx response never exposes its raw body. A 422 keeps only
        ``loc`` and ``msg`` of each problem (the carrier's text says what to
        fix); the API's ``input`` and ``ctx`` keys are dropped. Any other
        status keeps ``detail`` only for the API's own short messages, which
        the tool layer decides to show.
        """
        resp = await self._client.post(
            "/verifications",
            files=_verification_parts(
                country_code=country_code,
                number_type=number_type,
                subject_type=subject_type,
                purpose=purpose,
                fields=fields,
                documents=documents,
                files=files,
                uploads=uploads or [],
                address=address,
                quote_id=quote_id,
                number_id=number_id,
            ),
            timeout=120.0,
        )
        _raise_verification_error(resp)
        return VerificationResponse.model_validate(resp.json()).model_dump(mode="json")

    async def resubmit_verification(
        self,
        verification_id: str,
        *,
        fields: dict[str, str] | None = None,
        documents: dict[str, Any] | None = None,
        files: list[tuple[str, str, bytes]] | None = None,
        address: dict[str, str] | None = None,
        quote_id: str | None = None,
        uploads: list[tuple[str, str]] | None = None,
    ) -> dict[str, Any]:
        """POST /verifications/{id}/resubmit: file a rejected number
        registration again from what Hail kept. Only the parts given are
        sent; the API reuses the kept value of every other one. Errors as
        ``submit_verification``."""
        verification_id_ = _path_id(verification_id, name="verification_id")
        if quote_id is not None:
            quote_id = str(uuid.UUID(quote_id))  # ValueError before anything is sent
        text: dict[str, str] = {}
        if fields is not None:
            text["fields"] = json.dumps(fields)
        if documents is not None:
            text["documents"] = json.dumps(documents)
        if address is not None:
            text["address"] = json.dumps(address)
        if quote_id is not None:
            text["quote_id"] = quote_id
        for slot, upload_id in uploads or []:
            text[f"upload.{slot}"] = upload_id
        parts: list = [(name, (None, value)) for name, value in text.items()]
        parts += [
            (f"file.{slot}", ("upload", content, content_type))
            for slot, content_type, content in files or []
        ]
        # Always multipart, even with nothing to change.
        parts = parts or [("_", (None, "1"))]
        resp = await self._client.post(
            f"/verifications/{verification_id_}/resubmit",
            files=parts,
            timeout=120.0,
        )
        _raise_verification_error(resp)
        return VerificationResponse.model_validate(resp.json()).model_dump(mode="json")

    async def check_verification(
        self,
        *,
        country_code: str,
        number_type: str,
        fields: dict[str, str],
        documents: dict[str, Any],
        files: list[tuple[str, str, bytes]],
        subject_type: str,
        address: dict[str, str] | None = None,
        quote_id: str | None = None,
        number_id: str | None = None,
        purpose: str = "number",
        uploads: list[tuple[str, str]] | None = None,
    ) -> dict[str, Any]:
        """POST /verifications/check: the same form as submit, read-only.
        Files nothing, saves nothing, uses no upload. Errors are reduced the
        same way as ``submit_verification``."""
        resp = await self._client.post(
            "/verifications/check",
            files=_verification_parts(
                country_code=country_code,
                number_type=number_type,
                subject_type=subject_type,
                purpose=purpose,
                fields=fields,
                documents=documents,
                files=files,
                uploads=uploads or [],
                address=address,
                quote_id=quote_id,
                number_id=number_id,
            ),
            timeout=120.0,
        )
        _raise_verification_error(resp)
        return VerificationCheckResponse.model_validate(resp.json()).model_dump(
            mode="json"
        )

    async def check_verification_documents(
        self,
        *,
        country_code: str,
        number_type: str,
        fields: dict[str, str],
        documents: dict[str, Any],
        files: list[tuple[str, str, bytes]],
        subject_type: str,
        quote_id: str,
        address: dict[str, str] | None = None,
        uploads: list[tuple[str, str]] | None = None,
    ) -> dict[str, Any]:
        """POST /verifications/document-check: read the files of a number
        verification form. Files nothing, saves nothing, uses no upload.
        Errors are reduced the same way as ``submit_verification``."""
        resp = await self._client.post(
            "/verifications/document-check",
            files=_verification_parts(
                country_code=country_code,
                number_type=number_type,
                subject_type=subject_type,
                purpose="number",
                fields=fields,
                documents=documents,
                files=files,
                uploads=uploads or [],
                address=address,
                quote_id=quote_id,
                number_id=None,
            ),
            timeout=60.0,
        )
        _raise_verification_error(resp)
        return VerificationDocumentCheckResponse.model_validate(resp.json()).model_dump(
            mode="json"
        )

    # ------------------------------------------------------------------ #
    # POST /uploads
    # ------------------------------------------------------------------ #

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


def _verification_parts(
    *,
    country_code: str,
    number_type: str,
    subject_type: str,
    purpose: str,
    fields: dict[str, str],
    documents: dict[str, Any],
    files: list[tuple[str, str, bytes]],
    uploads: list[tuple[str, str]],
    address: dict[str, str] | None,
    quote_id: str | None,
    number_id: str | None,
) -> list[tuple[str, tuple[str | None, Any] | tuple[str, bytes, str]]]:
    """Every part of a verification form. Text parts go in as ``(None,
    value)`` entries so the body is multipart even with no file part (the
    API accepts multipart only; httpx sends ``data`` alone urlencoded)."""
    text: dict[str, str] = {
        "country_code": country_code,
        "number_type": number_type,
        "subject_type": subject_type,
        "purpose": purpose,
        "fields": json.dumps(fields),
        "documents": json.dumps(documents),
    }
    if quote_id is not None:
        text["quote_id"] = quote_id
    if number_id is not None:
        text["number_id"] = number_id
    if address is not None:
        text["address"] = json.dumps(address)
    for slot, upload_id in uploads:
        text[f"upload.{slot}"] = upload_id
    return [(name, (None, value)) for name, value in text.items()] + [
        (f"file.{slot}", ("upload", content, content_type))
        for slot, content_type, content in files
    ]


def _raise_verification_error(resp: httpx.Response) -> None:
    """Raise :class:`HailAPIError` for a failed verification form. Never
    keeps a raw body: a 422 keeps ``loc`` and ``msg`` per problem, a 402,
    409 or 503 keeps ``detail``, anything else only its status."""
    if resp.status_code == 422:
        raise HailAPIError(
            status=422,
            detail="verification rejected",
            problems=_problems(resp),
        )
    if resp.status_code in (402, 409, 503):
        # A 402 names the credit needed; it never echoes submitted values.
        raise HailAPIError(status=resp.status_code, detail=_error_detail(resp))
    if not 200 <= resp.status_code < 300:
        # Unknown failure: keep the status, drop the body.
        raise HailAPIError(
            status=resp.status_code,
            detail="request failed",
            retry_after=resp.headers.get("retry-after"),
        )


def _decode(resp: httpx.Response, *, problems: bool = False) -> Any:
    """Return the JSON body on 2xx, raise :class:`HailAPIError` otherwise.
    With ``problems``, a 422 carries its field problems (without the input)
    and the error carries the API's own sentence when there is one."""
    if 200 <= resp.status_code < 300:
        return resp.json()
    raise HailAPIError(
        status=resp.status_code,
        detail=_error_detail(resp),
        retry_after=resp.headers.get("retry-after"),
        problems=_problems(resp) if problems and resp.status_code == 422 else None,
        message=_api_message(resp) if problems else None,
    )


def _api_message(resp: httpx.Response) -> str | None:
    """The JSON body's ``detail`` when it is a plain string, else None."""
    try:
        payload = resp.json()
    except ValueError:
        return None
    detail = payload.get("detail") if isinstance(payload, dict) else None
    return detail if isinstance(detail, str) and detail.strip() else None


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


def _problems(resp: httpx.Response) -> list[dict[str, Any]]:
    """Reduce a 422 body to ``[{"loc": [...], "msg": "..."}]``.

    Nothing else from the body survives (FastAPI adds ``input`` and ``ctx``,
    which can hold submitted values). A body that is not a list of problems
    gives an empty list.
    """
    try:
        detail = resp.json().get("detail")
    except (ValueError, AttributeError):
        return []
    if not isinstance(detail, list):
        return []
    out: list[dict[str, Any]] = []
    for item in detail:
        # A problem with no message text tells the agent nothing: drop it here,
        # once, for every tool.
        msg = item.get("msg") if isinstance(item, dict) else None
        if not isinstance(msg, str) or not msg.strip():
            continue
        loc = item.get("loc")
        loc = (
            [p if isinstance(p, int) else str(p) for p in loc]
            if isinstance(loc, list)
            else []
        )
        out.append({"loc": loc, "msg": item["msg"]})
    return out


def _error_detail(resp: httpx.Response) -> str:
    """Extract a ``detail`` string from a non-success response body."""
    try:
        payload = resp.json()
    except ValueError:
        return resp.text or resp.reason_phrase
    if isinstance(payload, dict) and "detail" in payload:
        d = payload["detail"]
        return d if isinstance(d, str) else str(d)
    return str(payload)


__all__ = ["HailAPIError", "HailClient", "PreviewShapeError"]
