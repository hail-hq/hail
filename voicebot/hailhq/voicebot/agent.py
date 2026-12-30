"""LiveKit Agents entrypoint + lifecycle for the Hail voicebot.

A worker that dies mid-call: LiveKit gives the room to another one, which
goes on with the same call (:mod:`hailhq.voicebot.resume`).

Verified 2026-04-28 against:

* ``livekit-agents/livekit/agents/job.py``, ``JobContext.connect``,
  ``ctx.job.metadata`` (``str``), ``ctx.add_shutdown_callback``,
  ``ctx.proc.userdata``.
* ``livekit-agents/livekit/agents/voice/agent_session.py``, ``start()``
  and ``on()`` (inherits ``rtc.EventEmitter``).
* ``livekit-agents/livekit/agents/voice/events.py``, event type strings
  (``conversation_item_added``, ``function_tools_executed``, ``error``).

Verified 2026-08-06 against livekit-agents 1.6.6 for the mode B give-up
(:func:`arm_byo_llm_giveup`): ``llm/llm.py`` (``LLMError.recoverable``),
``voice/events.py`` (``ErrorEvent.error`` union / ``ConversationItemAddedEvent``),
``voice/agent_activity.py`` and ``voice/agent_session.py`` (``_on_error``).
"""

from __future__ import annotations

import asyncio
import contextlib
import dataclasses
import json
import logging
import math
import re
import threading
import time
from collections.abc import (
    AsyncIterable,
    AsyncIterator,
    Awaitable,
    Callable,
    Collection,
    Sequence,
)
from datetime import datetime, timezone
from functools import partial
from typing import Any
from uuid import UUID

import json_repair
from cryptography.fernet import InvalidToken
from google.protobuf.duration_pb2 import Duration
from hailhq.core import google_cloud, threads
from hailhq.core.agent_tools import extend_call, transfer_call
from hailhq.core.agent_tools.client import AgentApiClient
from hailhq.core.agent_tools.send_dtmf import (
    DIGIT_DELAY_SECONDS,
    DTMF_CODES,
    KEYPAD_TOOLS,
    key_count,
)
from hailhq.core.agent_tools.spec import BridgeOutcome, BridgeRoute
from hailhq.core.browser_calls import SETUP_SECONDS
from hailhq.core.call_allowance import SAFETY_SECONDS
from hailhq.core.call_end_reasons import CallEndReason
from hailhq.core.call_failures import DESTINATION_NOT_ALLOWED, call_failure_message
from hailhq.core.call_flows import ANSWER_WAIT_SECONDS, RING_SECONDS
from hailhq.core.call_legs import record_call_legs
from hailhq.core.call_limits import (
    HANDOVER_RING_SECONDS,
    HANDOVER_SETTLE_SECONDS,
    HANDOVER_SILENCE_SECONDS,
    handover_call_backstop,
)
from hailhq.core.call_resume import (
    KEPT_HOLD,
    CallResume,
    open_call_in_room,
    resume_call,
)
from hailhq.core.config import settings
from hailhq.core.db import session_scope
from hailhq.core.directory import DirectoryEntry, find_by_phone, has_member_phone
from hailhq.core.disclosure import (
    LINE_TELLS_RECORDING,
    after_greeting_text,
    disclosure_text,
    has_speech_markup,
)
from hailhq.core.handover import HANDOVER_DEFAULT_MAX_SECONDS, country_of
from hailhq.core.inbound_calls import (
    SIP_SECRET_ATTRIBUTE,
    CheckArrived,
    Rejected,
    SipAttributes,
    finish_check,
    open_inbound_call,
)
from hailhq.core.internal_webhook import finish_pending, notify_usage_event_recorded
from hailhq.core.languages import SUPPORTED_LANGUAGES
from hailhq.core.livekit import VOICE_READY_ATTRIBUTE
from hailhq.core.models import Call, CallBalanceHold, CallEvent, UsageEvent
from hailhq.core.phone_checks import (
    PHONE_CHECK_LINE_SECONDS,
    PHONE_CHECK_RING_SECONDS,
    PHONE_CHECK_SETUP_SECONDS,
)
from hailhq.core.pool import CALL_META_FROM_POOL, release_pool_reservation
from hailhq.core.prompts import (
    CALL_RESUMED_NOTE,
    VOICE_PREAMBLE,
    VOICE_PREAMBLE_INBOUND,
    build_voice_instructions,
    call_language_section,
    call_resumed_section,
    greeting_cut_check_instructions,
    greeting_fit_instructions,
    other_party_section,
    safe_clock_section,
)
from hailhq.core.providers.voice import TwilioVoiceProvider
from hailhq.core.schemas import (
    BROWSER,
    CALL_TRIAL_META,
    TERMINAL_CALL_STATUSES,
    blank_to_none,
    is_free_talk,
)
from hailhq.core.secret_cipher import SecretKeyMissing
from hailhq.core.sip_connections import (
    CHECK_ARRIVAL_WAIT_SECONDS,
    CHECK_CODE_DIGITS,
    CHECK_CODE_SECONDS,
    CHECK_RING_SECONDS,
    CHECK_SEND_DELAY_SECONDS,
    CHECK_SETUP_SECONDS,
    PBX_CHECK_LINE_SECONDS,
    carrier_caller,
    check_outcomes,
)
from hailhq.core.sip_outcomes import sip_outcome
from hailhq.core.telemetry import (
    configure_telemetry,
    flush_telemetry,
    telemetry_enabled,
)
from hailhq.core.telemetry_identity import (
    bind_root,
    get_identity,
    identity_scope,
    resolve_identity,
    set_identity,
    tag_context,
)
from hailhq.core.url_guard import assert_public_https_url
from hailhq.core.webhook_fanout import (
    caller_hidden_data,
    fanout_call_event,
    transport_data,
)
from hailhq.core.welcome_calls import (
    SAMPLE_STEP_META,
    hail_pays,
    prompt_direction,
    sample_step,
)
from hailhq.voicebot import answer_check, sip_legs, text_watch
from hailhq.voicebot import recording as call_recording
from hailhq.voicebot.amd import (
    MACHINE_HANGUP_CATEGORIES,
    MACHINE_IVR_CATEGORY,
    AMDModels,
    amd_end_reason,
    build_amd_models,
    build_classifier,
    close_models,
    customer_model,
    house_classifier,
    ivr_navigation_instructions,
    run_amd,
)
from hailhq.voicebot.audio import prewarm_audio, room_options
from hailhq.voicebot.call_languages import (
    CallVoices,
    OpeningLanguage,
    greeting_language,
    reply_language,
    stt_follows_language,
    stt_hear_many,
    usable_languages,
    warm_text_languages,
)
from hailhq.voicebot.call_time import CallLimit, call_limit_seconds, warn_before_end
from hailhq.voicebot.chat_loop import run_chat
from hailhq.voicebot.flow_walk import (
    cancel_flow_cap,
    stay_connected,
    walk_until_agent,
)
from hailhq.voicebot.forward_ring import (
    finish_forward,
    forward_leg_open,
    is_forward_leg,
    wait_notices,
)
from hailhq.voicebot.handover_watch import contact_speaks
from hailhq.voicebot.hold import HOLD_ENDED_NOTE, Hold
from hailhq.voicebot.ivr import GREET_TIMEOUT_SECONDS, PhoneMenu
from hailhq.voicebot.knowledge import (
    SEARCH_TOOL,
    CallKnowledge,
    fold_old_searches,
    recent_user_text,
)
from hailhq.voicebot.leg_tracker import LegTracker
from hailhq.voicebot.opening_audio import OpeningAudio
from hailhq.voicebot.pipeline import (
    ProviderKeyError,
    build_llm,
    build_session,
    build_tts,
    call_voice_gender,
    decrypt_llm_metadata,
    org_tts_speaks,
    resolve_org_configs,
    stt_takes_keyterms,
)
from hailhq.voicebot.recording import (
    CallRecorder,
    is_recorded,
    start_recording,
    stop_recording,
    will_record,
)
from hailhq.voicebot.recovery import ConversationRecovery
from hailhq.voicebot.resume import (
    connected_person,
    dialed_leg_call_id,
    gone_legs,
    last_language,
    other_agent_gone,
    other_party_leg,
    said_opening,
    stored_chat,
    take_over,
    was_on_hold,
)
from hailhq.voicebot.ring_room import (
    RingRoom,
    close_ring_rooms,
    ring_room_open,
    ring_rooms,
)
from hailhq.voicebot.short_speech import (
    SpeechLength,
    Verdict,
    answered_by_reply,
    asked_before_reply,
    before_reply,
    drop_short_speech,
    last_reply_text,
    last_user_message_id,
    said_before_asked,
    same_words,
)
from hailhq.voicebot.sip_legs import remove_leg as _remove_handover_leg
from hailhq.voicebot.spell import group_spelled_stream, number_region
from hailhq.voicebot.spoken_lines import spoken_lines
from hailhq.voicebot.telemetry import connect_livekit_tracing
from hailhq.voicebot.tools import (
    SpeechTracker,
    answer_while_working,
    build_agent_tools,
    drop_stale_tool_outcomes,
    every_call_tools,
    for_other_party,
    pop_tool_outcome,
    still_working,
)
from hailhq.voicebot.tools import (
    keep_turn as keep_agent_turn,
)
from livekit import rtc
from livekit.agents import Agent, JobContext, JobProcess, StopResponse, room_io
from livekit.agents.llm import LLM, LLMError, Tool
from livekit.agents.tts import TTSError
from livekit.agents.voice import AgentSession
from livekit.agents.voice.amd import AMDCategory
from livekit.api import (
    CreateSIPParticipantRequest,
    Destination,
    SipCallError,
)
from livekit.plugins import silero
from opentelemetry import context as otel_context
from opentelemetry import trace
from opentelemetry.trace.propagation.tracecontext import TraceContextTextMapPropagator
from sqlalchemy import cast, delete, select, update
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.exc import SQLAlchemyError


def speech_text(text: str) -> str:
    """The speakable part of one LLM turn; "" when there is nothing to say.

    Fast-tier models occasionally emit tool-call syntax as content instead
    of a real function call, for example spoken turns of
    '```json\\n{}' and '{"digits":"2"}' during IVR navigation. Rules:
    truncate from the first code fence or newline-opening JSON (the
    session's default ``filter_markdown`` TTS transform strips fences
    before ``tts_node`` runs, leaving the bare JSON on its own line), drop
    turns that open with JSON syntax, and drop punctuation-only turns (the
    IVR prompt's sanctioned "..." nothing-to-say reply). Applied both to
    the TTS input (so garbage is never spoken) and to the ``agent_turn``
    event writer (so the stored transcript reflects what was actually
    said).
    """
    t = text.strip()
    cut = _syntax_cut(t)
    if cut != -1:
        t = t[:cut].strip()
    if not t or t[0] in "{[`":
        return ""
    if not any(ch.isalnum() for ch in t):
        return ""
    return t


def _syntax_cut(text: str) -> int:
    """Index of the first tool-syntax marker in ``text``; -1 when clean.

    Markers: a code fence, or a newline that opens a JSON object/array,
    speech never continues past either.
    """
    cut = -1
    for marker in ("```", "\n{", "\n["):
        idx = text.find(marker)
        if idx != -1 and (cut == -1 or idx < cut):
            cut = idx
    return cut


async def _sanitize_tts_stream(source: Any) -> Any:
    """Streaming twin of :func:`speech_text` for the TTS text stream.

    Streams text through with a two-char carry (a ``\\`\\`\\``` fence or a
    ``\\n{`` can split across chunks) instead of buffering the turn, so
    time-to-first-audio is unchanged for normal speech. Drops the whole
    turn when its first non-space character is JSON/fence syntax or no
    alphanumeric ever arrives (the "..." nothing-to-say reply); truncates
    from any :func:`_syntax_cut` marker.
    """
    started = False
    carry = ""
    async for chunk in source:
        buf = carry + chunk
        if not started:
            stripped = buf.lstrip()
            if not stripped:
                carry = buf
                continue
            if stripped[0] in "{[`":
                return
            if not any(ch.isalnum() for ch in stripped):
                # Punctuation so far ("...", the sanctioned nothing-to-say
                # reply), hold until a real character arrives or the turn
                # ends, mirroring speech_text's punctuation-only drop.
                carry = buf
                continue
            started = True
        cut = _syntax_cut(buf)
        if cut != -1:
            out = buf[:cut]
            if out:
                yield out
            return
        if len(buf) > 2:
            yield buf[:-2]
            carry = buf[-2:]
        else:
            carry = buf
    if started and carry:
        yield carry


class SpeechSanitizingAgent(Agent):
    """Agent whose TTS input passes through :func:`_sanitize_tts_stream`.

    Every synthesis flows through ``tts_node``, LLM turns *and*
    ``session.say`` (``AgentActivity._tts_task_impl`` routes say() text
    through the agent's node too). So a caller-supplied ``first_message``
    opening with ``{``, ``[``, or a backtick would be dropped; Hail's own
    say() lines (disclosure, soft cap) open with letters. Uses the
    documented ``Agent.default.tts_node`` delegation pattern.
    """

    def __init__(
        self,
        *,
        opening_pending: bool = False,
        knowledge: CallKnowledge | None = None,
        spell_region: str | None = None,
        **kwargs: Any,
    ) -> None:
        super().__init__(**kwargs)
        self._opening_pending = opening_pending
        # A hold the caller asked for ended while a held tool ran: the
        # tool's answer, the next reply, gets the hold-ended note.
        self._hold_note_owed = False
        # A reply took the hold note in llm_node and has not played yet: if
        # that reply is dropped, the note is owed again.
        self._hold_note_unsaid = False
        # The model or the voice failed on the reply to the caller's latest
        # words: they heard only its start, or nothing. LiveKit saves the
        # start of a reply whose model failed as a whole line (see
        # _words_passed). Kept until a reply to newer words.
        self._reply_cut = False
        # The caller's message the latest reply was written after, by id.
        self._reply_to: str | None = None
        # The check on words that waited, started as they pass: their text,
        # the reply and what it answered, and the check's result.
        self._early_check: tuple[str, str, str, asyncio.Future[bool]] | None = None
        self.knowledge = knowledge
        # The call's region, for phone numbers read without a country code.
        self.spell_region = spell_region
        self._held_words: list[str] = []
        self._words_held = asyncio.Event()
        self.phone_menu: PhoneMenu | None = None
        # The turn the phone menu is classifying (see on_user_turn_completed).
        self.menu_turn: Any = None
        self.speech_length = SpeechLength()
        # The model that checks whether a reply already answered words said
        # before it played (``answered_by_reply``); set once the call's
        # models are built.
        self.waited_words_llm: Callable[[], LLM | None] | None = None
        self.hold: Hold | None = None
        self.recovery: ConversationRecovery | None = None
        # The call's voice per language: with more than one language, each
        # reply gets the voice for the language its text is in.
        self.call_voices: CallVoices | None = None

    def release_opening(self) -> str | None:
        """Let replies through. Returns what the person said while held."""
        self._opening_pending = False
        # An early (preemptive) reply started while held is empty, because
        # llm_node returned None. Drop it so the next turn is generated fresh
        # instead of reusing it.
        self._drop_early_reply()
        heard, self._held_words = " ".join(self._held_words), []
        return heard or None

    async def answer_or_timeout(self, seconds: float) -> None:
        """Return once the person says something while the opening is held,
        or after ``seconds``."""
        try:
            await asyncio.wait_for(self._words_held.wait(), seconds)
        except TimeoutError:
            pass

    def _drop_early_reply(self) -> None:
        """Drop LiveKit's early (preemptive) reply to a turn we will not
        answer. Private in livekit-agents 1.8.8; test_opening_order.py fails
        if it moves."""
        cancel = getattr(self._activity, "_cancel_preemptive_generation", None)
        if cancel is not None:
            try:
                cancel()
            except Exception:
                logger.exception("could not drop the held early reply")

    async def on_user_turn_completed(self, turn_ctx: Any, new_message: Any) -> None:
        # Taken first, so it never reaches a later turn.
        after_reply = self.speech_length.take_words_after_reply()
        # Read now as well: this turn's early reply took the hold note in
        # llm_node before the turn ended, and any line that plays while the
        # check below runs clears the flag although that reply never played.
        note_unsaid = self._hold_note_unsaid
        if new_message is not None and not (new_message.text_content or "").strip():
            # An empty turn has nothing to answer. speak_greeting clears the
            # pickup turn and cancels its end of turn. This is the backup if
            # that cancel misses (LiveKit's "ignore empty turns" pattern).
            raise StopResponse()
        if self._opening_pending:
            # AMD pauses playback, but still allows automatic replies to queue.
            # The explicit introduction owns the first turn, including when a
            # recipient says hello while classification is still pending.
            if new_message is not None:
                if text := (new_message.text_content or "").strip():
                    self._held_words.append(text)
                    self._words_held.set()
                self.keep_turn(new_message)
            raise StopResponse()
        if self.phone_menu is not None and self.phone_menu.active:
            self.release_opening()
            # The greeting keeps this turn if the words are a person's.
            self.menu_turn = new_message
            try:
                category = await self.phone_menu.observe(
                    (new_message.text_content or "") if new_message is not None else ""
                )
            finally:
                self.menu_turn = None
            # Discard a preemptive reply made before classification completed.
            self.release_opening()
            if category in (AMDCategory.MACHINE_VM, AMDCategory.MACHINE_UNAVAILABLE):
                raise StopResponse()
            if category == AMDCategory.HUMAN:
                # The greeting kept these words and was just said after them,
                # and the opening (when the call has no first message)
                # answers them. A reply here would come after the agent's own
                # greeting with nothing new to answer: Claude 4.6 and later
                # reject that request, and other models add a second turn the
                # person did not ask for.
                raise StopResponse()
        if self._hold_note_owed and not (
            self._activity is not None and still_working(self._activity.session)
        ):
            # A hold note owed to a held tool's answer that has not been made
            # (no answer, or the caller spoke first): this turn's reply is
            # the first after the hold, so it gets the note, once.
            self._hold_note_owed = False
            note_taken = True
            turn_ctx.add_message(role="system", content=HOLD_ENDED_NOTE)
        else:
            note_taken = False
        hold_ended = False
        if (
            self.hold is not None
            and self.hold.active
            and new_message is not None
            and not (self.phone_menu is not None and self.phone_menu.active)
        ):
            # The early reply was made before we knew whether to answer.
            self._drop_early_reply()
            if await self.hold.keep_holding(new_message.text_content or ""):
                # A recorded hold announcement: keep it, say nothing. Also drop
                # an early reply LiveKit started while the check ran.
                self._drop_early_reply()
                self.keep_turn(new_message)
                raise StopResponse()
            if not self.hold.auto:
                # Only a hold they asked for gets the note; after a music
                # hold the usual rules apply. In ``turn_ctx``, LiveKit's copy
                # for this turn's reply: the history keeps only the turn and
                # the reply, so the note never reaches a later prompt (it
                # would make later turns wait on normal requests).
                turn_ctx.add_message(role="system", content=HOLD_ENDED_NOTE)
                hold_ended = True
                # An early reply LiveKit started while the check ran has no
                # note: drop it, so the reply is made with the note.
                self._drop_early_reply()
        working = self._activity is not None and still_working(self._activity.session)
        menu = self.phone_menu is not None and self.phone_menu.active
        early_check, self._early_check = self._early_check, None
        check = (
            after_reply
            and not working
            and not hold_ended
            and not menu
            and new_message is not None
        )
        if not check and early_check is not None:
            # Started when the words passed, but this turn is not checked
            # (the caller spoke on, a tool runs): its model call is not needed.
            early_check[3].cancel()
        if check and await self._answered_by_reply(new_message, early_check):
            # Words said before the caller heard the reply that has just
            # played, which already answers them ("Are you there?"): no reply
            # of their own. Kept in the history where they were said, before
            # that reply, so later replies read them as answered, never as
            # words still owed an answer. A hold note this turn took stays
            # owed: no reply carried it, nor the early reply dropped here (it
            # may have taken the note in llm_node).
            if note_taken or note_unsaid or self._hold_note_unsaid:
                self._hold_note_owed = True
                self._hold_note_unsaid = False
            self._drop_early_reply()
            before_reply(new_message, self.chat_ctx)
            self.keep_turn(new_message)
            raise StopResponse()
        if working and not menu:
            # A held tool still runs (``still_working``): no full reply beside
            # it, and no early reply either (it would run beside the tool).
            # Reached after a hold read the words and let them through. A
            # phone menu turn goes on: its key press cannot wait.
            self._drop_early_reply()
            if hold_ended:
                # Back from a hold: the words may not be for the agent, so
                # no "still on it"; the tool's answer comes next, with the
                # note this turn's reply would have had.
                self._hold_note_owed = True
                self.keep_turn(new_message)
                raise StopResponse()
            self._answer_while_working(new_message)

    def _words_passed(self, words: str) -> None:
        """Words that waited reach the session. When their turn will be
        checked against the reply that played, the check starts now: it
        runs while the turn ends, not after it, so a reply to new words
        does not wait for it."""
        self.speech_length.words_passed()
        if getattr(self._activity, "_background_speeches", None):
            # A tool still runs: what played is only a line said meanwhile
            # ("I'm on it"), and this turn stops the reply that would bring
            # the tool's answer. The turn always gets a reply, or the
            # question behind the tool gets none. Private in livekit-agents
            # 1.8.10; test_waited_words.py fails if it moves.
            self.speech_length.take_words_after_reply()
        if self._reply_cut:
            # The caller still waits for the rest of that answer: their
            # "Hello?" is never taken for answered.
            self.speech_length.take_words_after_reply()
        if self._early_check is not None:
            self._early_check[3].cancel()
            self._early_check = None
        if not self.speech_length.words_after_reply:
            return
        try:
            reply = last_reply_text(self.chat_ctx, speech_text)
            llm = self.waited_words_llm() if self.waited_words_llm else None
            if not (llm and reply and words):
                return
            asked = asked_before_reply(self.chat_ctx)
            before = said_before_asked(self.chat_ctx, speech_text)
        except Exception:
            # An optional check, run inside stt_node: a failure here must
            # never stop speech recognition. The turn then gets its reply.
            logger.exception("waited words check could not start")
            self.speech_length.take_words_after_reply()
            return
        task = asyncio.ensure_future(
            answered_by_reply(llm, reply, words, asked=asked, before=before)
        )
        self._early_check = (words, reply, asked, task)

    def on_session_error(self, ev: Any) -> None:
        """The session's ``error`` event. A voice that fails before any of
        the reply plays leaves nothing in the history, so a later line of
        the agent's own would look like the answer."""
        error = getattr(ev, "error", None)
        if isinstance(error, (LLMError, TTSError)) and not error.recoverable:
            self._reply_cut = True

    async def _answered_by_reply(
        self,
        new_message: Any,
        early: tuple[str, str, str, asyncio.Future[bool]] | None,
    ) -> bool:
        try:
            words = new_message.text_content or ""
            reply = last_reply_text(self.chat_ctx, speech_text)
            asked = asked_before_reply(self.chat_ctx)
            if early is not None:
                if same_words(early[0], words) and (early[1], early[2]) == (
                    reply,
                    asked,
                ):
                    # Started when the words passed (``_words_passed``).
                    return await early[3]
                early[3].cancel()
            llm = self.waited_words_llm() if self.waited_words_llm else None
            before = said_before_asked(self.chat_ctx, speech_text)
        except Exception:
            # An optional check: LiveKit drops the turn's reply when this
            # hook raises, so a failure here lets the reply happen.
            logger.exception("waited words check failed")
            if early is not None:
                early[3].cancel()
            return False
        return await answered_by_reply(llm, reply, words, asked=asked, before=before)

    def _answer_while_working(self, new_message: Any) -> None:
        answer_while_working(self, new_message)

    def keep_turn(self, message: Any) -> None:
        keep_agent_turn(self, message)

    async def llm_node(self, chat_ctx: Any, tools: Any, model_settings: Any) -> Any:
        reply_to = last_user_message_id(chat_ctx)
        if reply_to != self._reply_to:
            # Not for a line the agent starts by itself after a cut reply
            # ("Are you still there?"): the caller still waits for the rest.
            self._reply_to = reply_to
            self._reply_cut = False
        if self._opening_pending:
            # Preemptive generation can run before on_user_turn_completed.
            return None
        if self._hold_note_owed and not (
            self._activity is not None and still_working(self._activity.session)
        ):
            # Once, in this reply's copy only (see the hold note above): the
            # first reply after the held tool ends, its answer.
            self._hold_note_owed = False
            self._hold_note_unsaid = True
            chat_ctx = chat_ctx.copy()
            chat_ctx.add_message(role="system", content=HOLD_ENDED_NOTE)
        if self.phone_menu is not None and self.phone_menu.active:
            if self.phone_menu.checking or not self.phone_menu.can_navigate:
                return None
            chat_ctx = chat_ctx.copy()
            names = [t.info.name for t in tools or [] if hasattr(t, "info")]
            chat_ctx.add_message(
                role="system", content=ivr_navigation_instructions(None, names)
            )
        elif self.knowledge is not None:
            # This model call only (a copy): pieces never stay in the history.
            chat_ctx = fold_old_searches(chat_ctx)
            section = await self.knowledge.context_for(recent_user_text(chat_ctx))
            chat_ctx = self.knowledge.with_rules(chat_ctx)
            if section:
                chat_ctx = chat_ctx.copy()
                chat_ctx.add_message(role="system", content=section)
        return Agent.default.llm_node(self, chat_ctx, tools, model_settings)

    async def stt_node(self, audio: Any, model_settings: Any) -> Any:
        # A short sound said over the agent does not stop it (short_speech.py).
        # Words said while it writes a reply wait for that reply.
        events = Agent.default.stt_node(self, audio, model_settings)
        async for event in drop_short_speech(
            events,
            self._short_speech_verdict,
            when_free=self.speech_length.when_free,
            on_waiting=self.speech_length.set_words_waiting,
            on_passed=self._words_passed,
            on_text=self.speech_length.text_passed,
        ):
            yield event

    def _short_speech_verdict(self) -> Verdict:
        # A phone menu is not a person: everything it says is kept.
        if self.phone_menu is not None and self.phone_menu.active:
            return "pass"
        # The call ends after this goodbye unless they say something: a short
        # "yes?" counts too.
        if self.recovery is not None and self.recovery.saying_goodbye:
            return "pass"
        # LiveKit says "thinking" while a held tool runs too: no reply is
        # being written then, and words said meanwhile get their short
        # answer now (answer_while_working), not after the tool. Nor do they
        # count as a stop that would keep the reply after the tool.
        held = self._activity is not None and still_working(self._activity.session)
        verdict = self.speech_length.verdict(time.monotonic(), replies_wait=not held)
        if verdict == "wait" and held:
            return "pass"
        return verdict

    async def tts_node(self, text: Any, model_settings: Any) -> Any:
        if self.phone_menu is not None and self.phone_menu.active:
            return None
        spoken = group_spelled_stream(_sanitize_tts_stream(text), self.spell_region)
        voices = self.call_voices
        # The usual reply goes to the voice at once: while the person speaks
        # the voice's language (or recognition did not say), it is read
        # only by the voice. A reply is read first only after the person
        # spoke another language the call speaks (``CallVoices.switching``).
        if voices is None or len(voices.allowed) < 2 or not voices.switching():
            return Agent.default.tts_node(self, spoken, model_settings)
        return self._in_its_language(voices, spoken, model_settings)

    async def _in_its_language(
        self, voices: CallVoices, text: AsyncIterable[str], model_settings: Any
    ) -> AsyncIterator[Any]:
        """Speak ``text`` with the voice for the language it is written in,
        picked from its start (``reply_language``): a sure read in the
        voice's language or in the one the person spoke picks at once,
        another waits for a start long enough to tell it.

        Telling the language never costs the reply: on any error the voice
        stays as it is and every word is still spoken.
        """
        stream = text.__aiter__()
        head: list[str] = []
        picked: str | None = None
        async for chunk in stream:
            head.append(chunk)
            try:
                done, picked = reply_language(
                    "".join(head), voices.allowed, voices.current, voices.heard
                )
            except Exception:
                logger.warning("reply language not told", exc_info=True)
                done, picked = True, None
            if done:
                break
        else:
            try:
                _, picked = reply_language(
                    "".join(head),
                    voices.allowed,
                    voices.current,
                    voices.heard,
                    whole=True,
                )
            except Exception:
                logger.warning("reply language not told", exc_info=True)
                picked = None
        if picked is not None and picked != voices.current:
            try:
                # Made off the loop since the person spoke it: ready now.
                await voices.take(self, picked)
            except Exception:
                logger.warning("voice not changed to %s", picked, exc_info=True)

        async def whole() -> AsyncIterator[str]:
            for chunk in head:
                yield chunk
            async for chunk in stream:
                yield chunk

        # LiveKit's node reads the agent's voice before its first await, so
        # nothing between the choice above and this loop can change it.
        async for frame in Agent.default.tts_node(self, whole(), model_settings):
            yield frame


async def _add_search_tool(agent: Agent, knowledge: CallKnowledge, tool: Tool) -> None:
    """Give ``agent`` the search_knowledge ``tool`` once the knowledge access
    check says it uses the knowledge base, then turn on the rules that name
    it. Fails open: logged, the call goes on without the tool."""
    try:
        if await knowledge.searcher() is None:
            return
        await agent.update_tools([*agent.tools, tool])
        knowledge.search_on()
    except Exception as exc:
        logger.warning("knowledge: search tool not added (%s)", type(exc).__name__)


def call_knowledge(metadata: dict[str, Any]) -> CallKnowledge | None:
    """Start loading the call's knowledge base in the background, when the
    dispatch names an agent and its organization. Whether the agent and the
    workspace use documents is checked in the database by the load itself,
    which also marks the call (when the dispatch names it) as priced for them."""
    try:
        org_id = UUID(str(metadata["organization_id"]))
        agent_id = UUID(str(metadata["agent_id"]))
    except (KeyError, TypeError, ValueError):
        return None
    try:
        call_id: UUID | None = UUID(str(metadata["call_id"]))
    except (KeyError, TypeError, ValueError):
        call_id = None
    knowledge = CallKnowledge(org_id, agent_id, call_id)
    knowledge.start()
    return knowledge


