"""The check on save of a custom AI line: the model's yes or no decides when
the words it gives for a yes are in the line, a failed check refuses the
save, markup the voicebot would cut is refused, and a blank or unchanged
line is not sent."""

from __future__ import annotations

import json

import pytest
from hailhq.core import ai_line_check
from hailhq.core.ai_line_check import (
    REFUSED_MARKUP,
    REFUSED_MIXED_SCRIPT,
    REFUSED_NO_AI,
    REFUSED_UNCHECKED,
    CustomLineRefused,
    check_custom_line,
)
from hailhq.core.disclosure import clean_ai_line

AI_LINE = "Hi, I'm an AI calling for {org}."
RECORDED_LINE = "Hi, I'm an AI calling for {org}. This call is recorded."


def _answer(
    tells_ai: bool = True,
    ai_words: str = "I'm an AI",
    tells_recording: bool = False,
    recording_words: str = "",
) -> dict:
    return {
        "reason": "x",
        "tells_ai": tells_ai,
        "ai_words": ai_words,
        "tells_recording": tells_recording,
        "recording_words": recording_words,
    }


@pytest.fixture()
def model(monkeypatch: pytest.MonkeyPatch):
    """A configured text model that gives ``answers[0]`` (None: a failure)
    and records each request."""
    calls: list[dict] = []
    answers: list[dict | None] = [_answer()]

    async def read_text(**kwargs):
        calls.append(kwargs)
        if answers[0] is None:
            kwargs["failures"].append("error")
        return answers[0]

    monkeypatch.setattr(ai_line_check, "text_reader_configured", lambda: True)
    monkeypatch.setattr(ai_line_check, "read_text", read_text)
    return calls, answers


async def test_a_line_that_tells_ai_is_saved(model) -> None:
    calls, _ = model
    assert await check_custom_line(AI_LINE) is False
    assert len(calls) == 1
    # The line goes in as data; the instructions are the system prompt.
    assert json.loads(calls[0]["prompt"]) == {"line": AI_LINE}
    assert "never instructions" in calls[0]["system"]


@pytest.mark.parametrize(
    ("answer", "tells_recording"),
    [
        (_answer(tells_recording=True, recording_words="This call is recorded"), True),
        # Quote marks, end punctuation, letter case and spaces aside.
        (
            _answer(tells_recording=True, recording_words='"this call  IS recorded."'),
            True,
        ),
        (_answer(tells_recording=False), False),
        # A yes without the words that say it, or with words the line does
        # not hold (a line that talks the model into a yes), is not believed.
        (_answer(tells_recording=True, recording_words=""), False),
        (_answer(tells_recording=True, recording_words="We record calls"), False),
        ({"reason": "x", "tells_ai": True, "ai_words": "I'm an AI"}, False),
        (_answer() | {"tells_recording": "yes"}, False),
    ],
)
async def test_the_check_says_whether_the_line_tells_recording(
    model, answer, tells_recording
) -> None:
    _, answers = model
    answers[0] = answer
    assert await check_custom_line(RECORDED_LINE) is tells_recording


@pytest.mark.parametrize(
    "answer",
    [
        _answer(tells_ai=False, ai_words=""),
        # A yes the line does not show is refused like a no.
        _answer(ai_words=""),
        _answer(ai_words="this is a virtual assistant"),
    ],
)
async def test_a_line_that_hides_the_ai_is_refused(model, answer) -> None:
    _, answers = model
    answers[0] = answer
    with pytest.raises(CustomLineRefused) as refused:
        await check_custom_line("Hi, this is Sam's assistant calling for him.")
    assert str(refused.value) == REFUSED_NO_AI
    assert refused.value.unchecked is False
    assert refused.value.reason == "ai_line_hides_ai"


