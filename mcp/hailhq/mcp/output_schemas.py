"""Schemas for the structured results published in MCP tools/list.

Use the response models HailClient serializes, with the additions and
projections made by the tool functions. These schemas document the wire
contract without changing the SDK's existing conversion of returned dicts.

MCP clients keep the tools/list they fetched when they connected and check
every later result against it, for as long as the connection lives (days, in
a long session). So a published schema never requires a field and never
closes an object: a release may then add or remove a result field without
breaking clients connected before it. ``tests/test_output_schema_compat.py``
fails when a field's type or allowed values change, which old clients reject.
"""

from __future__ import annotations

from typing import Any

from hailhq.core import schemas as api
from hailhq.core.carrier_offer import NumberQuotesResponse
from hailhq.core.regions import NumberRegionsResponse
from pydantic import TypeAdapter
from pydantic.json_schema import GenerateJsonSchema

from .hail_client import AgentListView, AgentView


class _SerializedFields(GenerateJsonSchema):
    def field_is_required(self, field, total):
        # HailClient dumps defaults and nulls, even when the API omitted them.
        if self.mode == "serialization" and field["type"] in {
            "model-field",
            "dataclass-field",
        }:
            return (
                not field.get("serialization_exclude")
                and field.get("serialization_exclude_if") is None
            )
        return super().field_is_required(field, total)


def _model(
    model: type,
    *,
    extra: dict[str, Any] | None = None,
    by_alias: bool = False,
) -> dict[str, Any]:
    schema = TypeAdapter(model).json_schema(
        mode="serialization", by_alias=by_alias, schema_generator=_SerializedFields
    )
    if extra:
        schema["properties"].update(extra)
        schema.setdefault("required", []).extend(extra)
    return schema


def _object(properties: dict[str, Any]) -> dict[str, Any]:
    return {"type": "object", "properties": properties, "required": list(properties)}


def _result(
    *successes: dict[str, Any], error_fields: dict[str, Any] | None = None
) -> dict[str, Any]:
    error = _object({"error": _STRING})
    if error_fields:
        error["properties"].update(error_fields)
    definitions: dict[str, Any] = {}
    alternatives = []
    for success in successes:
        # Pydantic's local references are relative to the whole outputSchema.
        definitions.update(success.get("$defs", {}))
        alternatives.append({k: v for k, v in success.items() if k != "$defs"})
    schema = {"type": "object", "anyOf": [*alternatives, error]}
    if definitions:
        schema["$defs"] = definitions
    return schema


_STRING = {"type": "string"}
_TRUE = {"type": "boolean", "const": True}
_RETRY_KEY = {
    "idempotency_key": {
        "type": "string",
        "description": "Key that identifies this exact request when retrying.",
    },
}
_FILE_URL = _result(
    _object({"url": {"type": "string", "description": "Short-lived download URL."}})
)
_CONSOLE_URL = {
    "console_url": {
        "type": ["string", "null"],
        "description": "Console page where the user corrects this registration, "
        "enters the carrier's code or files again. Null without a website.",
    },
}
_VERIFICATION = _model(api.VerificationResponse, extra=_CONSOLE_URL)
_VERIFICATION["properties"]["confirmation"]["description"] = (
    "For US texting registration, 'code' means the applicant finishes confirmation "
    "in the Hail console at console_url. For 'reply', the applicant replies to "
    "the carrier's text. Null means no confirmation is due."
)
_VERIFICATION["properties"]["cancellable"][
    "description"
] = "True when cancel_verification can cancel this registration."
_VERIFICATION["properties"]["resubmittable"]["description"] = (
    "True when the applicant can correct and resubmit a rejected number "
    "registration in the Hail console at console_url."
)
# The published text of the three registration tools: the API's own text
# names routes these tools do not offer. Keep it as it is.
_VERIFICATION_TEXT = {
    "state": (
        "'awaiting_review', 'submitting', 'submitted', 'approved', "
        "'rejected', or 'cancelled'."
    ),
    "kept_until": (
        "For a number registration: when Hail deletes the answers and "
        "files it keeps so the filing can be fixed and sent again (30 "
        "days after submit). They go sooner when it is approved or "
        "cancelled, or the account closes. Null when nothing is kept."
    ),
    "waiting_for_credit": (
        "True when a US texting registration waits for credit: its next"
        " step, filing the campaign, has a carrier fee your balance "
        "does not cover. Nothing is filed until it does. Add credit; "
        "Hail goes on at its next check."
    ),
    "credit_needed_cents": (
        "The credit this registration still needs before Hail files its"
        " campaign, in US cents; null when `waiting_for_credit` is "
        "false. Per registration, not a running total: the first "
        "waiting registration shows the carrier's campaign fee less the"
        " credit left after the registrations already covered (more "
        "when the balance is short), each later one its whole fee. Add "
        "the sum over every registration with `waiting_for_credit` "
        "true, and one top-up lets them all go. It follows the balance,"
        " so read it again before you pay."
    ),
}
for _name, _text in _VERIFICATION_TEXT.items():
    _VERIFICATION["properties"][_name]["description"] = _text