def build_instructions(
    system_prompt: str | None,
    direction: str | None = None,
    *,
    language: str | None = None,
    other_party: str | None = None,
    clock: str | None = None,
    tool_names: Collection[str] | None = None,
    also: Sequence[str] = (),
    start: str | None = None,
) -> str:
    """The call's instructions (see :func:`hailhq.core.prompts.build_voice_instructions`).
    ``also``: the other languages the call follows the person into
    (``hailhq.voicebot.call_languages``), as codes; ``start``: the one of
    them the call opens in (its greeting's language), when it does.
    ``tool_names`` are the call's tools; None means every tool. The prompt
    never names a tool the call lacks: the model would write its name as
    text, and the voice would read it aloud."""
    # The language section goes before the privacy reminder, which stays
    # last. A call with no language runs English speech recognition.
    spoken = call_language_section(
        (
            SUPPORTED_LANGUAGES[language].name
            if language in SUPPORTED_LANGUAGES
            else SUPPORTED_LANGUAGES["en"].name
        ),
        [SUPPORTED_LANGUAGES[c].name for c in also if c in SUPPORTED_LANGUAGES],
        SUPPORTED_LANGUAGES[start].name if start in SUPPORTED_LANGUAGES else None,
    )
    tail = "\n\n".join(part for part in (other_party, clock, spoken) if part) or None
    return build_voice_instructions(
        system_prompt, direction, other_party=tail, tool_names=tool_names
    )


def _call_clock(metadata: dict[str, Any], inbound: bool) -> str | None:
    """The date and time section for this call (see
    :func:`hailhq.core.prompts.clock_section`). The business's number is the
    one dialed on an inbound call and the caller ID on an outbound one. A
    failure leaves the section out instead of failing the call."""
    caller, dialed = metadata.get("from_e164"), metadata.get("to_e164")
    if not inbound and metadata.get(CALL_META_FROM_POOL):
        caller = None  # a shared pool number, not the business's own
    return safe_clock_section(
        started_at=datetime.now(timezone.utc),
        inbound=inbound,
        # A conversation from the browser dials nothing: it names the number.
        business_number=metadata.get("business_e164")
        or (dialed if inbound else caller),
        other_number=caller if inbound else dialed,
    )


# The other-party lookup runs before the session starts, so a slow DB must
# not hold back the greeting.
_OTHER_PARTY_TIMEOUT_SECONDS = 1.0
# The member check's own share of that budget: a slow directory lookup must
# not use it all, or a member silently loses the setup steps.
_MEMBER_CHECK_SECONDS = 0.3


async def _line_number(session: Any, call_id: UUID) -> tuple[UUID, str] | None:
    """(organization id, number of the person on the line): the caller on an
    inbound call, the callee on an outbound one. None when either is
    missing."""
    row = (
        await session.execute(
            select(
                Call.organization_id,
                Call.direction,
                Call.from_e164,
                Call.to_e164,
            ).where(Call.id == call_id)
        )
    ).one_or_none()
    if row is None:
        return None
    organization_id, direction, from_e164, to_e164 = row
    number = from_e164 if direction == "inbound" else to_e164
    return (organization_id, number) if number else None


def instructions_direction(metadata: dict[str, Any]) -> str | None:
    """The direction the call's instructions are framed for: the call's own,
    except a sample's ``agent`` step, which Hail places but the agent
    answers like a call to the business (``hailhq.core.welcome_calls``)."""
    return prompt_direction(metadata)


async def party_on_line(
    call_id: UUID, metadata: dict[str, Any]
) -> tuple[DirectoryEntry | None, bool]:
    """:func:`line_party`, except on a sample of a new user's setup: the
    workspace's own member is on the line, playing a caller or hearing one,
    so the call treats them as a stranger (no name, no setup help). The same
    on a call from the browser: a member tests what a caller gets."""
    if sample_step(metadata) is not None or metadata.get("transport") == BROWSER:
        return None, False
    return await line_party(call_id)


async def line_party(call_id: UUID) -> tuple[DirectoryEntry | None, bool]:
    """Who is on the line: their directory entry when their number is in
    the org's directory, and whether they are a
    workspace member (their number is a member's profile number, which
    decides who hears setup steps).

    The lookup runs in its own task and the call waits for it at most
    ``_OTHER_PARTY_TIMEOUT_SECONDS``. Past that, the task is cancelled and
    left to close its session on its own: a session close against a dead
    database is shielded and can wait for long, and the call must not. The
    directory lookup stops early enough to leave the member check its own
    ``_MEMBER_CHECK_SECONDS``, on a fresh session when the directory lookup
    was cut off. A failure or a timeout gives no setup steps
    (a customer must never hear them; a member can retry the call), but
    keeps an entry already found (the name section and STT keyterms)."""
    found: dict[str, Any] = {}
    loop = asyncio.get_running_loop()
    lookup_deadline = loop.time() + _OTHER_PARTY_TIMEOUT_SECONDS - _MEMBER_CHECK_SECONDS

    async def look_up() -> None:
        try:
            async with session_scope() as session:
                async with asyncio.timeout_at(lookup_deadline):
                    line = await _line_number(session, call_id)
                    if line is None:
                        return
                    found["line"] = line
                    found["entry"] = await find_by_phone(session, *line)
                entry = found["entry"]
                if entry is not None and entry.source == "member":
                    found["member"] = True
                    return
                found["member"] = await has_member_phone(session, *line)
                return
        except Exception:
            # Only a directory lookup cut off by its deadline still gets the
            # member check; anything else is a failed lookup.
            cut_off = loop.time() >= lookup_deadline
            if "line" not in found or "entry" in found or not cut_off:
                raise
            logger.warning("call_id=%s directory lookup timed out", call_id)
        # The cut-off query may still hold that session's connection, so the
        # member check opens its own.
        async with session_scope() as session:
            found["member"] = await has_member_phone(session, *found["line"])

    task = asyncio.create_task(look_up(), name="line_party")
    try:
        done, _ = await asyncio.wait({task}, timeout=_OTHER_PARTY_TIMEOUT_SECONDS)
    except BaseException:
        task.cancel()
        raise
    if not done:
        task.cancel()
        task.add_done_callback(_ignore_result)
        logger.warning("call_id=%s other-party lookup timed out", call_id)
        return found.get("entry"), False
    if task.cancelled() or task.exception() is not None:
        logger.warning(
            "call_id=%s other-party lookup failed",
            call_id,
            exc_info=None if task.cancelled() else task.exception(),
        )
        return found.get("entry"), False
    return found.get("entry"), bool(found.get("member"))


def _ignore_result(task: asyncio.Task[Any]) -> None:
    """Retrieve a background task's outcome so asyncio does not log it."""
    if not task.cancelled():
        task.exception()


# Proactive AI disclosure, spoken by default as the first thing on every
# call, immediately after session.start(). Unlike VOICE_PREAMBLE (LLM
# instructions the model could ignore), this is a literal session.say() so
# it is a real, enforced disclosure, not a prompt hope. When the API
# resolved the requesting organization's display name, the line names it,
# 47 CFR 64.1200(b)(1) requires identifying the initiating business at the
# start of an artificial-voice call, otherwise it falls back to generic
# wording. The template (``hailhq.core.disclosure``) is set by workspace
# admins on the agent or in call settings and arrives in the server-built
# dispatch metadata as ``ai_disclosure_line``, never from
# body.system_prompt, body.first_message, or body.metadata. Callers can opt
# out per call or per agent via ``ai_disclosure: false`` (the API records
# the opt-out in the audit log; the responsibility for it is theirs), and
# the preamble still makes the agent identify as an AI when asked.
AI_DISCLOSURE_LINE = disclosure_text("outbound", None)


def disclosure_line(
    org_name: str | None,
    direction: str | None = None,
    template: str | None = None,
    language: str | None = None,
) -> str:
    """The exact disclosure to speak, named when the org name resolved."""
    return disclosure_text(
        "inbound" if direction == "inbound" else "outbound",
        org_name,
        template,
        language,
    )


def make_agent_hangup(
    ctx: JobContext,
    captured: dict[str, str | None],
    bridge_state: dict[str, Any] | None = None,
    call_id: UUID | None = None,
) -> Callable[[], Awaitable[None]]:
    """Build the hangup handle wired into the ``end_call`` agent tool.

    Stamps ``end_reason`` BEFORE ``ctx.shutdown()``: ``_on_session_close``
    (registered in ``entrypoint``) maps a bare ``job_shutdown`` reason to
    ``worker_shutdown``/``failed``, which would mis-record a deliberate,
    successful agent-initiated hangup. Status is left untouched (``None``)
    so ``on_call_end`` falls back to its ``"completed"`` default, matching
    a normal, callee-initiated hangup.

    Deletes the room, not just the job: ``ctx.shutdown()`` alone ends the
    agent while the SIP participant keeps hearing silence until they hang
    up themselves (docs.livekit.io/telephony/making-calls/outbound-calls,
    "Hang up"). Room deletion (:func:`_drop_call_room`: retried, then the
    room's phone legs removed) disconnects the phone leg; the resulting
    ``ROOM_DELETED`` disconnect is not mapped to a status override, so the stamped ``normal_hangup`` /
    default ``completed`` outcome is preserved. ``ctx.shutdown()`` still
    runs afterwards as the job release and the path to ``on_call_end``,
    also when the teardown failed.

    While a handover is connected the agent is muted and the two people are
    talking; ``end_call`` then does nothing, so a stray tool call cannot drop
    them. While the contact rings, ``bridge_state["ending"]`` is set before
    the delete so the disconnect handler and the shutdown path skip it.
    """

    async def _hangup() -> None:
        if bridge_state is not None and bridge_state.get("connected"):
            logger.info("end_call ignored: a handover is connected")
            return
        # During the time-limit goodbye the call ends as the limit.
        if bridge_state is None or not bridge_state.get("soft_cap_fired"):
            captured["end_reason"] = CallEndReason.NORMAL_HANGUP.value
        try:
            # Shared with the shutdown path, which joins it.
            await _drop_call_room(
                ctx, bridge_state if bridge_state is not None else {}, call_id
            )
        except Exception as exc:
            # The type only: an inbound room's name holds the caller's number.
            logger.error(
                "call_id=%s room teardown failed during agent hangup (%s)",
                call_id,
                type(exc).__name__,
            )
        ctx.shutdown(reason="agent_end_call")

    return _hangup


def make_agent_send_dtmf(
    ctx: JobContext, call_id: str
) -> Callable[[str], Awaitable[None]]:
    """Build the DTMF handle wired into the ``send_dtmf`` agent tool.

    One already-validated digit per call, ``core``'s tool owns the vocabulary
    (:data:`hailhq.core.agent_tools.send_dtmf.DTMF_CODES`) and the inter-digit
    pacing; this side owns only the transport, which is what keeps ``core``
    free of ``livekit`` imports.
    """

    async def _send_dtmf(digit: str) -> None:
        code = DTMF_CODES[digit]
        try:
            await ctx.room.local_participant.publish_dtmf(code=code, digit=digit)
        except Exception as exc:
            # The other side of the same diagnosis problem: without this, a
            # publish that throws is swallowed by the tool wrapper and the
            # call just goes quiet with no way to tell why.
            # No digit or code: together they can spell an account number.
            # The call id, never the room name: a room name can hold the
            # caller's phone number. The error's type only, and a plain error
            # raised in its place: its text may hold the key (as in
            # send_check_code), and the tool wrapper logs what it gets.
            logger.error(
                "call_id=%s publish_dtmf failed (%s)", call_id, type(exc).__name__
            )
            raise RuntimeError("publish_dtmf failed") from None
        # The call recording writes the key's tone (best effort, never raises).
        call_recording.note_dtmf(ctx.room, digit)

    return _send_dtmf


def human_identity(call_id: UUID, attempt: int = 1) -> str:
    """Room identity of the handover contact's SIP leg: one per dial, so a
    cancelled leg that rings on is never taken for a later dial's."""
    return f"human-{call_id}-{attempt}"


def is_handover_leg(identity: str, call_id: UUID) -> bool:
    """True for any handover dial's leg on this call."""
    return identity.startswith(f"human-{call_id}-")


def handover_leg_open(bridge_state: dict[str, Any]) -> bool:
    """True while a contact leg may be in the room or still ring: the
    current dial, a call flow forward ring's leg, or a ring leg in its own
    room (also one watched for a late pickup)."""
    return bool(
        bridge_state.get("human")
        or forward_leg_open(bridge_state)
        or ring_room_open(bridge_state)
    )


def contact_may_join(bridge_state: dict[str, Any]) -> bool:
    """True while a contact's phone may still reach the caller: the current
    dial, a call flow forward ring, or a ring room not closed yet. A closed
    ring room stays listed while it is watched for a late pickup or its
    delete is tried again, but it only hangs that leg up: it never brings
    anyone to the caller."""
    return bool(
        bridge_state.get("human")
        or forward_leg_open(bridge_state)
        or any(not room.closed for room in ring_rooms(bridge_state).values())
    )


async def _remove_or_end(
    ctx: JobContext, bridge_state: dict[str, Any], identity: str, call_id: UUID
) -> bool:
    """Hang up a contact leg; when that fails, end the call so the leg never
    stays on it. False when the call was ended."""
    if await _remove_handover_leg(ctx, identity, call_id):
        return True
    await _drop_call_room(ctx, bridge_state, call_id)
    ctx.shutdown(reason="handover_leg_stuck")
    return False


def set_agent_track_muted(ctx: JobContext, call_id: UUID, muted: bool) -> None:
    """Mute or unmute the agent's published audio for everyone in the room.

    Turning the session's audio output off silences new speech only: in
    livekit-agents 1.8.8 a sentence already playing goes on. Muting the
    track silences it within a fraction of a second, while that speech,
    and any tool it runs, finish unheard (its audio source still drains in
    real time).
    """
    for pub in ctx.room.local_participant.track_publications.values():
        track = pub.track
        if pub.kind != rtc.TrackKind.KIND_AUDIO or track is None:
            continue
        try:
            if muted:
                track.mute()
            else:
                track.unmute()
        except Exception:
            logger.exception(
                "call_id=%s could not set the agent track muted=%s", call_id, muted
            )


# How long job shutdown waits for a pending "answered" post before cancelling.
ANSWER_POST_SHUTDOWN_WAIT_SECONDS = 5.0


async def _report_answer(post: Awaitable[None], call_id: UUID) -> None:
    try:
        await post
    except asyncio.CancelledError:
        raise
    except Exception:
        logger.exception("call_id=%s handover answered post failed", call_id)


async def finish_answer_post(bridge_state: dict[str, Any], call_id: UUID) -> None:
    """At job shutdown, give a pending "answered" post a few seconds to land,
    then cancel it."""
    task = bridge_state.get("answer_task")
    if task is None or task.done():
        return
    await asyncio.wait({task}, timeout=ANSWER_POST_SHUTDOWN_WAIT_SECONDS)
    if not task.done():
        logger.warning("call_id=%s handover answered post cancelled", call_id)
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


def make_agent_bridge(
    ctx: JobContext,
    session: AgentSession,
    call_id: UUID,
    bridge_state: dict[str, Any],
    handover_seconds: int = 0,
    on_cap_fired: Callable[[], None] | None = None,
    watch: Callable[[str], Awaitable[bool]] | None = None,
    language: str | None = None,
    *,
    caller_e164: str | None = None,
    caller_pbx: bool = False,
    org_cfgs: dict | None = None,
    vad: Any = None,
    current_language: Callable[[], str | None] | None = None,
) -> Callable[[BridgeRoute], Awaitable[BridgeOutcome]]:
    """Build the bridge handle wired into the ``transfer_call`` agent tool.

    Dials the contact as ``human-{call_id}`` into a room of its own
    (:mod:`hailhq.voicebot.ring_room`) and waits for an answer; the caller
    hears ringback. A leg that picks up is moved into the caller's room
    (after the answer check, when the step has one), so a contact who picks
    up after the caller cancelled never hears the call. Expected dial failures come back as outcomes (the tool tells the
    caller the person could not pick up); only bugs raise. A plain forward:
    the agent keeps listening to the caller while it rings (the caller can
    ask to stop, see :func:`make_bridge_cancel`), stops listening and
    speaking when the phone picks up, and says nothing to the contact (they
    got a text and an email with the caller's number and reason while it
    rang).

    ``watch`` listens to the contact's leg once it is moved in (no answer
    check) and reports whether
    anyone there spoke within ``HANDOVER_SILENCE_SECONDS``. When nobody did
    (a mailbox that answers in silence), the leg is removed, the agent is
    unmuted and the outcome is ``no_answer``. Only after speech does the
    handover count as answered.

    ``bridge_state["human"]`` is set before dialing so
    :func:`handle_sip_disconnect` can tell the contact's leg from the
    caller's while it rings; ``bridge_state["connected"]`` flips on answer.
    Until then a contact who hangs up is reported by this handle, not by the
    disconnect handler. On answer the pending soft cap task (``bridge_state["soft_cap_task"]``)
    is cancelled and, when ``handover_seconds`` is above 0, replaced by a new
    one that counts from the answer: the handover call limit
    (``handover_max_duration_seconds``) takes over from ``max_duration_seconds``.

    Verified against livekit-api ``sip_service.py`` (``create_sip_participant``
    raises ``SipCallError`` with ``sip_status_code``; ``wait_until_answered``
    pins ``ringing_timeout`` and sizes the HTTP timeout from it).

    A call flow's handover ring (``route.answer_check`` set) rings for the
    step's ``ring_seconds`` and runs its answer check
    (:mod:`hailhq.voicebot.answer_check`) in the ring room instead of the
    silence watch: only a person who passes the check is moved into the
    caller's room.
    ``caller_e164``, ``org_cfgs`` and ``vad`` feed that check; the person
    is told when the call is recorded.
    """

    async def _bridge(route: BridgeRoute) -> BridgeOutcome:
        if bridge_state.get("human") or bridge_state.get("connected"):
            # Parallel tool calls or a retry while ringing: the contact leg's
            # identity is fixed, so a second dial would collide with the first.
            logger.info("call_id=%s handover already in progress", call_id)
            return BridgeOutcome("failed", None, 0)
        # Every contact leg rings in a room of its own, also one with no
        # answer check: a contact who picks up after the caller cancelled
        # never hears the call. The caller hears ringback meanwhile.
        audio = answer_check.LegAudio(ctx, call_id)
        recording = route.answer_check is not None and await is_recorded(call_id)
        if route.answer_check == "press_1":
            prompt, notice = answer_check.prompt_text(
                caller_e164, language, recording=recording, pbx=caller_pbx
            )
            if notice is not None:
                audio.prepare(notice, language)
            audio.prepare(prompt, language)
        try:
            await audio.start_ringback()
            return await _dial(route, audio, recording)
        finally:
            await audio.aclose()

    async def _passes(route: BridgeRoute, ring: RingRoom, recording: bool) -> bool:
        """The call flow's answer check on a leg that picked up in its ring
        room."""
        identity = ring.identity
        if route.answer_check == "detect":
            verdict = await answer_check.detect(
                ring.room, call_id, identity, org_cfgs=org_cfgs, language=language
            )
            if verdict == "machine":
                return False
            if verdict == "no_verdict" and vad is not None:
                return await contact_speaks(
                    ring.room, identity, vad, HANDOVER_SILENCE_SECONDS
                )
            return True
        return await answer_check.press_1(
            ring.room,
            ring,
            identity,
            caller_e164=caller_e164,
            language=language,
            recording=recording,
            pbx=caller_pbx,
            vad=vad,
        )

    async def _dial(
        route: BridgeRoute,
        audio: answer_check.LegAudio,
        recording: bool,
    ) -> BridgeOutcome:
        bridge_state["attempt"] = bridge_state.get("attempt", 0) + 1
        identity = human_identity(call_id, bridge_state["attempt"])
        bridge_state["human"] = identity
        bridge_state.pop("cancelled", None)
        ring = RingRoom(
            ctx,
            call_id,
            identity,
            voice=audio,
            legs=bridge_state.get("legs"),
            state=bridge_state,
        )
        final = False
        try:
            try:
                # Joined first: the prompt plays the moment the phone picks up.
                await ring.connect()
            except Exception as exc:
                logger.warning(
                    "call_id=%s ring room refused (%s)", call_id, type(exc).__name__
                )
                bridge_state["human"] = None
                # A stop asked for while it joined still reads as one.
                cancelled = bridge_state.pop("cancelled", False)
                return BridgeOutcome("cancelled" if cancelled else "failed", None, 0)
            outcome = await _ring(route, identity, ring, recording)
            # A final SIP answer: the leg never picks up later.
            final = outcome.sip_status is not None
            return outcome
        finally:
            # Not moved into the call: hung up with its room. One that may
            # still ring is watched for a late pickup.
            await ring.close(0 if final else LATE_LEG_WATCH_SECONDS)

    async def _ring(
        route: BridgeRoute,
        identity: str,
        ring: RingRoom,
        recording: bool,
    ) -> BridgeOutcome:
        """Dial ``identity`` into ``ring``'s room and connect it: moved into
        the caller's room at pickup, or once it passed the answer check."""
        voice = ring.voice
        started = time.monotonic()

        def _ring_ms() -> int:
            return int((time.monotonic() - started) * 1000)

        def _gone(
            outcome: str, code: int | None = None, *, stuck: bool = False
        ) -> BridgeOutcome:
            bridge_state["human"] = None
            bridge_state.pop("picked_up", None)
            # A dial that ends after the caller asked to stop ended because
            # of it, whatever the error, except a leg that could not be
            # dropped: that stays "failed" so the event shows it.
            if bridge_state.pop("cancelled", False) and not stuck:
                outcome = "cancelled"
            return BridgeOutcome(outcome, code, _ring_ms())  # type: ignore[arg-type]

        native_limit = handover_call_backstop(
            handover_seconds,
            int(route.ring_seconds or HANDOVER_RING_SECONDS)
            # A leg with an answer check waits for the key press after pickup.
            + (ANSWER_WAIT_SECONDS if route.answer_check is not None else 0),
        )
        request = CreateSIPParticipantRequest(
            sip_trunk_id=route.trunk_id,
            sip_call_to=route.to_e164,
            sip_number=route.from_e164,
            room_name=ring.name,
            participant_identity=identity,
            participant_name=route.name,
            participant_attributes={
                **sip_legs.allowed_attributes(handover_seconds, route.max_seconds),
                **(
                    {sip_legs.ANSWER_CHECKED_ATTRIBUTE: "1"}
                    if route.answer_check is not None
                    else {}
                ),
            },
            headers=route.headers or {},
            wait_until_answered=True,
            ringing_timeout=Duration(
                seconds=int(route.ring_seconds or HANDOVER_RING_SECONDS)
            ),
            # A ring room leg's dial tone would not reach the caller: the
            # bridge plays its own ringback.
            play_dialtone=False,
            max_call_duration=(
                Duration(seconds=native_limit) if native_limit is not None else None
            ),
        )
        country = country_of(route.to_e164) if route.to_e164.startswith("+") else None
        if country:
            # Upper case: LiveKit refuses a lower case country.
            request.destination.CopyFrom(Destination(country=country.upper()))
        if bridge_state.get("cancelled"):
            # The caller asked to stop while the ring room was joined.
            logger.info("call_id=%s handover cancelled before the dial", call_id)
            return _gone("no_answer")
        if ring.closed or bridge_state.get("ending"):
            # The call ended while the ring room was joined: a leg dialed
            # now would ring in a room nobody closes.
            logger.info("call_id=%s call ended before the dial", call_id)
            return _gone("no_answer")
        ring.dialed = True
        dial = asyncio.ensure_future(ctx.api.sip.create_sip_participant(request))
        bridge_state["dial_task"] = dial
        cancels = asyncio.current_task().cancelling()
        try:
            await dial
        except asyncio.CancelledError:
            # A cancel of this task also cancels the dial it awaits: check
            # the task itself (cancelling() went up), not only the dial.
            if (
                asyncio.current_task().cancelling() > cancels
                or not dial.cancelled()
                or not bridge_state.get("cancelled")
            ):
                raise  # this task itself was cancelled, not just the dial
            logger.info("call_id=%s handover dial cancelled", call_id)
            return _gone("no_answer")
        except SipCallError as exc:
            code = exc.sip_status_code
            outcome = sip_outcome(code)
            logger.info(
                "call_id=%s handover dial ended: %s (sip %s)", call_id, outcome, code
            )
            return _gone(outcome, code)
        except asyncio.TimeoutError:
            logger.info("call_id=%s handover dial timed out", call_id)
            return _gone("no_answer")
        except Exception as exc:
            # The type only: a dial error can echo the number it dialed.
            logger.error(
                "call_id=%s handover dial failed (%s)", call_id, type(exc).__name__
            )
            return _gone("failed")
        finally:
            bridge_state.pop("dial_task", None)

        ring_ms = _ring_ms()
        # Picked up: the two people hear each other now. The agent stops
        # listening and speaking; every outcome short of connected undoes it.
        bridge_state["picked_up"] = True
        session.input.set_audio_enabled(False)
        # A sentence for the caller may be playing (they spoke while it
        # rang). The track mute silences it for the contact; the output
        # toggle alone does not. Not muted: the reply to a caller who asked
        # to stop (they get the call back below) and a soft cap announcing
        # to both people.
        if not bridge_state.get("cancelled") and not bridge_state.get("soft_cap_fired"):
            set_agent_track_muted(ctx, call_id, True)
        session.output.set_audio_enabled(False)

        def _unmute() -> None:
            session.input.set_audio_enabled(True)
            session.output.set_audio_enabled(True)
            set_agent_track_muted(ctx, call_id, False)

        async def _give_back(outcome: str) -> BridgeOutcome:
            if ring.moved:
                stuck = not await _remove_or_end(ctx, bridge_state, identity, call_id)
            else:
                # Still in its ring room: hung up with it.
                stuck = not await ring.close()
            if stuck:
                outcome = "failed"
            _unmute()
            return _gone(outcome, stuck=stuck)

        if bridge_state.get("cancelled"):
            # The caller asked to stop just as the phone picked up.
            logger.info("call_id=%s handover cancelled at pickup", call_id)
            return await _give_back("cancelled")
        spoke = True
        if route.answer_check is not None:
            try:
                spoke = await _passes(route, ring, recording)
            except Exception:
                logger.exception("call_id=%s handover answer check failed", call_id)
                spoke = False
        if not ring.joined():
            # The contact hung up before speaking; the disconnect handler
            # ignores a leg that never connected.
            logger.info("call_id=%s handover contact left before connecting", call_id)
            _unmute()
            return _gone("no_answer")
        if not spoke:
            logger.info("call_id=%s handover contact line silent, dropping", call_id)
            return await _give_back("no_answer")
        # Passed, or no check: moved into the caller's room, where both hear
        # each other.
        if route.answer_check == "detect" and recording:
            await answer_check.notice_to_leg(ring, identity, language)
        await voice.stop_ringback()
        if bridge_state.get("ending") or not await ring.move():
            logger.warning("call_id=%s handover leg not joined", call_id)
            return await _give_back("failed")
        if route.answer_check is None and watch is not None:
            # No answer check: a mailbox that answers in silence is found
            # by listening in the call.
            try:
                spoke = await watch(identity)
            except Exception:
                logger.exception("call_id=%s handover silence check failed", call_id)
            if identity not in ctx.room.remote_participants:
                logger.info(
                    "call_id=%s handover contact left before connecting", call_id
                )
                _unmute()
                return _gone("no_answer")
            if not spoke:
                logger.info(
                    "call_id=%s handover contact line silent, dropping", call_id
                )
                return await _give_back("no_answer")
        # Connected, but a leg that hangs up within HANDOVER_SETTLE_SECONDS
        # was a recording: the disconnect handler leaves it to this handle.
        bridge_state["connected"] = True
        bridge_state["settling"] = True
        left = asyncio.Event()

        def _on_leave(participant: rtc.RemoteParticipant) -> None:
            if participant.identity == identity:
                left.set()

        ctx.room.on("participant_disconnected", _on_leave)
        try:
            if identity in ctx.room.remote_participants:
                await asyncio.wait_for(left.wait(), HANDOVER_SETTLE_SECONDS)
        except TimeoutError:
            pass
        finally:
            ctx.room.off("participant_disconnected", _on_leave)
            bridge_state.pop("settling", None)
        if bridge_state.get("ending"):
            # The caller hung up meanwhile; the call is ending.
            bridge_state["connected"] = False
            return _gone("no_answer")
        if identity not in ctx.room.remote_participants:
            logger.info("call_id=%s handover leg hung up at once", call_id)
            bridge_state["connected"] = False
            _unmute()
            return _gone("no_answer")
        # Settled: a person. The soft cap no longer waits on the check.
        bridge_state.pop("picked_up", None)
        logger.info("call_id=%s handover answered after %d ms", call_id, ring_ms)
        # The contact answered: max_duration_seconds no longer applies. The
        # handover limit counts from now. A cap that already fired
        # (announcing now) is left to finish.
        soft_cap = bridge_state.pop("soft_cap_task", None)
        if not bridge_state.get("soft_cap_fired"):
            if soft_cap is not None and not soft_cap.done():
                soft_cap.cancel()
                await asyncio.gather(soft_cap, return_exceptions=True)
            # Armed even when the call had no cap of its own: the balance
            # cap (route.max_seconds) must always apply.
            limit = handover_seconds
            if route.max_seconds:
                # The balance pays for no more than this.
                limit = (
                    min(limit, route.max_seconds) if limit > 0 else route.max_seconds
                )
            if limit > 0:
                bridge_state["soft_cap_task"] = asyncio.create_task(
                    soft_cap_announce_and_hangup(
                        ctx,
                        session,
                        call_id,
                        limit,
                        on_fire=on_cap_fired,
                        bridge_state=bridge_state,
                        language=language,
                        # The caller hears it in the language the agent's
                        # voice speaks now.
                        current_language=current_language,
                    )
                )
        if route.on_answered is not None:
            # The sweepers lift the time limit only once the "answered" event
            # exists. Runs in the background (the post retries for about a
            # minute, see transfer_call._post_answered); the task is held in
            # bridge_state and awaited briefly at job shutdown.
            try:
                post = route.on_answered(ring_ms)
            except Exception:
                logger.exception("call_id=%s handover answered hook failed", call_id)
            else:
                bridge_state["answer_task"] = asyncio.create_task(
                    _report_answer(post, call_id)
                )
        return BridgeOutcome("answered", None, ring_ms)

    return _bridge


