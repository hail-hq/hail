# Data Protection Impact Assessment — Summary

Hail conducts a Data Protection Impact Assessment (GDPR Art. 35) for its
outbound AI voice-calling activity, and treats it as the pre-launch gate
for any new communication channel (including SMS/text messaging) before
that channel goes live for real users. This page summarizes the
assessment; it is prepared internally, with legal sufficiency review
ongoing.

## Why a DPIA

Outbound AI voice calling combines new/emerging technology (a real-time
speech-to-text → LLM → text-to-speech pipeline), a chain of third-party
sub-processors handling conversation content, and the realistic
possibility that a call could incidentally touch sensitive topics.
Recipients — the people a Developer calls through Hail — are third
parties who never signed up for the service and have no direct
relationship with Hail. Each of these is independently sufficient to
warrant an assessment under the ICO/EDPB screening criteria, so we treat
this as required rather than optional.

## What we assessed

- **Nature of the processing** — how a call flows through the platform:
  Developer trigger → carrier dial-out → speech-to-text → LLM reasoning
  → text-to-speech → stored transcript. See our
  [Privacy Policy](https://hail.so/legal/privacy) for the full data-flow
  description and [sub-processor list](https://hail.so/legal/subprocessors).
- **Call recording**: on the hosted Service, best-effort recording is on by default, so it collects call audio unless recording is off. A workspace owner or admin sets the workspace default. A per-call setting, then the agent setting, applies before it in either direction, so an API caller can record a call when the workspace default is off. Inbound calls follow the agent setting, then the workspace default.
- **Data minimization** — recordings use private storage, authenticated playback and workspace-selected 7-, 30-, or 365-day expiry. Voice output is limited to a fixed set of
  platform-provided voices — Developers cannot supply or select a custom
  or cloned voice, which closes off voice-cloning misuse as a platform
  capability rather than relying solely on policy to prohibit it.
- **Necessity and proportionality** — each sub-processor in the pipeline
  serves a distinct, non-redundant role; the LLM providers are chained as
  failover for reliability, not parallel processing, so a given
  conversation is only ever sent to one provider at a time.
- **Monitoring and tracing**: Hail sends application traces to
  Pydantic Logfire, in its EU region, to run and debug the service.
  Traces include voice, SMS, and email agent prompts, conversation content,
  replies, and tool call arguments and results, sent as is. Email model inputs
  can include file indexes, extracted attachment text, and normalized page images.
  Native model instrumentation can export those inputs too. This content can hold a
  Recipient's full phone number, email address or name. In trace tags,
  a Recipient's phone number is masked to its country code and last 4
  digits, and an email address to its domain. The Developer's own number
  and address are sent in full. Retention follows the Logfire project
  retention setting.
- **Consent and lawful basis** — Developers (Hail's customers) warrant
  that they hold the lawful basis and consent required to contact each
  Recipient, per our [Acceptable Use Policy](https://hail.so/legal/aup)
  and [Terms of Use](https://hail.so/legal/terms). We continue to invest
  in account-level compensating controls (signup verification, rate
  limiting) as part of our overall risk posture.
- **International transfers** — Hail operates as a global service.
  Where a transfer requires a safeguard under EU/UK data protection law,
  Standard Contractual Clauses are incorporated by reference in our
  [DPA](https://hail.so/legal/dpa), applied as a blanket safeguard.
- **Security measures** — encryption in transit and at rest, access
  controls, least-privilege, and audit logging, detailed in our DPA's
  Annex II.

## Outcome

Based on this assessment, we consider the residual risk of the outbound
voice-calling activity acceptable to proceed at Hail's current scale.
Call recording is on by default, so this assessment no longer relies on
recording being off. For call audio, it relies on these measures: private
storage, authenticated playback, a 30-day default recording period, and
controls to turn recording off for a workspace, an agent, or a call. Short excerpts published as marketing examples are a separate activity (RoPA § 4c) and are public. They come only from Pay As You Go workspaces that have never been on another plan, unless the customer approves a specific example in writing. For those, Hail removes or masks identifying details, disguises other people's voices or replaces them with noise or silence, treats a disguised voice as personal data, and removes an example on objection.
Hail does not give callers a recording notice. Developers must give the
recording notices and get the recording consent that their callers' laws
require, as the Terms and the DPA state.
This is reviewed and re-assessed before general availability, before any
new communication channel launches, whenever a new sub-processor is
added, on any material change to the voice pipeline, and periodically as
usage grows.

_This summary is not a substitute for the full internal risk assessment
and does not constitute legal advice._