# Not in the published text. The results still carry it.
for _name in ("hold_cents", "setup_cents", "monthly_cents", "address_check"):
    del _VERIFICATION["properties"][_name]
    _VERIFICATION["required"].remove(_name)
_VERIFICATION_RESULT = _result(_VERIFICATION)
_VERIFICATION_LIST = _object(
    {
        "items": {
            "type": "array",
            "items": {k: v for k, v in _VERIFICATION.items() if k != "$defs"},
        }
    }
)
_VERIFICATION_LIST["$defs"] = _VERIFICATION.get("$defs", {})


_AGENT_CONSOLE_URL = {
    "console_url": {
        "type": ["string", "null"],
        "description": "Console page for this agent, where the user chooses the "
        "tools it may use on calls and replies. Null without a website.",
    },
}
_AGENT = _result(_model(AgentView, extra=_AGENT_CONSOLE_URL))
_AGENT_LIST = _model(AgentListView)
_AGENT_LIST["$defs"]["AgentView"]["properties"].update(_AGENT_CONSOLE_URL)
_AGENT_LIST["$defs"]["AgentView"].setdefault("required", []).extend(_AGENT_CONSOLE_URL)
# ``held`` came after the first published ``status`` values: the tools show
# it as ``pending`` plus ``held`` (``tools.published_document``), so clients
# connected earlier still accept every result.
_HELD = {
    "held": {
        "type": "boolean",
        "description": "True while the document is stored but not read yet "
        "because the workspace's knowledge base is off (`status` is then "
        "`pending`). It is read once the knowledge base is on: on Hail's "
        "cloud, with the Pro, Business or Enterprise plan.",
    }
}


def _published_document(schema: dict[str, Any]) -> dict[str, Any]:
    status = schema["properties"]["status"]
    status["enum"] = [v for v in status["enum"] if v != "held"]
    status["description"] = (
        "`pending`: waiting to be read (see `held`). `processing`: being read "
        "and indexed. `ready`: available to open, and searchable if indexed. "
        "`failed`: see `error`."
    )
    schema["properties"].update(_HELD)
    schema.setdefault("required", []).extend(_HELD)
    return schema