# How long after a cancel the bridge keeps watching for a ringing leg that
# could not be removed: past the longest ring (a call flow step's maximum),
# so a late pickup is caught.
LATE_LEG_WATCH_SECONDS = max(HANDOVER_RING_SECONDS, RING_SECONDS[1]) + 10


def make_bridge_cancel(
    ctx: JobContext, call_id: UUID, bridge_state: dict[str, Any]
) -> Callable[[], Awaitable[bool]]:
    """Build the ``cancel_transfer`` tool's handle: stop a handover dial that
    is still ringing. True when a ring was stopped.

    The pending dial request is cancelled, and the bridge reports
    ``cancelled``. The contact's leg rings in its own room, so it never
    hears the call: the dial's end hangs it up with that room, and a leg
    that picks up after the cancel is hung up there too. A pickup that races
    the cancel is dropped by the bridge. Each dial has its own identity, so
    a new dial may start meanwhile.
    """

    async def _cancel() -> bool:
        identity = bridge_state.get("human")
        dial = bridge_state.get("dial_task")
        ring = ring_rooms(bridge_state).get(identity) if identity else None
        if dial is None and ring is not None and not ring.dialed:
            # Still joining its ring room: the dial never starts.
            bridge_state["cancelled"] = True
            logger.info("call_id=%s handover cancel requested", call_id)
            return True
        if not identity or dial is None or bridge_state.get("connected"):
            return False
        bridge_state["cancelled"] = True
        # Before the first await: a stop cut short still ends the dial.
        dial.cancel()
        logger.info("call_id=%s handover cancel requested", call_id)
        # The leg rings in its own room: the dial's end hangs it up with the
        # room, and watches for a late pickup there.
        return True

    return _cancel


async def _contact_spoke(ctx: JobContext, session: AgentSession, identity: str) -> bool:
    """The bridge's silence check; True (connect) without a VAD."""
    if session.vad is None:
        return True
    return await contact_speaks(
        ctx.room, identity, session.vad, HANDOVER_SILENCE_SECONDS
    )


async def _prompt_agent(
    session: AgentSession, bridge_state: dict[str, Any], text: str
) -> None:
    """Have the agent speak about something that happened after its tool
    returned (a handover dial that ended). Nothing when the call is ending."""
    if bridge_state.get("ending"):
        return
    session.generate_reply(instructions=text)


def without_trial_extend(tools: list, metadata: dict[str, Any]) -> list:
    """A free trial call, a test run call or a free talk from the browser
    keeps its length: no extend_call (the extend route refuses it too)."""
    if not (
        metadata.get(CALL_TRIAL_META)
        or metadata.get(SAMPLE_STEP_META)
        or is_free_talk(metadata.get("transport") or "phone", metadata)
    ):
        return tools
    return [t for t in tools if t.info.name != extend_call.NAME]


async def build_tools_safely(
    metadata: dict[str, Any],
    call_id: UUID,
    hangup: Callable[[], Awaitable[None]],
    send_dtmf: Callable[[str], Awaitable[None]],
    bridge: Callable[[BridgeRoute], Awaitable[BridgeOutcome]] | None = None,
    spoke_since: Callable[[float], bool] | None = None,
    cancel_bridge: Callable[[], Awaitable[bool]] | None = None,
    prompt: Callable[[str], Awaitable[None]] | None = None,
    hold: Callable[[], Awaitable[None]] | None = None,
    time_limit: CallLimit | None = None,
    search_knowledge: Callable[[list[str]], Awaitable[str]] | None = None,
    can_speak: Callable[[], bool] | None = None,
) -> tuple[list, AgentApiClient | None]:
    """Build this call's agent tools, degrading to the tools every call
    keeps on any failure.

    A tool-layer startup failure (e.g. a DB rollback on a dead connection
    inside ``build_agent_tools``) must never kill the call: it degrades
    rather than let the exception escape ``entrypoint()`` and abort the
    session. The every-call tools stay, so the call can still hang up.
    """
    try:
        return await build_agent_tools(
            metadata,
            call_id=call_id,
            hangup=hangup,
            send_dtmf=send_dtmf,
            bridge=bridge,
            spoke_since=spoke_since,
            cancel_bridge=cancel_bridge,
            prompt=prompt,
            hold=hold,
            time_limit=time_limit,
            search_knowledge=search_knowledge,
            can_speak=can_speak,
        )
    except Exception:
        logger.exception(
            "call_id=%s build_agent_tools failed; continuing with every-call tools",
            call_id,
        )
        # Every-call tools that need no database or API (ToolSpec.needs).
        try:
            tools = every_call_tools(
                metadata,
                call_id=call_id,
                hangup=hangup,
                send_dtmf=send_dtmf,
                spoke_since=spoke_since,
                hold=hold,
                search_knowledge=search_knowledge,
                can_speak=can_speak,
            )
        except Exception:
            logger.exception("call_id=%s every-call tools fallback failed", call_id)
            tools = []
        return tools, None


# Spoken opening when the caller supplied no ``first_message``. A real LLM
# turn, mirroring the IVR branch's reasoning: ``session.say`` is TTS-only,
# so without this a call with no ``first_message`` opened in dead air,
# nothing spoken beyond the disclosure and no LLM turn until the callee
# spoke first. The AMD pickup transcript, when there is one, lets the model
# react to how the call was answered ("Joe's Pizza, good evening") instead
# of talking past it; after pickup silence (AMD's no-speech
# threshold) the transcript is empty and the model introduces itself cold.
_OPENING_BASE = (
    "The call was just answered. Open the conversation: briefly greet the "
    "person and say why you are calling, following your instructions, then "
    "give them room to respond."
)


def opening_instructions(
    pickup_transcript: str | None, *, already_introduced: bool = False
) -> str:
    """The prompt for the generated opening turn (no caller ``first_message``)."""
    base = (
        "The spoken introduction has already identified you and who you represent. "
        "Continue directly with the reason for calling, following your instructions, "
        "then give them room to respond. Do not greet or introduce yourself again."
        if already_introduced
        else _OPENING_BASE
    )
    heard = (pickup_transcript or "").strip()
    if heard:
        return (
            f'{base} They answered the phone saying: "{heard}", '
            "respond to that naturally."
        )
    return f"{base} They have not said anything yet."


# The fit and its checks run side by side while the phone rings, short
# calls to Hail's model under this one deadline. The greeting does not wait
# for them: their result is used only when it is ready at pickup. The
# answering machine path, which makes the opening audio after the answer,
# waits for them only until the detection's verdict.
# Shorter than one model's own time limit in the house chain, so only the
# first model that answers counts: a later one would be too late for the
# pickup.
GREETING_FIT_SECONDS = 6.0
# A longer line, or one with more clauses, is said as written: the code
# checks stay a few milliseconds on the call's opening path.
FIT_LINE_MAX_CHARS = 2000
FIT_LINE_MAX_CLAUSES = 64
# The most opening clauses the model may choose from (one check starts for
# each), and the most text it may leave out: a greeting and an introduction
# said again are short ("Hello!", "thanks for calling Acme,", "I'm its AI
# assistant.").
FIT_MAX_CLAUSES = 4
# The most words a fit may leave out of the first clause when a greeting
# runs into it with no mark after it ("Hi this is Sam", "Good morning Mrs.
# Lee,"): a greeting is a few words.
FIT_MAX_WORDS = 3
FIT_CUT_MAX_CHARS = 200


async def _no_tools(call: Any) -> tuple[str, bool]:
    return "", False


async def fit_first_message(
    first_message: str, disclosure: str, built_in: bool, call_id: Any = None
) -> str | None:
    """The ``first_message`` as it is said right after the AI ``disclosure``,
    so the call opens with one greeting and one introduction, or None to say
    the line as written.

    Hail's own model decides what goes, never code that matches words:
    callers speak many languages, and only a model can tell "this is Acme's
    AI assistant" (said again) from "this is not Acme" or "I'm the billing
    assistant" (new). Two independent calls, neither of which can change a
    word of the line:

    1. The fit (``greeting_fit_instructions``) gets the line's opening
       clauses (:func:`opening_clauses`) and names how many of them go, or,
       for a greeting with no mark after it, how many first words of the
       first clause go (:func:`opening_words`).
    2. The check (``greeting_cut_check_instructions``) gets, in a fresh
       chat, only the introduction, the text that would go and the text
       that would stay, and must answer that the text that goes only
       repeats the introduction, quoting nothing new, and that the rest
       still makes sense (:func:`cut_only_repeats`). One check for each cut the fit may name
       starts with the fit, so the answer takes one model round trip; the
       one for the cut the fit names decides, the others are cancelled.

    Code keeps the structural rules (:func:`fit_cut`): whole clauses from
    the start of the opening sentence or a few words from the start of the
    first clause, never the line's last clause or a whole clause by words,
    never a digit, size limits. What is said is the line's own text from the first
    clause kept. Both calls share ``GREETING_FIT_SECONDS``. A model that is
    slow, fails, or answers anything else leaves the line as written. A
    customer's model never sees the line: it would go to a model they did
    not choose. The texts go in as JSON data, the models have no tools, and
    logs hold no text of the line."""
    try:
        return await asyncio.wait_for(
            _fit_and_check(first_message.strip(), disclosure, built_in, call_id),
            timeout=GREETING_FIT_SECONDS,
        )
    except Exception as exc:
        # By type only: a provider error can quote the request.
        logger.warning(
            "call_id=%s greeting fit failed, saying the line as written: %s",
            call_id,
            type(exc).__name__,
        )
        return None


async def _fit_and_check(
    line: str, disclosure: str, built_in: bool, call_id: Any
) -> str | None:
    spans, offered = opening_clauses(line)
    words, offered_words = opening_words(line, spans)
    if not offered and not offered_words:
        return None

    def check(cut: tuple[str, str]) -> asyncio.Task[dict[str, Any] | None]:
        task = asyncio.create_task(
            _ask_house_model(
                greeting_cut_check_instructions(),
                {"introduction": disclosure, "left_out": cut[0], "kept": cut[1]},
                f"call_id={call_id} greeting fit check",
            )
        )
        # A check that is not used may fail unseen: no warning for it.
        task.add_done_callback(lambda done: done.cancelled() or done.exception())
        return task

    # The check of each clause cut the fit may name starts with the fit, so
    # the answer takes one model round trip, not two, and is more often
    # ready at pickup. A cut of words inside the first clause (a greeting
    # with no mark after it) is rarer: its check starts once the fit names
    # it. Each check sees only the introduction and its own cut of the line,
    # never the fit's answer.
    checks: dict[int, asyncio.Task[dict[str, Any] | None]] = {}
    for n in range(1, offered + 1):
        cut = fit_cut(line, n)
        if cut is not None:
            checks[n] = check(cut)
    word_check: asyncio.Task[dict[str, Any] | None] | None = None
    try:
        fit = await _ask_house_model(
            greeting_fit_instructions(built_in),
            {
                "introduction": disclosure,
                "opening_line": line,
                "clauses": [line[a:b] for a, b in spans[:offered]],
                "first_words": [line[a:b] for a, b in words[:offered_words]],
            },
            f"call_id={call_id} greeting fit",
        )
        # The field that does not apply may be missing or null: 0.
        drop = (fit.get("drop") or 0) if fit else None
        word_count = (fit.get("words") or 0) if fit else None
        cut = fit_cut(line, drop, word_count)
        if cut is None:
            logger.info(
                "call_id=%s greeting fit: nothing left out, saying the line as written",
                call_id,
            )
            return None
        if drop:
            answer = await checks[drop]
        else:
            word_check = check(cut)
            answer = await word_check
    finally:
        for task in [*checks.values(), word_check]:
            if task is not None:
                task.cancel()
    if not cut_only_repeats(answer):
        logger.info(
            "call_id=%s greeting fit: the check kept the %d opening clauses and "
            "%d words, saying the line as written",
            call_id,
            drop,
            word_count,
        )
        return None
    logger.info(
        "call_id=%s greeting fit: %d opening clauses and %d words left out",
        call_id,
        drop,
        word_count,
    )
    return cut[1]


async def _ask_house_model(
    instructions: str, data: dict[str, Any], log_label: str
) -> dict[str, Any] | None:
    """The JSON object Hail's model answers to ``data``, which goes in its
    own message as JSON, never inside the instructions. A fresh chat and a
    fresh model client for each question: ``run_chat`` closes its client."""
    text = await run_chat(
        build_llm(None, None),
        [
            {"role": "system", "content": instructions},
            {"role": "user", "content": json.dumps(data, ensure_ascii=False)},
        ],
        [],
        _no_tools,
        max_rounds=1,
        log_label=log_label,
    )
    return json_object(text)


def json_object(text: str) -> dict[str, Any] | None:
    """The JSON object in a model's answer, or None. A model may put it in a
    code fence: it is read from the first "{" to the last "}"."""
    start, end = text.find("{"), text.rfind("}")
    if start < 0 or end < start:
        return None
    try:
        value = json.loads(text[start : end + 1])
    except ValueError:
        return None
    return value if isinstance(value, dict) else None


def cut_only_repeats(check: dict[str, Any] | None) -> bool:
    """Whether the check's answer lets the cut go ahead: ``only_repeats`` is
    exactly true and ``quote_of_anything_new`` is an empty string. Any other
    answer, a missing field or a wrong type keeps the line as written."""
    if not check:
        return False
    quote = check.get("quote_of_anything_new")
    return (
        check.get("only_repeats") is True
        and isinstance(quote, str)
        and not quote.strip()
    )


# Where one clause of a line ends: a clause mark then a space, or a
# Chinese or Japanese mark (no space follows those). A mark inside a word or
# a number ("3.5", "a,b") is not an end, nor is the full stop of a title
# ("Mrs. Lee", see :func:`_holds_together`).
_CLAUSE_END = re.compile(r"(?<=[,;:.!?،؛؟।\u037e])\s+|(?<=[，、；：。！？])")
# Marks at the edges of a clause.
_EDGE_MARKS = ",;:.!?،؛؟।\u037e，、；：。！？ \t\n"
# How a sentence ends, in any script. Greek asks with ";".
_SENTENCE_MARKS = (".", "!", "?", "。", "！", "？", "؟", "।", "\u037e", ";")
_DIGIT = re.compile(r"\d")
_WORD_RUN = re.compile(r"\S+")


def _holds_together(text: str, mark: int) -> bool:
    """Whether the full stop at ``text[mark]`` belongs to a title ("Mrs.
    Lee", "St. Louis"), so it ends no clause. A single capital ("J. Smith",
    "Plan A. Your order") does end one: taken for an initial, it could hide a
    sentence end, and a split there only leaves more of the line said."""
    if text[mark] != ".":
        return False
    start = mark
    while start and text[start - 1].isalnum():
        start -= 1
    return text[start:mark].casefold() in _TITLES


def _clause_spans(text: str) -> list[tuple[int, int]]:
    """Where each clause of ``text`` starts and ends, empty ones left out."""
    spans: list[tuple[int, int]] = []
    start = 0
    for end in _CLAUSE_END.finditer(text):
        if _holds_together(text, end.start() - 1):
            continue
        spans.append((start, end.start()))
        start = end.end()
    spans.append((start, len(text)))
    return [(a, b) for a, b in spans if text[a:b].strip(_EDGE_MARKS)]


def opening_clauses(line: str) -> tuple[list[tuple[int, int]], int]:
    """The clauses of ``line`` and how many of them, from its start, a fit
    may leave out: those of its opening sentence, up to the first one with
    a digit, never the line's last clause, at most ``FIT_MAX_CLAUSES``. A
    first sentence of one clause ("Good afternoon.", "Hello!") does not end
    the opening: the sentence after it counts too, so a greeting said on its
    own and the introduction after it can both go. None (0) over the size
    limits."""
    if len(line) > FIT_LINE_MAX_CHARS:
        return [], 0
    spans = _clause_spans(line)
    if len(spans) > FIT_LINE_MAX_CLAUSES:
        return [], 0
    clauses = [line[a:b] for a, b in spans]
    ends = [i for i, c in enumerate(clauses) if c.rstrip().endswith(_SENTENCE_MARKS)]
    if ends[:1] == [0]:
        ends = ends[1:]
    offered = min(ends[0] + 1 if ends else len(spans), len(spans) - 1, FIT_MAX_CLAUSES)
    for i, clause in enumerate(clauses[:offered]):
        if _DIGIT.search(clause):
            return spans, i
    return spans, max(offered, 0)


def opening_words(
    line: str, spans: list[tuple[int, int]]
) -> tuple[list[tuple[int, int]], int]:
    """The words of the first of ``spans`` (the clauses of ``line``) and how
    many of them, from its start, a fit may leave out on their own: at most
    ``FIT_MAX_WORDS``, never the whole clause, none from the first word with
    a digit. A word is what spaces separate (a phrase, in Thai). A script
    written without spaces (Chinese, Japanese) gives one word, so none."""
    if not spans:
        return [], 0
    a, b = spans[0]
    words = [(a + m.start(), a + m.end()) for m in _WORD_RUN.finditer(line[a:b])]
    offered = min(len(words) - 1, FIT_MAX_WORDS)
    for i, (start, end) in enumerate(words[:offered]):
        if _DIGIT.search(line[start:end]):
            return words, i
    return words, max(offered, 0)


def fit_cut(line: str, drop: Any, words: Any = 0) -> tuple[str, str] | None:
    """The text left out of ``line`` and the text said, when its first
    ``drop`` clauses go, or else its first ``words`` words, or None when
    that breaks a rule: one of the two is 0 and the other a whole number
    from 1 to what :func:`opening_clauses` or :func:`opening_words` offers,
    and the text left out holds no digit and at most ``FIT_CUT_MAX_CHARS``
    characters. The text said is always the line's own (:func:`_spoken`)."""
    if type(drop) is not int or type(words) is not int:
        return None
    spans, offered = opening_clauses(line)
    if drop and not words and 0 < drop <= offered:
        start = spans[drop][0]
    else:
        word_spans, offered_words = opening_words(line, spans)
        if drop or not 0 < words <= offered_words:
            return None
        start = word_spans[words][0]
    left_out = line[:start].strip()
    if len(left_out) > FIT_CUT_MAX_CHARS or _DIGIT.search(left_out):
        return None
    return left_out, _spoken(line, start)


def _spoken(line: str, start: int) -> str:
    """The ``line`` from ``start``, as written. Said after the
    introduction's full stop, it starts a new sentence: its first letter is
    capitalized when the line's was, unless that word has a capital inside
    it ("iPhone")."""
    text = line[start:].lstrip()
    first_word = text.split(maxsplit=1)[0]
    if (
        text[0].islower()
        and line[0].isupper()
        and first_word[1:] == first_word[1:].lower()
    ):
        text = text[0].upper() + text[1:]
    return text


# A sentence end followed by the next sentence. Chinese and Japanese marks
# take no space after them.
_SENTENCE_END = re.compile(r"(\w*)(?:[.!?؟।\u037e]\s+|[。！？]\s*)(?=\S)")
# How a greeting's last sentence ends. Greek asks with ";".
_QUESTION_ENDS = ("?", "？", "؟", ";", "\u037e")
_STATEMENT_ENDS = (".", "!", "。", "！", "।")
# Words whose "." does not end a sentence: "Mrs. Smith", "Prof. Lee".
_TITLES = frozenset(
    {
        "dr",
        "mr",
        "mrs",
        "ms",
        "mx",
        "prof",
        "st",
        "jr",
        "sr",
        "mt",
        "rev",
        "hon",
        "sra",
        "srta",
        "dra",
        "fr",
        "hr",
        "mme",
        "mlle",
        "sig",
        "dott",
    }
)


def _first_sentence_end(message: str) -> re.Match[str] | None:
    for match in _SENTENCE_END.finditer(message):
        word = match.group(1)
        if match.group(0)[len(word)] == "." and (
            word.lower() in _TITLES or (len(word) == 1 and word.isupper())
        ):
            continue
        return match
    return None


def greeting_with_ai_line(first_message: str, ai_line: str) -> str:
    """The agent's greeting with the short AI line after its first sentence:
    "Hey, this is Joker! I'm an AI answering for Acme. Want to hear a joke?"
    A one-sentence greeting gets the line at its end, or at its start when
    it is a question, so the question stays last."""
    message = first_message.strip()
    match = _first_sentence_end(message)
    if match is None:
        if message.endswith(_QUESTION_ENDS):
            return f"{ai_line} {message}"
        end = "" if message.endswith(_STATEMENT_ENDS) else "."
        return f"{message}{end} {ai_line}"
    end = match.start() + len(match.group(1)) + 1
    head, tail = message[:end], message[match.end() :]
    return f"{head} {ai_line} {tail}"


def own_classifier(
    built: tuple[LLM | None, list[LLM]],
    conversation: Any,
    instead: Callable[[], tuple[LLM | None, list[LLM]]] | None = None,
) -> tuple[LLM | None, list[LLM]]:
    """``build_classifier``'s result, or ``instead`` (no classifier when not
    given) when it is the call's own conversation model (a per-call LLM, or
    an org LLM without fallback): that model may reject the forced tool the
    check uses. Applied to AMD's classifier too, which is the conversation
    model in those cases."""
    llm, owned = built
    if llm is not conversation:
        return llm, owned
    return instead() if instead is not None else (None, owned)


def build_hold_classifier(
    session: Any,
    *,
    org_cfgs: dict[str, Any] | None = None,
    llm_override: bool = False,
) -> tuple[LLM | None, list[LLM]]:
    """The hold check's own classifier and the clients to close. On a call
    with the customer's own model (a per-call LLM, or an org LLM without
    fallback), the house checkers: that model may reject the forced tool
    the check uses, and with none the hold would end on any word. None when
    no house checker has a model and a key."""
    return own_classifier(
        build_classifier(session, org_cfgs=org_cfgs, llm_override=llm_override),
        session.llm,
        instead=house_classifier,
    )


class HoldClassifier:
    """The hold check's classifier: AMD's when the call ran AMD, else one of
    its own (inbound calls, skipped AMD), built on first use. ``owned`` are
    the clients to close at shutdown."""

    def __init__(
        self,
        amd: Callable[[], LLM | None],
        build: Callable[[], tuple[LLM | None, list[LLM]]],
        *,
        call_id: UUID | None = None,
    ) -> None:
        self._amd = amd
        self._build = build
        self._call_id = call_id
        self._built = False
        self._failures = 0
        self._llm: LLM | None = None
        self.owned: list[LLM] = []

    def __call__(self) -> LLM | None:
        if (llm := self._amd()) is not None:
            return llm
        # Built once; a failed build is tried once more on the next use.
        if not self._built and self._failures < 2:
            try:
                self._llm, self.owned = self._build()
                self._built = True
            except Exception:
                self._failures += 1
                logger.exception(
                    "call_id=%s hold classifier unavailable", self._call_id
                )
        return self._llm


def _heard_so_far(session: Any) -> str | None:
    """The words of the turn in progress, before it is cleared.

    Private in livekit-agents 1.8.8; test_opening_order.py fails if it moves.
    """
    recognition = getattr(
        getattr(session, "_activity", None), "_audio_recognition", None
    )
    text = getattr(recognition, "_current_transcript", None)
    return text.strip() or None if isinstance(text, str) else None


def _first_message(metadata: dict[str, Any]) -> str | None:
    """The call's ``first_message``, or None when it is unset or only
    spaces. An agent saved before the API turned blank greetings into null
    can still hold one, and speaking it would open the call with a stray "."."""
    return blank_to_none(metadata.get("first_message"))


def _opening_lines(
    metadata: dict[str, Any], language: str | None
) -> tuple[str | None, bool]:
    """The AI disclosure to speak (None when opted out) and whether it is the
    built-in line. A custom line that cannot be spoken falls back to the
    built-in one."""
    if not metadata.get("ai_disclosure", True):
        return None, False
    # A sample's agent step says the line a caller of the business hears.
    direction = instructions_direction(metadata)
    disclosure = disclosure_line(
        metadata.get("org_name"),
        direction,
        metadata.get("ai_disclosure_line"),
        language,
    )
    built_in = disclosure == disclosure_line(
        metadata.get("org_name"), direction, None, language
    )
    return disclosure, built_in


def _recording_notice(metadata: dict[str, Any], language: str | None) -> str | None:
    """The recording notice the opening says right after the AI line, in the
    call's language: when the agent records the call and nothing told the
    caller yet (``recording_notice``, set in :func:`_run_call`). Said even
    with ``ai_disclosure: false``: that opts out of the AI line only.
    Skipped when the custom AI line spoken says the call is recorded
    (:data:`LINE_TELLS_RECORDING`, from the check on save), so the caller
    does not hear it twice, and only when that line is spoken as the check
    read it: no markup the speech filters cut (``has_speech_markup``, also
    after ``{org}`` is filled in) and nothing :func:`speech_text` drops. A
    built-in line, including one spoken in place of a custom line that
    cannot be spoken, never says it."""
    if not metadata.get("recording_notice"):
        return None
    if metadata.get(LINE_TELLS_RECORDING) is True:
        disclosure, built_in = _opening_lines(metadata, language)
        if disclosure and not built_in and _said_as_written(disclosure):
            return None
    return spoken_lines(language).recording_notice


def blends_greeting(
    metadata: dict[str, Any], language: str | None = None, house_model: bool = True
) -> bool:
    """Whether the ``first_message`` is fitted to the AI disclosure before it
    is said (see :func:`fit_first_message`). Not on an inbound call with the
    built-in line: there the short AI line goes inside the greeting. Not on
    a customer's own model (``house_model`` False)."""
    disclosure, built_in = _opening_lines(metadata, language)
    inbound = instructions_direction(metadata) == "inbound"
    return bool(
        house_model
        and _first_message(metadata)
        and disclosure
        and not (inbound and built_in)
    )


def _said_as_written(text: str) -> bool:
    """True when the voice says ``text`` as written: no markup its speech
    filters cut (``has_speech_markup``) and nothing :func:`speech_text`
    drops."""
    return not has_speech_markup(text) and speech_text(text) == text.strip()


def opening_parts(
    metadata: dict[str, Any],
    language: str | None,
    fitted: Callable[[], str | None] | None = None,
) -> list[tuple[str, bool]]:
    """The lines :func:`speak_greeting` says first, in order, each with
    whether the person can speak over it. Empty when the opening is
    generated (no ``first_message`` and no disclosure). ``fitted`` as in
    :func:`speak_greeting`; it is called only when the line uses it."""
    disclosure, built_in_line = _opening_lines(metadata, language)
    notice = _recording_notice(metadata, language)
    first_message = _first_message(metadata)
    # The AI line, then the recording notice.
    told = " ".join(filter(None, (disclosure, notice))) or None
    # A caller who speaks over the opening must still hear that the call is
    # recorded, as with a call flow's notice (say_recording_notice), also
    # when the custom AI line is what says it.
    interruptible = not metadata.get("recording_notice")
    if not first_message:
        return [(told, interruptible)] if told else []
    if not told:
        return [(first_message, True)]
    # A first message the voice does not say as written (markup the speech
    # filters cut) is never joined to the AI line: the cut could take the AI
    # line or the notice with it. Said after them, on its own (below, with
    # the fitted line when that is ready, so the person hears one greeting).
    if (
        instructions_direction(metadata) == "inbound"
        and built_in_line
        and _said_as_written(first_message)
    ):
        # The AI line sits after the first sentence: a caller who speaks
        # over the greeting must still hear it.
        ai_line = after_greeting_text(metadata.get("org_name"), language)
        return [
            (
                greeting_with_ai_line(
                    first_message, " ".join(filter(None, (ai_line, notice)))
                ),
                False,
            )
        ]
    # As written, except that the line comes without a greeting the notice
    # already gave when that fit is ready (see fit_first_message). Never
    # waited for.
    line = (fitted() if fitted is not None else None) or first_message
    if interruptible and _said_as_written(line):
        return [(f"{told} {line}", True)]
    # Two parts: only what tells the person the call is recorded is said
    # whole, so they can still talk over the agent's own first message; and
    # a fitted line with markup stays apart from the AI line, as above.
    return [(told, interruptible), (line, True)]