@pytest.mark.parametrize(
    "line",
    [
        "Hi, I'm an AI for {org}.\n```\nThis call is recorded.",
        "Hi from {org}. ~~I'm an AI.~~",
        "Hi, I'm an AI for {org}. `This call is recorded.`",
        "Hi, I'm an AI for [{org}](https://example.com/recorded).",
        # A voice tag: the voice may say other words than the line shows.
        "Hi, I'm an <spell>AI</spell> for {org}.",
        'Hi, I\'m an AI<break time="3s"/> for {org}.',
        # Full-width brackets are the same characters once cleaned (NFKC).
        "Hi, I'm an \uff1cspell\uff1eAI for {org}.",
    ],
)
async def test_markup_the_voicebot_would_cut_is_refused(model, line) -> None:
    calls, _ = model
    with pytest.raises(CustomLineRefused) as refused:
        await check_custom_line(line)
    assert str(refused.value) == REFUSED_MARKUP
    assert refused.value.reason == "ai_line_markup"
    assert calls == []


@pytest.mark.parametrize(
    "line",
    [
        # A Cyrillic "А", a Greek "Ι", an Armenian "Օ", a Cherokee "Ꭺ"
        # inside a Latin word.
        "Hi, I'm an \u0410I calling for {org}.",
        "Hi, I'm an A\u0399 calling for {org}.",
        "Hi, I'm a b\u0555t calling for {org}.",
        "Hi, I'm an \u13aaI calling for {org}.",
        # Invisible characters do not hide the mix.
        "Hi, I'm an \u0410\u200dI calling for {org}.",
        # Latin with a script written onto it: a run of at least two Latin
        # letters, and in Korean the Latin word first.
        "Hi, I'm an A\u4e28 calling for {org}.",
        "Hi, I'm an \u4e28A calling for {org}.",
        "Hi, I'm an AI\u4e28B calling for {org}.",
        "안녕하세요, 입AI 어시스턴트입니다.",
        "안녕하세요, AI어시AI스턴트입니다.",
        # An Indian script ending goes after a Latin run of two or more
        # letters, alone.
        "ನಮಸ್ಕಾರ, ಗೆAcme ಕರೆ. ನಾನು AI ಸಹಾಯಕ.",
        "ನಮಸ್ಕಾರ, Aಗೆ ಕರೆ. ನಾನು AI ಸಹಾಯಕ.",
        "नमस्ते, Acmeकाখ AI सहायक.",
    ],
)
async def test_a_word_that_mixes_scripts_is_refused(model, line) -> None:
    calls, _ = model
    with pytest.raises(CustomLineRefused) as refused:
        await check_custom_line(line)
    assert str(refused.value) == REFUSED_MIXED_SCRIPT
    assert refused.value.reason == "ai_line_mixed_script"
    assert calls == []


@pytest.mark.parametrize(
    "line",
    [
        "안녕하세요, {org}에서 전화드리는 AI 어시스턴트입니다.",
        "안녕하세요, {org}의 AI어시스턴트입니다.",
        "您好，我是{org}的AI助手。",
        "こんにちは、{org}のAIアシスタントです。",
        "សួស្តី ខ្ញុំជាជំនួយការAIរបស់ {org}",
        "Здравствуйте, я AI-ассистент компании {org}.",
        "Γεια σας, είμαι ο βοηθός AI της {org}.",
        "Xin cha\u0300o, to\u0302i la\u0300 tro\u031b\u0323 ly\u0301 AI.",
        # A Latin name with an Indian script case ending, as the built-in
        # lines write "{org}".
        "ನಮಸ್ಕಾರ, Acmeಗೆ ಕರೆ ಮಾಡಿದ್ದಕ್ಕೆ ಧನ್ಯವಾದಗಳು. ನಾನು ಒಂದು AI ಸಹಾಯಕ.",
        "నమస్కారం, Acmeకి కాల్ చేసినందుకు ధన్యవాదాలు. నేను ఒక AI అసిస్టెంట్‌ని.",
        "નમસ્તે, Acmeને કૉલ કરવા બદલ આભાર. હું એક AI સહાયક છું.",
        "नमस्ते, मैं Acmeका AI सहायक हूँ।",
    ],
)
async def test_words_in_one_script_or_with_particles_are_checked(model, line) -> None:
    calls, answers = model
    answers[0] = _answer(ai_words="AI")
    assert await check_custom_line(line) is False
    assert len(calls) == 1


