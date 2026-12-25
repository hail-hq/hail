"""Call analysis worker: sends ``call.summarized`` with a short AI summary,
and has the API email it to the people the call's agent names
(``agents.call_summary_to``).

Runs as one more poller in the text worker thread (``textbot.run_forever``),
so the summary uses the same LLM precedence and keys as texts:
``build_llm(None, org_llm)`` (the org's own LLM, with Hail's chain as
fallback when the org turned it on, else Hail's chain). A per-call ``llm``
from ``POST /v1/calls`` is not stored, so it is not used here.

The DB side lives in ``hailhq.core.call_analysis``.

The model also says whether the person clearly asked not to be called
again (``do_not_call_requested``). On a call Hail placed, a yes saves the
same ``voice`` suppression the opt_out_of_calls tool saves, through the same
API route: a person who says it and hangs up before the agent uses the tool
is still never called again. On a call Hail answered, the field alone tells
the team (a caller ID can be faked, so no row).

An outbound call the person spoke on that gets no summary (no webhook
listener, no summary email) is still checked: one short structured answer
from Hail's own background model (``read_text``, the transcript only), on
Hail's account, never the workspace's LLM. It fails open: an error saves
nothing, after a few tries of a failed model call or save. The marker
(``opt_out_checked``) is written only once the save is done or given up,
and keeps the answer. A call is claimed before
the model runs, so two voicebot replicas never summarize the same call. No DB
session is open while the model runs. A failed summary never blocks the event: it is sent
with ``summary`` null and a warning is logged.
"""

from __future__ import annotations

import asyncio
import json
import logging
import time
import uuid
from dataclasses import dataclass
from typing import Any

from hailhq.core.call_analysis import (
    ANALYSIS_WINDOW,
    call_transcript,
    claim_call_to_analyze,
    mark_opt_out_checked,
    mark_summary_emailed,
    send_call_summarized,
    summary_email_wanted,
    summary_wanted,
    transcript_text,
)
from hailhq.core.db import session_scope
from hailhq.core.pool import own_team_phone
from hailhq.core.prompts import (
    CALL_SUMMARY_INSTRUCTIONS,
    DO_NOT_CALL_CHECK_INSTRUCTIONS,
    DO_NOT_CALL_CHECK_SCHEMA,
)
from hailhq.core.providers.llm.document_reader import read_text
from hailhq.core.telemetry_identity import db_queue_poll
from hailhq.core.welcome_calls import hail_pays
from hailhq.voicebot.chat_loop import LLM_TIMEOUT_SECONDS, run_chat
from hailhq.voicebot.pipeline import build_llm, resolve_org_configs
from livekit.agents.llm import FunctionToolCall

logger = logging.getLogger("hailhq.voicebot.callsummary")

__all__ = [
    "MAX_SEND_ATTEMPTS",
    "MAX_SUMMARY_CHARS",
    "Summary",
    "analyze_once",
    "parse_summary",
    "summarize",
]

MAX_SUMMARY_CHARS = 1000
# The API route that emails the summary (api routes/internal/call_summaries.py).
SUMMARY_EMAIL_PATH = "/internal/agent/call-summary-email"
# Failed tries (a DB error) per call before this process stops trying it.
MAX_SEND_ATTEMPTS = 3
# The API route that saves a do-not-call request (routes/internal/call_opt_out.py).
OPT_OUT_PATH = "/internal/agent/opt-out"
# The do-not-call check of a call with no summary: one short answer.
CHECK_TIMEOUT_S = 20.0
CHECK_MAX_TOKENS = 64


@dataclass(frozen=True)
class Summary:
    text: str | None
    # None when the model did not answer it: unknown, never "no".
    do_not_call_requested: bool | None = None


_NO_SUMMARY = Summary(None)


@dataclass
class _Failure:
    count: int  # tries that failed before the email step
    first: float  # monotonic time of the first failure
    summary: Summary = _NO_SUMMARY  # kept, so a retry does not run the model again
    summarized: bool = False
    opt_out_saved: bool = False  # the do-not-call step is done
    opt_out_tries: int = 0  # failed tries of the do-not-call step
    check_tries: int = 0  # failed tries of Hail's do-not-call check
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