async def speak_greeting(
    session: AgentSession,
    metadata: dict[str, Any],
    pickup_transcript: str | None = None,
    *,
    clear_pickup_turn: bool = True,
    on_opened: Callable[[], str | None] | None = None,
    language: str | None = None,
    fitted: Callable[[], str | None] | None = None,
    opening: OpeningAudio | None = None,
    wait_for_answer: Callable[[], Awaitable[None]] | None = None,
    on_told: Callable[[], None] | None = None,
) -> None:
    """Open the call: disclosure (unless opted out), the recording notice
    when the agent records the call (:func:`_recording_notice`), then the
    first message. ``on_told`` runs once the part with the notice has
    played: the recording starts only then.
    ``fitted`` returns the first message as fitted to the disclosure, when
    that is ready (see :func:`fit_first_message`). ``opening`` holds the
    line's audio when it was synthesized during answering machine detection.

    The disclosure leads by default and can only be skipped, never
    customized or reordered: its template is not reachable via
    caller-controlled fields (``body.system_prompt`` /
    ``body.first_message``); only ``org_name``, resolved server-side by
    the API from the organization record, is interpolated into it, and a
    caller-supplied ``first_message`` can never precede it. The
    ``ai_disclosure`` default is ``True`` so a dispatch that predates the
    field (rolling deploy) keeps the disclosure.

    A ``first_message`` is joined onto the disclosure as a single
    ``session.say()`` call, one spoken turn. When both greet, the caller
    would hear two hellos ("Hi, this is an AI assistant… Hi, this is…"), so
    Hail's model fits the line to the disclosure while the phone rings
    (:func:`fit_first_message`) and the fitted line is said instead when it
    is ready. That holds in both directions, with the built-in or a custom
    AI line, and on the phone-menu path. An inbound agent with the
    built-in line keeps its own form: the
    short line goes inside its greeting (:func:`greeting_with_ai_line`),
    because "Hi, this is an AI assistant… Hey, this is Joker!" still
    greets the caller twice. Without a ``first_message``, the LLM generates the
    opening (see :func:`opening_instructions`) so the call never opens in
    dead air, including with ``ai_disclosure: false``; that path stays a
    separate turn since a generated reply's text isn't known until the
    model produces it, so it can't be joined into the literal disclosure
    string. Call this right after ``session.start()``.

    ``wait_for_answer``: the line was answered but nobody spoke (a phone
    system that answers and then rings on, hold music, or a person waiting
    for us). The disclosure is still said, so a waiting person hears it,
    then the generated opening waits on this awaitable: it returns once the
    person answers (their words are held for the opening, which answers
    them) or after a bounded wait, so a silent person still hears why we
    called. Said straight into a ringing line, the reason was lost and then
    said again.

    ``clear_pickup_turn=False`` keeps the turn the person may be starting.
    It is for the deferred IVR path (:func:`arm_deferred_greeting`), where
    the greeting fires *because* a person just finished speaking: their
    words come in ``pickup_transcript``, and the agent's completed-turn hook
    stops the turn loop's own reply to that turn, so the greeting and the
    opening answer it. A turn that ends while the greeting plays waits for
    that hook and gets its own reply after the opening.
    """
    disclosure, _ = _opening_lines(metadata, language)
    told = disclosure or _recording_notice(metadata, language)
    first_message = _first_message(metadata)
    inbound = metadata.get("direction") == "inbound"
    if clear_pickup_turn and not inbound:
        # The turn detector can wait up to MAX_TURN_WAIT_SECONDS on a bare pickup
        # "Hello?". If that turn ends after this opening starts, it cuts the
        # opening off, so drop the unfinished turn. Its words reach the
        # generated opening only through pickup_transcript (AMD's transcript,
        # or after a one-word pickup the words the session heard so far). A first_message opening does not answer them. Not
        # when a person just spoke on the menu path (clear_pickup_turn=False):
        # their finished turn is already in pickup_transcript.
        try:
            session.clear_user_turn()
        except RuntimeError:
            # The callee hung up and the session stopped.
            pass
        except Exception:
            logger.exception("could not clear the pickup turn")
        # clear_user_turn leaves the running end-of-turn wait alone. If that
        # wait ends while no speech is current (before the scheduler picks up
        # the opening), LiveKit interrupts the opening before
        # on_user_turn_completed can drop the empty turn. Cancel the wait, as
        # LiveKit does on new speech. Cancel even when the clear raised: it
        # empties the transcript first. A turn whose end already fired is not
        # stopped here. Private in livekit-agents 1.8.8; test_opening_order.py
        # fails if it moves.
        recognition = getattr(
            getattr(session, "_activity", None), "_audio_recognition", None
        )
        eou_task = getattr(recognition, "_end_of_turn_task", None)
        if eou_task is not None:
            eou_task.cancel()
    own_opening: OpeningAudio | None = None
    try:
        parts = opening_parts(metadata, language, fitted)
        if opening is None and len(parts) > 1 and getattr(session, "tts", None):
            # LiveKit starts a say's text to speech only when it plays:
            # synthesize the parts now, so each follows the one before it
            # with no pause.
            own_opening = opening = OpeningAudio(session, session.current_agent)
            opening.prepare([text for text, _ in parts])
        handles = []
        for text, interruptible in parts:
            audio = opening.audio_for(text) if opening is not None else None
            handles.append(
                session.say(
                    text,
                    allow_interruptions=interruptible,
                    **({"audio": audio} if audio is not None else {}),
                )
            )
        for i, handle in enumerate(handles):
            await handle
            # The first part holds the AI line and the recording notice. Cut
            # off (the session closed), it told nobody: nothing is recorded.
            if i == 0 and on_told is not None:
                if getattr(handle, "interrupted", False):
                    logger.warning(
                        "opening cut off before its recording notice: not recorded"
                    )
                else:
                    on_told()
        if first_message:
            return
        if wait_for_answer is not None and told:
            await wait_for_answer()
    finally:
        # Release even when say fails, so the agent is never left unable to reply.
        heard = on_opened() if on_opened is not None else None
        if own_opening is not None:
            await own_opening.aclose()
    # An inbound caller dialed in: with no ``first_message`` the agent waits
    # for them to speak (the documented ``first_message: null`` behavior). The
    # generated opening is written for a call Hail placed ("say why you are
    # calling") and would tell the caller the agent called them.
    if not inbound:
        session.generate_reply(
            instructions=opening_instructions(
                " ".join(filter(None, (pickup_transcript, heard))),
                already_introduced=bool(disclosure),
            )
        )


DTMF_TOOL_NAME = "send_dtmf"


async def stop_menu_prompts(session: AgentSession, call_id: UUID) -> None:
    """Stop LiveKit's phone-menu helper once a person is on the line.

    The helper (``IVRActivity``, started for a ``machine-ivr`` verdict) asks
    for a reply after 5 s of silence, so a person who stops to look something
    up hears the agent again and again. LiveKit closes it only with the
    session. Closing it only stops its silence and loop checks: its keypad
    tool stays. Private in livekit-agents 1.8.8; test_opening_order.py fails
    if it moves.
    """
    activity = getattr(session, "_ivr_activity", None)
    if activity is None:
        return
    try:
        await activity.aclose()
    except Exception:
        logger.exception("call_id=%s could not stop the phone-menu helper", call_id)


def arm_deferred_greeting(
    session: AgentSession,
    metadata: dict[str, Any],
    call_id: UUID,
    tasks: set[asyncio.Task[None]],
    on_greeted: Callable[[], None] | None = None,
    *,
    agent: SpeechSanitizingAgent,
    on_machine: Callable[[AMDCategory], Awaitable[None]],
    classifier: LLM | None,
    opening: OpeningLanguage | None = None,
    fitted: Callable[[], str | None] | None = None,
    on_told: Callable[[], None] | None = None,
) -> None:
    """Release the greeting once completed speech is not a recorded menu.
    ``on_told`` as in :func:`speak_greeting`.

    ``opening`` picks the greeting's language (and its voice) when it is
    said, not when the menu is found. It waits at most
    ``VOICE_READY_SECONDS`` for that voice, made off the loop since the
    call started (``OpeningLanguage.ready``).

    ``classifier`` is AMD's classifier (``AMDModels.llm``, built once per
    call by ``build_classifier``), never the call's chain. None skips the
    menu check: speech stays uncertain and greets after the bounded wait.

    A keypress and subsequent VAD/transcript used to be treated as a handoff.
    A multi-stage menu satisfies both, so classification now runs in the
    agent's completed-turn hook, before its normal reply can be generated.
    Speech that stays unclassified greets after a bounded wait, and only an
    explicit voicemail or unavailable verdict hangs up (see :class:`PhoneMenu`).
    A greeting that fails is logged; it never sets a call status.
    """

    async def greet(text: str) -> None:
        if text:
            # The person spoke first: their words go before the greeting, so
            # the opening's request has them (the knowledge base looks up
            # the last thing the person said).
            agent.keep_turn(agent.menu_turn)
        agent._opening_pending = True
        # A person is on the line now: no more prompts on menu silence, and
        # a "please hold" from the menu no longer applies.
        await stop_menu_prompts(session, call_id)
        if agent.hold is not None:
            agent.hold.stop()
        marker = asyncio.create_task(write_call_event(call_id, "person_detected", {}))
        tasks.add(marker)
        marker.add_done_callback(tasks.discard)
        if opening is not None:
            await opening.ready()
        language = None if opening is None else opening.now()
        try:
            # Text is what the person just said; empty text means the wait
            # ran out. Either way the opening answers it and anything said
            # over the greeting, like the opening of any other call. The
            # completed-turn hook stops the turn loop's own reply.
            await speak_greeting(
                session,
                metadata,
                pickup_transcript=text or agent.phone_menu.unconfirmed,
                clear_pickup_turn=not text,
                on_opened=agent.release_opening,
                language=language,
                fitted=fitted if opening is None else opening.fitted(fitted),
                on_told=on_told,
            )
        except Exception:
            # The session can close while the greeting plays.
            logger.exception("call_id=%s deferred greeting failed after IVR", call_id)
            return
        if on_greeted is not None:
            on_greeted()

    agent.phone_menu = PhoneMenu(
        classifier,
        on_human=greet,
        on_machine=on_machine,
    )

    @session.on("user_state_changed")
    def _on_speech(ev: Any) -> None:
        if getattr(ev, "new_state", None) == "speaking":
            agent.phone_menu.heard_speech()
        elif getattr(ev, "new_state", None) in ("listening", "away"):
            agent.phone_menu.finished_speaking()

    @session.on("function_tools_executed")
    def _on_keypress(ev: Any) -> None:
        if any(c.name == DTMF_TOOL_NAME for c in getattr(ev, "function_calls", [])):
            agent.phone_menu.pressed_keys()

    @session.on("user_input_transcribed")
    def _on_transcript(ev: Any) -> None:
        agent.phone_menu.transcript_progress(getattr(ev, "transcript", ""))
        if agent.phone_menu.checking and getattr(ev, "is_final", False):
            agent.phone_menu.invalidate()


# How long the line said after the agent session closed on an error may
# take before the hang-up. The line is about 6 s.
SESSION_CLOSED_LINE_SECONDS = 10.0
# After the session closed while a contact's phone rings: how often to check
# whether the ring ended (no answer: hang up) or the contact answered.
SESSION_CLOSED_RING_CHECK_SECONDS = 1.0

# Shutdown reason passed to ctx.shutdown() when the soft cap fires. Value
# matches the call_end_reason ENUM so it can land directly in the calls row.
SOFT_CAP_END_REASON: str = CallEndReason.SOFT_CAP_REACHED.value


# Consecutive non-recoverable LLM errors tolerated on a mode B (per-call BYO)
# call before Hail gives up on the endpoint. Hardcoded on purpose: one
# transient failure has to be tolerated and a persistently dead endpoint has
# to end the call promptly, there is no operator decision between those, so
# there is no env var.
MAX_CONSECUTIVE_LLM_ERRORS = 3

# Shutdown reason passed to ctx.shutdown() when the BYO endpoint is given up
# on. Value matches the call_end_reason ENUM, like SOFT_CAP_END_REASON.
BYO_LLM_FAILURE_END_REASON: str = CallEndReason.LLM_ENDPOINT_FAILED.value

_DISCONNECT_REASON_MAP: dict[int, tuple[str, CallEndReason]] = {
    rtc.DisconnectReason.USER_UNAVAILABLE: (
        "no_answer",
        CallEndReason.USER_UNAVAILABLE,
    ),
    rtc.DisconnectReason.USER_REJECTED: ("busy", CallEndReason.USER_REJECTED),
    rtc.DisconnectReason.SIP_TRUNK_FAILURE: ("failed", CallEndReason.SIP_TRUNK_FAILURE),
    rtc.DisconnectReason.CONNECTION_TIMEOUT: (
        "failed",
        CallEndReason.CONNECTION_TIMEOUT,
    ),
    rtc.DisconnectReason.MEDIA_FAILURE: ("failed", CallEndReason.MEDIA_FAILURE),
}


# Only statuses that have a real data source are emittable. `ringing` and
# `canceled` are deliberately absent, the voicebot never produces them.
_STATUS_TO_CALL_EVENT: dict[str, str] = {
    "in_progress": "call.answered",
    "completed": "call.completed",
    "failed": "call.failed",
    "busy": "call.busy",
    "no_answer": "call.no_answer",
}


# LiveKit SIP participant attribute carrying the live call state. For an
# outbound call it walks `dialing` → `active` when the callee picks up; `active`
# is our answer signal. Verified 2026-06-05 against
# docs.livekit.io/reference/telephony/sip-participant (SIP attributes table).
# NB: `participant_connected` fires when the trunk *accepts the INVITE* (dial
# time), not on pickup, so we key off this attribute reaching `active` rather
# than the connect event.
SIP_CALL_STATUS_ATTRIBUTE = "sip.callStatus"
SIP_CALL_STATUS_ACTIVE = "active"


# How long the person who pressed the button may take to join the room: as
# long as their way in is valid.
BROWSER_JOIN_SECONDS = float(SETUP_SECONDS)


async def _browser_person_joined(
    room: rtc.Room, identity: str, joined: asyncio.Event
) -> bool:
    """True once the person of a call from the browser is in the room. They
    join while the agent does, so either can come first."""
    if identity in room.remote_participants:
        return True
    try:
        await asyncio.wait_for(joined.wait(), BROWSER_JOIN_SECONDS)
    except TimeoutError:
        return False
    # They may have left again while this waited.
    return identity in room.remote_participants


async def _browser_talk_open(call_id: UUID) -> bool:
    """False once the call's row is closed (or gone)."""
    async with session_scope() as session:
        status = await session.scalar(select(Call.status).where(Call.id == call_id))
    return status is not None and status not in TERMINAL_CALL_STATUSES


async def _browser_talk_answered(call_id: UUID) -> bool:
    """Answer a call from the browser in the database, the one place that
    decides: a session runs only on a row that is ``in_progress``, so every
    conversation has the answer time its billing and free minutes count from.
    The join handler may have written it first."""
    if await mark_call_answered(call_id):
        return True
    async with session_scope() as session:
        status = await session.scalar(select(Call.status).where(Call.id == call_id))
    return status == "in_progress"


async def _leave_closed_talk(ctx: JobContext, call_id: UUID) -> None:
    """The conversation was closed before the agent could answer: nobody
    talks. Its row is final, so only the room and the job are left to end."""
    logger.info("call_id=%s closed before the agent answered", call_id)
    await _delete_talk_room(ctx, call_id)
    ctx.shutdown(reason="call_closed")


async def _fail_talk(ctx: JobContext, call_id: UUID) -> None:
    """The conversation could not be read or answered in the database: end
    it, so the person does not wait in a silent room. The stale-call sweep
    closes the row when this cannot."""
    logger.exception("call_id=%s conversation not answered", call_id)
    await _delete_talk_room(ctx, call_id)
    try:
        await on_call_end(
            call_id,
            ctx.room.name,
            status_override="failed",
            end_reason_override=CallEndReason.AGENT_ERROR.value,
            talked=False,
        )
    except Exception as exc:
        logger.warning("call_id=%s row not closed (%s)", call_id, type(exc).__name__)
    ctx.shutdown(reason="call_failed")


async def _delete_talk_room(ctx: JobContext, call_id: UUID) -> None:
    try:
        await ctx.delete_room()
    except Exception as exc:
        logger.warning(
            "call_id=%s room of a closed conversation not deleted (%s)",
            call_id,
            type(exc).__name__,
        )


def is_sip_answer_signal(participant: rtc.Participant) -> bool:
    """True when ``participant`` is the SIP leg and its call just went active.

    The callee answering is the only thing that should flip a call to
    ``in_progress``; the agent's own participant and any non-SIP participant
    are ignored.
    """
    return (
        participant.kind == rtc.ParticipantKind.PARTICIPANT_KIND_SIP
        and participant.attributes.get(SIP_CALL_STATUS_ATTRIBUTE)
        == SIP_CALL_STATUS_ACTIVE
    )


def disconnect_reason_to_status(reason: int | None) -> tuple[str | None, str | None]:
    """Map a LiveKit ``rtc.DisconnectReason`` to ``(call_status, end_reason)``.

    Returns ``(None, None)`` when the disconnect should NOT override the
    default ``"completed"`` Call status, i.e., the callee answered and
    hung up normally (``CLIENT_INITIATED``) or the reason is something we
    do not specifically map. The caller's default applies in that case.

    The ``end_reason`` strings are members of the ``call_end_reason``
    Postgres ENUM (see :class:`hailhq.core.call_end_reasons.CallEndReason`).
    """
    if reason is None:
        return (None, None)
    mapped = _DISCONNECT_REASON_MAP.get(reason)
    if mapped is None:
        return (None, None)
    status, end_reason = mapped
    return (status, end_reason.value)


async def reconcile_sip_rejection(
    call_id: UUID, captured: dict[str, str | None]
) -> None:
    """Resolve an ambiguous LiveKit rejection before publishing its outcome.

    LiveKit uses USER_REJECTED for SIP 403 (a call the carrier blocks) as
    well as for a busy or declined call (486, 603). Twilio's call status does
    not tell them apart: it is ``failed`` for a 603 decline too. Only a
    blocked call has an error code, so a ``failed`` call without one stays
    busy: the person was reached. When the code cannot be read, nothing says
    the person declined, and Twilio's ``failed`` stands. Only query the exact
    Call SID supplied by the SIP participant; the stored SCL_ id belongs to
    LiveKit, not Twilio. A failed lookup must not prevent settlement or
    pool-number release.
    """
    sid = captured.get("twilio_call_sid")
    if captured["status"] != "busy" or not sid:
        return
    try:
        async with asyncio.timeout(4):
            provider = TwilioVoiceProvider(timeout=3)
            result = await provider.get_call_status(sid)
    except Exception:
        logger.warning(
            "call_id=%s could not resolve carrier rejection", call_id, exc_info=True
        )
        return
    error_code = None
    blocked = False
    if result.status == "failed":
        try:
            async with asyncio.timeout(2):
                error_code = await provider.get_call_error_code(sid)
            blocked = error_code is not None
        except Exception:
            blocked = True
            logger.warning(
                "call_id=%s carrier failure details unavailable", call_id, exc_info=True
            )
    # A later outcome, set while the lookups ran, wins.
    if (
        blocked
        and captured["status"] == "busy"
        and captured["end_reason"] == CallEndReason.USER_REJECTED.value
        and captured.get("twilio_call_sid") == sid
    ):
        captured["status"] = "failed"
        captured["end_reason"] = CallEndReason.SIP_TRUNK_FAILURE.value
        if error_code == "32205":
            captured["failure_code"] = DESTINATION_NOT_ALLOWED
    logger.info(
        "call_id=%s carrier rejection result=%s error_code=%s",
        call_id,
        result.status,
        error_code,
    )
    message = call_failure_message(
        captured["status"] or "", captured, captured["end_reason"]
    )
    await write_call_event(
        call_id,
        "connection_result",
        {
            "status": captured["status"],
            **({"failure_message": message} if message else {}),
        },
    )


# The limit keeps SAFETY_SECONDS of paid time for the goodbye and the
# hang-up together. The goodbye gets all but this reserve; the room
# teardown aims to end by the same deadline. A teardown that starts late
# (a shutdown near the deadline) can run up to about 2 s past it: hanging
# up matters more than those seconds.
_SOFT_CAP_TEARDOWN_RESERVE_SECONDS = 3.0
_SOFT_CAP_ANNOUNCEMENT_SECONDS = SAFETY_SECONDS - _SOFT_CAP_TEARDOWN_RESERVE_SECONDS


async def _drop_call_room(
    ctx: JobContext, bridge_state: dict[str, Any], call_id: UUID
) -> None:
    """Share teardown with shutdown, which can cancel the cap mid-request."""
    task = sip_legs.start_room_teardown(ctx, bridge_state, call_id)
    bridge_state["room_disconnected"] = await asyncio.shield(task)


# The whole room teardown at shutdown (joining an earlier one, and one
# retry) ends within this, so the leg records right after it are written
# early in LiveKit's shutdown_process_timeout. The answer and handover
# post waits (ANSWER_POST_SHUTDOWN_WAIT_SECONDS each) still come before the
# usage write. A teardown still running then gets the same time again at the
# very end of shutdown (finish_room_teardown).
_SHUTDOWN_TEARDOWN_SECONDS = 3.0


async def drop_handover_leg(
    ctx: JobContext,
    bridge_state: dict[str, Any],
    call_id: UUID,
    phone_leg_up: Callable[[], bool] = lambda: False,
) -> None:
    """Delete the room at shutdown if no teardown ran yet and a phone leg
    may still be up: a contact leg ringing or connected, a time limit that
    fired, or a phone leg that joined and has not left (``phone_leg_up``,
    from the job's leg tracker: the room's own participant list is not
    reliable once the SDK disconnected from it before shutdown callbacks).

    ``ctx.shutdown()`` does not delete the room, so without this the caller
    (and the contact) stay on a silent line after the job ends (and after
    billing stops). Any exit that only calls ``ctx.shutdown()`` (worker
    shutdown, BYO-LLM give-up, a shutdown during the time-limit goodbye)
    ends here. Sets ``bridge_state["ending"]`` first, so it runs once and
    the disconnect handler ignores the legs leaving because of it. A
    teardown that ran earlier and could not confirm the hang-up gets one
    more try here while a phone or contact leg may be up. All of it ends
    within ``_SHUTDOWN_TEARDOWN_SECONDS``; a teardown still running then
    goes on in the background while shutdown continues, and
    ``finish_room_teardown`` waits for it last.
    """
    loop = asyncio.get_running_loop()
    deadline = loop.time() + _SHUTDOWN_TEARDOWN_SECONDS
    # Ring legs are in rooms of their own: deleting the caller's room does
    # not hang them up. Closed alongside it, within the same time; a close
    # still running then goes on (never cut in the middle of a delete).
    rings = asyncio.ensure_future(close_ring_rooms(bridge_state))
    bridge_state["ring_close_task"] = rings
    try:
        await _drop_call_room_at_shutdown(
            ctx, bridge_state, call_id, phone_leg_up, loop, deadline
        )
    finally:
        await asyncio.wait({rings}, timeout=max(0.0, deadline - loop.time()))
        if not rings.done():
            logger.warning("call_id=%s ring rooms still closing at shutdown", call_id)


async def _drop_call_room_at_shutdown(
    ctx: JobContext,
    bridge_state: dict[str, Any],
    call_id: UUID,
    phone_leg_up: Callable[[], bool],
    loop: asyncio.AbstractEventLoop,
    deadline: float,
) -> None:
    """The caller's room part of :func:`drop_handover_leg`."""

    async def join() -> bool:
        """True once the hang-up is confirmed or still being tried."""
        task = sip_legs.start_room_teardown(ctx, bridge_state, call_id)
        try:
            ok = await asyncio.wait_for(
                asyncio.shield(task), max(0.0, deadline - loop.time())
            )
        except TimeoutError:
            logger.warning(
                "call_id=%s room teardown still running at shutdown", call_id
            )
            return True
        bridge_state["room_disconnected"] = ok
        return ok

    def leg_up() -> bool:
        return phone_leg_up() or handover_leg_open(bridge_state)

    # Room deletion can disconnect the worker before its HTTP response
    # arrives. Shutdown must join that request even for an ordinary call.
    if bridge_state.get("room_delete_task") is not None:
        # Checked after the join: legs that left during it need no retry.
        if await join() or not leg_up():
            return
        # A retry needs time for one delete try and the phone leg removal.
        if deadline - loop.time() < 2 * sip_legs.SIP_REMOVE_RESERVE_SECONDS:
            logger.error("call_id=%s no time left to retry room teardown", call_id)
            return
        # The earlier teardown could not confirm the hang-up: one more try
        # with the time left. The paid time is over either way, and a caller
        # left on a silent line keeps the carrier leg running.
        logger.warning("call_id=%s retrying room teardown at shutdown", call_id)
        bridge_state["room_delete_task"] = None
        bridge_state["teardown_deadline"] = deadline
        await join()
        return
    if bridge_state.get("ending"):
        return
    if (
        handover_leg_open(bridge_state)
        or bridge_state.get("soft_cap_fired")
        or phone_leg_up()
    ):
        # Keep an earlier deadline (the time limit's) if there is one.
        earlier = bridge_state.get("teardown_deadline")
        bridge_state["teardown_deadline"] = (
            deadline if earlier is None else min(earlier, deadline)
        )
        await join()


async def finish_room_teardown(bridge_state: dict[str, Any], call_id: UUID) -> None:
    """Last step of shutdown: give a room teardown that outlived
    ``drop_handover_leg`` its time again, so the job process does not exit
    under it (its delete retries and phone leg removal would be lost)."""
    # The ring rooms' close too: their legs are not in the caller's room.
    tasks = {
        task
        for task in (
            bridge_state.get("room_delete_task"),
            bridge_state.get("ring_close_task"),
        )
        if task is not None and not task.done()
    }
    if not tasks:
        return
    await asyncio.wait(tasks, timeout=_SHUTDOWN_TEARDOWN_SECONDS)
    if not all(task.done() for task in tasks):
        logger.error("call_id=%s room teardown unfinished at job exit", call_id)
        return
    task = bridge_state.get("room_delete_task")
    if task in tasks and not task.cancelled() and task.exception() is None:
        bridge_state["room_disconnected"] = task.result()


def handle_browser_disconnect(
    ctx: JobContext,
    participant: rtc.RemoteParticipant,
    captured: dict[str, str | None],
    bridge_state: dict[str, Any],
    call_id: UUID,
) -> None:
    """The person of a call from the browser left: they pressed End, closed
    the page or lost the connection for good. That is a hang-up: the call
    and its billed time end now. A browser that reconnects joins again under
    the same identity, which removes its earlier self: not a hang-up."""
    if (
        bridge_state.get("ending")
        or participant.disconnect_reason == rtc.DisconnectReason.DUPLICATE_IDENTITY
    ):
        return
    logger.info("call_id=%s person left the browser, ending call", call_id)
    if captured["end_reason"] is None:
        captured["end_reason"] = CallEndReason.NORMAL_HANGUP.value
    sip_legs.start_room_teardown(ctx, bridge_state, call_id)
    ctx.shutdown(reason="caller_left")


def handle_sip_disconnect(
    ctx: JobContext,
    participant: rtc.RemoteParticipant,
    captured: dict[str, str | None],
    bridge_state: dict[str, Any],
    call_id: UUID,
) -> None:
    """The room's ``participant_disconnected`` handler.

    Without a handover this maps the SIP leg's disconnect reason onto the
    call's terminal status (see :func:`disconnect_reason_to_status`). A
    normal hangup deletes the room and shuts down at once.

    With a handover there are two SIP legs. The contact's leg is identified
    only by ``human-{call_id}-{attempt}`` (an inbound caller's identity is
    assigned by LiveKit, so everything else SIP is the caller):

    * contact leaves while ringing, or within the settle window after
      connecting, or an earlier dial's leg leaves → nothing; the bridge
      handle reports it.
    * contact hangs up after connecting → normal hangup; end the call.
    * caller leaves → today's mapping, then delete the room so the contact's
      leg (ringing or connected) is dropped too, then shut down.
    """
    # We only care about SIP participants, the agent (this process)
    # also fires participant_disconnected on shutdown, which we ignore.
    if participant.kind != rtc.ParticipantKind.PARTICIPANT_KIND_SIP:
        return
    if bridge_state.get("ending"):
        # A handover teardown already deleted the room; this is the other
        # leg leaving because of it.
        return
    if is_forward_leg(participant.identity, call_id):
        forward = bridge_state.get("forward") or {}
        forward.get("open", set()).discard(participant.identity)
        if participant.identity != forward.get(
            "bridged"
        ) or participant.identity == forward.get("moving"):
            # Ringing, checked, removed or still moving in: the forward ring
            # reports it.
            return
        logger.info("call_id=%s forwarded person hung up, ending call", call_id)
        if captured["end_reason"] is None:
            captured["end_reason"] = CallEndReason.NORMAL_HANGUP.value
        # Published before the shutdown, as for a handover: the shutdown
        # joins this teardown and retries it when the hang-up is unconfirmed.
        sip_legs.start_room_teardown(ctx, bridge_state, call_id)
        ctx.shutdown(reason="forward_ended")
        return
    # Match the contact's leg by its fixed identity, not by
    # bridge_state["human"]: the handle clears that on a failed dial, and
    # the leg's own disconnect can arrive after it.
    if is_handover_leg(participant.identity, call_id):
        if (
            participant.identity != bridge_state.get("human")
            or not bridge_state.get("connected")
            or bridge_state.get("settling")
        ):
            # A cancelled or earlier leg, one that never connected, or one
            # the bridge is still settling: the bridge handle reports it.
            return
        logger.info("call_id=%s handover contact hung up, ending call", call_id)
        if captured["end_reason"] is None:
            captured["end_reason"] = CallEndReason.NORMAL_HANGUP.value
        sip_legs.start_room_teardown(ctx, bridge_state, call_id)
        ctx.shutdown(reason="handover_ended")
        return
    leg_open = handover_leg_open(bridge_state)
    status, end_reason = disconnect_reason_to_status(participant.disconnect_reason)
    if status is not None:
        # A later SIP outcome invalidates details derived from the previous leg.
        captured.pop("failure_code", None)
        captured.pop("twilio_call_sid", None)
        captured["status"] = status
        captured["end_reason"] = end_reason
        if status == "busy":
            sid = getattr(participant, "attributes", {}).get("sip.twilio.callSid")
            if sid:
                captured["twilio_call_sid"] = sid
        logger.info(
            "call_id=%s sip participant disconnected, status=%s reason=%s",
            call_id,
            status,
            end_reason,
        )
    hung_up = participant.disconnect_reason == rtc.DisconnectReason.CLIENT_INITIATED
    if leg_open or hung_up:
        # The SDK closes the session on a hangup but leaves the job running
        # until LiveKit drops the empty room, about 20s later, and the call
        # (and its billed duration) ends only then. End it now.
        logger.info("call_id=%s caller left, ending call", call_id)
        if captured["end_reason"] is None:
            captured["end_reason"] = CallEndReason.NORMAL_HANGUP.value
        sip_legs.start_room_teardown(ctx, bridge_state, call_id)
        ctx.shutdown(reason="caller_left")
        return
    if status is None:
        # ROOM_DELETED (our own hangup) or an unmapped reason: leave captured
        # as-is so `_shutdown` falls back to "completed".
        return
    # Even when the SDK closes the session itself (USER_REJECTED), the job
    # lingers until LiveKit drops the room. Shut down so `_shutdown` →
    # `on_call_end` runs promptly.
    ctx.shutdown(reason=status)


