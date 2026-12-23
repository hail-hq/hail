"""Call analysis worker: sends ``call.summarized`` with a short AI summary,
and has the API email it to the people the call's agent names
(``agents.call_summary_to``).

Runs as one more poller in the text worker thread (``textbot.run_forever``),
so the summary uses the same LLM precedence and keys as texts:
``build_llm(None, org_llm)`` (the org's own LLM, with Hail's chain as
fallback when the org turned it on, else Hail's chain). A per-call ``llm``
from ``POST /v1/calls`` is not stored, so it is not used here.

The DB side lives in ``hailhq.core.call_analysis``. A call is claimed before
the model runs, so two voicebot replicas never summarize the same call. No DB
session is open while the model runs. A failed summary never blocks the event: it is sent
with ``summary`` null and a warning is logged.
"""

from __future__ import annotations

import asyncio
import logging
import time
import uuid
from dataclasses import dataclass
from typing import Any

from hailhq.core.call_analysis import (
    ANALYSIS_WINDOW,
    call_transcript,
    claim_call_to_analyze,
    mark_summary_emailed,
    send_call_summarized,
    summary_email_wanted,
    transcript_text,
)
from hailhq.core.db import session_scope
from hailhq.core.prompts import CALL_SUMMARY_INSTRUCTIONS
from hailhq.core.telemetry_identity import db_queue_poll
from hailhq.core.welcome_calls import hail_pays
from hailhq.voicebot.chat_loop import LLM_TIMEOUT_SECONDS, run_chat
from hailhq.voicebot.pipeline import build_llm, resolve_org_configs
from livekit.agents.llm import FunctionToolCall

logger = logging.getLogger("hailhq.voicebot.callsummary")

__all__ = ["MAX_SEND_ATTEMPTS", "MAX_SUMMARY_CHARS", "analyze_once", "summarize"]

MAX_SUMMARY_CHARS = 1000
# The API route that emails the summary (api routes/internal/call_summaries.py).
SUMMARY_EMAIL_PATH = "/internal/agent/call-summary-email"
# Failed tries (a DB error) per call before this process stops trying it.
MAX_SEND_ATTEMPTS = 3


@dataclass
class _Failure:
    count: int  # tries that failed before the email step
    first: float  # monotonic time of the first failure
    summary: str | None = None  # kept, so a retry does not run the model again
    summarized: bool = False
    # The turns the summary was written from, sent with it on a retry.
    turns: list[dict[str, Any]] | None = None
    email_tries: int = 0  # failed tries of the email step


# Calls whose last try failed. In memory only: a restart tries such a call
# again, while it is inside the window. A failed try keeps its claim, so the
# next try comes after ``CLAIM_LEASE``: the tries outlast a short DB outage,
# and no other worker runs the model while the claim lasts. Another replica
# that picks the call later has no kept summary and runs the model again.
_failures: dict[uuid.UUID, _Failure] = {}


async def _no_tools(call: FunctionToolCall) -> tuple[str, bool]:
    # run_chat gets no tools, so the model cannot call one.
    return "", True


async def summarize(
    organization_id: uuid.UUID | None, call_id: uuid.UUID, turns: list[dict[str, Any]]
) -> str | None:
    """A short summary of the call, or None when the model fails for any
    reason (no key, a bad org LLM, a timeout, an empty answer)."""
    try:
        org_cfgs = await resolve_org_configs(organization_id)
        llm = build_llm(None, org_cfgs.get("llm"))
        messages = [
            {"role": "system", "content": CALL_SUMMARY_INSTRUCTIONS},
            {"role": "user", "content": transcript_text(turns)},
        ]
        text = await asyncio.wait_for(
            run_chat(
                llm,
                messages,
                [],
                _no_tools,
                max_rounds=1,
                log_label=f"call_id={call_id}",
            ),
            timeout=LLM_TIMEOUT_SECONDS,
        )
    except Exception as exc:
        logger.warning(
            "call_id=%s call summary failed, sending without it: %s: %s",
            call_id,
            type(exc).__name__,
            exc,
        )
        return None
    text = text.strip()[:MAX_SUMMARY_CHARS]
    if not text:
        logger.warning("call_id=%s call summary was empty", call_id)
        return None
    return text