_KNOWLEDGE_DOCUMENT = _result(
    _published_document(_model(api.KnowledgeDocumentResponse))
)
_KNOWLEDGE_DOCUMENT_LIST = _model(api.KnowledgeDocumentListResponse)
_published_document(_KNOWLEDGE_DOCUMENT_LIST["$defs"]["KnowledgeDocumentResponse"])
_NUMBER = _result(_model(api.PhoneNumberResponse))
_FLOW = _model(api.FlowOut)
# The API text names a check that saves refuse; state what results carry.
_FLOW["$defs"]["FlowNodeOut"]["properties"]["answer_check"]["description"] = (
    "How Hail knows a person picked up, not a voicemail box. `press_1` asks "
    "the person to press 1. Only on `ring` steps. Null means `press_1`."
)
_CALL_FLOW = _result(_FLOW)
_CONTACTS = _result(_model(api.ContactListResponse))
_MANUAL_CONTACT = _model(api.ContactEntry)
_MANUAL_CONTACT["description"] = "A manually saved workspace contact."
_MANUAL_CONTACT["properties"].update(
    {
        "id": {"type": "string", "description": "The contact's ID."},
        "kind": {"type": "string", "const": "manual"},
        "role": {
            "type": "null",
            "description": "Manual contacts have no workspace role.",
        },
    }
)
_QUOTES = _model(
    NumberQuotesResponse,
    extra={
        "register_url": {
            "type": ["string", "null"],
            "description": "Console page where the user files the registration "
            'an offer with readiness="verification_required" needs. Null '
            "without a website.",
        }
    },
)
# This tool never sends subject_type, so the API omits subject-specific paperwork.
_QUOTES["$defs"]["QuoteOffer"]["properties"]["paperwork"] = {
    "type": "null",
    "description": "Always null for this tool. The console at register_url "
    "shows the paperwork for the chosen offer.",
}
_QUOTES["$defs"].pop("PaperworkItem")

_UPLOAD_LINK = _model(
    api.FileUploadLinkResponse,
    extra={
        "curl": {"type": "string", "description": "Upload command template."},
        "next": {"type": "string", "description": "Upload instructions."},
    },
)
# The tool offers only these purposes (tools.UploadPurpose).
_UPLOAD_LINK["properties"]["purpose"]["enum"] = [
    "email_attachment",
    "knowledge_document",
]

_SCHEMAS = {
    "place_call": _result(_model(api.CallResponse, extra=_RETRY_KEY)),
    "send_email": _result(_model(api.EmailResponse, extra=_RETRY_KEY)),
    "upload_email_attachment": _result(_model(api.EmailAttachmentUploadResponse)),
    "create_file_upload": _result(_UPLOAD_LINK),
    "get_call": _result(_model(api.CallResponse)),
    "list_calls": _result(_model(api.CallListResponse)),
    "send_sms": _result(_model(api.SmsResponse, extra=_RETRY_KEY)),
    "get_sms": _result(_model(api.SmsResponse)),
    "list_sms": _result(_model(api.SmsListResponse)),
    "get_email": _result(_model(api.EmailResponse)),
    "list_emails": _result(_model(api.EmailListResponse)),
    "get_email_raw": _FILE_URL,
    "get_email_attachment": _FILE_URL,
    "get_email_events": _result(_model(api.EmailEventListResponse)),
    "get_email_stats": _result(_model(api.EmailStatsResponse, by_alias=True)),
    "get_events": _result(_model(api.EventStreamResponse)),
    "list_agents": _result(_AGENT_LIST),
    "create_agent": _AGENT,
    "route_number": _NUMBER,
    "get_call_flow": _CALL_FLOW,
    "set_call_flow": _CALL_FLOW,
    "delete_call_flow": _result(_object({"deleted": _TRUE, "number_id": _STRING})),
    "route_email_domain": _result(_model(api.EmailDomainResponse)),
    "list_email_inboxes": _result(_model(api.EmailInboxListResponse)),
    "create_email_inbox": _result(_model(api.EmailInboxResponse)),
    "update_email_inbox": _result(_model(api.EmailInboxResponse)),
    "delete_email_inbox": _result(
        _object({"deleted": _TRUE, "inbox_id": _STRING, "address": _STRING})
    ),
    "set_email_domain_sending": _result(_model(api.EmailDomainResponse)),
    "set_hail_mail_address": _result(_model(api.EmailDomainResponse)),
    "check_email_domain": _result(_model(api.DomainCheckResponse)),
    "add_email_domain": _result(_model(api.EmailDomainResponse)),
    "get_email_domain": _result(_model(api.EmailDomainResponse)),
    "check_email_domain_dns": _result(_model(api.EmailDomainDnsCheck)),
    "verify_email_domain": _result(_model(api.EmailDomainResponse)),
    "delete_email_domain": _result(
        _object({"deleted": _TRUE, "domain_id": _STRING, "domain": _STRING})
    ),
    "quote_numbers": _result(_QUOTES),
    "acquire_number": _result(
        _model(api.PhoneNumberResponse, extra=_RETRY_KEY), error_fields=_RETRY_KEY
    ),
    "create_pending_purchase": _result(
        _model(
            api.PendingPurchase,
            extra={
                "register_url": {
                    "type": ["string", "null"],
                    "description": "Console page where the user files the "
                    "registration this purchase waits for. Null without a website.",
                }
            },
        )
    ),
    "list_pending_purchases": _result(_model(api.PendingPurchaseList)),
    "update_pending_purchase": _result(_model(api.PendingPurchase)),
    "cancel_pending_purchase": _result(
        _object({"cancelled": _TRUE, "purchase_id": _STRING})
    ),
    "list_numbers": _result(_model(api.PhoneNumberListResponse)),
    "list_number_regions": _result(_model(NumberRegionsResponse)),
    "find_number_places": _result(_model(api.NumberPlacesResponse)),
    "get_number": _NUMBER,
    "release_number": _result(
        _object({"released": _TRUE, "number_id": _STRING, "e164": _STRING}),
        _object({"dismissed": _TRUE, "number_id": _STRING, "e164": _STRING}),
    ),
    "list_verifications": _result(_VERIFICATION_LIST),
    "get_verification": _VERIFICATION_RESULT,
    "cancel_verification": _VERIFICATION_RESULT,
    "get_agent": _AGENT,
    "update_agent": _AGENT,
    "delete_agent": _result(
        _object({"deleted": _TRUE, "agent_id": _STRING, "name": _STRING})
    ),
    "list_contacts": _CONTACTS,
    "lookup_contact": _CONTACTS,
    "list_email_domains": _result(_model(api.EmailDomainListResponse)),
    "whoami": _result(_model(api.WhoamiResponse)),
    "get_call_settings": _result(_model(api.CallSettingsResponse)),
    "update_call_settings": _result(_model(api.CallSettingsResponse)),
    "create_contact": _result(_MANUAL_CONTACT),
    "add_knowledge_document": _KNOWLEDGE_DOCUMENT,
    "get_knowledge_document": _KNOWLEDGE_DOCUMENT,
    "list_knowledge_documents": _result(_KNOWLEDGE_DOCUMENT_LIST),
    "set_knowledge_document_tags": _KNOWLEDGE_DOCUMENT,
    "find_knowledge_document_tags": _result(_model(api.KnowledgeTagFindResponse)),
    "delete_knowledge_document": _result(
        _object({"deleted": _TRUE, "document_id": _STRING, "name": _STRING})
    ),
    "search_knowledge": _result(
        _model(api.KnowledgeSearchResponse, extra={"note": _STRING})
    ),
}