logger = logging.getLogger("hailhq.voicebot")


class _NoPrivateLogFields(logging.Filter):
    """Drop LiveKit's ``lk.pii.*`` log fields (raw tool arguments, which can
    hold keys or card digits, transcripts, key presses) from a record
    before any handler sees it. The span exporter drops them too
    (``hailhq.core.telemetry``); this covers every other handler."""

    def filter(self, record: logging.LogRecord) -> bool:
        for key in [k for k in record.__dict__ if k.startswith("lk.pii.")]:
            del record.__dict__[key]
        return True


_NO_PRIVATE_LOG_FIELDS = _NoPrivateLogFields()


def hide_private_log_fields() -> None:
    """Put :class:`_NoPrivateLogFields` on every LiveKit logger. A logger's
    filter runs only for records logged on that logger, not its children,
    so each one gets it: ``livekit.agents`` (tool argument parsing) and each
    plugin's own. Safe to call again: loggers created since get it too."""
    names = {"livekit", "livekit.agents"} | {
        name
        for name in list(logging.Logger.manager.loggerDict)
        if name.startswith("livekit.")
    }
    for name in names:
        named = logging.getLogger(name)
        if _NO_PRIVATE_LOG_FIELDS not in named.filters:
            named.addFilter(_NO_PRIVATE_LOG_FIELDS)


hide_private_log_fields()


def prewarm(proc: JobProcess) -> None:
    """Load VAD and the native input filter before accepting a call.

    The SDK runs this hook during job-process initialization. VAD is cached
    in ``proc.userdata`` for the session; the filter's native library is loaded
    before the event loop starts handling live audio. Hail's Google Cloud
    token loads in a background thread, for the first knowledge search of a
    call: finding credentials can wait on network lookups, and the SDK limits
    how long this hook may take.
    """
    prewarm_audio()
    warm_text_languages()
    proc.userdata["vad"] = silero.VAD.load()
    threading.Thread(
        target=google_cloud.warm, name="google-cloud-warm", daemon=True
    ).start()


# How long the first reply after a takeover waits for the documents.
RESUME_KNOWLEDGE_SECONDS = 2.0


def parse_metadata(raw: str | None) -> dict[str, Any]:
    """Parse the JSON metadata the API service attached to the dispatch.

    Required: ``call_id`` (returned as a parsed :class:`UUID`). Optional:
    ``voice_config``, ``system_prompt``, ``llm`` (None → mode A fallback
    chain), ``first_message``, ``ai_disclosure`` (absent → ``True``),
    ``org_name`` (server-resolved display name spoken in the AI
    disclosure; absent/None → generic wording).
    """
    payload = json.loads(raw) if raw else {}
    if "call_id" not in payload:
        if payload.get("direction") == "inbound":
            # The dispatch rule's static metadata: the Call row does not
            # exist yet, `open_inbound_from_room` creates it.
            return payload
        raise ValueError(
            "dispatch metadata missing required field 'call_id'; check the API "
            "service's CreateAgentDispatchRequest payload"
        )
    payload["call_id"] = UUID(str(payload["call_id"]))
    return payload


# How long to wait for the SIP participant on an inbound room. LiveKit adds
# the caller before dispatching the agent, so this is a backstop for a room
# the caller already left.
INBOUND_PARTICIPANT_TIMEOUT_SECONDS = 15.0


async def _confirm_contact(
    ctx: JobContext, call_id: UUID, bridge_state: dict[str, Any]
) -> bool:
    """A handover contact is in the call's room, but the process that dialed
    them died before it stored that they answered: the line may be a silent
    mailbox. Listen as the bridge does (``handover_watch``). When nobody
    speaks there, hang it up, and the agent goes on with the caller. Known to
    be a person: ``bridge_state["person_known"]`` is set. False when the leg
    could not be hung up and the call was ended."""
    person = connected_person(ctx.room)
    if person is None or not is_handover_leg(person.identity, call_id):
        return True
    if (person.attributes or {}).get(sip_legs.ANSWER_CHECKED_ATTRIBUTE):
        # Passed its check: a person, who may only be listening.
        bridge_state["person_known"] = True
        return True
    # Not connected yet: a contact who leaves now does not end the call.
    bridge_state["connected"] = False
    try:
        spoke = await contact_speaks(
            ctx.room,
            person.identity,
            ctx.proc.userdata["vad"],
            HANDOVER_SILENCE_SECONDS,
        )
        heard = spoke
    except Exception:
        # Unknown: never hang up on two people who may be talking.
        logger.exception("call_id=%s handover silence check failed", call_id)
        spoke, heard = True, False
    here = person.identity in ctx.room.remote_participants
    if spoke and here:
        bridge_state["connected"] = True
        bridge_state["person_known"] = heard
        return True
    logger.info("call_id=%s handover contact silent or gone", call_id)
    if here and not await _remove_or_end(ctx, bridge_state, person.identity, call_id):
        return False
    bridge_state["human"] = None
    return True


async def _record_connected(
    call_id: UUID, metadata: dict[str, Any], resume: CallResume
) -> CallResume:
    """Store that the person on the line answered, which the dead process had
    not. Their own time limit counts from here: the stale call sweeper keeps
    the call's shorter one until the answer is stored."""
    dialed = next(
        (
            t
            for t in reversed(resume.tools)
            if t.name == transfer_call.SPEC.name and t.ok is not False
        ),
        None,
    )
    if dialed is None or not settings.hail_internal_secret:
        return resume
    api = AgentApiClient(settings.hail_api_url, settings.hail_internal_secret)
    try:
        stored = await transfer_call.report_connected(
            api, call_id, metadata, dialed.args
        )
    finally:
        await api.aclose()
    if not stored:
        return resume
    return dataclasses.replace(
        resume,
        person_seconds=0.0,
        used_seconds=resume.used_now,
        read_at=time.monotonic(),
    )


async def _end_without_caller(
    ctx: JobContext, call_id: UUID, person: rtc.RemoteParticipant | None
) -> None:
    """The caller hung up while no process ran the call. ``person``: whoever a
    handover or forward had connected and is now alone on the line, None when
    the room is empty. Record the legs, close the call and hang up."""
    logger.info("call_id=%s caller left, ending call", call_id)
    status: str | None = None
    try:
        state: dict[str, Any] = {}
        try:
            resume = await take_over(ctx, call_id, state)
        except Exception:
            # Once more: without it the call has no legs, and it is priced
            # from them.
            logger.warning("call_id=%s state not read, trying again", call_id)
            resume = await take_over(ctx, call_id, state)
        if resume is None:
            status = "canceled"  # never answered: nothing to bill
        else:
            legs = LegTracker(
                True,
                lambda identity: is_handover_leg(identity, call_id),
                lambda identity: is_forward_leg(identity, call_id),
                state.get("live_legs"),
            )
            if person is not None:
                legs.seen(person)
                legs.backdate(person.identity, resume.person_seconds or 0)
            seen = legs.records()
            # Before the call's usage row: the rater prices the legs with it.
            await record_call_legs(
                call_id, [*seen, *gone_legs(resume, seen, inbound=True)]
            )
    except Exception:
        logger.exception("call_id=%s connected leg not recorded", call_id)
    try:
        await on_call_end(
            call_id,
            ctx.room.name,
            status_override=status,
            end_reason_override=CallEndReason.NORMAL_HANGUP.value,
        )
    finally:
        # Also when the write failed: never leave the person on a silent line.
        await sip_legs.drop_room(ctx, call_id)
        # The job process exits soon after: the price request must be out.
        await finish_pending()
        ctx.shutdown(reason="caller_left")


async def _end_if_everyone_left(ctx: JobContext) -> bool:
    """Close an inbound call whose process died and whose room is empty: the
    caller hung up before this worker looked, so no phone leg is left to find
    the call by. False when a phone leg is here, or the room has no open
    call (a new one, whose caller may still join)."""
    if other_party_leg(ctx.room) or connected_person(ctx.room):
        return False
    try:
        async with session_scope() as db:
            call_id = await open_call_in_room(db, ctx.room.name)
    except Exception as exc:
        # Never the room name: an inbound room's name holds the caller's number.
        logger.error("inbound call: open call not looked up (%s)", type(exc).__name__)
        return False
    if call_id is None:
        return False
    await _end_without_caller(ctx, call_id, None)
    return True


async def open_inbound_from_room(
    ctx: JobContext, on_caller: Callable[[rtc.Participant], None] | None = None
) -> dict[str, Any] | None:
    """Turn an inbound room into a ``Call`` row and dispatch-shaped metadata.

    Reads the SIP participant's attributes (``sip.trunkPhoneNumber`` is the
    org number, ``sip.phoneNumber`` the caller, ``sip.trunkID`` the LiveKit
    inbound trunk, ``hail.sip_secret`` the Twilio shared secret) and asks
    core who answers. On a refusal the room is
    deleted, which hangs up on the caller, and ``None`` is returned so the
    entrypoint exits without starting a session.
    """
    try:
        participant = await asyncio.wait_for(
            ctx.wait_for_participant(kind=rtc.ParticipantKind.PARTICIPANT_KIND_SIP),
            timeout=INBOUND_PARTICIPANT_TIMEOUT_SECONDS,
        )
    except asyncio.TimeoutError:
        # No call row yet, so no call_id. Never the room name: an inbound
        # room's name holds the caller's number.
        logger.warning("inbound call: no SIP participant; leaving")
        ctx.shutdown(reason="no_sip_participant")
        return None
    dialed_for = dialed_leg_call_id(participant.identity)
    if dialed_for is not None:
        # Another worker ran this call and died with a handover or forward
        # leg connected. The caller is the other phone leg.
        caller = other_party_leg(ctx.room)
        if caller is None:
            await _end_without_caller(ctx, dialed_for, participant)
            return None
        participant = caller
    if on_caller is not None:
        on_caller(participant)
    attrs = participant.attributes
    sip = SipAttributes(
        dialed=carrier_caller(attrs.get("sip.trunkPhoneNumber", "")),
        # Raw: core normalizes it by number type (a PBX extension stays as is).
        caller=(attrs.get("sip.phoneNumber") or "").strip(),
        trunk_id=attrs.get("sip.trunkID", ""),
        room_name=ctx.room.name,
        provider_call_sid=attrs.get("sip.callIDFull")
        or attrs.get("sip.callID")
        or None,
        # The X-Hail-Secret header, mapped by the LiveKit Twilio trunk.
        sip_secret=attrs.get(SIP_SECRET_ATTRIBUTE, ""),
    )
    try:
        async with session_scope() as db:
            outcome = await open_inbound_call(db, sip)
    except Exception as exc:
        # The call row may not exist: no call_id. The type only: the room
        # name, and a database error's detail, can hold the caller's number.
        logger.error("inbound call: could not open the call (%s)", type(exc).__name__)
        outcome = Rejected("error")
    if isinstance(outcome, CheckArrived):
        await run_check_leg(ctx, outcome)
        return None
    if isinstance(outcome, Rejected):
        try:
            await ctx.delete_room()
        except Exception as exc:
            logger.error(
                "call_id=%s delete_room failed after refusing an inbound call (%s)",
                outcome.call_id,
                type(exc).__name__,
            )
        ctx.shutdown(reason=outcome.reason)
        return None
    return outcome.metadata


async def collect_check_digits(
    room: rtc.Room, seconds: float = CHECK_CODE_SECONDS
) -> str:
    """The key presses the check leg receives: returns at the
    ``CHECK_CODE_DIGITS``-th digit (only the first ones count), or after
    ``seconds`` with the digits it has."""
    digits: list[str] = []
    full = asyncio.Event()

    def on_dtmf(event: rtc.SipDTMF) -> None:
        if len(digits) < CHECK_CODE_DIGITS and len(event.digit or "") == 1:
            digits.append(event.digit)
        if len(digits) >= CHECK_CODE_DIGITS:
            full.set()

    room.on("sip_dtmf_received", on_dtmf)
    try:
        await asyncio.wait_for(full.wait(), timeout=seconds)
    except asyncio.TimeoutError:
        pass
    finally:
        room.off("sip_dtmf_received", on_dtmf)
    return "".join(digits)


async def say_fixed_line(
    ctx: JobContext,
    call_id: UUID,
    line: str,
    language: str | None,
    seconds: float,
) -> None:
    """Say ``line`` once in Hail's house voice for ``language`` (no STT or
    LLM, no recording) on call ``call_id``. Best effort, at most
    ``seconds``. Errors are logged by type only: a line may hold a code."""
    session: AgentSession | None = None
    try:
        async with asyncio.timeout(seconds):
            session = AgentSession(tts=build_tts(language=language))
            await session.start(
                agent=Agent(instructions=""),
                room=ctx.room,
                record=False,
                room_options=room_io.RoomOptions(audio_input=False, text_input=False),
                session_host=False,
            )
            await session.say(line, allow_interruptions=False)
    except Exception as exc:
        logger.warning(
            "call_id=%s fixed line not played (%s)", call_id, type(exc).__name__
        )
    finally:
        if session is not None:
            try:
                await asyncio.wait_for(session.aclose(), timeout=2)
            except Exception as exc:
                logger.warning(
                    "fixed line session did not close (%s)", type(exc).__name__
                )


async def play_check_line(
    ctx: JobContext, call_id: UUID, language: str | None = None
) -> None:
    """Say the ownership check line on check call ``call_id`` in
    ``language`` (English when unknown). Best effort, at most
    ``PBX_CHECK_LINE_SECONDS``."""
    await say_fixed_line(
        ctx,
        call_id,
        spoken_lines(language).pbx_check,
        language,
        PBX_CHECK_LINE_SECONDS,
    )


# Phone check code call: how long the dialed phone may take to answer,
# timed from when the voicebot joins, before the API dials.
PHONE_CHECK_ANSWER_WAIT_SECONDS = PHONE_CHECK_SETUP_SECONDS + PHONE_CHECK_RING_SECONDS


async def say_phone_check_code(
    ctx: JobContext, call_id: UUID, code: str, language: str | None
) -> None:
    """The phone check code call: once the phone answers, say the code line
    (it reads the code twice), then hang up. No conversation, transcript or
    call event; the API closes the call (free, never billed). Never logs
    the code."""
    try:
        if await _check_leg_answered(ctx.room, PHONE_CHECK_ANSWER_WAIT_SECONDS):
            line = spoken_lines(language).phone_check_code.format(code=" ".join(code))
            await say_fixed_line(ctx, call_id, line, language, PHONE_CHECK_LINE_SECONDS)
        else:
            logger.info("phone check call %s: not answered", call_id)
    except Exception as exc:
        logger.warning(
            "phone check call %s: line not said (%s)", call_id, type(exc).__name__
        )
    finally:
        try:
            await ctx.delete_room()
        except Exception as exc:
            logger.warning(
                "phone check call %s: room not deleted (%s)",
                call_id,
                type(exc).__name__,
            )
        ctx.shutdown(reason="phone_check")


async def run_check_leg(ctx: JobContext, arrived: CheckArrived) -> None:
    """The inbound leg of an ownership check: receive the code, record the
    result, play the line on a pass, then hang up. Always deletes the room."""
    try:
        digits = await collect_check_digits(ctx.room)
        async with session_scope() as db:
            passed = await finish_check(db, arrived, digits)
        if passed:
            await play_check_line(ctx, arrived.check_call_id)
    except Exception as exc:
        # The type only: an error's text can hold a phone number or a key.
        logger.error(
            "ownership check call %s: inbound leg failed (%s)",
            arrived.check_call_id,
            type(exc).__name__,
        )
    finally:
        try:
            await ctx.delete_room()
        except Exception as exc:
            logger.error(
                "ownership check call %s: delete_room failed (%s)",
                arrived.check_call_id,
                type(exc).__name__,
            )
        ctx.shutdown(reason="pbx_check")


# Ownership check, outbound leg: it only sends the code as key presses, once.
# Only the first 6 key presses count and a check call has one result, so a
# second send could never help. It waits CHECK_ARRIVAL_WAIT_SECONDS for
# "arrived", then CHECK_SEND_DELAY_SECONDS (both in core: the API derives
# its result wait from them).
# How long the dialed leg may take to answer, timed from when the voicebot
# joins, before the API dials.
CHECK_ANSWER_WAIT_SECONDS = CHECK_SETUP_SECONDS + CHECK_RING_SECONDS
# How often to look for "arrived".
CHECK_ARRIVAL_POLL_SECONDS = 0.25


async def check_arrival(
    call_id: UUID, seconds: float = CHECK_ARRIVAL_WAIT_SECONDS
) -> bool:
    """True once the inbound side wrote ``arrived`` for check call
    ``call_id``; False after ``seconds``, or once the check has a final
    result. A wrong-trunk INVITE (``not_authenticated``) is not final: the
    right trunk can still arrive."""
    loop = asyncio.get_running_loop()
    deadline = loop.time() + seconds
    while True:
        async with session_scope() as db:
            outcomes = await check_outcomes(db, call_id)
        if "arrived" in outcomes:
            return True
        if outcomes - {"not_authenticated"} or loop.time() >= deadline:
            return False
        await asyncio.sleep(CHECK_ARRIVAL_POLL_SECONDS)


async def _check_leg_answered(room: rtc.Room, seconds: float) -> bool:
    """True once a SIP participant in ``room`` is ``active`` (answered)."""
    answered = asyncio.Event()

    def _look(*_args: Any) -> None:
        if any(is_sip_answer_signal(p) for p in room.remote_participants.values()):
            answered.set()

    room.on("participant_attributes_changed", _look)
    room.on("participant_connected", _look)
    try:
        _look()
        await asyncio.wait_for(answered.wait(), timeout=seconds)
        return True
    except asyncio.TimeoutError:
        return False
    finally:
        room.off("participant_attributes_changed", _look)
        room.off("participant_connected", _look)


async def send_check_code(ctx: JobContext, call_id: UUID, code: str) -> None:
    """Send the ownership check code as key presses on the outbound leg:
    after the answer and the inbound side's ``arrived``, plus
    ``CHECK_SEND_DELAY_SECONDS``, once. Never logs the code, never raises.
    The API deletes the room when it has the result."""
    try:
        if not await _check_leg_answered(ctx.room, CHECK_ANSWER_WAIT_SECONDS):
            logger.info("ownership check call %s: not answered", call_id)
            return
        if not await check_arrival(call_id):
            logger.info("ownership check call %s: no arrival; code not sent", call_id)
            return
        await asyncio.sleep(CHECK_SEND_DELAY_SECONDS)
        for i, key in enumerate(code):
            if i:
                await asyncio.sleep(DIGIT_DELAY_SECONDS)
            # Not make_agent_send_dtmf: it writes each key to the recording.
            await ctx.room.local_participant.publish_dtmf(
                code=DTMF_CODES[key], digit=key
            )
        logger.info("ownership check call %s: code sent", call_id)
    except Exception as exc:
        # The type only: an error text may hold a key.
        logger.warning(
            "ownership check call %s: code not sent (%s)",
            call_id,
            type(exc).__name__,
        )


async def write_call_event(call_id: UUID, kind: str, payload: dict[str, Any]) -> None:
    """Append one ``call_events`` row in a fresh transaction.

    Each event lands in its own ``session_scope`` so a DB blip on event N
    doesn't disrupt event N+1. Errors are logged and swallowed so the agent
    loop keeps running.
    """
    try:
        async with session_scope() as session:
            session.add(CallEvent(call_id=call_id, kind=kind, payload=payload))
            await session.commit()
    except Exception:  # pragma: no cover
        logger.warning(
            "call_events insert failed for call_id=%s kind=%s",
            call_id,
            kind,
            exc_info=True,
        )


async def soft_cap_announce_and_hangup(
    ctx: JobContext,
    session: AgentSession,
    call_id: UUID,
    delay_seconds: int,
    on_fire: Callable[[], None] | None = None,
    bridge_state: dict[str, Any] | None = None,
    language: str | None = None,
    limit: CallLimit | None = None,
    current_language: Callable[[], str | None] | None = None,
) -> None:
    """Wait ``delay_seconds`` (or until ``limit``'s deadline, which
    extend_call can move later) then politely end the call.

    The goodbye is in ``current_language()`` when given (the language the
    agent's voice speaks now), else ``language``.

    Soft cap (not a hard cutoff): the agent speaks the announcement,
    allows up to ``_SOFT_CAP_ANNOUNCEMENT_SECONDS`` for goodbye playback, then
    deletes the room to disconnect the phone leg before requesting
    ``ctx.shutdown()``. The existing shutdown callback runs
    ``on_call_end`` → writes the ``usage_events`` row → fires the rater
    webhook. Same lifecycle as a natural call end.

    Cancellable: if the call ends naturally before the cap, the
    entrypoint cancels this task and the announcement never plays.

    ``on_fire`` is called synchronously before room deletion if
    the cap actually fires (i.e. not cancelled). The entrypoint uses this
    hook to stamp ``end_reason='soft_cap_reached'`` in its captured-state
    dict so ``on_call_end`` writes the right value.

    The cap stops applying once a handover contact answers: the bridge
    handle cancels this task (it sets ``bridge_state["soft_cap_fired"]``
    once the wait is over, so a cap already announcing is not cut short).
    With a contact leg in the room (connected, or picked up and still in
    the silence check) the agent's output audio may be off, so it is turned back
    on for the announcement (both people hear it). The room is deleted
    with or without a handover. Failed deletion is retried and falls back
    to removing this room's SIP participants.
    """
    # A cancel (hang-up, handover answer, shutdown) ends the task here; its
    # callers gather it with return_exceptions=True.
    if limit is None:
        await asyncio.sleep(delay_seconds)
    else:
        await limit.wait_until_left(0)
    # A contact who just picked up may be speaking: the bridge either
    # connects them (and cancels this cap) or gives the caller back
    # within HANDOVER_SILENCE_SECONDS + HANDOVER_SETTLE_SECONDS.
    while bridge_state is not None and bridge_state.get("picked_up"):
        await asyncio.sleep(0.5)
    if bridge_state is not None and bridge_state.get("ending"):
        # Another hang-up (end_call, the caller leaving) is already tearing
        # the room down: its end reason stands, and there is no one to
        # say goodbye to.
        return
    if bridge_state is None:
        bridge_state = {}
    bridge_state["soft_cap_fired"] = True
    # The goodbye and the hang-up share the paid SAFETY_SECONDS: teardown,
    # here or at shutdown, ends by this deadline.
    bridge_state["teardown_deadline"] = (
        asyncio.get_running_loop().time() + SAFETY_SECONDS
    )
    # Stamped now: a hang-up during the goodbye still ends as the limit.
    if on_fire is not None:
        on_fire()

    logger.info(
        "call_id=%s reached %ds soft-cap, announcing and ending",
        call_id,
        limit.limit_seconds if limit is not None else delay_seconds,
    )
    try:
        async with asyncio.timeout(_SOFT_CAP_ANNOUNCEMENT_SECONDS):
            if bridge_state.get("connected") or bridge_state.get("human"):
                session.output.set_audio_enabled(True)
                set_agent_track_muted(ctx, call_id, False)
            spoken = current_language() if current_language else language
            handle = session.say(
                spoken_lines(spoken).soft_cap, allow_interruptions=False
            )
            await handle.wait_for_playout()
    except Exception:  # pragma: no cover, best-effort; we still hang up
        logger.exception(
            "call_id=%s soft-cap announcement failed; proceeding to hangup",
            call_id,
        )
    # Shutdown alone leaves the SIP participant connected. End ordinary
    # calls too, and suppress disconnect/shutdown callbacks repeating a
    # handover teardown once deletion starts.
    await _drop_call_room(ctx, bridge_state, call_id)
    ctx.shutdown(reason=SOFT_CAP_END_REASON)


def arm_byo_llm_giveup(
    ctx: JobContext,
    session: AgentSession,
    call_id: UUID,
    tasks: set[asyncio.Task[None]],
    on_fire: Callable[[], None] | None = None,
    language: str | None = None,
    bridge_state: dict[str, Any] | None = None,
    current_language: Callable[[], str | None] | None = None,
) -> None:
    """End the call after 3 consecutive non-recoverable LLM errors.

    Mode B only (a per-call ``llm`` block in dispatch metadata). Mode B has
    no failover by design and, before this, no give-up either: an endpoint
    that 500s every turn burned the caller's minutes until the wall-clock
    soft cap. Mode A fails over across the house chain and mode C either
    falls back (``fallback_enabled``) or already fails fast at session build
    as ``provider_key_error``, so neither arms this.

    **Counting on the session ``error`` event is the safety property here**,
    not an implementation detail. A caller interrupting the agent mid-sentence
    (barge-in) cancels the in-flight LLM stream with
    :class:`asyncio.CancelledError`, which is a ``BaseException`` and so never
    reaches the plugin's ``except Exception``, it is never classified as an
    :class:`~livekit.agents.llm.LLMError` at all. A wrapper counting failures
    around ``LLM.chat()`` would see that cancellation as a failure and could
    hang up on a healthy, talkative caller. This path cannot make that
    mistake: LiveKit classifies the failure before Hail sees it.

    Only ``LLMError`` with ``recoverable=False`` counts. ``ErrorEvent.error``
    is a union (``LLMError | STTError | TTSError | RealtimeModelError | ...``)
    and the STT/TTS members carry a ``recoverable`` flag of their own, so the
    ``isinstance`` check is what keeps a dying TTS from being blamed on the
    caller's endpoint. Recoverable errors are the plugin's own retry ladder
    and are not evidence of anything yet.

    The counter resets on ``conversation_item_added`` with an assistant item,
    proof that a turn actually completed. NB ``session.say()`` defaults to
    ``add_to_chat_ctx=True``, so Hail's own spoken lines (disclosure,
    ``first_message``, the deferred IVR greeting, the soft cap, the goodbye
    below) also emit assistant items and also reset the counter. Harmless in
    practice: they all happen at the start of the call (counter already 0),
    at its very end, or, for the deferred greeting, once, right after a
    keypress.

    On the threshold, the fired latch is set **synchronously inside the event
    handler** so a fourth error arriving while the goodbye is still playing is
    a no-op, then the goodbye + hangup runs as a task (LiveKit dispatches
    sync callbacks). Ordering mirrors :func:`soft_cap_announce_and_hangup`:
    speak, wait for playout, stamp ``end_reason`` via ``on_fire``, *then*
    ``ctx.shutdown()``, the stamp has to precede shutdown or
    ``_on_session_close`` maps the bare ``job_shutdown`` to
    ``worker_shutdown``.

    Verified 2026-08-06 against installed livekit-agents 1.6.6:
    ``llm/llm.py`` (``LLMError`` fields ``timestamp``/``label``/``error``/
    ``recoverable``; ``_emit_error(..., recoverable=False)`` only from
    ``except APIError`` / ``except Exception``), ``voice/events.py``
    (``ErrorEvent.error`` union, ``ConversationItemAddedEvent.item``),
    ``voice/agent_activity.py::_on_error`` (LLM errors re-emitted on the
    session as ``"error"``), and ``voice/agent_session.py::_on_error``
    (the SDK's own breaker closes the session only *after*
    ``max_unrecoverable_errors=3`` is exceeded, i.e. on the 4th, so this
    fires first and the call ends with a spoken goodbye and a precise
    ``llm_endpoint_failed`` instead of a silent ``agent_error``).
    """
    consecutive = {"errors": 0}
    fired = {"value": False}

    async def _announce_and_hangup() -> None:
        logger.warning(
            "call_id=%s BYO llm endpoint failed %d consecutive turns, ending call",
            call_id,
            MAX_CONSECUTIVE_LLM_ERRORS,
        )
        try:
            # Fixed text: the endpoint that would compose a line is what broke.
            # In the language the agent's voice speaks now.
            spoken = current_language() if current_language else language
            handle = session.say(
                spoken_lines(spoken).llm_failure, allow_interruptions=False
            )
            await handle.wait_for_playout()
        except Exception:
            logger.exception(
                "call_id=%s BYO llm goodbye failed; proceeding to hangup", call_id
            )
        if on_fire is not None:
            on_fire()
        # Shutdown alone leaves the phone leg connected.
        await _drop_call_room(
            ctx, bridge_state if bridge_state is not None else {}, call_id
        )
        ctx.shutdown(reason=BYO_LLM_FAILURE_END_REASON)

    @session.on("error")
    def _on_llm_error(ev: Any) -> None:
        if fired["value"]:
            return
        error = getattr(ev, "error", None)
        if not isinstance(error, LLMError) or error.recoverable:
            return
        consecutive["errors"] += 1
        logger.warning(
            "call_id=%s non-recoverable llm error %d/%d: %s",
            call_id,
            consecutive["errors"],
            MAX_CONSECUTIVE_LLM_ERRORS,
            str(error.error)[:200],
        )
        if consecutive["errors"] < MAX_CONSECUTIVE_LLM_ERRORS:
            return
        fired["value"] = True
        if bridge_state is not None:
            # This goodbye hangs up: a session close meanwhile must not.
            bridge_state["llm_giveup_fired"] = True
        task = asyncio.ensure_future(_announce_and_hangup())
        tasks.add(task)
        task.add_done_callback(tasks.discard)

    @session.on("conversation_item_added")
    def _on_assistant_turn(ev: Any) -> None:
        if getattr(ev.item, "role", None) == "assistant":
            consecutive["errors"] = 0