def _given_up() -> set[uuid.UUID]:
    """Calls this process stopped trying. Forgets entries older than the
    window (those calls are no longer picked anyway)."""
    cutoff = time.monotonic() - ANALYSIS_WINDOW.total_seconds()
    for call_id, failure in list(_failures.items()):
        if failure.first < cutoff:
            del _failures[call_id]
    return {cid for cid, f in _failures.items() if f.count >= MAX_SEND_ATTEMPTS}


async def _email_summary(
    api: Any, call_id: uuid.UUID, summary: str | None, failure: _Failure | None
) -> None:
    """Have the API email the summary. A failed post raises, so the call is
    tried again, except on its last try: then the email is given up."""
    if api is None:
        logger.warning("call_id=%s call summary email skipped: no API", call_id)
        return
    try:
        answer = await api.post(
            SUMMARY_EMAIL_PATH, {"call_id": str(call_id), "summary": summary}
        )
        results = answer.get("results", {}) if isinstance(answer, dict) else {}
        if {"failed", "pending"} & set(results.values()):
            # The API sends again only to whom it never reached.
            raise RuntimeError("a call summary email failed or is still sending")
    except Exception as exc:
        tries = (failure.email_tries if failure is not None else 0) + 1
        if tries < MAX_SEND_ATTEMPTS:
            raise
        logger.warning(
            "call_id=%s call summary email given up after %d tries: %s: %s",
            call_id,
            tries,
            type(exc).__name__,
            exc,
        )


async def analyze_once(api: Any = None) -> bool:
    """Send ``call.summarized`` for one call, and email the summary to the
    people its agent names (``agents.call_summary_to``) through the API
    client the poller hands every worker. Returns False when none waited.

    The webhook goes first and never waits on the email. Each step has its own
    marker: a failed email is tried again alone (``_email_summary``), and the
    API sends each person at most one. Any error after a call is picked counts against
    that call, so one bad call cannot hold the queue: after
    ``MAX_SEND_ATTEMPTS`` this process skips it."""
    with db_queue_poll():
        async with session_scope() as db:
            call = await claim_call_to_analyze(db, exclude=_given_up())
            if call is None:
                return False
            call_id, org_id = call.id, call.organization_id
            # Hail's welcome call is summarized on Hail's models.
            models_org = None if hail_pays(call.metadata_) else org_id
            emails = await summary_email_wanted(db, call_id)
    failure = _failures.get(call_id)
    summarized = failure is not None and failure.summarized
    summary = failure.summary if failure is not None else None
    turns = failure.turns if summarized and failure is not None else None
    emailing = False
    try:
        if turns is None:
            async with session_scope() as db:
                turns = await call_transcript(db, call_id)
        if not summarized:
            # Empty after filtering: no model call; the marker alone is written.
            summary = await summarize(models_org, call_id, turns) if turns else None
            summarized = True
        async with session_scope() as db:
            # Does nothing on a retry of the email alone.
            await send_call_summarized(db, call_id, turns, summary)
        if emails:
            if turns:
                emailing = True
                await _email_summary(api, call_id, summary, failure)
                emailing = False
            async with session_scope() as db:
                await mark_summary_emailed(db, call_id)
    except Exception:
        if failure is None:
            failure = _failures[call_id] = _Failure(0, time.monotonic())
        if emailing:
            failure.email_tries += 1  # gives up on its own (_email_summary)
        else:
            failure.count += 1
        failure.summary, failure.summarized = summary, summarized
        failure.turns = turns if summarized else None
        raise
    _failures.pop(call_id, None)
    return True