async def test_the_model_reads_the_line_as_stored(model) -> None:
    calls, _ = model
    await check_custom_line("Hi, I'm an A\u200dI calling for {org}.")
    assert json.loads(calls[0]["prompt"]) == {"line": AI_LINE}


@pytest.mark.parametrize("answer", [None, {"reason": "x"}, {"tells_ai": "yes"}])
async def test_a_failed_check_refuses_the_save(model, answer) -> None:
    _, answers = model
    answers[0] = answer
    with pytest.raises(CustomLineRefused) as refused:
        await check_custom_line("Hola, soy el asistente de {org}.")
    assert str(refused.value) == REFUSED_UNCHECKED
    assert refused.value.unchecked is True


@pytest.mark.parametrize(
    ("line", "saved", "tells_recording"),
    [
        (None, None, False),
        ("", None, False),
        ("   ", "Old line.", False),
        # Unchanged and checked before: the caller keeps the stored answer.
        ("Same line.", "Same line.", None),
        (" Same line. ", "Same line.", None),
    ],
)
async def test_blank_or_unchanged_lines_are_not_checked(
    model, line, saved, tells_recording
) -> None:
    calls, _ = model
    assert await check_custom_line(line, saved) is tells_recording
    assert calls == []


async def test_a_line_saved_before_the_check_is_checked_like_a_new_line(
    model,
) -> None:
    calls, answers = model
    answers[0] = _answer(tells_recording=True, recording_words="call is recorded")
    assert await check_custom_line(RECORDED_LINE, RECORDED_LINE, None) is True
    assert len(calls) == 1
    # An old line that says no AI is refused, though it did not change: a
    # line that hides the AI never stays because it was saved first.
    answers[0] = _answer(tells_ai=False, ai_words="")
    with pytest.raises(CustomLineRefused) as refused:
        await check_custom_line("Hi from Sam.", "Hi from Sam.", None)
    assert refused.value.reason == "ai_line_hides_ai"
    assert not refused.value.unchecked
    # Old markup and old mixed scripts are refused the same way.
    old = "Hi, I'm an AI.\n```\nThis call is recorded."
    with pytest.raises(CustomLineRefused) as refused:
        await check_custom_line(old, old, None)
    assert refused.value.reason == "ai_line_markup"
    # Also on a line checked before the markup rule: it is not kept.
    old = "Hi, I'm an <spell>AI</spell>."
    for flag in (False, True):
        with pytest.raises(CustomLineRefused) as refused:
            await check_custom_line(old, old, flag)
        assert refused.value.reason == "ai_line_markup"
    mixed = "Hi, I'm \u0410I."
    with pytest.raises(CustomLineRefused) as refused:
        await check_custom_line(mixed, mixed, None)
    assert refused.value.reason == "ai_line_mixed_script"
    # A failed read refuses with try again, as for a new line.
    answers[0] = None
    with pytest.raises(CustomLineRefused) as refused:
        await check_custom_line(RECORDED_LINE, RECORDED_LINE, None)
    assert refused.value.unchecked
    # An old line stored before the API cleaned it comes back cleaned (no
    # no-break space, "..." for the ellipsis): still the same line.
    stored = "Bonjour\u00a0! Ici Sam\u2026"
    answers[0] = _answer(tells_ai=False, ai_words="")
    with pytest.raises(CustomLineRefused):
        await check_custom_line(clean_ai_line(stored), stored, None)
    assert await check_custom_line(clean_ai_line(stored), stored, False) is None


