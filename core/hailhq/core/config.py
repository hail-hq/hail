import logging
import os
import re
from uuid import UUID

from dotenv import dotenv_values
from hailhq.core.languages import Language
from pydantic import (
    Field,
    computed_field,
    field_validator,
    model_validator,
)
from pydantic_settings import BaseSettings, SettingsConfigDict

# Nil UUID: sentinel organization for every shared-key (HAIL_API_KEY) request.
# No row in ``organizations``; self-hosted deployments consent to recording
# through the deploy flag alone.
SELF_HOSTED_ORG_ID = UUID(int=0)

# HAIL_SIP_INBOUND_SECRET goes into a SIP URI as is (Twilio origination URL),
# so only URI-safe characters; long enough not to guess. Checked where it is
# used (inbound_calls.py, scripts/ops/sip_trunks.py), never at startup.
SIP_SECRET_PATTERN = re.compile(r"[A-Za-z0-9_-]{20,}")

OPENAI_DEFAULT_BASE_URL = "https://api.openai.com/v1"


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=(".env", ".env.local"),
        env_file_encoding="utf-8",
        extra="ignore",
        # A startup error must never print a secret value.
        hide_input_in_errors=True,
    )

    # Optional backend observability (EU only).
    hail_logfire_enabled: bool = False
    logfire_token: str = ""
    logfire_base_url: str = ""
    logfire_credentials_dir: str = ".logfire"
    logfire_environment: str = "development"
    logfire_service_version: str = ""
    hail_logfire_sample_rate: float = Field(default=1.0, ge=0, le=1)

    # LLM providers
    # Base URL of every house OpenAI client (chat models and the pickup
    # transcription). Blank means OpenAI's default endpoint.
    openai_api_base_url: str = OPENAI_DEFAULT_BASE_URL
    openai_api_key: str = ""
    # Hail's Google Cloud service account (hailhq.core.google_cloud): its key
    # file and its project. Every Google API Hail calls on its own account
    # (Gemini on Vertex AI, Places) uses it. Empty project: none is called.
    google_application_credentials: str = ""
    google_cloud_project: str = ""
    # Vertex AI locations (hailhq.core.google_cloud): speech and the default,
    # then chat models and embeddings. An empty chat or embedding location
    # takes google_cloud_location; an empty google_cloud_location is global.
    google_cloud_location: str = "global"
    google_cloud_chat_location: str = ""
    google_cloud_embedding_location: str = ""
    anthropic_api_key: str = ""

    # LLM models for the FallbackAdapter chain (mode A, system_prompt only).
    # Set via .env / .env.local, see .env.example for current values.
    openai_model: str = ""
    # Last backup in the chain. Empty: skipped.
    google_model: str = ""
    # The first model and its backup, both at low effort with thinking off
    # (a live call on Bedrock sends Sonnet 5.5 no thinking value).
    # See docs/operations/voice-llm.md.
    anthropic_model: str = ""
    anthropic_backup_model: str = ""
    # The model that reads verification documents before submit
    # (providers/llm/document_reader.py). Empty: ANTHROPIC_BACKUP_MODEL. Not
    # in .env.example: the code default works (settings with a working code
    # default stay out of .env files). It must take thinking "disabled",
    # effort "low" and structured output. On an API error the same read
    # tries ANTHROPIC_BACKUP_MODEL, then ANTHROPIC_MODEL (thinking
    # "between_tools"). See docs/operations/carrier-verification.md.
    document_reader_model: str = ""
    # Set: the house Anthropic model runs on Amazon Bedrock in this region,
    # signed with the AWS credentials below. Empty: Anthropic's API.
    anthropic_bedrock_region: str = ""
    # Answering machine detection: transcribes and classifies the pickup
    # greeting. Empty = reuse the call's own STT / LLM.
    openai_transcribe_model: str = ""
    google_amd_model: str = ""

    # Voice pipeline
    deepgram_api_key: str = ""
    cartesia_api_key: str = ""
    eleven_api_key: str = ""
    speechmatics_api_key: str = ""
    xai_api_key: str = ""
    assemblyai_api_key: str = ""

    # STT/TTS, model names set via .env / .env.local.
    deepgram_model: str = ""
    speechmatics_model: str = ""
    # Gemini voice for calls that inherit Hail's English voice.
    gemini_voice_id: str = Field(
        default="Charon", min_length=1, max_length=128, pattern=r"^[A-Za-z0-9_-]+$"
    )
    cartesia_voice_id: str = ""
    cartesia_model: str = ""
    elevenlabs_voice_id: str = ""
    elevenlabs_model: str = ""

    # For Cartesia models absent from the documented capability snapshot.
    # ElevenLabs model capabilities are discovered from GET /v1/models.
    cartesia_model_languages: dict[str, list[Language]] = Field(default_factory=dict)

    # Operator contact address, for anywhere a third party needs a contact for
    # Hail (carrier verification notices, support links). Always Hail's own,
    # never a customer's.
    hail_support_email: str = "hi@hail.so"

    # Carriers
    twilio_account_sid: str = ""
    twilio_auth_token: str = ""
    # Elastic SIP trunk (TK...) whose origination URI is LiveKit. Numbers are
    # attached to it when they route calls to an agent. Empty = Twilio
    # numbers cannot take calls.
    twilio_sip_trunk_sid: str = ""
    # Shared secret Twilio sends on every call to LiveKit, as the X-Hail-Secret
    # SIP header in the trunk's origination URI. LiveKit maps it to a
    # participant attribute; a Twilio call without it is refused
    # (inbound_calls.py). Set on both sides by scripts/ops/sip_trunks.py.
    # Empty = no check (self-host default). Never stops startup: a value
    # that does not match SIP_SECRET_PATTERN, or no Twilio trunk of its own,
    # turns the check off with an ERROR log (inbound_calls.py).
    hail_sip_inbound_secret: str = ""
    # Hail's approved primary customer profile (Trust Hub, business identity
    # "ISV Reseller or Partner"). Customers' 10DLC profiles are assigned to it.
    twilio_primary_profile_sid: str = ""
    telnyx_api_key: str = ""
    telnyx_connection_id: str = ""
    telnyx_sip_username: str = ""
    telnyx_public_key: str = ""
    # Carrier of an SMS sent from an alphanumeric sender ID, which has no
    # number: a name listed in core/hailhq/core/carrier_routing.py CARRIERS
    # that sends SMS. Which destinations accept a sender ID is this carrier's
    # table in core/hailhq/core/sender_id_corridors.py.
    sender_id_sms_carrier: str = "twilio"
    # DIDWW: numbers, orders and end-user registration through API v3.
    # Empty key = DIDWW offers are hidden and its verification plug-in is off.
    didww_api_key: str = ""
    # "production" or "sandbox" (https://sandbox-api.didww.com/v3).
    didww_environment: str = "production"
    # DIDWW voice IN trunk (SIP, pointed at LiveKit) DIDs are assigned to when
    # they route calls to an agent. Empty = DIDWW numbers cannot take calls.
    didww_voice_in_trunk_id: str = ""
    # Digest password DIDWW sends to the DIDWW LiveKit inbound trunk. Only the
    # operator script reads it (scripts/ops/sip_trunks.py); it sets the same
    # password on both trunks, and refuses to run for DIDWW without it.
    didww_sip_inbound_password: str = ""

    # AWS, used today for SES (outbound email). boto3 falls back to its
    # default credential chain (env / config file / IAM role) when these
    # are empty, so workloads running on EC2/ECS pick up IAM-role creds
    # automatically.
    aws_region: str = ""
    aws_access_key_id: str = ""
    aws_secret_access_key: str = ""

    # Email, operator-managed parent domain used to mint hail-mail
    # addresses of the form ``<workspace>+<name>@<HAIL_MAIL_BASE_DOMAIN>``
    # (e.g. ``acme+amber@mail.hail.so``). The operator pre-verifies this
    # one SES identity out-of-band; per-org rows land already-verified.
    # Leave empty to disable hail-mail mode (only custom domains accepted).
    hail_mail_base_domain: str = ""

    # Shortcut for self-hosters running a SINGLE org: one full address the
    # server splits into the workspace/name prefix pair internally. Wins over
    # the per-org derived name prefix when set. Example:
    #   HAIL_MAIL_FROM=hi+selfhost@mail.hail.so
    # The domain portion must match ``HAIL_MAIL_BASE_DOMAIN`` (the
    # SES-verified parent); each side of the ``+`` must match the
    # ``^[a-z0-9]([a-z0-9-]{0,18}[a-z0-9])?$`` prefix regex.
    # Do NOT set this on a multi-tenant deployment, a fixed workspace prefix
    # is shared across orgs and only the first org can claim it.
    hail_mail_from: str = ""

    # Default WORKSPACE prefix (the part before the '+') for
    # ``POST /email-domains`` (``kind='hail_mail'``) when the request omits
    # ``local_prefix_workspace``. Hail appends a per-org token (see
    # ``hailhq.core.hail_mail.default_workspace_prefix``), because one org only
    # may hold a workspace prefix. The NAME prefix (after the '+') is never a
    # deploy-wide constant, it is derived per-org from the organization id.
    # The env key keeps its old USER name. Must match
    # ``^[a-z0-9]([a-z0-9-]{0,18}[a-z0-9])?$``.
    hail_mail_default_user_prefix: str = ""

    # SES configuration set attached to every outbound send. Provisioned by
    # infra/terraform (event destinations → SNS → ingest Lambda → API); the
    # name must match the Terraform variable. Empty = sends carry no config
    # set and no delivery/engagement events are published.
    hail_ses_configuration_set: str = ""

    # Inbound email (SES). Off by default so a misconfigured Lambda can't
    # write rows into a deployment that hasn't opted into inbound. The
    # Terraform module under ``infra/terraform/`` provisions S3 bucket,
    # SES Receipt Rule, and Lambda; HAIL_INBOUND_HMAC_SECRET is shared
    # between the Lambda env and the API.
    # Background re-poll cadence (seconds) for pending custom sender domains.
    # The worker flips them to verified once DKIM lands and fails them past a
    # 72h TTL. Set 0 to disable (rely on POST /email-domains/{id}/verify only).
    hail_domain_verify_poll_seconds: int = 120

    hail_inbound_enabled: bool = False
    # Single source of truth for both the Terraform module and the API.
    # The mail bucket name is derived as ``{prefix}-mail``; SES Lambda
    # writes inbound raw MIME there, outbound sends write uploaded
    # attachments there, and the API reads both back. Set in .env /
    # .env.example.
    hail_mail_name_prefix: str = ""
    hail_inbound_hmac_secret: str = ""
    # Forwarding controls, see docs spec §6.2.
    hail_forward_max_hops: int = 3
    hail_forward_rate_per_hour: int = 200
    # Per-org soft cap on inbound. Beyond it we persist but skip fan-out.
    hail_inbound_org_rate_per_hour: int = 1000
    # Self-host convenience, when true, webhook targets pointing at
    # localhost / RFC-1918 / link-local are accepted. Leave false in prod.
    hail_webhook_allow_private_networks: bool = False
    # Fernet key for encrypting webhook secrets at rest. Generate with
    # `python -c "from hailhq.core.secret_cipher import generate_key; print(generate_key())"`.
    hail_webhook_secret_key: str = ""
    # Fernet key for org provider API keys at rest (BYO keys). Dedicated,
    # do NOT reuse hail_webhook_secret_key; rotating one must not break the
    # other. Generate like the webhook key (see secret_cipher.generate_key).
    hail_provider_secret_key: str = ""

    # Integrations (help desk, CRM) through Nango (hailhq.core.integrations).
    # Unset secret key: integrations are off. The base URL defaults to Nango
    # Cloud; set NANGO_BASE_URL only for a self-hosted Nango.
    nango_secret_key: str = ""
    nango_base_url: str = "https://api.nango.dev"
    # The id of Hail's app in the CRM (its client id, up to the dash). Lists
    # the accounts an agency's sign-in covers, and uninstalls the app from
    # one. Public (every sign-in address shows it), so Hail's own is the
    # default; set HIGHLEVEL_APP_ID only for your own app.
    highlevel_app_id: str = "6b321f1b66a740dbdfc4225d"

    # Media
    livekit_url: str = ""
    livekit_api_key: str = ""
    livekit_api_secret: str = ""
    # LiveKit outbound SIP trunks, one per carrier: POST /calls dials through
    # the trunk of the number's carrier (core/hailhq/core/carrier_routing.py).
    # The legacy LIVEKIT_SIP_OUTBOUND_TRUNK_ID stays a Twilio alias (see the
    # validator at the end).
    livekit_twilio_sip_outbound_trunk_id: str = ""
    livekit_sip_outbound_trunk_id: str = ""
    livekit_telnyx_sip_outbound_trunk_id: str = ""
    # Empty = DIDWW numbers cannot dial and DIDWW offers are hidden.
    livekit_didww_sip_outbound_trunk_id: str = ""
    # LiveKit inbound SIP trunks. A trunk holds the numbers Hail registers when
    # a number routes calls to an agent (core/hailhq/core/inbound_routing.py).
    # The per-carrier trunks are each locked to their carrier: Twilio and
    # Telnyx by signaling IPs, DIDWW by digest password
    # (infra/livekit/inbound-trunks.json). A blank per-carrier id falls back
    # to the shared trunk (self-host: one trunk for every carrier). A call is
    # accepted on the trunk of the number's carrier, and on the shared trunk
    # until it is retired (inbound_calls.py).
    livekit_sip_inbound_trunk_id: str = ""
    livekit_twilio_sip_inbound_trunk_id: str = ""
    livekit_telnyx_sip_inbound_trunk_id: str = ""
    livekit_didww_sip_inbound_trunk_id: str = ""
    # The LiveKit project's SIP host (``<project>.sip.livekit.cloud``): where
    # a customer's phone system sends calls (connected numbers). Shown in the
    # API and console. Empty: the /sip-connections routes answer 503.
    livekit_sip_host: str = ""

    # Optional recording: deploy capability, separately from workspace consent.
    hail_recording_enabled: bool = False
    hail_recording_retention_days: int = 30

    # Storage
    database_url: str = "postgresql://hail:hail@postgres:5432/hail"
    # Per-pool limits. The API opens one pool for requests and one for
    # background jobs. Session poolers share a small connection budget
    # across the API, voice jobs, background workers, and other clients.
    # At least 2: inbound call setup holds two sessions at once.
    database_pool_size: int = Field(default=5, ge=2)
    database_max_overflow: int = Field(default=0, ge=0)
    s3_endpoint: str = ""
    s3_bucket: str = "hail-assets"
    s3_access_key: str = ""
    s3_secret_key: str = ""
    s3_region: str = "us-east-1"

    # Hail
    # Shared-key mode: when set, requests carrying this bearer authenticate
    # to the sentinel "Self-hosted" organization. The balance gate at
    # POST /v1/calls is skipped for this path, billing is cloud-only. Leave
    # empty in managed cloud; per-user keys are the only auth path there.
    hail_api_key: str = ""
    hail_api_url: str = "http://localhost:8080"

    # Soft cap on voice-call duration. When a call reaches this many seconds
    # the voicebot says a polite "we've reached the time limit" line, waits
    # for playout, then triggers ctx.shutdown(). Set to 0 to disable the cap.
    # Worst-case overrun ≈ this × per-minute rate, bounding abuse from a
    # single long call.
    hail_voice_max_duration_seconds: int = 300

    # Pool-number sweeper backstop. Force-release a pool reservation when
    # now() > calls.requested_at + max_duration_seconds + this grace, even
    # if neither the API nor the voicebot called release_pool_reservation.
    # Set wide enough to absorb LiveKit/Twilio teardown + clock skew; small
    # enough that a stuck reservation doesn't starve the pool for long.
    hail_pool_release_grace_seconds: int = 120

    # Base URL of the hail-website deployment. Used by voicebot / api to
    # trigger internal endpoints (e.g., the usage-events rater). Leave
    # empty in self-host, the corresponding internal calls become no-ops.
    hail_base_url: str = ""
    # Shared HMAC secret for internal API↔website calls (rater webhook
    # today; other internal endpoints later). Generate with
    #   openssl rand -base64 32
    # Must match the value set in hail-website's HAIL_INTERNAL_SECRET.
    hail_internal_secret: str = ""

    # Hail auth backend (cloud), OAuth/JWT verification alongside the
    # existing API-key path. ``hail_auth_url`` is the issuer URL the auth
    # backend stamps on JWTs (Better Auth's ``ctx.baseURL``, e.g.
    # "https://hail.so/api/auth"); the JWKS endpoint is derived as
    # ``${hail_auth_url}/jwks``. ``hail_auth_audiences`` is a CSV of
    # accepted ``aud`` claims (e.g. "https://api.hail.so,https://mcp.hail.so").
    # Leave both empty in self-host: the JWT path stays disabled and only
    # shared-key + API-key paths are tried.
    hail_auth_url: str = ""
    hail_auth_audiences: str = ""
    # Optional access to JWKS on a protected Vercel preview. Never changes JWT
    # signature, issuer, audience, expiration, or organization validation.
    hail_auth_vercel_protection_bypass: str = ""

    # MCP service resource identity (cloud), the public URL the MCP
    # serves under (e.g. "https://mcp.hail.so"). Used by the MCP server's
    # MCPServer AuthSettings as ``resource_server_url`` so the 401's
    # WWW-Authenticate header points clients at this MCP's own
    # ``.well-known/oauth-protected-resource``. Empty in self-host.
    mcp_resource_url: str = ""
    # Optional PostHog MCP analytics for the HTTP MCP server. Reuses the web
    # costs site's project key and host. An empty key disables it.
    next_public_posthog_key: str = ""
    next_public_posthog_host: str = ""

    # --- Pre-send compliance gate (hailhq.core.compliance_gate) --------- #

    # Signs GET /unsubscribe tokens (email + organization_id + expiry). A
    # dedicated secret, deliberately NOT hail_internal_secret, which is a
    # different concern (internal API<->website HMAC signing). Generate
    # with: openssl rand -base64 32
    hail_unsubscribe_secret: str = ""

    # National Do Not Call registry (donotcall.gov) scrub. Off by default:
    # there is no live vendor integration today (a real check requires a
    # paid subscription, a Bucket-1/founder task). See
    # ``compliance_gate.check_national_dnc`` for the stub this gates.
    hail_national_dnc_enabled: bool = False

    # CSV of E.164 prefixes to block outright (premium-rate / high-risk
    # destinations), e.g. "+1900,+1976". Parsed at the use site, same
    # convention as ``hail_auth_audiences`` (see api/hailhq/api/deps.py).
    # Empty = no prefix blocking. Illustrative examples in .env.example;
    # the complete list is an ops decision, not hardcoded here.
    hail_blocked_e164_prefixes: str = ""

    # Velocity / new-account caps, flat defaults for now; a per-tier
    # scheme is out of scope. Counted against hailhq.core.models.UsageEvent
    # rows in a rolling window (see compliance_gate for the voice-channel
    # lag caveat: voice usage_events are written by the voicebot at call
    # completion, not at dial time).
    hail_velocity_call_per_hour: int = 20
    hail_velocity_call_per_day: int = 200
    hail_velocity_email_per_hour: int = 50
    hail_velocity_email_per_day: int = 500
    hail_velocity_sms_per_hour: int = 100
    hail_velocity_sms_per_day: int = 1000

    # Abuse-monitoring guardrail (SMS opt-out rate -> ChannelSuspension).
    # Conservative starting thresholds per the design spec's own caution
    # that these are unvalidated pending real traffic data, tune post-launch.
    hail_sms_abuse_window_hours: int = 24
    hail_sms_abuse_min_sends: int = 20  # floor: don't flag low-volume orgs
    hail_sms_abuse_max_opt_out_rate: float = 0.05  # 5% opt-out rate trips it
    # Poll cadence (seconds) for the AbuseMonitorWorker's coarse-grained batch
    # check, hourly by default, not a per-send check. Set 0 to disable.
    hail_abuse_monitor_poll_seconds: int = 3600
    # Background pass over carrier verifications: retry unsent drafts and pull
    # the carrier's decision for submitted ones. 0 disables the worker.
    hail_verification_poll_seconds: int = 600
    # Knowledge base embeddings (hailhq.core.knowledge.embed). Code defaults
    # only. Empty base URL: the model on Vertex AI through Hail's Google Cloud
    # service account. Set: any OpenAI-compatible /embeddings API with
    # HAIL_EMBEDDING_API_KEY. Neither: keyword search only. The width must
    # match the knowledge_pieces column (halfvec(1536)): another one needs a
    # migration and a re-embed (docs/operations/knowledge-base.md).
    hail_embedding_base_url: str = ""
    hail_embedding_api_key: str = ""
    hail_embedding_model: str = "gemini-embedding-001"
    hail_embedding_dimensions: int = 1536
    # Cosine floor for a piece found by meaning only. Each model scores on
    # its own scale: 0.5 fits gemini-embedding-001, about 0.2 OpenAI's
    # text-embedding-3 models (measurements in the ops doc).
    hail_embedding_min_similarity: float = 0.5
    # Poll cadence (seconds) of the knowledge ingest worker. 0 disables it.
    hail_knowledge_poll_seconds: int = 5

    # Text worker (voicebot): an inbound text pending longer than this is
    # skipped, not answered; how many texts are answered at once per worker
    # (also emails, and call.summarized summaries).
    hail_text_reply_max_age_seconds: int = Field(default=3600, ge=1)
    hail_text_reply_concurrency: int = Field(default=4, ge=1)

    # Agent self-signup velocity caps (spec: 2026-07-14-agent-self-signup-design).
    # Per agent-origin org:
    agent_email_per_hour: int = 20
    agent_email_per_day: int = 50
    agent_sms_per_hour: int = 5
    agent_sms_per_day: int = 15
    agent_voice_per_hour: int = 3
    agent_voice_per_day: int = 10
    # Distinct recipients per org, per channel, per day:
    agent_email_recipients_per_day: int = 10
    agent_sms_recipients_per_day: int = 5
    agent_voice_recipients_per_day: int = 5
    # Global ceilings across ALL agent-origin orgs, per channel, per hour:
    agent_global_email_per_hour: int = 200
    agent_global_sms_per_hour: int = 30
    agent_global_voice_per_hour: int = 15

    # General per-caller HTTP request-rate ceiling (api/hailhq/api/ratelimit.py).
    # Distinct from the agent_* velocity caps above: those are a DB-backed,
    # per-org, per-channel *send* cap for agent-origin orgs only; this is an
    # in-memory request-rate limiter across every customer-facing route, for
    # every caller. 300/min = 5 req/sec sustained per caller, generous for
    # legitimate agent/automation traffic, still bounds a runaway loop. This
    # is a starting point, not a researched-and-final threshold, tune
    # post-launch same as the velocity caps above.
    # Must be >= 1: 0 would 429 every request and a negative value makes
    # limits.parse raise on every request, so reject both at startup.
    api_rate_limit_per_minute: int = Field(default=300, ge=1)

    # SMS compliance auto-replies (HELP/STOP/START). OFF by default: Twilio's
    # own opt-out handling already auto-replies to these keywords, so enabling
    # Hail replies on top would double-text. Enable only when Twilio's default
    # filtering is disabled (account-wide Support ticket) or on a non-Twilio
    # provider. The suppression record is written regardless of this flag.
    hail_sms_compliance_replies_enabled: bool = False
    hail_sms_stop_reply: str = (
        "You replied STOP and are unsubscribed from Hail messages and will receive no more. "
        "Reply START to resubscribe. Help: hi@hail.so"
    )
    hail_sms_help_reply: str = (
        "Hail: for help contact hi@hail.so. Msg&data rates may apply. "
        "Reply STOP to unsubscribe."
    )
    hail_sms_start_reply: str = (
        "You are resubscribed to Hail messages. Reply STOP to unsubscribe, "
        "HELP for help."
    )

    @field_validator("openai_api_base_url")
    @classmethod
    def _openai_base_url_default(cls, value: str) -> str:
        return value.strip() or OPENAI_DEFAULT_BASE_URL

    @field_validator("hail_recording_retention_days")
    @classmethod
    def _recording_retention_preset(cls, value: int) -> int:
        if value not in (7, 30, 365):
            raise ValueError("Recording retention must be 7, 30, or 365 days")
        return value

    @model_validator(mode="after")
    def _trunk_fallbacks(self) -> "Settings":
        """Outbound: the explicit Twilio name wins over the legacy alias; a
        blank explicit value must not hide a populated legacy one. Inbound:
        a per-carrier override wins over the shared trunk; blank falls back
        to the shared one."""
        self.livekit_twilio_sip_outbound_trunk_id = (
            self.livekit_twilio_sip_outbound_trunk_id
            or self.livekit_sip_outbound_trunk_id
        )
        shared = self.livekit_sip_inbound_trunk_id
        self.livekit_twilio_sip_inbound_trunk_id = (
            self.livekit_twilio_sip_inbound_trunk_id or shared
        )
        self.livekit_telnyx_sip_inbound_trunk_id = (
            self.livekit_telnyx_sip_inbound_trunk_id or shared
        )
        self.livekit_didww_sip_inbound_trunk_id = (
            self.livekit_didww_sip_inbound_trunk_id or shared
        )
        return self

    @computed_field  # type: ignore[prop-decorator]
    @property
    def hail_mail_bucket(self) -> str:
        """Shared mail bucket name. Derived to match Terraform's `${prefix}-mail`."""
        if not self.hail_mail_name_prefix:
            return ""
        return f"{self.hail_mail_name_prefix}-mail"


settings = Settings()

# Keys Hail no longer reads, and what replaced them: warn when one is still
# set, in the environment (Docker exports .env) or in a .env file.
_RETIRED_KEYS = {
    key: "Hail's Google Cloud service account (GOOGLE_CLOUD_PROJECT) replaced it"
    for key in (
        "GOOGLE_API_KEY",
        "GEMINI_API_KEY",
        "GOOGLE_CLOUD_API_KEY",
        "GOOGLE_GENAI_USE_VERTEXAI",
    )
}
_env_files = [dotenv_values(f) for f in (".env", ".env.local") if os.path.isfile(f)]
for _old, _why in _RETIRED_KEYS.items():
    if os.environ.get(_old) or any(f.get(_old) for f in _env_files):
        logging.getLogger(__name__).warning(
            "%s is set but Hail no longer reads it: %s", _old, _why
        )