def _unfenced(text: str) -> str:
    """``text`` without a Markdown code fence around all of it."""
    if not (text.startswith("```") and text.endswith("```") and len(text) > 6):
        return text
    inner = text[3:-3]
    # The fence's first line can name a language (```json).
    first, _, rest = inner.partition("\n")
    return (rest if first.strip().isalnum() or not first.strip() else inner).strip()


def _json_object(text: str) -> dict[str, Any] | None:
    """The answer as a JSON object, when all of it is one (a code fence
    around it is fine). Not strict: a model often puts a raw line break
    inside a string."""
    try:
        value = json.loads(_unfenced(text), strict=False)
    except ValueError:
        return None
    return value if isinstance(value, dict) else None


def parse_summary(text: str) -> Summary:
    """The model's answer (``CALL_SUMMARY_INSTRUCTIONS``). An answer that is
    all one JSON object gives ``summary`` and ``do_not_call_requested``
    (keys in any case); without a usable ``summary`` string the summary is
    null, never the raw JSON. Any other answer is the summary text itself,
    as before, with the do-not-call answer unknown."""
    text = text.strip()
    answer = _json_object(text)
    if answer is None:
        return Summary(text[:MAX_SUMMARY_CHARS] or None)
    fields = {k.lower(): v for k, v in answer.items() if isinstance(k, str)}
    flag = fields.get("do_not_call_requested")
    summary = fields.get("summary")
    summary_text = (
        (summary.strip()[:MAX_SUMMARY_CHARS] or None)
        if isinstance(summary, str)
        else None
    )
    return Summary(summary_text, flag if isinstance(flag, bool) else None)


async def summarize(
    organization_id: uuid.UUID | None, call_id: uuid.UUID, turns: list[dict[str, Any]]
) -> Summary:
    """A short summary of the call and the do-not-call answer. Both None
    when the model fails for any reason (no key, a bad org LLM, a timeout,
    an empty answer)."""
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
        return _NO_SUMMARY
    summary = parse_summary(text)
    if summary.text is None:
        logger.warning("call_id=%s call summary was empty", call_id)
    return summary


def _given_up() -> set[uuid.UUID]:
    """Calls this process stopped trying. Forgets entries older than the
    window (those calls are no longer picked anyway)."""
    cutoff = time.monotonic() - ANALYSIS_WINDOW.total_seconds()
    for call_id, failure in list(_failures.items()):
        if failure.first < cutoff:
            del _failures[call_id]
    return {cid for cid, f in _failures.items() if f.count >= MAX_SEND_ATTEMPTS}


async def _save_opt_out(api: Any, call_id: uuid.UUID, failure: _Failure | None) -> None:
    """Save the do-not-call request the summary found, through the tool's
    route. A failed post raises, so the call is tried again, except on its
    last try: then it is given up and the webhook still goes out."""
    if api is None:
        logger.warning("call_id=%s do-not-call request not saved: no API", call_id)
        return
    try:
        answer = await api.post(OPT_OUT_PATH, {"call_id": str(call_id)})
    except Exception as exc:
        tries = (failure.opt_out_tries if failure is not None else 0) + 1
        if tries < MAX_SEND_ATTEMPTS:
            raise
        logger.warning(
            "call_id=%s do-not-call request given up after %d tries: %s: %s",
            call_id,
            tries,
            type(exc).__name__,
            exc,
        )
        return
    logger.info("call_id=%s do-not-call request from the summary: %s", call_id, answer)


