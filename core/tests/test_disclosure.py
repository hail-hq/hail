"""The AI line: direction-aware defaults, workspace and agent templates."""

from __future__ import annotations

import pytest
from hailhq.core.disclosure import (
    BUILT_IN_LINES,
    DEFAULT_INBOUND_LINE,
    DEFAULT_OUTBOUND_LINE,
    after_greeting_text,
    clean_ai_line,
    disclosure_text,
)


def test_outbound_default_with_and_without_org():
    assert (
        disclosure_text("outbound", "Acme Dental")
        == "Hi, I'm an AI calling for Acme Dental."
    )
    assert disclosure_text("outbound", None) == "Hi, I'm an AI."


def test_inbound_default_with_and_without_org():
    assert (
        disclosure_text("inbound", " Acme Dental ")
        == "Thanks for calling Acme Dental. I'm an AI."
    )
    assert disclosure_text("inbound", "") == "Thanks for calling. I'm an AI."


def test_custom_template_without_org_name_keeps_generic_wording():
    line = disclosure_text("inbound", None, template="You reached {org}. I am an AI.")
    assert line == "You reached this number. I am an AI."


def test_after_greeting_line():
    assert after_greeting_text(" Acme ") == "I'm an AI answering for Acme."
    assert after_greeting_text(None) == "I'm an AI."


def test_template_with_placeholder():
    line = disclosure_text("inbound", "Acme", template="You reached {org}. I am an AI.")
    assert line == "You reached Acme. I am an AI."


def test_template_without_placeholder_is_spoken_as_is():
    assert disclosure_text("outbound", "Acme", template="An AI assistant here.") == (
        "An AI assistant here."
    )


def test_blank_template_falls_back_to_default():
    assert disclosure_text(
        "outbound", "Acme", template="   "
    ) == DEFAULT_OUTBOUND_LINE.format(org="Acme")
    assert "X." in DEFAULT_INBOUND_LINE.format(org="X")


def test_template_opening_with_tool_syntax_falls_back_to_default():
    """The voicebot's TTS filter drops a turn that opens with ``[``, ``{`` or a
    backtick, so such a template would leave the call with no AI line."""
    for template in ("[AI] You reached {org}.", "`AI` for {org}", "{x} AI for {org}"):
        assert disclosure_text("inbound", "Acme", template=template) == (
            DEFAULT_INBOUND_LINE.format(org="Acme")
        )
    # A placeholder that resolves to ordinary text is fine.
    assert disclosure_text("inbound", "Acme", template="{org}: AI line.") == (
        "Acme: AI line."
    )


def test_a_line_the_voice_would_not_say_as_written_falls_back_to_default():
    """Markup in a saved template, or in the workspace name filled into it,
    could cut or hide the AI line: the built-in line is said instead, and a
    name with markup is left out of it."""
    assert disclosure_text(
        "outbound", "Acme", template="Hi, I'm an <spell>AI</spell> for {org}."
    ) == DEFAULT_OUTBOUND_LINE.format(org="Acme")
    assert disclosure_text(
        "outbound", "Acme <break/>", template="Hi, I'm an AI for {org}."
    ) == disclosure_text("outbound", None, template="Hi, I'm an AI for {org}.")
    assert disclosure_text("inbound", "Acme `Dental`") == disclosure_text(
        "inbound", None
    )
    assert after_greeting_text("Acme ~~Dental~~") == after_greeting_text(None)


def test_built_in_lines_cover_every_supported_language():
    from hailhq.core.languages import SUPPORTED_LANGUAGES

    assert BUILT_IN_LINES.keys() == SUPPORTED_LANGUAGES.keys()
    for lines in BUILT_IN_LINES.values():
        for named in (lines.outbound, lines.inbound, lines.after_greeting):
            assert named.count("{org}") == 1
            # An org name like "[Beta] Labs" must not open a spoken line.
            assert not named.startswith("{org}")
        for unnamed in (
            lines.unnamed_outbound,
            lines.unnamed_inbound,
            lines.unnamed_after_greeting,
        ):
            assert "{org}" not in unnamed
        # Each direction says its own thing: a call placed, a call answered.
        assert lines.outbound != lines.inbound
        assert lines.unnamed_outbound != lines.unnamed_inbound


def test_built_in_lines_follow_the_call_language():
    assert disclosure_text("outbound", "Acme", language="sv") == (
        "Hej, jag är en AI som ringer från Acme."
    )
    assert disclosure_text("inbound", None, language="fr") == (
        "Merci de votre appel. Je suis une intelligence artificielle."
    )
    assert after_greeting_text("Acme", language="de") == (
        "Ich bin eine KI und spreche für Acme."
    )


def test_unknown_language_and_custom_line_stay_as_before():
    for language in (None, "xx", {"bad": "shape"}):
        assert disclosure_text("outbound", "Acme", language=language) == (
            DEFAULT_OUTBOUND_LINE.format(org="Acme")
        )
    line = disclosure_text("outbound", "Acme", template="AI for {org}.", language="sv")
    assert line == "AI for Acme."


def test_after_greeting_line_never_opens_with_the_org_name():
    for language in BUILT_IN_LINES:
        assert not after_greeting_text("[Beta] Labs", language).startswith("[")


def test_custom_template_without_org_name_fills_in_the_call_language():
    line = disclosure_text(
        "inbound", None, template="Du har nått {org}.", language="sv"
    )
    assert line == "Du har nått det här numret."
    line = disclosure_text("outbound", None, template="For {org}.", language="xx")
    assert line == "For whoever requested this call."


@pytest.mark.parametrize(
    ("raw", "clean"),
    [
        # Invisible characters go: a zero-width joiner, a soft hyphen, a
        # variation selector, a combining grapheme joiner, a Hangul filler.
        ("Hi, I'm an A\u200dI for {org}.", "Hi, I'm an AI for {org}."),
        ("Hi, I'm an A\u00adI for {org}.", "Hi, I'm an AI for {org}."),
        ("Hi, I'm an AI\ufe0f for {org}.", "Hi, I'm an AI for {org}."),
        ("Hi, I'm an A\u034fI for {org}.", "Hi, I'm an AI for {org}."),
        ("Hi, I'm an AI\u3164 for {org}.", "Hi, I'm an AI for {org}."),
        # One Unicode form: full-width letters, decomposed accents.
        ("Hi, I'm an \uff21\uff29 for {org}.", "Hi, I'm an AI for {org}."),
        ("Xin cha\u0300o", "Xin chào"),
        # Nothing left but spaces: not set.
        ("\u200b \u200d", None),
        ("", None),
        (None, None),
    ],
)
def test_clean_ai_line(raw, clean) -> None:
    assert clean_ai_line(raw) == clean


def test_built_in_lines_name_no_role():
    """An agent can be a receptionist, a support agent, a sales caller or a
    person's assistant, and its own greeting says which. The built-in line
    says only that it is an AI, so the caller never hears two roles."""
    english = BUILT_IN_LINES["en"]
    for line in english[:6]:
        for role in ("assistant", "receptionist", "agent", "support"):
            assert role not in line.lower(), line