# OpenAI reviews these three tool definitions by hand, and a changed
# definition starts that review again. They keep the schema they were
# submitted with until the review ends.
_REVIEW_FROZEN = frozenset(
    {"list_verifications", "get_verification", "cancel_verification"}
)
_NAMED_SCHEMAS = ("properties", "$defs", "patternProperties")


def _open(schema: Any) -> Any:
    """``schema`` without ``required`` lists or ``additionalProperties: false``."""
    if isinstance(schema, list):
        return [_open(item) for item in schema]
    if not isinstance(schema, dict):
        return schema
    opened = {}
    for key, value in schema.items():
        if key == "required" or (key == "additionalProperties" and value is False):
            continue
        if key in _NAMED_SCHEMAS:
            opened[key] = {name: _open(sub) for name, sub in value.items()}
        elif key in {"default", "const", "enum", "examples"}:
            opened[key] = value
        else:
            opened[key] = _open(value)
    return opened


def _published(schema: dict[str, Any]) -> dict[str, Any]:
    """Open every success result; the error result (``_result`` puts it last)
    keeps its required ``error``, so a success still has to match its types."""
    *successes, error = schema["anyOf"]
    opened = _open({k: v for k, v in schema.items() if k != "anyOf"})
    return {**opened, "anyOf": [*_open(successes), error]}


OUTPUT_SCHEMAS = {
    name: schema if name in _REVIEW_FROZEN else _published(schema)
    for name, schema in _SCHEMAS.items()
}