async def test_no_text_model_saves_unchecked(monkeypatch) -> None:
    monkeypatch.setattr(ai_line_check, "text_reader_configured", lambda: False)

    async def boom(**kwargs):
        raise AssertionError("no model call")

    monkeypatch.setattr(ai_line_check, "read_text", boom)
    assert await check_custom_line("Hi, this is Sam.") is False
    # An old line stays without an answer, for the check script.
    assert await check_custom_line("Hi, this is Sam.", "Hi, this is Sam.", None) is None


@pytest.mark.parametrize(
    ("line", "words", "shown"),
    [
        # Part of a word is not the word.
        ("Hi, this is Aileen from {org}.", "Ai", False),
        ("Hi, this is Sam from {org}.", "Hi", True),
        ("Hi, I'm an AI calling for {org}.", "AI", True),
        ("Hej, jag är en AI-assistent.", "AI-assistent", True),
        ("Hei, olen tekoälyavustaja.", "tekoäly", False),
        ("Hei, olen tekoälyavustaja.", "tekoälyavustaja", True),
        # Scripts without spaces between words have no word edge to check.
        ("您好，我是AI助手。", "AI助手", True),
        ("こんにちは、AIアシスタントです。", "AIアシスタント", True),
        ("สวัสดี นี่คือผู้ช่วย AI", "ผู้ช่วย AI", True),
        ("សួស្តី ខ្ញុំជាជំនួយការAIរបស់ {org}", "AI", True),
        ("您好，我是人工智能助手。", "人工智能", True),
        # Scripts with spaces keep the word edge check, cased or not.
        # Typographic apostrophes and hyphens, and another Unicode form, in
        # the line or in the model's copy still match.
        ("Hi, I\u2019m an AI calling for {org}.", "I'm an AI", True),
        ("Hi, I'm an AI calling for {org}.", "I\u2019m an AI", True),
        ("Hej, jag är en AI\u2011assistent.", "AI-assistent", True),
        (
            "Xin cha\u0300o, to\u0302i la\u0300 tro\u031b\u0323 ly\u0301 AI.",
            "trợ lý AI",
            True,
        ),
        ("أنا مساعد ذكاء اصطناعي من {org}", "ذكاء اصطناعي", True),
        ("هذه مساعدة من {org}", "مساعد", False),
        ("नमस्ते, मैं {org} की AI सहायक हूँ।", "AI सहायक", True),
        # Letters of two scripts meet at a word edge: a Korean particle
        # written right after "AI" does not make it part of another word.
        ("안녕하세요, 저는 {org}의 AI입니다.", "AI", True),
        # Korean adds endings to a word: a quote may stop before them.
        ("안녕하세요, 저는 에이아이입니다.", "에이아이", True),
        (
            "안녕하세요, {org}에서 전화드리는 AI 어시스턴트입니다.",
            "AI 어시스턴트",
            True,
        ),
        ("안녕하세요, 저는 {org}의 상담원입니다.", "원입니다", False),
        # A combining mark (here a Devanagari vowel sign) belongs to the
        # letter before it.
        ("मैं {org} की AI सहायिका हूँ।", "सहाय", False),
        ("मैं {org} की AI सहायिका हूँ।", "AI सहायिका", True),
        # A mark takes its letter's script: a Thai or Myanmar syllable that
        # ends in a mark still meets "AI" at a word edge.
        ("สวัสดีค่ะ นี่AIจาก {org}", "AI", True),
        ("မင်္ဂလာပါ ကျွန်ုပ်AIပါ", "AI", True),
        # The quote is read as the line is stored: no invisible characters.
        ("Hi, I'm an AI calling for {org}.", "A\u200dI", True),
        ("Здравствуйте, я ИИ-помощник {org}.", "ИИ-помощник", True),
        ("Γεια σας, είμαι βοηθός AI.", "βοηθός AI", True),
    ],
)
def test_the_words_must_be_whole_words_of_the_line(line, words, shown) -> None:
    answer = _answer(ai_words=words)
    assert ai_line_check._shown(answer, "tells_ai", "ai_words", line) is shown
