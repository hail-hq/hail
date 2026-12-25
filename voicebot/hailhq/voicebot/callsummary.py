"""Call analysis worker: sends ``call.summarized`` with a short AI summary,
and has the API email it to the people the call's agent names
(``agents.call_summary_to``).

Runs as one more poller in the text worker thread (``textbot.run_forever``),
so the summary uses the same LLM precedence and keys as texts:
``build_llm(None, org_llm)`` (the org's own LLM, with Hail's chain as
fallback when the org turned it on, else Hail's chain). A per-call ``llm``
from ``POST /v1/calls`` is not stored, so it is not used here.

The DB side lives in ``hailhq.core.call_analysis``.

Do-not-call requests: on an answered outbound phone call the person spoke
on, Hail's own background model (``read_text`` on ``ANTHROPIC_BACKUP_MODEL``
with a JSON schema, the transcript only, on Hail's account) says whether
the person clearly asked not to be called again. The workspace's LLM is
never asked, and the summary is unchanged. A yes saves a ``voice``
suppression through the opt_out_of_calls tool's API route (source
``call_review``), so a person who says it and hangs up before the agent
uses the tool is still never called again.

A summarized call runs the check beside its summary, and tries the save
once, before its webhook. ``do_not_call_requested`` is true only once the
row exists. A check that failed, or a yes whose save failed, sends the
webhook with null and leaves the call due: it is checked again on its own,
with a few tries of a failed model call or save. A finished check with no
true or false (no usable answer, an own phone, a refused save) gets an
``opt_out_checked`` marker, so it is not checked again. A call with no
summary is checked on its own the same way. A save that keeps failing is
given up by this process without a marker. Not checked: calls Hail
answered (a caller ID can be faked), the workspace's own phones, Hail's
welcome call, voicemail, numbers already saved, and any call when Hail's
text reader is not set up. A number the agent's tool saved during the call
is reported true with no model call.

A call is claimed before the model runs, so two voicebot replicas never
summarize the same call. No DB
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
    mark_opt_out_checked,
    mark_summary_emailed,
    number_saved,
    opt_out_check_wanted,
    saved_on_call,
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
from hailhq.core.providers.llm.document_reader import (
    read_text,
    text_reader_configured,
)
from hailhq.core.telemetry_identity import db_queue_poll
from hailhq.core.welcome_calls import hail_pays
from hailhq.voicebot.chat_loop import LLM_TIMEOUT_SECONDS, run_chat
from hailhq.voicebot.pipeline import build_llm, resolve_org_configs
from livekit.agents.llm import FunctionToolCall

logger = logging.getLogger("hailhq.voicebot.callsummary")

__all__ = [
    "MAX_SEND_ATTEMPTS",
    "MAX_SUMMARY_CHARS",
    "analyze_once",
    "check_do_not_call",
    "summarize",
]

MAX_SUMMARY_CHARS = 1000
# The API route that emails the summary (api routes/internal/call_summaries.py).
SUMMARY_EMAIL_PATH = "/internal/agent/call-summary-email"
# Failed tries (a DB error) per call before this process stops trying it.
MAX_SEND_ATTEMPTS = 3
# The API route that saves a do-not-call request (routes/internal/call_opt_out.py).
OPT_OUT_PATH = "/internal/agent/opt-out"
# Hail's do-not-call check: one short structured answer.
CHECK_TIMEOUT_S = 20.0
CHECK_MAX_TOKENS = 64


@dataclass
class _Failure:
    count: int  # tries that failed before the email step
    first: float  # monotonic time of the first failure
    summary: str | None = None  # kept, so a retry does not run the model again
    summarized: bool = False
    # Hail's do-not-call check finished (``answer``: True, False or None for
    # no usable answer). A check that failed is not finished.
    checked: bool = False
    answer: bool | None = None
    check_tries: int = 0  # failed tries of Hail's do-not-call check
    opt_out_tries: int = 0  # failed tries of the do-not-call save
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


def _saves_given_up() -> set[uuid.UUID]:
    """Calls whose do-not-call save this process gave up: not picked for the
    check again here, while their webhook or email step still is."""
    return {cid for cid, f in _failures.items() if f.opt_out_tries >= MAX_SEND_ATTEMPTS}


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


async def _save_opt_out(api: Any, call_id: uuid.UUID) -> bool:
    """Save the do-not-call request Hail's check found, through the tool's
    route. True when the row is saved, False when the route refused (no
    row, and none will be). A failed post, or no API client, raises."""
    if api is None:
        raise RuntimeError("no API client")
    reply = await api.post(OPT_OUT_PATH, {"call_id": str(call_id), "after_call": True})
    if reply.get("ok") is True:
        logger.info("call_id=%s do-not-call request saved", call_id)
        return True
    logger.info(
        "call_id=%s do-not-call request not saved: %s", call_id, reply.get("reason")
    )
    return False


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


async def _worth_checking(
    org_id: uuid.UUID, called: str | None, turns: list[dict[str, Any]]
) -> bool:
    """The person spoke, and the number is not one of the workspace's own
    phones: the route saves nothing for those, so Hail runs no model."""
    if not called or not any(t["role"] == "user" for t in turns):
        return False
    async with session_scope() as db:
        return not await own_team_phone(db, org_id, called)


async def _save_or_landed(api: Any, call_id: uuid.UUID) -> bool:
    """``_save_opt_out``, except that a failed post whose row landed anyway
    (the reply was lost after the API committed) counts as saved."""
    try:
        return await _save_opt_out(api, call_id)
    except Exception:
        async with session_scope() as db:
            if await number_saved(db, call_id):
                logger.info(
                    "call_id=%s do-not-call request saved (reply lost)", call_id
                )
                return True
        raise


async def _check_before_webhook(
    call_id: uuid.UUID, turns: list[dict[str, Any]], failure: _Failure | None
) -> tuple[bool, bool | None]:
    """Hail's check beside a summary: (finished, answer). A failed model
    call fails open: not finished, so the call is checked again on its own."""
    try:
        return True, await check_do_not_call(call_id, turns, failure)
    except Exception as exc:
        logger.warning(
            "call_id=%s do-not-call check failed before the webhook: %s",
            call_id,
            exc,
        )
        return False, None


def _keep(call_id: uuid.UUID) -> _Failure:
    failure = _failures.get(call_id)
    if failure is None:
        failure = _failures[call_id] = _Failure(0, time.monotonic())
    return failure


async def analyze_once(api: Any = None) -> bool:
    """Send ``call.summarized`` for one call, email the summary to the
    people its agent names (``agents.call_summary_to``), and check an
    outbound call for a do-not-call request, through the API client the
    poller hands every worker. Returns False when none waited.

    The webhook goes first and never waits on the email or on a failed
    do-not-call check or save. Each step has its own marker: a failed email
    is tried again alone (``_email_summary``), and the API sends each person
    at most one. Any error after a call is picked counts against that call,
    so one bad call cannot hold the queue: after ``MAX_SEND_ATTEMPTS`` this
    process skips it. The do-not-call check and save count their own tries."""
    reader = text_reader_configured()
    with db_queue_poll():
        async with session_scope() as db:
            call = await claim_call_to_analyze(
                db,
                exclude=_given_up(),
                opt_out_check=reader,
                skip_check=_saves_given_up(),
            )
            if call is None:
                return False
            call_id, org_id = call.id, call.organization_id
            # Hail's welcome call is summarized on Hail's models.
            models_org = None if hail_pays(call.metadata_) else org_id
            called = call.to_e164
            emails = await summary_email_wanted(db, call_id)
            summary_due = await summary_wanted(db, call_id)
            # Outbound, answered, the welcome call and saved numbers left out
            # (call_analysis._opt_out_check_due).
            check_due = reader and await opt_out_check_wanted(db, call_id)
            # The agent's tool saved it during the call: true, no model call.
            tool_saved = summary_due and await saved_on_call(db, call_id)
    failure = _failures.get(call_id)
    summarized = failure is not None and failure.summarized
    summary = failure.summary if failure is not None else None
    checked = failure is not None and failure.checked
    answer = failure.answer if failure is not None else None
    turns = failure.turns if failure is not None else None
    emailing = checking = saving = pending = False
    try:
        if turns is None:
            async with session_scope() as db:
                turns = await call_transcript(db, call_id)
        if (
            check_due
            and not checked
            and not await _worth_checking(org_id, called, turns)
        ):
            checked, answer = True, None
        if not summary_due:
            if not check_due:
                return True  # another worker finished it
            if not checked:
                checking = True
                answer = await check_do_not_call(call_id, turns, failure)
                checking, checked = False, True
            if answer:
                saving = True
                try:
                    if not await _save_or_landed(api, call_id):
                        answer = None  # refused: no row
                except Exception as exc:
                    tries = (failure.opt_out_tries if failure is not None else 0) + 1
                    if tries < MAX_SEND_ATTEMPTS:
                        raise
                    # Given up by this process, with no marker: the call
                    # stays due for another worker or a restart.
                    logger.warning(
                        "call_id=%s do-not-call request given up after %d tries:"
                        " %s: %s",
                        call_id,
                        tries,
                        type(exc).__name__,
                        exc,
                    )
                    kept = _keep(call_id)
                    kept.checked, kept.answer, kept.turns = True, answer, turns
                    kept.opt_out_tries = tries
                    return True
                saving = False
            async with session_scope() as db:
                await mark_opt_out_checked(db, call_id, answer)
            _failures.pop(call_id, None)
            return True
        # The summary and Hail's check run side by side.
        need_check = check_due and not checked
        done = await asyncio.gather(
            (
                summarize(models_org, call_id, turns)
                if not summarized and turns
                else asyncio.sleep(0, summary)
            ),
            (
                _check_before_webhook(call_id, turns, failure)
                if need_check
                else asyncio.sleep(0, (checked, answer))
            ),
        )
        summary, (checked, answer) = done[0], done[1]
        summarized = True
        # The field says true only once a row exists, never from a kept
        # answer alone.
        field: bool | None = True if tool_saved else answer
        tries = failure.opt_out_tries if failure is not None else 0
        if answer and check_due and tries >= MAX_SEND_ATTEMPTS:
            field, pending = None, True  # given up here: no more tries
        elif answer and check_due:
            # One try before the webhook; more tries come on their own later.
            field = None
            try:
                if await _save_or_landed(api, call_id):
                    field = True
                else:
                    answer = None  # refused: no row, finished
            except Exception as exc:
                pending, tries = True, tries + 1
                logger.warning(
                    "call_id=%s do-not-call save failed before the webhook: %s",
                    call_id,
                    exc,
                )
        elif answer:
            async with session_scope() as db:
                field = True if await number_saved(db, call_id) else None
        async with session_scope() as db:
            # Does nothing on a retry of the email alone.
            await send_call_summarized(db, call_id, turns, summary, field)
        if checked and not pending and (check_due or field is True):
            # Finished: not checked again. Also keeps a true from a save on
            # a retry, after the webhook went out with null.
            async with session_scope() as db:
                await mark_opt_out_checked(db, call_id, field)
        if pending:
            kept = _keep(call_id)
            kept.summary, kept.summarized = summary, True
            kept.checked, kept.answer, kept.turns = True, True, turns
            kept.opt_out_tries = tries
            failure = kept
        if emails:
            if turns:
                emailing = True
                await _email_summary(api, call_id, summary, failure)
                emailing = False
            async with session_scope() as db:
                await mark_summary_emailed(db, call_id)
    except Exception:
        if failure is None:
            failure = _keep(call_id)
        if emailing:
            failure.email_tries += 1  # gives up on its own (_email_summary)
        elif checking:
            failure.check_tries += 1  # gives up on its own (check_do_not_call)
        elif saving:
            failure.opt_out_tries += 1  # given up above, with no marker
        else:
            failure.count += 1
        failure.summary, failure.summarized = summary, summarized
        failure.checked, failure.answer = checked, answer
        failure.turns = turns if summarized or checked else None
        raise
    if pending:
        return True  # the save waits for its next try (kept above)
    _failures.pop(call_id, None)
    return True