async def check_do_not_call(
    call_id: uuid.UUID, turns: list[dict[str, Any]], failure: _Failure | None
) -> bool | None:
    """Whether the person asked not to be called again, from Hail's own
    background model. None when it is not set up or gives no usable answer.
    A failed or timed-out model call raises, so the call is tried again,
    except on its last try: then the answer is None."""
    failures: list[str] = []
    try:
        answer = await asyncio.wait_for(
            read_text(
                prompt=transcript_text(turns),
                system=DO_NOT_CALL_CHECK_INSTRUCTIONS,
                schema=DO_NOT_CALL_CHECK_SCHEMA,
                timeout_s=CHECK_TIMEOUT_S,
                max_tokens=CHECK_MAX_TOKENS,
                failures=failures,
            ),
            CHECK_TIMEOUT_S + 1.0,
        )
    except Exception as exc:
        failures.append(f"error ({type(exc).__name__})")
        answer = None
    value = answer.get("do_not_call_requested") if isinstance(answer, dict) else None
    if isinstance(value, bool):
        return value
    if failures:
        # ``error``: the call failed or timed out, and a try again may help.
        tries = (failure.check_tries if failure is not None else 0) + 1
        if failures[0].startswith("error") and tries < MAX_SEND_ATTEMPTS:
            raise RuntimeError(f"do-not-call check failed: {failures[0]}")
        logger.warning(
            "call_id=%s do-not-call check gave no answer: %s", call_id, failures[0]
        )
    return None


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
            # Hail's welcome call is summarized on Hail's models. It records
            # its own opt-out (``welcome_calls``) and never gets a row here.
            welcome = hail_pays(call.metadata_)
            models_org = None if welcome else org_id
            # Only a call Hail placed saves a row (see the module docstring).
            may_save = call.direction == "outbound" and not welcome
            called = call.to_e164
            emails = await summary_email_wanted(db, call_id)
            # Picked only for its do-not-call check: no summary to write.
            check_only = not await summary_wanted(db, call_id)
    failure = _failures.get(call_id)
    summarized = failure is not None and failure.summarized
    summary = failure.summary if failure is not None else _NO_SUMMARY
    saved = failure is not None and failure.opt_out_saved
    turns = failure.turns if summarized and failure is not None else None
    emailing = saving = checking = False
    try:
        if check_only:
            # Hail's own check: same bookkeeping as the summary, so a failed
            # model call or save is tried again after the claim lease, and
            # the marker is written only once the save is done or given up.
            if turns is None:
                async with session_scope() as db:
                    turns = await call_transcript(db, call_id)
            # Whatever try left the answer unknown (a summary try that
            # failed, or a replica that finished the summary steps), Hail's
            # model answers it here.
            if summary.do_not_call_requested is None:
                spoke = any(t["role"] == "user" for t in turns)
                # The route saves nothing for the workspace's own phones:
                # Hail runs no model for them either.
                async with session_scope() as db:
                    own = await own_team_phone(db, org_id, called) if called else True
                answer = None
                if spoke and not own:
                    checking = True
                    answer = await check_do_not_call(call_id, turns, failure)
                    checking = False
                summary, summarized = Summary(None, answer), True
            if may_save and summary.do_not_call_requested and not saved:
                saving = True
                await _save_opt_out(api, call_id, failure)
                saving, saved = False, True
            async with session_scope() as db:
                await mark_opt_out_checked(db, call_id, summary.do_not_call_requested)
            _failures.pop(call_id, None)
            return True
        if turns is None:
            async with session_scope() as db:
                turns = await call_transcript(db, call_id)
        if not summarized:
            # Empty after filtering: no model call; the marker alone is written.
            summary = (
                await summarize(models_org, call_id, turns) if turns else _NO_SUMMARY
            )
            summarized = True
        if may_save and summary.do_not_call_requested and not saved:
            # Before the webhook: its marker ends every later try of this call.
            saving = True
            await _save_opt_out(api, call_id, failure)
            saving, saved = False, True
        async with session_scope() as db:
            # Does nothing on a retry of the email alone.
            await send_call_summarized(
                db, call_id, turns, summary.text, summary.do_not_call_requested
            )
        if emails:
            if turns:
                emailing = True
                await _email_summary(api, call_id, summary.text, failure)
                emailing = False
            async with session_scope() as db:
                await mark_summary_emailed(db, call_id)
    except Exception:
        if failure is None:
            failure = _failures[call_id] = _Failure(0, time.monotonic())
        if emailing:
            failure.email_tries += 1  # gives up on its own (_email_summary)
        elif saving:
            failure.opt_out_tries += 1  # gives up on its own (_save_opt_out)
        elif checking:
            failure.check_tries += 1  # gives up on its own (check_do_not_call)
        else:
            failure.count += 1
        failure.summary, failure.summarized = summary, summarized
        failure.opt_out_saved = saved
        failure.turns = turns if summarized else None
        raise
    _failures.pop(call_id, None)
    return True