async def mark_call_answered(call_id: UUID) -> bool:
    """Transition a dialing/ringing call to ``in_progress`` and stamp ``answered_at``.

    Called when the SIP participant's ``sip.callStatus`` reaches ``active``
    (see :func:`is_sip_answer_signal`). The ``answered_at`` stamp is the
    pickup timestamp, distinct from ``started_at`` (dial time), and is what
    :func:`on_call_end` bills from.

    Returns ``True`` iff this call actually transitioned a row. Idempotent and
    race-safe by construction: the guard matches only a not-yet-answered,
    non-terminal row, so a duplicate attribute event, the API's slightly-later
    ``dialing`` write, or an already-terminal call all fall through to a no-op
    (and return ``False``). The ``state_change`` event is written only on a
    real transition, so observers see exactly one ``dialing → in_progress``.
    The boolean lets the caller latch its dedupe flag on success only, so a
    signal that arrives a hair before the ``dialing`` write can be retried.
    """
    now = datetime.now(timezone.utc)
    async with session_scope() as session:
        result = await session.execute(
            update(Call)
            .where(
                Call.id == call_id,
                Call.status.in_(("dialing", "ringing")),
                Call.answered_at.is_(None),
            )
            .values(status="in_progress", answered_at=now)
            .returning(
                Call.organization_id,
                Call.direction,
                Call.from_e164,
                Call.to_e164,
                Call.agent_id,
                Call.metadata_,
                Call.transport,
            )
        )
        row = result.one_or_none()
        transitioned = row is not None
        if transitioned:
            (
                organization_id,
                direction,
                from_e164,
                to_e164,
                agent_id,
                meta,
                transport,
            ) = row
            # Outbound calls are `dialing` here (we never write `ringing` for
            # them); inbound rows are written `ringing` by `open_inbound_call`.
            session.add(
                CallEvent(
                    call_id=call_id,
                    kind="state_change",
                    payload={
                        "from": "ringing" if direction == "inbound" else "dialing",
                        "to": "in_progress",
                    },
                )
            )
            await fanout_call_event(
                session,
                organization_id=organization_id,
                event_type=_STATUS_TO_CALL_EVENT["in_progress"],
                event_id=call_id,
                data={
                    "id": str(call_id),
                    "status": "in_progress",
                    "direction": direction,
                    "from": from_e164,
                    "to": to_e164,
                    "agent_id": str(agent_id) if agent_id else None,
                    **transport_data(transport),
                    **caller_hidden_data(direction, meta),
                },
            )
        await session.commit()
    return transitioned


async def _revive_skipped_texts(call_id: UUID) -> None:
    """The call is over (every end path runs ``on_call_end``): texts skipped
    for it that the voice agent never got go back to the text agent. Never
    blocks or fails the shutdown."""
    try:
        async with session_scope() as db:
            call = await db.get(Call, call_id)
            if call is None:
                return
            n = await threads.requeue_skipped_for_call(db, call)
            await db.commit()
        if n:
            logger.info("call_id=%s requeued %d skipped texts", call_id, n)
    except Exception:
        logger.exception("call_id=%s requeue of skipped texts failed", call_id)


async def on_call_end(
    call_id: UUID,
    room_name: str,
    status_override: str | None = None,
    end_reason_override: str | None = None,
    *,
    failure_code: str | None = None,
    talked: bool = True,
) -> None:
    """Finalize the ``Call`` row when the session ends.

    Called from a shutdown callback registered against ``ctx``. Egress handles
    the recording on its own (see :mod:`hailhq.voicebot.recording`). This marks
    the call with the final status (``"completed"`` by default), sets
    ``ended_at = now()``, and records one raw ``usage_events`` row with the
    call duration in milliseconds.

    ``status_override`` lets the entrypoint pass a SIP-derived terminal
    status (e.g. ``"no_answer"`` from ``DisconnectReason.USER_UNAVAILABLE``)
    when the call ended without a real conversation; in those cases
    ``end_reason_override`` carries the lowercased DisconnectReason name
    for operational triage. ``None`` for both keeps the existing happy-path
    behavior (``status="completed"``, ``end_reason`` unchanged).

    ``talked=False``: no agent ever ran for the person (a conversation from
    the browser that ended first), so nothing is billed.

    Idempotent against a row that is already terminal: the status UPDATE is
    guarded ``status NOT IN terminal``, so if the reconciler sweeper (or a
    prior shutdown) already closed this call, this call no-ops, it does not
    overwrite the recorded outcome, emit a contradictory ``state_change``, or
    write a duplicate ``usage_events`` row (``usage_events.ref`` is not unique).
    The pool release still runs unconditionally (it is idempotent) so the
    number is never leaked regardless of which writer recorded the terminal.

    No money math happens here. The website's private rater converts the
    raw units into a dollar debit against ``account_credits`` using its
    private cents-per-unit rates. Self-host operators (no website running)
    see ``usage_events`` accumulate as a generic analytics primitive they
    can query directly.
    """
    now = datetime.now(timezone.utc)

    async with session_scope() as session:
        # Pull started_at + organization_id in the same txn we'll write back.
        # Falls back to recording_duration_ms when started_at is missing
        # (call failed before SIP answered → no billable duration).
        stmt = select(
            Call.status,
            Call.started_at,
            Call.answered_at,
            Call.organization_id,
            Call.recording_duration_ms,
            Call.metadata_,
            Call.direction,
            Call.from_e164,
            Call.to_e164,
            Call.agent_id,
            Call.transport,
        ).where(Call.id == call_id)
        row = (await session.execute(stmt)).one_or_none()
        if row is None:
            logger.warning("on_call_end: call_id=%s not found", call_id)
            return
        (
            prior_status,
            started_at,
            answered_at,
            organization_id,
            recording_duration_ms,
            call_metadata,
            direction,
            from_e164,
            to_e164,
            agent_id,
            transport,
        ) = row

        # Bill from pickup (answered_at) when we have it, ring time before the
        # callee answered isn't conversation and isn't billable. Fall back to
        # started_at (dial time) for legacy rows or calls that closed without a
        # recorded answer.
        billed_from = answered_at or started_at
        if billed_from is not None:
            duration_ms = max(0, int((now - billed_from).total_seconds() * 1000))
        elif recording_duration_ms is not None:
            duration_ms = int(recording_duration_ms)
        else:
            duration_ms = 0

        final_status = status_override or "completed"
        # Always populate end_reason, the call_end_reason ENUM + CHECK
        # constraint requires it for terminal rows. Defaults:
        #   - status='completed' with no override → 'normal_hangup'
        #   - any other override-less terminal write → 'unknown' (defensive;
        #     in practice the entrypoint passes both overrides together).
        if end_reason_override is not None:
            final_end_reason = end_reason_override
        elif final_status == "completed":
            final_end_reason = CallEndReason.NORMAL_HANGUP.value
        else:
            final_end_reason = CallEndReason.UNKNOWN.value
        # Guard on a non-terminal status: if the reconciler sweeper already
        # force-closed this call (or a prior shutdown finalized it), this write
        # must lose cleanly rather than overwrite the recorded outcome. Whether
        # the row actually transitioned gates the event + the bill below.
        failure_values = {}
        if (
            final_status == "failed"
            and final_end_reason == CallEndReason.SIP_TRUNK_FAILURE.value
            and failure_code == DESTINATION_NOT_ALLOWED
        ):
            failure_values["metadata_"] = Call.metadata_.op("||")(
                cast({"failure_code": failure_code}, JSONB)
            )
            call_metadata = {**(call_metadata or {}), "failure_code": failure_code}
        failure_message = call_failure_message(
            final_status, call_metadata or {}, final_end_reason
        )
        result = await session.execute(
            update(Call)
            .where(Call.id == call_id, Call.status.not_in(TERMINAL_CALL_STATUSES))
            .values(
                status=final_status,
                end_reason=final_end_reason,
                ended_at=now,
                # Egress writes recording metadata independently.
                **failure_values,
            )
        )
        transitioned = (result.rowcount or 0) > 0
        if transitioned:
            # Terminal state_change so observers see the full lifecycle, not
            # just queued→dialing. Same transaction as the status UPDATE, they
            # commit atomically. `prior_status` is whatever the row held coming
            # in (in_progress on a normal call, dialing on a no-answer/busy).
            session.add(
                CallEvent(
                    call_id=call_id,
                    kind="state_change",
                    payload={
                        "from": prior_status,
                        "to": final_status,
                        "reason": final_end_reason,
                        **(
                            {"failure_message": failure_message}
                            if failure_message
                            else {}
                        ),
                    },
                )
            )
            event_type = _STATUS_TO_CALL_EVENT.get(final_status)
            if event_type is not None:
                await fanout_call_event(
                    session,
                    organization_id=organization_id,
                    event_type=event_type,
                    event_id=call_id,
                    data={
                        "id": str(call_id),
                        "status": final_status,
                        "direction": direction,
                        "from": from_e164,
                        "to": to_e164,
                        "agent_id": str(agent_id) if agent_id else None,
                        "end_reason": final_end_reason,
                        **transport_data(transport),
                        **caller_hidden_data(direction, call_metadata),
                        **(
                            {"failure_message": failure_message}
                            if failure_message
                            else {}
                        ),
                    },
                )
        # Idempotent and order-independent, free the pool number regardless of
        # which writer recorded the terminal status, so it is never leaked. In
        # the same transaction as the status update: a rollback (e.g. failed
        # usage_events insert) must also unwind the release so the sweeper
        # backstop can retry. No-op for non-pool calls.
        await release_pool_reservation(session, call_id=call_id)
        usage_event_id: str | None = None
        # Bill when the call actually consumed minutes. Two sufficient
        # conditions, deliberately OR'd:
        #   - `answered_at` set: the SIP leg went active, so someone (or
        #     something) picked up. This is what lets a voicemail box
        #     (status=no_answer) or a call that died mid-conversation
        #     (status=failed) still bill for the minutes it burned.
        #   - status='completed': the historical test, kept so a completed
        #     call whose answer signal never landed, a DB blip inside
        #     `mark_call_answered`, a missed `sip.callStatus` event, a legacy
        #     row predating `answered_at`, or the `recording_duration_ms`
        #     fallback above, is still billed rather than silently free.
        # A genuine no-answer satisfies neither and stays unbilled. An
        # already-terminal row (transitioned is False) was billed, or
        # deliberately not, by whoever closed it first. Hail's own welcome
        # call, a free trial call (hailhq.core.call_trial) and a talk from the
        # browser on the free minutes (hailhq.core.browser_calls) are never
        # billed: no usage row, so the rater charges nothing.
        billable = (
            talked
            and (answered_at is not None or final_status == "completed")
            and not hail_pays(call_metadata)
            and not (call_metadata or {}).get(CALL_TRIAL_META)
            and not is_free_talk(transport, call_metadata)
        )
        if transitioned and billable and duration_ms > 0:
            usage = UsageEvent(
                organization_id=organization_id,
                channel="voice",
                units=duration_ms,
                # Recording is included in the call price.
                ref=str(call_id),
            )
            session.add(usage)
            await session.flush()
            usage_event_id = str(usage.id)
        if transitioned and not talked:
            # Nothing will be billed: give the money back to the next call now.
            await session.execute(
                delete(CallBalanceHold).where(CallBalanceHold.call_id == call_id)
            )
        await session.commit()

    await _revive_skipped_texts(call_id)
    if usage_event_id is not None:
        # The caller waits for it once the line is down (finish_pending): a
        # slow website must not hold up the end of the call.
        notify_usage_event_recorded(usage_event_id)


# ChatMessage.metrics key -> turn payload key, per turn role. The payload
# keeps the timing names older voice_metrics rows used.
_TURN_TIMINGS: dict[str, dict[str, str]] = {
    "user": {
        "transcription_delay": "transcription_delay",
        "end_of_turn_delay": "end_of_utterance_delay",
        "on_user_turn_completed_delay": "on_user_turn_completed_delay",
    },
    "assistant": {
        "llm_node_ttft": "ttft",
        "tts_node_ttfb": "ttfb",
        "e2e_latency": "e2e_latency",
        "playback_latency": "playback_latency",
    },
}


def attach_event_handlers(
    session: AgentSession,
    call_id: UUID,
    *,
    speech_allowed: Callable[[], bool] | None = None,
    holding: Callable[[], bool] | None = None,
) -> set[asyncio.Task[None]]:
    """Wire AgentSession events to ``call_events`` row writes.

    Returns the set of pending row-write tasks so the caller can ``gather``
    them before final cleanup; without this, fire-and-forget writes from the
    last few events can be cut off by shutdown. Handlers schedule async work
    via ``asyncio.ensure_future`` because LiveKit's EventEmitter dispatches
    sync callbacks.

    Per-turn timings come from committed ChatMessage.metrics, so they stay
    associated with the correct user or assistant turn, including the last one.

    ``holding``: whether the agent is on hold. A user turn that did not end the
    hold is marked, so a process that takes the call over stays on hold.
    https://docs.livekit.io/testing/observability/data/#per-turn-latency
    """
    tasks: set[asyncio.Task[None]] = set()

    def _spawn(kind: str, payload: dict[str, Any]) -> None:
        task = asyncio.ensure_future(write_call_event(call_id, kind, payload))
        tasks.add(task)
        task.add_done_callback(tasks.discard)

    @session.on("conversation_item_added")
    def _on_item(ev: Any) -> None:
        item = ev.item
        role = getattr(item, "role", None)
        if role == "user":
            kind = "user_turn"
        elif role == "assistant":
            kind = "agent_turn"
        else:
            return
        metrics = getattr(item, "metrics", {}) or {}
        # Only persist numeric measurements.
        timings = {}
        for source, target in _TURN_TIMINGS[role].items():
            value = metrics.get(source)
            if type(value) in (int, float) and math.isfinite(value) and value >= 0:
                timings[target] = value
        text = getattr(item, "text_content", "") or ""
        if kind == "agent_turn":
            # Mirror the TTS sanitizer: a turn that was never spoken
            # (tool-syntax leakage, "..." placeholders) is not part of the
            # conversation and must not be recorded as one. Its timings
            # still go in a voice_metrics row.
            text = (
                speech_text(text) if speech_allowed is None or speech_allowed() else ""
            )
            if not text:
                if timings:
                    _spawn(
                        "voice_metrics",
                        {"message_id": item.id, "role": role, **timings},
                    )
                return
        payload = {"role": role, "text": text, **timings}
        if kind == "user_turn" and holding is not None and holding():
            payload[KEPT_HOLD] = True
        # These are speech wall times, not the time a delayed STT event reached DB.
        for key in ("started_speaking_at", "stopped_speaking_at"):
            value = metrics.get(key)
            if type(value) in (int, float) and math.isfinite(value) and value > 0:
                payload[key] = value
        _spawn(kind, payload)

    @session.on("function_tools_executed")
    def _on_tools(ev: Any) -> None:
        # `calls` carries per-call arguments (FunctionCall.arguments is the
        # raw JSON string the LLM produced) so consumers can show *what* a
        # tool did. Keypad tools keep only how many keys they pressed
        # (KEYPAD_TOOLS): keys can spell an account number. String values are
        # capped recursively (nested dicts/lists included) so a long
        # SMS/email body can't bloat the event row. The legacy `tools`
        # name list stays for older readers.
        #
        # Each call also says how it went: `ok` is True when the tool did
        # it and False when it refused (a Refusal answer). A call without
        # `ok` has an unknown result: the tool raised, and a send may have
        # gone out first. A keypad tool that raised says `ok: false`, so a
        # failed press never reads as keys pressed. Hail's own tools add `started_at` / `ended_at`
        # (wall times, the clock of the speech times). A framework tool
        # Hail does not wrap gets `ok` from its output's error flag only.
        # Rows written before this have neither.
        def _cap(v: Any) -> Any:
            if isinstance(v, str) and len(v) > 200:
                return v[:200] + "…"
            if isinstance(v, dict):
                return {k: _cap(x) for k, x in v.items()}
            if isinstance(v, list):
                return [_cap(x) for x in v]
            return v

        outputs = list(getattr(ev, "function_call_outputs", None) or [])
        calls = []
        for index, c in enumerate(ev.function_calls):
            raw = getattr(c, "arguments", "") or ""
            # RecursionError too: deeply nested JSON from a model must not
            # lose the event (it fails open, as for malformed JSON).
            try:
                parsed = _cap(json.loads(raw)) if raw else {}
            except (ValueError, RecursionError):
                parsed = {"_raw": _cap(raw)}
            if c.name in KEYPAD_TOOLS:
                # Keys can spell an account number, one press at a time too:
                # keep only how many. LiveKit repairs malformed JSON (with
                # json_repair) and runs the tool, so the count repairs it too.
                # Not LiveKit's parser: it logs a warning of its own.
                try:
                    pressed = json.loads(raw) if raw else {}
                except (ValueError, RecursionError):
                    try:
                        pressed = json_repair.loads(raw)
                    except Exception:  # the event still goes out, with 0 keys
                        pressed = raw
                # Some models send the arguments as a JSON string inside JSON:
                # LiveKit unwraps them and runs the tool, so unwrap them too.
                while isinstance(pressed, str) and pressed != raw:
                    try:
                        pressed = json.loads(pressed)
                    except (ValueError, RecursionError):
                        break
                parsed = {"keys": key_count(pressed)}
            entry: dict[str, Any] = {"name": c.name, "args": parsed}
            # Only this event's runs: another batch's wait for their own.
            outcome = pop_tool_outcome(session, c)
            if outcome is not None:
                entry.update(outcome)
                if c.name in KEYPAD_TOOLS:
                    # A keypad tool that raised pressed nothing it can vouch
                    # for: say it failed, never leave it to read as pressed.
                    entry.setdefault("ok", False)
            elif index < len(outputs):
                entry["ok"] = not getattr(outputs[index], "is_error", False)
            calls.append(entry)
        drop_stale_tool_outcomes(session)
        _spawn(
            "tool_call",
            {"tools": [c.name for c in ev.function_calls], "calls": calls},
        )

    @session.on("error")
    def _on_error(ev: Any) -> None:
        _spawn("error", {"error": str(ev.error)[:500]})

    return tasks


async def entrypoint(ctx: JobContext) -> None:
    # LiveKit jobs spawn separately from main; configure in every job process.
    # https://docs.livekit.io/testing/observability/tracing/
    configure_telemetry("hail-voicebot")
    # Plugins load lazily too: cover loggers created since import.
    hide_private_log_fields()
    if not telemetry_enabled():
        await _run_call(ctx)
        return
    connect_livekit_tracing()
    # LiveKit's job_entrypoint span is current here: tag_context() tags it too.
    bind_root()
    try:
        raw = json.loads(ctx.job.metadata or "{}")
    except ValueError:
        raw = {}
    carrier = raw.get("hail_trace_context", {}) if isinstance(raw, dict) else {}
    parent = TraceContextTextMapPropagator().extract(
        carrier if isinstance(carrier, dict) else {}
    )
    if not trace.get_current_span(parent).get_span_context().is_valid:
        # Inbound: no API trace to join, so stay under job_entrypoint.
        parent = None
    identity = raw.get("hail_actor_identity", {}) if isinstance(raw, dict) else {}
    identity = identity if isinstance(identity, dict) else {}
    # Inbound dispatches carry no organization yet; _run_call sets it once
    # the call is opened.
    if identity.get("organization_id"):
        try:
            # The dispatch carries ids only; look up the org name and email here.
            org_id = UUID(str(identity["organization_id"]))
            user_id = (
                UUID(str(identity["user_id"])) if identity.get("user_id") else None
            )
            async with session_scope() as db:
                identity = {
                    **identity,
                    **await resolve_identity(
                        db,
                        org_id,
                        user_id,
                        actor_kind=identity.get("actor_kind", "agent"),
                    ),
                }
        except Exception:
            logger.warning("actor telemetry lookup failed")
    with identity_scope(identity):
        await _run_traced_call(ctx, parent)


async def _run_traced_call(ctx: JobContext, parent) -> None:
    span = trace.get_tracer("hailhq").start_span(
        "invoke_agent hail-voicebot",
        context=parent,
        attributes={
            **get_identity(),
            "gen_ai.operation.name": "invoke_agent",
            "gen_ai.agent.name": "hail-voicebot",
        },
    )

    settlement_registered = [False]

    async def finish_trace() -> None:
        if settlement_registered[0]:
            return
        if span.is_recording():
            span.end()
        await asyncio.to_thread(flush_telemetry)

    ctx.add_shutdown_callback(finish_trace)
    token = otel_context.attach(trace.set_span_in_context(span, parent))
    try:
        await _run_call(
            ctx, telemetry_span=span, settlement_registered=settlement_registered
        )
    except BaseException as exc:
        span.record_exception(exc)
        if not settlement_registered[0]:
            # Otherwise _shutdown ends the span with the final call status.
            span.end()
        await asyncio.to_thread(flush_telemetry)
        raise
    finally:
        otel_context.detach(token)


def recording_role(identity: str, call_id: UUID) -> str:
    """A remote participant's name on the recording's timeline: a person a
    handover or a call flow ring connected, else the caller."""
    if is_handover_leg(identity, call_id) or is_forward_leg(identity, call_id):
        return "handover_contact"
    return "caller"


async def start_call_recording(ctx: JobContext, call_id: UUID) -> CallRecorder | None:
    """Start recording an answered call: in this process (``RECORDED_BY``
    "hail", the recorder is returned) or with LiveKit Egress (None)."""
    if call_recording.RECORDED_BY == "hail":
        return await CallRecorder.start(
            call_id,
            ctx.room,
            role_of=lambda identity: recording_role(identity, call_id),
        )
    await start_recording(call_id, ctx.room.name, ctx.api)
    return None


def stop_walk_capture(task: asyncio.Future | None) -> None:
    """The call ended: a recording the call flow walk started adds no more
    audio, also one whose start is still running (it stops the moment the
    start returns). The upload comes later (:func:`finish_walk_recording`)."""
    if task is None:
        return

    def _stop(done: asyncio.Future) -> None:
        if done.cancelled() or done.exception() is not None:
            return
        started = done.result()
        if started:
            started.stop_capture()

    if task.done():
        _stop(task)
    else:
        task.add_done_callback(_stop)


def agent_stops_egress(walk_recording: asyncio.Future | None) -> bool:
    """The agent's shutdown stops a LiveKit Egress it started itself; one the
    call flow walk started is stopped once, by :func:`finish_walk_recording`."""
    return call_recording.RECORDED_BY != "hail" and walk_recording is None


async def finish_walk_recording(
    ctx: JobContext, call_id: UUID, task: asyncio.Future | None
) -> None:
    """End a recording the call flow walk started, when no agent took the
    call over: stop it and save the file (or stop the Egress). A slow or
    failed start never holds the shutdown more than a few seconds."""
    if task is None:
        return
    started: CallRecorder | None = None
    # Only a cancel sent during the wait below is for this task: it stops
    # the shutdown chain after the cleanup, as finish_recording does.
    cancels = asyncio.current_task().cancelling()
    own_cancel: asyncio.CancelledError | None = None
    try:
        started = await asyncio.wait_for(asyncio.shield(task), timeout=6)
    except (Exception, asyncio.CancelledError) as exc:
        if (
            isinstance(exc, asyncio.CancelledError)
            and asyncio.current_task().cancelling() > cancels
        ):
            own_cancel = exc
        logger.warning("call_id=%s recording start did not finish", call_id)
        task.cancel()
        # Bounded: the start's cleanup writes the call row.
        await asyncio.wait({task}, timeout=6)
    if call_recording.RECORDED_BY != "hail":
        # Stopped even on a cancel: the row must not stay "starting".
        await stop_recording(call_id, ctx.api, ctx.room.name)
    elif started is not None:
        started.stop_capture()
        try:
            await started.finish()
        finally:
            if own_cancel is not None:
                raise own_cancel
    if own_cancel is not None:
        raise own_cancel


async def finish_recorders(
    ctx: JobContext,
    call_id: UUID,
    recorder: list[CallRecorder],
    walk_recording: asyncio.Future | None,
) -> None:
    """Last in an agent's shutdown chain: save this agent's recording, and a
    recording the call flow walk started before the agent took the call."""
    try:
        if recorder:
            await recorder[0].finish()
    finally:
        await finish_walk_recording(ctx, call_id, walk_recording)


def flow_records(metadata: dict[str, Any]) -> bool:
    """True when the call's flow switch records the whole call."""
    flow = metadata.get("flow")
    return isinstance(flow, dict) and flow.get("recording_enabled") is True


def flow_language(metadata: dict[str, Any]) -> str | None:
    flow = metadata.get("flow")
    return flow.get("language") if isinstance(flow, dict) else None


def stop_ringback_at_speech(
    session: AgentSession,
    bridge_state: dict[str, Any],
    tasks: set[asyncio.Task[None]],
) -> None:
    """The caller hears ringback while a call flow rang and this agent is set
    up (:func:`answer_check.start_caller_ringback`): end it at the agent's
    first word."""

    @session.on("agent_state_changed")
    def _on_state(ev: Any) -> None:
        if getattr(ev, "new_state", None) != "speaking":
            return
        if "ringback" not in bridge_state:
            return
        task = asyncio.create_task(answer_check.stop_caller_ringback(bridge_state))
        tasks.add(task)
        task.add_done_callback(tasks.discard)


async def say_recording_notice(session: AgentSession, language: str | None) -> bool:
    """Tell the caller the call is recorded, in the flow's language, and
    wait until it is said. True when it was said to its end. Best effort: an
    error is logged."""
    try:
        handle = session.say(
            spoken_lines(language).recording_notice, allow_interruptions=False
        )
        await handle
        return not getattr(handle, "interrupted", False)
    except Exception as exc:
        logger.warning("recording notice not said (%s)", type(exc).__name__)
        return False


async def opening_tells_recording(
    metadata: dict[str, Any], bridge_state: dict[str, Any], call_id: UUID
) -> bool:
    """Whether the agent's opening says the call is recorded, after the AI
    line: when the agent records the call and no call flow told the caller
    (a flow that records says it before the greeting, or in its walk).
    Read after the walk: an agent step can turn recording on."""
    if flow_records(metadata) or bridge_state.get("recording_notice_said"):
        return False
    return await will_record(call_id)


def walks_first(metadata: dict[str, Any]) -> bool:
    """True when an inbound call's flow starts with a step other than an
    agent: the walk runs before any session is built."""
    flow = metadata.get("flow")
    step = metadata.get("flow_step")
    if not isinstance(flow, dict) or not step:
        return False
    node = next((n for n in flow.get("nodes") or [] if n.get("key") == step), None)
    return node is not None and node.get("kind") != "agent"


# How long the walk's shutdown waits for a ring to hang up its legs and
# record their outcomes.
WALK_CLEANUP_SECONDS = 10.0


async def _close_after_notices(api: Any, bridge_state: dict[str, Any]) -> None:
    """Close the walk's API client once the ring's notice posts end."""
    await wait_notices(bridge_state)
    await api.aclose()


async def _walk_flow(
    ctx: JobContext,
    metadata: dict[str, Any],
    bridge_state: dict[str, Any],
    captured: dict[str, Any],
    legs: LegTracker,
    *,
    answer_event: asyncio.Event,
    answer_tasks: set[asyncio.Task[None]],
    telemetry_span: Any,
    settlement_registered: list[bool] | None,
    connected_seconds: int | None = None,
) -> dict[str, Any] | None:
    """Run the call flow before any agent (:mod:`hailhq.voicebot.flow_walk`).

    Until an agent takes over, this function's shutdown callback ends the
    call: it stops the walk (the ring hangs up its legs), records the legs
    and closes the call row. It does nothing once ``agent_started`` is set,
    since the agent path's own shutdown then owns the end. Returns the
    agent's metadata, or None when no agent runs.

    ``connected_seconds``: a person is already on the line with the caller
    (see :func:`hailhq.voicebot.flow_walk.stay_connected`), for at most this
    long. No step runs."""
    call_id: UUID = metadata["call_id"]
    room_name = ctx.room.name
    api = (
        AgentApiClient(settings.hail_api_url, settings.hail_internal_secret)
        if settings.hail_internal_secret
        else None
    )
    shutdown_identity = get_identity()

    async def _walk_shutdown_body() -> None:
        recorded = False
        # The recording ends with the call, before the walk's cleanup.
        stop_walk_capture(bridge_state.get("recording_task"))
        try:
            walk = bridge_state.get("walk_task")
            if walk is not None and not walk.done():
                walk.cancel()
                await asyncio.wait({walk}, timeout=WALK_CLEANUP_SECONDS)
            await cancel_flow_cap(bridge_state)
            recording = bridge_state.pop("recording_task", None)
            # A start that finished meanwhile: stop its capture too.
            stop_walk_capture(recording)
            # Worker shutdown while a leg rings or is connected: drop both.
            await drop_handover_leg(ctx, bridge_state, call_id)
            await record_call_legs(call_id, legs.records())
            recorded = True
            await finish_forward(bridge_state, call_id)
            if answer_tasks:
                await asyncio.gather(*list(answer_tasks), return_exceptions=True)
            if api is not None:
                await api.aclose()
            await on_call_end(
                call_id,
                room_name,
                status_override=captured["status"],
                end_reason_override=captured["end_reason"],
                failure_code=captured.get("failure_code"),
            )
            # A ring room close or room teardown still running must not die
            # with the job process, nor wait behind the recording upload.
            await finish_room_teardown(bridge_state, call_id)
            # After the call row: billing never waits on the upload.
            await finish_walk_recording(ctx, call_id, recording)
        finally:
            if not recorded:
                await record_call_legs(call_id, legs.records())
            if telemetry_span is not None:
                telemetry_span.set_attribute(
                    "call.status", captured["status"] or "completed"
                )
                telemetry_span.set_attribute(
                    "call.end_reason", captured["end_reason"] or ""
                )
                telemetry_span.end()
            await asyncio.to_thread(flush_telemetry)
            await finish_pending()

    async def _walk_shutdown() -> None:
        if bridge_state.get("agent_started"):
            return
        with identity_scope(shutdown_identity):
            await _walk_shutdown_body()

    ctx.add_shutdown_callback(_walk_shutdown)
    if settlement_registered is not None:
        settlement_registered[0] = True

    async def _say(line: str, language: str | None, seconds: float) -> None:
        await say_fixed_line(ctx, call_id, line, language, seconds)

    if connected_seconds is not None:
        await stay_connected(
            ctx,
            call_id,
            connected_seconds,
            bridge_state,
            captured=captured,
            # The agent's, as for its own handover; a flow with no agent on
            # the call has only the flow's.
            language=(metadata.get("voice_config") or {}).get("language")
            or flow_language(metadata),
            say=_say,
            # The rest of a recording that had started.
            record=(
                (lambda: start_call_recording(ctx, call_id))
                if bridge_state.get("recording_notice_said")
                else None
            ),
        )
        return None

    walk = asyncio.ensure_future(
        walk_until_agent(
            ctx,
            metadata,
            bridge_state,
            captured=captured,
            say=_say,
            answered=answer_event,
            org_cfgs=await _detect_configs(metadata),
            vad=ctx.proc.userdata.get("vad"),
            api=api,
            record=lambda: start_call_recording(ctx, call_id),
        )
    )
    bridge_state["walk_task"] = walk
    try:
        walked = await walk
    except asyncio.CancelledError:
        if walk.cancelled():
            return None  # the shutdown stopped the walk
        raise
    if walked is not None and api is not None:
        # An agent takes the call: the forward ring's text and email posts
        # may still run on this client. Close it once they end, without
        # holding up the agent.
        bridge_state["walk_api_close"] = asyncio.ensure_future(
            _close_after_notices(api, bridge_state)
        )
    return walked


