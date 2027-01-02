"""The agent-tool registry. New modality = add one module + one line here."""

from __future__ import annotations

from hailhq.core.agent_tools import (
    connected,
    end_call,
    extend_call,
    hail_help,
    list_contacts,
    opt_out_of_calls,
    reached_voicemail,
    read_email,
    search_knowledge,
    send_dtmf,
    send_email,
    send_setup_steps,
    send_sms,
    switch_language,
    thread_history,
    transfer_call,
    wait_for_other_party,
)
from hailhq.core.agent_tools.spec import ToolSpec


def all_tools() -> tuple[ToolSpec, ...]:
    return (
        end_call.SPEC,
        send_dtmf.SPEC,
        extend_call.SPEC,
        transfer_call.SPEC,
        list_contacts.SPEC,
        send_sms.SPEC,
        send_email.SPEC,
        thread_history.SPEC,
        read_email.SPEC,
    )


def integration_tools() -> tuple[ToolSpec, ...]:
    """Tools of the workspace's connected tools. An agent turns them on in
    ``agents.integration_tools``, never in ``tools``. Each conversation binds them (``connected.integration_tool_specs``).
    """
    return connected.SPECS


def known_tool_names() -> frozenset[str]:
    """The names a ``tools`` list may hold: built-in tools only. Tools every
    call keeps (the hold tool, the settings guide) are accepted too, and
    change nothing: they stay on whatever the list says."""
    return frozenset(t.name for t in all_tools()) | unlisted_tool_names()


def unlisted_tool_names() -> frozenset[str]:
    """Tools every call keeps that no ``tools`` list holds (the hold tool,
    the settings guide). A list may name them; the routes drop them before
    storing, since no list turns them off."""
    listed = {t.name for t in all_tools()}
    return frozenset(
        t.name for t in call_tools() if t.on_every_call and t.name not in listed
    )


def integration_tool_names() -> frozenset[str]:
    """The names ``agents.integration_tools`` may hold."""
    return frozenset(t.name for t in integration_tools())


def call_tools() -> tuple[ToolSpec, ...]:
    """Every built-in tool a call can have: the tools a `tools` list may
    name, plus the settings guide, the hold tool, the knowledge search, the
    voicemail tool, the opt-out, the language switch and the setup steps,
    which no list names."""
    return (
        *all_tools(),
        hail_help.SPEC,
        wait_for_other_party.SPEC,
        search_knowledge.SPEC,
        reached_voicemail.SPEC,
        opt_out_of_calls.SPEC,
        switch_language.SPEC,
        send_setup_steps.SPEC,
    )


__all__ = [
    "all_tools",
    "call_tools",
    "integration_tool_names",
    "integration_tools",
    "known_tool_names",
    "unlisted_tool_names",
]