async def _detect_configs(metadata: dict[str, Any]) -> dict | None:
    """The workspace's model settings, for a ring step that uses the
    ``detect`` answer check; None otherwise or on any error (the check
    then uses Hail's models)."""
    flow = metadata.get("flow") or {}
    if not any(n.get("answer_check") == "detect" for n in flow.get("nodes") or []):
        return None
    try:
        org_raw = metadata.get("organization_id")
        return await resolve_org_configs(UUID(org_raw) if org_raw else None)
    except Exception:
        logger.warning("call_id=%s workspace models unavailable", metadata["call_id"])
        return None


def follow_heard_language(session: AgentSession, voices: CallVoices) -> None:
    """Give ``voices`` the language speech recognition heard in each final
    transcript (Deepgram ``multi`` reports it per transcript), so replies
    are read before they are spoken only after the person speaks another
    language, and that language's voice is made ahead."""

    @session.on("user_input_transcribed")
    def _on_transcript(ev: Any) -> None:
        if not getattr(ev, "is_final", False) or not getattr(ev, "transcript", ""):
            return
        try:
            voices.hear(getattr(ev, "language", None))
        except Exception:
            logger.warning("heard language not kept", exc_info=True)


def follow_caller_language(
    session: AgentSession,
    call_id: UUID,
    metadata: dict[str, Any],
    voices: CallVoices,
    speaks: Callable[[str], bool],
) -> tuple[str, ...]:
    """Let the call follow the person into other languages
    (``hailhq.voicebot.call_languages``): only when the call's
    ``follow_caller_language`` is true (the call's own value, else the
    agent's setting, else the workspace's, set by the API), and only where
    every recognizer hears many languages in one stream. Missing or false
    keeps the call in its one language: recognition in one language hears
    it better. Speech recognition then hears every language a voice of the
    call speaks (``speaks``), each reply gets the voice for the language its
    text is in, and the opening is in the greeting's language. Runs before
    the session starts, so recognition never reconnects mid-call. Returns
    the other languages, for the instructions. Any failure keeps the
    configured language: logged, never raised."""
    if metadata.get("follow_caller_language") is not True:
        return ()
    try:
        if not stt_follows_language(session.stt):
            return ()
        configured = voices.configured
        also = usable_languages(list(SUPPORTED_LANGUAGES), configured, speaks)
        if not also:
            return ()
        greeting = greeting_language(_first_message(metadata), configured)
        disclosure, built_in = _opening_lines(metadata, configured)
        stt_hear_many(session.stt)
        # A custom AI notice is said as written, so with one the opening
        # stays in the configured language.
        voices.follow(also, greeting if disclosure is None or built_in else None)
    except Exception:
        logger.warning(
            "call_id=%s caller language not followed", call_id, exc_info=True
        )
        voices.follow(())
        return ()
    return voices.allowed[1:]


async def _run_call(
    ctx: JobContext, telemetry_span=None, settlement_registered=None
) -> None:
    """The function ``WorkerOptions.entrypoint_fnc`` points at."""
    metadata = parse_metadata(ctx.job.metadata)

    await ctx.connect()

    if metadata.get("transport") == BROWSER:
        # Connecting takes a moment, and the person may have ended it by now.
        browser_call = metadata["call_id"]
        try:
            is_open = await _browser_talk_open(browser_call)
        except Exception:
            await _fail_talk(ctx, browser_call)
            return
        if not is_open:
            await _leave_closed_talk(ctx, browser_call)
            return

    if metadata.get("pbx_check_send"):
        # Ownership check call: only the code sender. The API finalizes the
        # call (status, usage, pool line); no session, no webhook.
        await send_check_code(ctx, metadata["call_id"], metadata["pbx_check_send"])
        return

    if metadata.get("phone_check_code"):
        # Phone check code call: only the code line. The API closes the call
        # (free); no session, no transcript, no event, no webhook.
        language = metadata.get("phone_check_language")
        await say_phone_check_code(
            ctx,
            metadata["call_id"],
            str(metadata["phone_check_code"]),
            language if isinstance(language, str) else None,
        )
        return

    # Only a phone call goes on where it stopped. A conversation from the
    # browser starts again, and the person leaves a silent room before this
    # wait is over.
    if metadata.get("transport") != BROWSER and not await other_agent_gone(ctx.room):
        logger.error(
            "call_id=%s another agent runs this call; leaving",
            metadata.get("call_id"),
        )
        ctx.shutdown(reason="call_has_an_agent")
        return

    inbound = metadata.get("direction") == "inbound"
    # The caller's SIP leg as first seen: it may leave before the leg
    # tracker exists, and the carrier bills it anyway.
    callers: list[rtc.Participant] = []
    if inbound and "call_id" not in metadata:
        if await _end_if_everyone_left(ctx):
            return
        opened = await open_inbound_from_room(ctx, callers.append)
        if opened is None:
            return
        metadata = opened
    call_id: UUID = metadata["call_id"]
    if telemetry_span is not None:
        identity = get_identity()
        identity.setdefault("actor_kind", "agent")
        identity["organization_id"] = str(metadata.get("organization_id", ""))
        if metadata.get("org_name"):
            identity["organization_name"] = metadata["org_name"]
        set_identity(identity)
        telemetry_span.set_attributes(identity)
        telemetry_span.set_attribute("call_id", str(call_id))
        telemetry_span.set_attribute(
            "organization_id", str(metadata.get("organization_id", ""))
        )
        telemetry_span.set_attribute("agent_id", str(metadata.get("agent_id", "")))
        tag_context(
            channel="voice",
            direction=metadata.get("direction") or "outbound",
            agent_id=metadata.get("agent_id"),
            call_id=call_id,
            from_=metadata.get("from_e164"),
            to=metadata.get("to_e164"),
        )

    # Captured terminal status / end_reason set by the SIP-participant
    # disconnect handler below. Read by `_shutdown` to override the default
    # `"completed"` status when the call actually ended because of busy /
    # no-answer / trunk failure / etc. Mutable container so the closure
    # carries the latest value, not a snapshot.
    captured: dict[str, str | None] = {"status": None, "end_reason": None}

    # Human handover: identity of the contact's leg while one is dialed or
    # connected, and whether it answered. Written by the bridge handle.
    bridge_state: dict[str, Any] = {"human": None, "connected": False}

    # Every SIP leg of the call, for its carrier cost (hailhq.core.call_legs).
    # On a call from the browser the caller is this participant, not a phone.
    browser_person: str | None = (
        metadata.get("browser_identity")
        if metadata.get("transport") == BROWSER
        else None
    )
    browser_joined = asyncio.Event()
    legs = LegTracker(
        inbound,
        lambda identity: is_handover_leg(identity, call_id),
        lambda identity: is_forward_leg(identity, call_id),
        bridge_state.setdefault("live_legs", {}),
        browser_person=browser_person,
    )
    # Ring rooms report their legs here too (hailhq.voicebot.ring_room).
    bridge_state["legs"] = legs

    @ctx.room.on("participant_disconnected")
    def _on_participant_disconnected(participant: rtc.RemoteParticipant) -> None:
        legs.left(participant)
        if browser_person is not None and participant.identity == browser_person:
            handle_browser_disconnect(ctx, participant, captured, bridge_state, call_id)
            return
        handle_sip_disconnect(ctx, participant, captured, bridge_state, call_id)

    # The process that ran this call died: go on where it stopped. An
    # outbound job has nothing in its metadata that says so: the call row
    # does. The room may be empty by now, when the other party hung up.
    resume: CallResume | None = None
    if metadata.get("resumed") or not inbound:
        try:
            resume = await take_over(ctx, call_id, bridge_state)
        except Exception:
            logger.exception("call_id=%s could not read the call's state", call_id)
            if (
                metadata.get("resumed")
                or other_party_leg(ctx.room) is not None
                or connected_person(ctx.room) is not None
            ):
                # Someone is on the line and nothing says what was said or
                # who is connected: hang up, never leave them in silence. The
                # stale call sweeper closes the row if this write fails too.
                party = other_party_leg(ctx.room)
                person = connected_person(ctx.room)
                for _participant in ctx.room.remote_participants.values():
                    legs.seen(_participant)
                await sip_legs.drop_room(ctx, call_id)
                ctx.shutdown(reason="resume_failed")
                # Read once more, now that nobody waits: the legs were up
                # before this process joined, and a call is priced from them.
                late: CallResume | None = None
                try:
                    async with session_scope() as db:
                        late = await resume_call(db, call_id)
                except Exception:
                    logger.warning("call_id=%s leg times unknown", call_id)
                if late is not None:
                    if party is not None:
                        legs.backdate(party.identity, late.used_seconds)
                    if person is not None:
                        legs.backdate(person.identity, late.person_seconds or 0)
                seen = legs.records()
                if late is not None:
                    seen += gone_legs(late, seen, inbound=inbound)
                # Before the call's usage row: the rater prices the legs with it.
                await record_call_legs(call_id, seen)
                await on_call_end(
                    call_id,
                    ctx.room.name,
                    status_override="failed",
                    end_reason_override=CallEndReason.AGENT_ERROR.value,
                )
                await finish_pending()
                return
            # Nobody is in the room yet: an outbound call that starts.

    # Answer detection: flip the call to `in_progress` + stamp `answered_at`
    # the moment the SIP leg's `sip.callStatus` reaches `active` (callee
    # picked up). We watch BOTH `participant_attributes_changed` (the status
    # flips after the participant already exists) and `participant_connected`
    # (covers the case where the leg is already active when we register), plus
    # a one-shot scan of current participants, mirroring the SDK's own
    # `wait_for_participant_attribute`. A local flag dedupes; `mark_call_answered`
    # is idempotent regardless, so a missed dedupe is still safe.
    answer_tasks: set[asyncio.Task[None]] = set()
    answered = {"done": False}
    answer_event = asyncio.Event()
    # Set on the answer signal itself, before `mark_call_answered` writes it.
    sip_answered = asyncio.Event()
    if resume is not None:
        answered["done"] = True
        answer_event.set()
        sip_answered.set()

    def _maybe_mark_answered(participant: rtc.Participant) -> None:
        # The person in the browser is on the line as soon as they join.
        in_browser = (
            browser_person is not None and participant.identity == browser_person
        )
        if in_browser:
            browser_joined.set()
        if answered["done"] or not (in_browser or is_sip_answer_signal(participant)):
            return
        sip_answered.set()
        logger.info("call_id=%s participant answered, marking in_progress", call_id)

        async def _run() -> None:
            # Latch the dedupe flag only once the row actually transitioned, so
            # a signal seen a hair before the API's `dialing` commit (guard
            # no-op) is retried by a later attribute event rather than dropped.
            # `mark_call_answered` is idempotent, so the brief window in which a
            # duplicate event schedules a second task is harmless.
            if await mark_call_answered(call_id):
                answered["done"] = True
                answer_event.set()

        task = asyncio.ensure_future(_run())
        answer_tasks.add(task)
        task.add_done_callback(answer_tasks.discard)

    @ctx.room.on("participant_connected")
    def _on_participant_connected(participant: rtc.RemoteParticipant) -> None:
        legs.seen(participant)
        _maybe_mark_answered(participant)

    @ctx.room.on("participant_attributes_changed")
    def _on_participant_attributes_changed(
        _changed: Any, participant: rtc.Participant
    ) -> None:
        legs.seen(participant)
        _maybe_mark_answered(participant)

    # The SIP leg may already be present/active by the time handlers register.
    for _participant in [*callers, *ctx.room.remote_participants.values()]:
        legs.seen(_participant)
        _maybe_mark_answered(_participant)
    if resume is not None:
        # The legs were up before this process joined. The caller too when they
        # left while the call was read: a call is priced from its legs.
        party = other_party_leg(ctx.room)
        if (billed := party or next(iter(callers), None)) is not None:
            legs.backdate(billed.identity, resume.used_seconds)
        if (person := connected_person(ctx.room)) is not None:
            legs.backdate(person.identity, resume.person_seconds or 0)

        # With the other party gone the call ends below: a contact still on the
        # line is hung up at once, not listened to.
        if (
            party is not None
            and resume.person_seconds is None
            and not await _confirm_contact(ctx, call_id, bridge_state)
        ):
            await record_call_legs(call_id, legs.records())
            await on_call_end(
                call_id,
                ctx.room.name,
                status_override="failed",
                end_reason_override=CallEndReason.AGENT_ERROR.value,
            )
            await finish_pending()
            return
        if bridge_state.get("person_known"):
            resume = await _record_connected(call_id, metadata, resume)

    # A person had answered and is gone: they hung up while no process ran the
    # call, which ends it as it does with one (handle_sip_disconnect).
    person_left = (
        resume is not None
        and resume.person_seconds is not None
        and connected_person(ctx.room) is None
    )
    # The person left after the row was answered and before the agent ran.
    left_unheard = False
    if browser_person is not None:
        caller_here = await _browser_person_joined(
            ctx.room, browser_person, browser_joined
        )
        if caller_here:
            try:
                talk_answered = await _browser_talk_answered(call_id)
            except Exception:
                await _fail_talk(ctx, call_id)
                return
            if not talk_answered:
                await _leave_closed_talk(ctx, call_id)
                return
            answered["done"] = True
            answer_event.set()
        if bridge_state.get("ending"):
            # They joined and left again: the disconnect handler started the
            # hang-up, and no session will close the row.
            caller_here = False
        if not caller_here:
            # The join handler may still be writing the answer.
            await asyncio.gather(*list(answer_tasks), return_exceptions=True)
            left_unheard = answered["done"]
    else:
        caller_here = not (inbound or resume is not None) or (
            other_party_leg(ctx.room) is not None and not person_left
        )
    if not caller_here:
        # The caller hung up while the Call row was being opened (DB plus
        # the org-name lookup), before the disconnect handler existed. Close
        # the row now instead of starting a session in an empty room that
        # would bill until the soft cap.
        logger.info(
            "call_id=%s %s left before the agent joined",
            call_id,
            "connected person" if person_left else "caller",
        )
        seen = legs.records()
        if resume is not None:
            seen += gone_legs(resume, seen, inbound=inbound)
        # Before the call's usage row: the rater prices the legs with it.
        await record_call_legs(call_id, seen)
        # `call.answered` went out, so an answered one completes.
        status = "completed" if left_unheard else "canceled"
        try:
            await on_call_end(
                call_id,
                ctx.room.name,
                status_override=status if resume is None else None,
                end_reason_override=CallEndReason.NORMAL_HANGUP.value,
                talked=browser_person is None,
            )
        finally:
            # Also when the write failed: whoever is still on the line must
            # not stay there in silence.
            if browser_person is not None:
                await _delete_talk_room(ctx, call_id)
            elif person_left or connected_person(ctx.room) is not None:
                await sip_legs.drop_room(ctx, call_id)
            await finish_pending()
            ctx.shutdown(reason="person_left" if person_left else "caller_left")
        return

    # A silent contact _confirm_contact just hung up can still be listed in the
    # room until LiveKit reports the leave: ``connected`` is False then.
    if (
        resume is not None
        and (person := connected_person(ctx.room)) is not None
        and (bridge_state["connected"] or is_forward_leg(person.identity, call_id))
    ):
        # A handover or forward had connected a person: they and the caller
        # talk on, and no agent speaks over them.
        await _walk_flow(
            ctx,
            metadata,
            bridge_state,
            captured,
            legs,
            answer_event=answer_event,
            answer_tasks=answer_tasks,
            telemetry_span=telemetry_span,
            settlement_registered=settlement_registered,
            connected_seconds=resume.person_seconds_left(
                sip_legs.allowed_seconds(person)
            ),
        )
        return

    # A call taken over before any agent had it walks its flow, whatever the
    # first step is now.
    no_agent_yet = metadata.get("resumed") and metadata.get("agent_id") is None
    if inbound and (walks_first(metadata) or no_agent_yet):
        if resume is not None:
            # No agent had the call yet: its flow starts again, in the time
            # left. An agent it reaches opens the call as usual.
            metadata = {**metadata, "max_duration_seconds": resume.seconds_left}
            resume = None
        # The call flow rings a phone (or ends) before any agent runs.
        walked = await _walk_flow(
            ctx,
            metadata,
            bridge_state,
            captured,
            legs,
            answer_event=answer_event,
            answer_tasks=answer_tasks,
            telemetry_span=telemetry_span,
            settlement_registered=settlement_registered,
        )
        if walked is None:
            return
        metadata = walked

    # The agent had already spoken: it goes on, with no greeting, answering
    # machine check or AI notice. One that had not opens the call as usual.
    # One that waits for the caller to speak first owes no opening: the words
    # they already said are what it answers.
    goes_on = resume is not None and (
        said_opening(resume)
        or (
            inbound
            and not _first_message(metadata)
            and _opening_lines(metadata, None)[0] is None
            and any(turn.role == "user" for turn in resume.turns)
        )
    )

    vad = ctx.proc.userdata["vad"]
    voice_cfg = metadata.get("voice_config") or {}
    voice_id_override = voice_cfg.get("voice_id")
    language = voice_cfg.get("language")
    try:
        # Loading + decrypting the org's BYO config, decrypting the per-call
        # llm key, and building the session must all sit inside this guard: a
        # malformed org id (ValueError), a decrypt failure after a
        # HAIL_PROVIDER_SECRET_KEY rotation (InvalidToken) or an unset key
        # (SecretKeyMissing), a DB error (SQLAlchemyError), a malformed
        # dispatch-metadata shape build_session indexes into (TypeError, e.g.
        # an unhashable `voice_config.language`), and a provider ctor that
        # rejects an absent key with its own ValueError (e.g. the speechmatics
        # plugin), and the turn-detector model cache miss (MultilingualModel
        # raises a bare RuntimeError when the HF files were never downloaded,
        # e.g. a self-host that skipped `download-files`) are none of them
        # ProviderKeyError, but they all mean "can't honor this call's
        # provider config". Convert them so they fail fast through the same
        # clean finalize path below instead of escaping entrypoint() raw and
        # leaking the pool number. UnsafeUrlError (raised by
        # assert_public_https_url) is itself a ValueError subclass, so it's
        # covered by the tuple below. ProviderKeyError subclasses
        # RuntimeError, so it must be re-raised untouched before the tuple
        # or it would be double-wrapped.
        try:
            org_id_raw = metadata.get("organization_id")
            org_id = UUID(org_id_raw) if org_id_raw else None
            llm_cfg = decrypt_llm_metadata(metadata.get("llm"))
            if llm_cfg is not None:
                # A per-call BYO base_url was only resolved once, at POST
                # /calls time, re-check here (off the event loop) so a DNS
                # rebind between then and now can't slip a private/metadata
                # address past the guard the way the org BYO path already
                # re-checks in resolve_org_configs below.
                llm_cfg["base_url"] = await asyncio.to_thread(
                    assert_public_https_url, llm_cfg["base_url"]
                )
            # Hail's welcome call runs on Hail's models, never on the
            # workspace's own endpoint or keys.
            org_cfgs = await resolve_org_configs(
                None if hail_pays(metadata) else org_id, skip_llm=llm_cfg is not None
            )
            org_tts = org_cfgs.get("tts")
            language = language or (org_tts.params.get("language") if org_tts else None)
            session = build_session(
                llm_cfg,
                vad,
                org_cfgs=org_cfgs,
                voice_id_override=voice_id_override,
                language=language,
                voice_id_explicit=metadata.get("voice_id_explicit") is True,
                voice_provider=voice_cfg.get("voice_provider"),
            )
            # The voice for another language the call speaks: the same
            # settings, picked for that language. Where the call's voice
            # cannot speak it, Hail's voice keeps the gender it started with.
            # A code Hail does not speak runs in English, as in build_session:
            # the language tables have no row for it.
            voice_language = language if language in SUPPORTED_LANGUAGES else None
            call_voices = CallVoices(
                voice_language or "en",
                session.tts,
                partial(
                    build_tts,
                    org_cfgs.get("tts"),
                    voice_id_override,
                    voice_id_explicit=metadata.get("voice_id_explicit") is True,
                    voice_provider=voice_cfg.get("voice_provider"),
                    keep_gender=call_voice_gender(
                        org_cfgs.get("tts"),
                        voice_id_override,
                        voice_language,
                        voice_cfg.get("voice_provider"),
                    ),
                ),
            )
        except ProviderKeyError:
            raise
        except (
            SecretKeyMissing,
            InvalidToken,
            ValueError,
            TypeError,
            RuntimeError,
            SQLAlchemyError,
        ) as exc:
            raise ProviderKeyError(f"could not load provider config: {exc}") from exc
    except ProviderKeyError as exc:
        logger.warning("provider key error for call_id=%s: %s", call_id, exc)
        captured["end_reason"] = CallEndReason.PROVIDER_KEY_ERROR.value
        captured["status"] = "failed"
        await write_call_event(call_id, "provider_key_error", {"detail": str(exc)})
        # `ctx.add_shutdown_callback(_shutdown)` below (which is what normally
        # drives `on_call_end` -> status/end_reason write + pool release) has
        # not been registered yet at this point in entrypoint, session build
        # fails before we ever reach that line. Finalize directly here so a
        # BYO build failure still releases the pool reservation and closes
        # out the Call row, exactly like every other terminal path does.
        # This path ends the call itself: a call flow walk before it no
        # longer does.
        bridge_state["agent_started"] = True
        # A recording the walk started ends with the call, not after the
        # steps below.
        stop_walk_capture(bridge_state.get("recording_task"))
        await on_call_end(
            call_id,
            ctx.room.name,
            status_override=captured["status"],
            end_reason_override=captured["end_reason"],
            # No agent ran: a conversation from the browser costs nothing.
            talked=browser_person is None,
        )
        # Shutdown alone leaves the phone leg on a silent line.
        if legs.any_up():
            try:
                await _drop_call_room(ctx, bridge_state, call_id)
            except Exception as exc:
                logger.error(
                    "call_id=%s room teardown failed after a provider key error (%s)",
                    call_id,
                    type(exc).__name__,
                )
        await record_call_legs(call_id, legs.records())
        # A recording the call flow walk started ends with the call.
        await finish_walk_recording(
            ctx, call_id, bridge_state.pop("recording_task", None)
        )
        await finish_pending()
        ctx.shutdown(reason="provider_key_error")
        return

    # AgentSession-level close events that aren't already covered by the SIP
    # participant_disconnected handler above: `error` (LLM/STT/TTS crash) and
    # `job_shutdown` (worker shutdown signal). Only stamp end_reason if the
    # SIP path hasn't already claimed it.
    @session.on("close")
    def _on_session_close(ev: Any) -> None:
        if captured["end_reason"] is not None:
            return
        reason = getattr(ev, "reason", None)
        if reason == "error":
            captured["end_reason"] = CallEndReason.AGENT_ERROR.value
            captured["status"] = "failed"
        elif reason == "job_shutdown":
            captured["end_reason"] = CallEndReason.WORKER_SHUTDOWN.value
            captured["status"] = "failed"

    close_tasks: set[asyncio.Task[None]] = set()

    def _person_connected() -> bool:
        """A handover contact or a forwarded person is on the line."""
        forward = bridge_state.get("forward") or {}
        return bool(
            bridge_state.get("picked_up")
            or bridge_state.get("connected")
            or forward.get("bridged")
        )

    def _words_waited() -> bool:
        """Words said while the goodbye was written waited for it to play:
        they keep the call open too, however short, and reach the session
        now, so the reply after end_call answers them."""
        if agent.speech_length.words_waiting <= 0:
            return False
        agent.speech_length.release_waiting()
        return True

    def _other_hang_up() -> bool:
        """Another path ends the call: a shutdown, a teardown, or a goodbye
        that hangs up by itself (time limit, own model giving up), which can
        fire while this waits on a ring."""
        return bool(
            shutting_down
            or bridge_state.get("ending")
            or bridge_state.get("soft_cap_fired")
            or bridge_state.get("llm_giveup_fired")
        )

    async def _end_after_close(reason: str) -> None:
        # A contact phone that still rings may be answered: wait for it.
        # While someone is connected the two people talk without the agent,
        # and the leg handlers end the call when they hang up. A pick-up
        # still being checked, or a forward still moving in, can give the
        # caller back to the closed session: keep waiting until the leg is
        # gone, then hang up.
        while contact_may_join(bridge_state) or _person_connected():
            if _other_hang_up():
                return
            await asyncio.sleep(SESSION_CLOSED_RING_CHECK_SECONDS)
        if _other_hang_up():
            return
        logger.warning(
            "call_id=%s agent session closed (%s); ending call", call_id, reason
        )
        # With no phone leg up yet (an outbound call still dialing) nobody
        # hears a line: dropping the room stops the dial, so nobody answers
        # into a silent call.
        try:
            if reason == "error" and legs.any_up():
                # The session is gone: a fresh one says the line in the house
                # voice, so it works when the call's own voice was what failed.
                await say_fixed_line(
                    ctx,
                    call_id,
                    spoken_lines(language).llm_failure,
                    language,
                    SESSION_CLOSED_LINE_SECONDS,
                )
        except Exception:
            # The line is best effort: the call still ends.
            logger.exception("closing line failed after the session closed")
        finally:
            try:
                await _drop_call_room(ctx, bridge_state, call_id)
            except Exception:
                logger.exception("room teardown failed after the session closed")
            # Also when the teardown failed: shutdown deletes the room again.
            ctx.shutdown(reason=reason)

    # A session that closes by itself (a model, voice or speech-to-text
    # error LiveKit gave up on) leaves the phone leg on a silent line until
    # the other person hangs up: no shutdown path runs. End the call once no
    # contact or forwarded person rings or is connected.
    @session.on("close")
    def _hang_up_after_close(ev: Any) -> None:
        reason = getattr(ev, "reason", None)
        reason = str(getattr(reason, "value", reason) or "session_closed")
        if (
            shutting_down
            or bridge_state.get("ending")
            # The time-limit goodbye hangs up by itself, also when it fails.
            or bridge_state.get("soft_cap_fired")
            or bridge_state.get("llm_giveup_fired")
            or reason in ("job_shutdown", "participant_disconnected")
        ):
            return
        task = asyncio.ensure_future(_end_after_close(reason))
        close_tasks.add(task)
        task.add_done_callback(close_tasks.discard)

    def _on_soft_cap_fired() -> None:
        captured["end_reason"] = CallEndReason.SOFT_CAP_REACHED.value
        # Status stays None → on_call_end falls back to "completed".

    agent_hangup = make_agent_hangup(ctx, captured, bridge_state, call_id)
    # Whether the other party talked over the goodbye, for end_call.
    speech = SpeechTracker()
    # Set in _shutdown_body; read by the recovery and hold checks.
    shutting_down = False
    # AMD's clients. Its classifier also backs the phone menu check and the
    # hold check, so it closes only at shutdown, after the last check ends.
    amd_models: AMDModels | None = None

    def may_prompt() -> bool:
        """The agent may speak up on its own: the call is not ending, and no
        handover contact has picked up (the agent is muted then)."""
        return (
            not shutting_down
            and captured["end_reason"] is None
            and not bridge_state.get("picked_up")
            and not bridge_state.get("connected")
        )

    hold_classifier = HoldClassifier(
        lambda: (
            own_classifier((amd_models.llm, []), session.llm)[0]
            if amd_models is not None
            else None
        ),
        lambda: build_hold_classifier(
            session, org_cfgs=org_cfgs, llm_override=llm_cfg is not None
        ),
        call_id=call_id,
    )
    hold = Hold(
        session,
        classifier=hold_classifier,
        can_speak=may_prompt,
        call_id=call_id,
    )

    @session.on("user_state_changed")
    def _on_speech_state(ev: Any) -> None:
        speech.on_state(getattr(ev, "new_state", None), time.monotonic())
        agent.speech_length.on_state(
            getattr(ev, "new_state", None),
            time.monotonic(),
            agent_speaking=session.agent_state == "speaking",
        )

    @session.on("error")
    def _on_reply_error(ev: Any) -> None:
        agent.on_session_error(ev)

    @session.on("agent_state_changed")
    def _on_agent_state(ev: Any) -> None:
        if getattr(ev, "new_state", None) == "speaking":
            # The reply that carried the hold note plays: the note is said.
            agent._hold_note_unsaid = False
        agent.speech_length.on_agent_state(
            getattr(ev, "old_state", None),
            getattr(ev, "new_state", None),
            time.monotonic(),
        )
        if getattr(ev, "new_state", None) == "thinking" and still_working(session):
            # Back to a held tool after its "I'm on it" line: words that
            # waited get their short answer now (answer_while_working).
            agent.speech_length.notify_free()

    metadata["recording_notice"] = await opening_tells_recording(
        metadata, bridge_state, call_id
    )
    knowledge = call_knowledge(metadata)
    party_task = asyncio.create_task(party_on_line(call_id, metadata))
    # Hail's own model fits the greeting to the AI notice while the phone
    # rings (see fit_first_message). Not on a customer's own model: their
    # greeting would go to a model they did not choose.
    own_model = llm_cfg is not None or org_cfgs.get("llm") is not None
    fit_task: asyncio.Task[str | None] | None = None
    if not goes_on and blends_greeting(metadata, language, not own_model):
        notice, built_in = _opening_lines(metadata, language)
        fit_task = asyncio.create_task(
            fit_first_message(_first_message(metadata), notice, built_in, call_id)
        )

    def fitted_line() -> str | None:
        """The fitted greeting if it is ready now. A fit still running is
        cancelled: the greeting never waits for it."""
        if fit_task is None:
            return None
        if not fit_task.done():
            fit_task.cancel()
            logger.info(
                "call_id=%s greeting fit not ready, saying the line as written",
                call_id,
            )
            return None
        return None if fit_task.cancelled() else fit_task.result()

    soft_cap_seconds = (
        resume.limit_seconds if resume is not None else call_limit_seconds(metadata)
    )
    # One deadline for the time-limit goodbye, the soft-end note and
    # extend_call (hailhq.voicebot.call_time). Every call has one.
    call_limit = CallLimit(
        soft_cap_seconds,
        bridge_state,
        base_seconds=resume.base_limit_seconds if resume is not None else None,
    )
    # One keypad handle for the send_dtmf tool and the phone menu's tool.
    send_key = make_agent_send_dtmf(ctx, call_id)
    try:
        agent_tools, agent_api = await build_tools_safely(
            metadata,
            call_id,
            agent_hangup,
            send_key,
            make_agent_bridge(
                ctx,
                session,
                call_id,
                bridge_state,
                handover_seconds=metadata.get("handover_max_duration_seconds")
                or HANDOVER_DEFAULT_MAX_SECONDS,
                on_cap_fired=_on_soft_cap_fired,
                language=language,
                watch=lambda identity: _contact_spoke(ctx, session, identity),
                caller_e164=metadata.get("from_e164") if inbound else None,
                caller_pbx=inbound and bool(metadata.get("pbx")),
                org_cfgs=org_cfgs,
                vad=vad,
                current_language=lambda: call_voices.current,
            ),
            # Both always run: words that wait are let through also when
            # the call stays open for other speech.
            spoke_since=lambda t: any(
                [speech.talked_since(t, time.monotonic()), _words_waited()]
            ),
            cancel_bridge=make_bridge_cancel(ctx, call_id, bridge_state),
            prompt=lambda text: _prompt_agent(session, bridge_state, text),
            hold=hold.start,
            time_limit=call_limit,
            # Built with the tools, but held back: the agent gets it once the
            # load's access check says it uses the knowledge base
            # (``_add_search_tool``). The greeting never waits for the check.
            search_knowledge=knowledge.search if knowledge is not None else None,
            # The still-working line: not into a phone menu, not while the
            # other party has the agent on hold, not before the opening.
            # ``agent`` is set below, before any tool can run.
            can_speak=lambda: (
                may_prompt()
                and not hold.active
                and not agent._opening_pending
                and (agent.phone_menu is None or not agent.phone_menu.active)
            ),
        )
        search_tool = next((t for t in agent_tools if t.info.name == SEARCH_TOOL), None)
        agent_tools = [t for t in agent_tools if t.info.name != SEARCH_TOOL]
        known, member = await party_task
        # Setup help is for the workspace's own members, not its customers.
        agent_tools = for_other_party(agent_tools, member=member)
        agent_tools = without_trial_extend(agent_tools, metadata)
        tool_names = [t.info.name for t in agent_tools]
        if agent_tools:
            logger.info("call_id=%s agent tools enabled: %s", call_id, tool_names)
    finally:
        # A lookup still running here (setup failed or was cancelled) must not
        # outlive the call setup.
        if not party_task.done():
            party_task.cancel()
    if known is not None and stt_takes_keyterms(session.stt):
        # The STT then spells the known name right. Keyterm detection stays
        # off: a wrong detected term degrades recognition for the whole call.
        session.update_options(keyterms=[known.name])

    def instructions_for(also: Sequence[str]) -> str:
        return build_instructions(
            metadata.get("system_prompt"),
            instructions_direction(metadata),
            language=language,
            # send_email reaches members and contacts that have an email.
            other_party="\n\n".join(
                part
                for part in (
                    (
                        other_party_section(
                            known.name, can_email=known.has_email, tool_names=tool_names
                        )
                        if known is not None
                        else None
                    ),
                    (
                        call_resumed_section(
                            # Never a tool this call lacks (build_instructions).
                            [
                                (t.name, t.ok)
                                for t in resume.tools
                                if t.name in tool_names
                            ]
                        )
                        if goes_on
                        else None
                    ),
                )
                if part
            )
            or None,
            clock=_call_clock(metadata, inbound),
            tool_names=tool_names,
            also=also,
            # The greeting's language, when the opening is in it.
            start=call_voices.opening if call_voices.opening in also else None,
        )

    # The other languages the call follows the person into, set before the
    # session opens its recognition stream.
    also = follow_caller_language(
        session,
        call_id,
        metadata,
        call_voices,
        partial(org_tts_speaks, org_cfgs.get("tts")),
    )
    agent = SpeechSanitizingAgent(
        # After a takeover too: what they say before the first reply is kept
        # and answered by it, not by a second reply.
        opening_pending=not inbound or goes_on,
        **({"chat_ctx": stored_chat(resume)} if goes_on else {}),
        knowledge=knowledge,
        # The other party's number first: the numbers they hear are mostly
        # local to them.
        spell_region=number_region(
            *(
                (metadata.get("from_e164"), metadata.get("to_e164"))
                if inbound
                else (metadata.get("to_e164"), metadata.get("from_e164"))
            ),
            # A conversation from the browser has neither number.
            metadata.get("business_e164"),
        ),
        instructions=instructions_for(also),
        tools=agent_tools,
    )
    agent.hold = hold
    agent.call_voices = call_voices
    if also:

        async def name_again(left: Sequence[str]) -> None:
            # A language whose voice failed mid-call: the instructions name
            # only the ones a voice speaks, so later replies match it.
            with contextlib.suppress(Exception):
                await agent.update_instructions(instructions_for(left))

        call_voices.on_drop = name_again
        follow_heard_language(session, call_voices)
        if call_voices.opening is not None:
            # The greeting's voice, made off the loop while the call connects.
            call_voices.prepare(call_voices.opening)
        if goes_on:
            # Speech recognition is new, so it has heard nothing: the first
            # reply gets the voice for the language the call was in.
            call_voices.hear(last_language(resume, call_voices.allowed))
    # The hold check's house classifier also checks words said before a reply
    # was heard (short_speech.answered_by_reply). Not on a call with the
    # customer's own model: its text goes to no other model for an optional
    # check, and those words always get a reply.
    if not customer_model(org_cfgs, llm_override=llm_cfg is not None):
        agent.waited_words_llm = hold_classifier
    search_task = (
        asyncio.create_task(_add_search_tool(agent, knowledge, search_tool))
        if knowledge is not None and search_tool is not None
        else None
    )
    # Music starts a hold only once a person is on the line and no phone menu
    # plays: before that, the menu handling and the opening own the silence.
    hold.can_hold = lambda: agent.phone_menu is None or not agent.phone_menu.active
    hold.can_auto_hold = lambda: (
        may_prompt() and not agent._opening_pending and hold.can_hold()
    )
    event_tasks = attach_event_handlers(
        session,
        call_id,
        speech_allowed=lambda: agent.phone_menu is None or not agent.phone_menu.active,
        holding=lambda: hold.active,
    )
    stop_ringback_at_speech(session, bridge_state, event_tasks)
    opening_language = OpeningLanguage(call_voices, agent)

    # Explicitly prevent LiveKit project observability from silently retaining
    # audio outside Hail's workspace choice and storage lifecycle.
    # A silent contact hung up at a takeover can still be listed: the agent
    # listens to the other party, never to that leg.
    party = other_party_leg(ctx.room) if resume is not None else None
    await session.start(
        agent=agent,
        room=ctx.room,
        record=False,
        room_options=room_options(party.identity if party is not None else None),
        # Hail controls calls through its API/tools, with no RemoteSession client.
        # https://docs.livekit.io/reference/python/livekit/agents/
        session_host=False,
    )

    # The person in the browser left while the agent was set up: it never
    # spoke, so the shutdown bills nothing.
    talked = browser_person is None or not bridge_state.get("ending")

    # A call flow that records the call tells the caller before the
    # recording starts: just before the greeting, unless the walk did.
    notice_done = asyncio.Event()
    if not flow_records(metadata) or bridge_state.get("recording_notice_said"):
        notice_done.set()
    # When the agent's opening says the call is recorded (recording_notice,
    # see speak_greeting), the recording starts once that part has played.
    opening_told = asyncio.Event()
    if not metadata.get("recording_notice"):
        opening_told.set()
    # The in-process recorder, once the call is answered and records.
    recorder: list[CallRecorder] = []
    # Set when shutdown begins: a recorder that starts later adds no audio.
    capture_over = {"done": False}

    # The call flow walk's recording, read now: the same recording goes on
    # through this agent, and this agent's shutdown stops and saves it
    # (finish_recorders), whatever happens to record_answered_call.
    walk_recording = bridge_state.get("recording_task")

    async def record_answered_call() -> None:
        if walk_recording is not None:
            return
        # Record nothing during ringing or on unanswered calls.
        await answer_event.wait()
        await notice_done.wait()
        await opening_told.wait()
        started = await start_call_recording(ctx, call_id)
        if started is not None:
            recorder.append(started)
            if capture_over["done"]:
                started.stop_capture()

    recording_task = asyncio.create_task(record_answered_call())

    async def finish_recording() -> None:
        # Runs after _shutdown (chained below): billing never waits on upload.
        if not answered["done"] or not opening_told.is_set():
            # Unanswered, or the opening never told the person the call is
            # recorded: nothing was recorded.
            recording_task.cancel()
            await asyncio.gather(recording_task, return_exceptions=True)
            return
        # This runs in finally blocks after an earlier cancel: only a cancel
        # sent during the wait below (cancelling() goes up) is for this task.
        cancels = asyncio.current_task().cancelling()
        own_cancel: asyncio.CancelledError | None = None
        try:
            await asyncio.wait_for(asyncio.shield(recording_task), timeout=6)
        except (Exception, asyncio.CancelledError) as exc:
            # A job shutdown that cancels this task stops it, after the
            # cleanup below. A start that ended on its own cancel does not.
            if (
                isinstance(exc, asyncio.CancelledError)
                and asyncio.current_task().cancelling() > cancels
            ):
                own_cancel = exc
            # A failed or slow start never stops the shutdown chain.
            logger.warning("call_id=%s recording start did not finish", call_id)
            recording_task.cancel()
            # Bounded: the start's cleanup writes to the database and can
            # wait on the call's row lock. The stale recording sweep fixes a
            # row it leaves behind.
            await asyncio.wait({recording_task}, timeout=6)
        # The hail upload runs after the room teardown (below). An Egress
        # is stopped even on a cancel: LiveKit may have started it, and the
        # row must not stay "starting".
        if agent_stops_egress(walk_recording):
            await stop_recording(call_id, ctx.api, ctx.room.name)
        if own_cancel is not None:
            raise own_cancel

    room_name = ctx.room.name

    soft_cap_task: asyncio.Task[None] | None = None
    soft_end_task: asyncio.Task[None] | None = None
    # The limit counts from here, before AMD and before the greeting, so
    # it bounds the whole call from pickup. Starting it after those
    # would let a 20s detection window plus greeting playout
    # (`session.say` awaits full playout) push the real ceiling ~30s
    # past what the operator configured. The CallLimit was built
    # earlier for the tools; arm() starts its clock now, so building
    # the tools does not take seconds off the call. The cap task is
    # cancelled in `_shutdown` on every other exit path.
    call_limit.arm(used=resume.used_now if resume is not None else 0)
    #
    # When the cap actually fires (vs being cancelled by a natural
    # hangup) _on_soft_cap_fired stamps end_reason='soft_cap_reached'
    # before ctx.shutdown so the shutdown callback writes it.
    soft_cap_task = asyncio.create_task(
        soft_cap_announce_and_hangup(
            ctx,
            session,
            call_id,
            soft_cap_seconds,
            on_fire=_on_soft_cap_fired,
            bridge_state=bridge_state,
            language=language,
            current_language=lambda: call_voices.current,
            limit=call_limit,
        )
    )
    # The bridge handle cancels it when the handover contact answers.
    bridge_state["soft_cap_task"] = soft_cap_task
    # The private note shortly before the limit: finish, confirm the
    # outcome, or extend. Only once the agent may speak freely.
    soft_end_task = asyncio.create_task(
        warn_before_end(
            session,
            call_limit,
            call_id,
            has_extend_tool=extend_call.NAME in tool_names,
            ready=lambda: (
                not agent._opening_pending
                and not (agent.phone_menu is not None and agent.phone_menu.active)
            ),
        )
    )

    if llm_cfg is not None:
        # Mode B (per-call BYO endpoint) only, see arm_byo_llm_giveup. Mode A
        # fails over across the house chain; mode C either falls back or
        # already failed fast above as provider_key_error.
        #
        # status='failed' alongside the reason, matching every other member of
        # the agent-failure group (agent_error, worker_shutdown,
        # provider_key_error): the call ended because the brain never worked.
        # Billing is unaffected, on_call_end bills on `answered_at`.
        def _on_byo_llm_giveup() -> None:
            # During the time-limit goodbye the call ends as the limit.
            if bridge_state.get("soft_cap_fired"):
                return
            captured["end_reason"] = CallEndReason.LLM_ENDPOINT_FAILED.value
            captured["status"] = "failed"

        arm_byo_llm_giveup(
            ctx,
            session,
            call_id,
            event_tasks,
            on_fire=_on_byo_llm_giveup,
            language=language,
            current_language=lambda: call_voices.current,
            bridge_state=bridge_state,
        )

    shutdown_identity = get_identity()
    # Watcher for texts the caller sends during the call. Started at the end of
    # the entrypoint; `shutting_down` stops a late start after `_shutdown_body`
    # has run (both run on the same event loop, so the check is atomic).
    text_watch_task: asyncio.Task[None] | None = None
    recovery = ConversationRecovery(
        session,
        on_exhausted=agent_hangup,
        # While a handover rings the agent still talks with the caller; once
        # the phone picks up the agent is muted. A hold pauses recovery: the
        # other party asked the agent to wait. The same test runs again after
        # the goodbye, before the hang-up. A send still running after its
        # "I'm on it" line pauses it too: the agent owes the next words.
        can_recover=lambda: (
            may_prompt() and not hold.active and not still_working(session)
        ),
        is_person=lambda: agent.phone_menu is None or not agent.phone_menu.active,
        # Set while the contact's phone rings.
        is_ringing=lambda: bridge_state.get("dial_task") is not None,
        call_id=call_id,
    )
    agent.recovery = recovery

    async def _shutdown_body() -> None:
        nonlocal shutting_down
        shutting_down = True
        if fit_task is not None:
            fit_task.cancel()
        legs_recorded = False
        try:
            await recovery.aclose()
            await hold.aclose()
            # Never close the classifier under a running check: let the
            # menu finish its check first.
            if agent.phone_menu is not None:
                await agent.phone_menu.aclose()
            if amd_models is not None:
                await amd_models.aclose()
            await close_models(hold_classifier.owned)
            # The voices made for the other languages the call followed.
            await call_voices.aclose()
            if soft_end_task is not None and not soft_end_task.done():
                soft_end_task.cancel()
                await asyncio.gather(soft_end_task, return_exceptions=True)
            # The bridge swaps in the handover cap once a contact answers.
            cap_task = bridge_state.get("soft_cap_task") or soft_cap_task
            if cap_task is not None and not cap_task.done():
                cap_task.cancel()
                await asyncio.gather(cap_task, return_exceptions=True)
            # Worker shutdown, BYO-LLM give-up or any other end while a
            # contact leg is up: drop both legs, not just the job.
            await drop_handover_leg(
                ctx, bridge_state, call_id, phone_leg_up=legs.any_up
            )
            # Every leg has ended: write them before the slow steps below, so
            # a shutdown timeout cannot lose them.
            await record_call_legs(call_id, legs.records())
            legs_recorded = True
            await answer_check.stop_caller_ringback(bridge_state)
            await finish_answer_post(bridge_state, call_id)
            # The background handover dial, result and notice posts use
            # agent_api: give them a moment before it closes.
            await transfer_call.finish_pending(
                call_id, ANSWER_POST_SHUTDOWN_WAIT_SECONDS
            )
            if text_watch_task is not None and not text_watch_task.done():
                text_watch_task.cancel()
                await asyncio.gather(text_watch_task, return_exceptions=True)
            if search_task is not None and not search_task.done():
                search_task.cancel()
                await asyncio.gather(search_task, return_exceptions=True)
            if event_tasks:
                await asyncio.gather(*list(event_tasks), return_exceptions=True)
            if answer_tasks:
                await asyncio.gather(*list(answer_tasks), return_exceptions=True)
            if agent_api is not None:
                await agent_api.aclose()
            await reconcile_sip_rejection(call_id, captured)
            await on_call_end(
                call_id,
                room_name,
                status_override=captured["status"],
                end_reason_override=captured["end_reason"],
                failure_code=captured.get("failure_code"),
                talked=talked,
            )
        finally:
            # Also when a step above raised: the carrier still billed the legs.
            if not legs_recorded:
                await record_call_legs(call_id, legs.records())
            if telemetry_span is not None:
                telemetry_span.set_attribute(
                    "call.status", captured["status"] or "completed"
                )
                telemetry_span.set_attribute(
                    "call.end_reason", captured["end_reason"] or ""
                )
                telemetry_span.end()
            await asyncio.to_thread(flush_telemetry)

    async def _shutdown() -> None:
        with identity_scope(shutdown_identity):
            await _shutdown_body()

    async def _shutdown_then_finish_recording() -> None:
        # Shutdown callbacks run concurrently in the agents SDK, so chain
        # explicitly: finalizer and usage write first, recording stop after.
        # The recording ends with the call, not after the slow steps below.
        capture_over["done"] = True
        if recorder:
            recorder[0].stop_capture()
        stop_walk_capture(walk_recording)
        try:
            await _shutdown()
        finally:
            try:
                await finish_recording()
            finally:
                try:
                    # A room teardown still running must not die with the
                    # job process, nor wait behind a recording upload.
                    await finish_room_teardown(bridge_state, call_id)
                finally:
                    # The upload needs no room, and can take seconds.
                    try:
                        await finish_recorders(ctx, call_id, recorder, walk_recording)
                    finally:
                        # Last: the job process exits after this, and a price
                        # request still on its way would be lost.
                        await finish_pending()

    # From here this shutdown ends the call; a call flow walk's no longer.
    # It also ends a recording the walk started (finish_recorders).
    bridge_state["agent_started"] = True
    bridge_state.pop("recording_task", None)
    ctx.add_shutdown_callback(_shutdown_then_finish_recording)
    if settlement_registered is not None:
        settlement_registered[0] = True

    # Answering machine detection: classify the greeting before we say
    # anything. The event is written on every call, machine or not, so
    # classification quality is observable per call. A detection failure
    # returns None and the call proceeds exactly as it did before AMD.
    #
    # Skipped outright when the SIP leg is already gone. `captured["status"]`
    # is only ever set by the participant-disconnect handler above, so a
    # non-None value here means busy / no-answer / trunk failure, there is
    # no audio track to classify, and AMD would sit on its 30s backstop
    # before giving up (observed: a leg rejected at :20.475 still held the
    # job until :50.700, then "entrypoint did not exit in time").
    # The opening line's audio, synthesized while AMD listens (opening_audio.py).
    opening: OpeningAudio | None = None
    # The language that audio was made in (``answered_line``), once known.
    opening_made_in: list[str] = []
    if inbound or goes_on:
        # The caller dialed us (or this call was already open): a person is on
        # the line, no machine to detect.
        amd_result = None
    elif captured["status"] is not None:
        logger.info(
            "call_id=%s sip leg already gone (%s), skipping AMD",
            call_id,
            captured["status"],
        )
        amd_result = None
    else:

        async def signal_ready() -> None:
            if metadata.get("await_agent_ready"):
                await ctx.room.local_participant.set_attributes(
                    {VOICE_READY_ATTRIBUTE: "true"}
                )

        amd_models = models = build_amd_models(
            session,
            org_cfgs=org_cfgs,
            llm_override=llm_cfg is not None,
            language=language,
        )

        amd_settled = asyncio.Event()

        async def answered_line() -> list[str]:
            # After the answer, so an unanswered call costs no synthesis (a
            # machine that answers still costs one line). The greeting fit
            # (it runs while the phone rings) gets until the detection's
            # verdict, never longer: a person must not wait on it. A fit not
            # done by then is cancelled and the line is said as written, the
            # line made here.
            await sip_answered.wait()
            if fit_task is not None and not fit_task.done():
                verdict = asyncio.create_task(amd_settled.wait())
                try:
                    await asyncio.wait(
                        {fit_task, verdict}, return_when=asyncio.FIRST_COMPLETED
                    )
                finally:
                    verdict.cancel()
            # Made ahead in the opening's language as known now; the choice
            # is fixed only when it is said (a menu may answer first). A
            # line said in another language is made again then.
            # In that language's voice; the opening sets its voice again
            # when it is said.
            spoken = await opening_language.ahead()
            opening_made_in.append(spoken)
            return [
                text
                for text, _ in opening_parts(
                    metadata,
                    spoken,
                    fitted_line if spoken == call_voices.configured else None,
                )
            ]

        opening = OpeningAudio(session, agent)
        opening.start(answered_line)
        try:
            amd_result = await run_amd(
                session,
                call_id,
                models=models,
                on_ready=signal_ready,
                room=ctx.room,
                send_key=send_key,
            )
        except BaseException:
            await opening.aclose()
            raise
        finally:
            amd_settled.set()
    # A one-word pickup settles before AMD has a transcript. Take the words
    # the session heard, for the opening and for the record. Only on that
    # verdict: after a menu or a timeout the unfinished turn can be a
    # recording. Known limit: the session's transcription is pinned to the
    # call language, and words played before the answer can be in the turn.
    pickup_words = amd_result.transcript if amd_result else None
    if (
        amd_result is not None
        and amd_result.reason == "short_greeting"
        and not pickup_words
    ):
        pickup_words = _heard_so_far(session)
    if not inbound and not goes_on:
        # Not awaited: a slow database connection must not hold the greeting.
        # The shutdown waits for event_tasks. The row keeps its insert time,
        # like every event row: event readers page forward by that time.
        amd_event = asyncio.create_task(
            write_call_event(
                call_id,
                "amd_result",
                {
                    "category": amd_result.category.value if amd_result else None,
                    # Truncated like the `error` payload above: an IVR menu or
                    # a rambling voicemail greeting can run to multiple KB, and
                    # this row is written on every single call.
                    "transcript": ((pickup_words or "")[:500] if amd_result else None),
                    "reason": amd_result.reason if amd_result else "detection_failed",
                    "delay": amd_result.delay if amd_result else None,
                },
            )
        )
        event_tasks.add(amd_event)
        amd_event.add_done_callback(event_tasks.discard)
        if shutting_down:
            # The shutdown may have waited for event_tasks already.
            await amd_event

    async def hangup_no_answer(end_reason: str) -> None:
        # Voicemail or a dead mailbox at pickup, hang up without speaking: a
        # greeting cut by the beep is worse than silence. A mailbox reached
        # after the greeting gets one whole message (core
        # prompts, _MAILBOX_RULES). Mirrors `make_agent_hangup`: delete_room disconnects
        # the phone leg, ctx.shutdown releases the job and drives `_shutdown`.
        captured["status"] = "no_answer"
        captured["end_reason"] = end_reason
        try:
            await _drop_call_room(ctx, bridge_state, call_id)
        except Exception as exc:
            logger.error(
                "call_id=%s room teardown failed after machine detection (%s)",
                call_id,
                type(exc).__name__,
            )
        ctx.shutdown(reason=end_reason)

    async def hangup_machine(category: AMDCategory) -> None:
        logger.info("call_id=%s answered by %s, hanging up", call_id, category.value)
        await hangup_no_answer(amd_end_reason(category))

    if amd_result is not None and amd_result.category in MACHINE_HANGUP_CATEGORIES:
        if opening is not None:
            await opening.aclose()
        await hangup_machine(amd_result.category)
        return

    if amd_result is not None and amd_result.category == MACHINE_IVR_CATEGORY:
        # A phone tree answered. Do NOT speak the greeting here: `session.say`
        # is TTS-only and never invokes the LLM, so the model would get no
        # turn in which to press a key, observed in production as the agent
        # reciting its disclosure into a "press one / press two" menu while
        # the tree timed out. `generate_reply` is a real LLM turn with
        # `send_dtmf` attached when the call has it, which is what actually
        # navigates the menu; without it the no-keys menu prompt is used.
        # The disclosure is deferred, not dropped: `arm_deferred_greeting`
        # speaks it once speech is classified as a person, or after a bounded
        # wait when speech cannot be classified.
        logger.info("call_id=%s phone tree detected, navigating", call_id)
        if opening is not None:
            await opening.aclose()
        agent.release_opening()
        arm_deferred_greeting(
            session,
            metadata,
            call_id,
            event_tasks,
            on_greeted=recovery.start,
            agent=agent,
            on_machine=hangup_machine,
            # AMD's classifier, built once per call (see build_amd_models).
            classifier=models.llm,
            opening=opening_language,
            fitted=fitted_line,
            on_told=opening_told.set,
        )
        session.generate_reply(
            instructions=ivr_navigation_instructions(amd_result.transcript, tool_names)
        )
    else:
        # AMD holds the greeting for up to its detection window, and the
        # callee can hang up inside it. `AgentSession.say` raises
        # RuntimeError once the activity is torn down, so a greeting that
        # arrives after the session died must not escape entrypoint, the
        # shutdown callback registered above already finalizes the row.
        try:
            await opening_language.ready()
            spoken = opening_language.now()
            if opening is not None and opening_made_in[-1:] not in ([], [spoken]):
                # Made in another language's voice (that voice could not be
                # set when the opening was said):
                # a line that reads the same in both, like the greeting as
                # written, would play in it. speak_greeting makes them again.
                await opening.aclose()
                opening = None
            if not notice_done.is_set():
                try:
                    # In the opening's language when it is not the call's:
                    # the voice speaks that language now.
                    await say_recording_notice(
                        session,
                        (
                            spoken
                            if spoken != call_voices.configured
                            else flow_language(metadata)
                        ),
                    )
                finally:
                    notice_done.set()
            if goes_on:
                # The process died before the recording started, so the notice
                # may not have been heard. No opening says it now. Not said:
                # nothing more is recorded.
                if not opening_told.is_set() and await say_recording_notice(
                    session, spoken
                ):
                    opening_told.set()
                if was_on_hold(resume):
                    # Released first: words held back would not end the hold.
                    agent.release_opening()
                    # Else the silence checks end the call while they are away.
                    await hold.start()
                elif knowledge is not None:
                    # No greeting covers the load, and the reply may answer a
                    # question from before: without the documents the agent
                    # would say it is not sure.
                    await knowledge.loaded(RESUME_KNOWLEDGE_SECONDS)
                if agent._opening_pending:
                    agent.release_opening()
                session.generate_reply(instructions=CALL_RESUMED_NOTE)
            else:
                await speak_greeting(
                    session,
                    metadata,
                    pickup_transcript=pickup_words,
                    on_opened=agent.release_opening,
                    language=spoken,
                    fitted=opening_language.fitted(fitted_line),
                    opening=opening,
                    on_told=opening_told.set,
                    # Nobody spoke at pickup (a no-speech timeout, or another
                    # unsure verdict with no words). Wait as long as an unclassified
                    # menu turn does before greeting (see PhoneMenu).
                    wait_for_answer=(
                        (lambda: agent.answer_or_timeout(GREET_TIMEOUT_SECONDS))
                        if amd_result is not None
                        and amd_result.category == AMDCategory.UNCERTAIN
                        and not pickup_words
                        else None
                    ),
                )
            recovery.start()
        except Exception:
            logger.exception(
                "call_id=%s greeting failed; session closed during detection", call_id
            )
        finally:
            if goes_on and agent._opening_pending:
                # Something above failed: the agent must still answer.
                agent.release_opening()
            # Normally over at the agent's first word. An agent that waits for
            # the caller to speak first, or could not greet, says none.
            await answer_check.stop_caller_ringback(bridge_state)
            if opening is not None:
                await opening.aclose()

    if not shutting_down:
        text_watch_task = asyncio.create_task(
            text_watch.watch_incoming_texts(session, call_id)
        )


__all__ = [
    "AI_DISCLOSURE_LINE",
    "BYO_LLM_FAILURE_END_REASON",
    "CHECK_SEND_DELAY_SECONDS",
    "DTMF_TOOL_NAME",
    "MAX_CONSECUTIVE_LLM_ERRORS",
    "SIP_CALL_STATUS_ACTIVE",
    "SIP_CALL_STATUS_ATTRIBUTE",
    "SOFT_CAP_END_REASON",
    "VOICE_PREAMBLE",
    "VOICE_PREAMBLE_INBOUND",
    "SpeechSanitizingAgent",
    "arm_byo_llm_giveup",
    "arm_deferred_greeting",
    "attach_event_handlers",
    "build_instructions",
    "build_tools_safely",
    "check_arrival",
    "collect_check_digits",
    "disclosure_line",
    "disconnect_reason_to_status",
    "entrypoint",
    "follow_caller_language",
    "follow_heard_language",
    "handle_browser_disconnect",
    "is_sip_answer_signal",
    "make_agent_hangup",
    "make_agent_send_dtmf",
    "mark_call_answered",
    "on_call_end",
    "open_inbound_from_room",
    "opening_instructions",
    "parse_metadata",
    "play_check_line",
    "prewarm",
    "say_fixed_line",
    "say_phone_check_code",
    "send_check_code",
    "soft_cap_announce_and_hangup",
    "speak_greeting",
    "speech_text",
    "write_call_event",
]
