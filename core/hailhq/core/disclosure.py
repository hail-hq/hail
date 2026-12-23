"""The spoken AI line.

Spoken by the voicebot as the first thing on every call unless the agent or
the request opted out. The text is a template with one placeholder,
``{org}``, the organization's display name. Precedence, resolved by the
caller: the agent's line, else the workspace line
(``organization_call_settings.ai_disclosure_line``), else the built-in line
for the call's direction. Templates come from agents (``/agents``) and the
workspace call settings, never from the ``POST /calls`` body.

An inbound agent with a first message and no custom line speaks the short
:data:`AFTER_GREETING_LINE` inside its own greeting instead (see
:func:`after_greeting_text`), so the caller hears one greeting, not two.

The built-in lines are spoken in the call's language (:data:`BUILT_IN_LINES`).
A custom line is spoken as written; only a ``{org}`` with no organization name
takes the call's language.

A custom line must tell the person they are talking to an AI. It is checked
when it is saved (``hailhq.core.ai_line_check``, on the agent routes and the
workspace call settings route), in any language, by Hail's text model. When
Hail records the call, the voicebot adds the recording notice after the AI
line itself, so a custom line never has to say it and cannot leave it out.
"""

from __future__ import annotations

import re
import unicodedata
from typing import Any, Literal, NamedTuple

import regex
from hailhq.core.languages import by_language

Direction = Literal["outbound", "inbound"]

# Short on purpose: each says AI, names the business, and (outbound) that
# this is a call from it.
DEFAULT_OUTBOUND_LINE = "Hi, I'm an AI calling for {org}."
DEFAULT_INBOUND_LINE = "Thanks for calling {org}. I'm an AI assistant."
AFTER_GREETING_LINE = "I'm an AI assistant for {org}."

# The built-in lines when the organization name did not resolve. "On behalf
# of this number" told the caller nothing.
_UNNAMED_OUTBOUND_LINE = "Hi, I'm an AI."
_UNNAMED_INBOUND_LINE = "Thanks for calling. I'm an AI assistant."
_UNNAMED_AFTER_GREETING_LINE = "I'm an AI assistant."

# The voicebot's TTS filter (``SpeechSanitizingAgent``) drops any turn that
# opens with tool-call syntax. A line that opens with one of these would be
# dropped whole and the disclosure never spoken.
_UNSPEAKABLE_OPENERS = ("{", "[", "`")


class Lines(NamedTuple):
    """The built-in lines for one language."""

    outbound: str
    inbound: str
    after_greeting: str
    unnamed_outbound: str
    unnamed_inbound: str
    unnamed_after_greeting: str
    # What ``{org}`` becomes in a custom line when the organization name did
    # not resolve.
    filler_outbound: str
    filler_inbound: str


# Keyed by ``hailhq.core.languages.SUPPORTED_LANGUAGES``. Where the verb
# would mark the speaker's gender, the line uses a form that does not. Some
# languages' word for "assistant" stays masculine. No line opens with
# ``{org}``: see :data:`_UNSPEAKABLE_OPENERS`.
BUILT_IN_LINES: dict[str, Lines] = {
    "en": Lines(
        DEFAULT_OUTBOUND_LINE,
        DEFAULT_INBOUND_LINE,
        AFTER_GREETING_LINE,
        _UNNAMED_OUTBOUND_LINE,
        _UNNAMED_INBOUND_LINE,
        _UNNAMED_AFTER_GREETING_LINE,
        "whoever requested this call",
        "this number",
    ),
    "ar": Lines(
        "مرحبًا، أنا مساعد ذكاء اصطناعي أتصل نيابةً عن {org}.",
        "شكرًا على اتصالكم بـ {org}. أنا مساعد ذكاء اصطناعي.",
        "أنا مساعد ذكاء اصطناعي لدى {org}.",
        "مرحبًا، أنا مساعد ذكاء اصطناعي.",
        "شكرًا على اتصالكم. أنا مساعد ذكاء اصطناعي.",
        "أنا مساعد ذكاء اصطناعي.",
        "من طلب هذه المكالمة",
        "هذا الرقم",
    ),
    "bg": Lines(
        "Здравейте, аз съм асистент с изкуствен интелект и се обаждам от {org}.",
        "Благодарим, че се обадихте в {org}. Аз съм асистент с изкуствен интелект.",
        "Аз съм асистент с изкуствен интелект на {org}.",
        "Здравейте, аз съм асистент с изкуствен интелект.",
        "Благодарим, че се обадихте. Аз съм асистент с изкуствен интелект.",
        "Аз съм асистент с изкуствен интелект.",
        "този, който поиска това обаждане",
        "този номер",
    ),
    "bn": Lines(
        "হ্যালো, আমি একজন এআই সহকারী, {org}-এর পক্ষ থেকে ফোন করছি।",
        "হ্যালো, {org}-এ ফোন করার জন্য ধন্যবাদ। আমি একজন এআই সহকারী।",
        "আমি {org}-এর একজন এআই সহকারী।",
        "হ্যালো, আমি একজন এআই সহকারী।",
        "ফোন করার জন্য ধন্যবাদ। আমি একজন এআই সহকারী।",
        "আমি একজন এআই সহকারী।",
        "যিনি এই কলের অনুরোধ করেছেন",
        "এই নম্বর",
    ),
    "cs": Lines(
        "Dobrý den, tady AI asistent, volám jménem společnosti {org}.",
        "Děkujeme za zavolání, tady {org}. Jsem AI asistent.",
        "Jsem AI asistent společnosti {org}.",
        "Dobrý den, tady AI asistent.",
        "Děkujeme za zavolání. Jsem AI asistent.",
        "Jsem AI asistent.",
        "ten, kdo o tento hovor požádal",
        "toto číslo",
    ),
    "da": Lines(
        "Hej, jeg er en AI-assistent, der ringer fra {org}.",
        "Tak, fordi du ringer til {org}. Jeg er en AI-assistent.",
        "Jeg er en AI-assistent for {org}.",
        "Hej, jeg er en AI-assistent.",
        "Tak, fordi du ringer. Jeg er en AI-assistent.",
        "Jeg er en AI-assistent.",
        "den, der har bestilt dette opkald",
        "dette nummer",
    ),
    "de": Lines(
        "Hallo, ich bin ein KI-Assistent und rufe für {org} an.",
        "Danke für Ihren Anruf bei {org}. Ich bin ein KI-Assistent.",
        "Ich bin ein KI-Assistent von {org}.",
        "Hallo, ich bin ein KI-Assistent.",
        "Danke für Ihren Anruf. Ich bin ein KI-Assistent.",
        "Ich bin ein KI-Assistent.",
        "die Person, die diesen Anruf veranlasst hat",
        "diese Nummer",
    ),
    "el": Lines(
        "Γεια σας, είμαι βοηθός τεχνητής νοημοσύνης και σας καλώ εκ μέρους της εταιρείας {org}.",
        "Ευχαριστούμε για την κλήση σας, εδώ {org}. Είμαι βοηθός τεχνητής νοημοσύνης.",
        "Είμαι βοηθός τεχνητής νοημοσύνης της εταιρείας {org}.",
        "Γεια σας, είμαι βοηθός τεχνητής νοημοσύνης.",
        "Ευχαριστούμε για την κλήση σας. Είμαι βοηθός τεχνητής νοημοσύνης.",
        "Είμαι βοηθός τεχνητής νοημοσύνης.",
        "όποιον ζήτησε αυτή την κλήση",
        "αυτόν τον αριθμό",
    ),
    "es": Lines(
        "Hola, soy una inteligencia artificial y llamo de parte de {org}.",
        "Gracias por llamar a {org}. Soy una inteligencia artificial.",
        "Soy una inteligencia artificial al servicio de {org}.",
        "Hola, soy una inteligencia artificial.",
        "Gracias por llamar. Soy una inteligencia artificial.",
        "Soy una inteligencia artificial.",
        "quien solicitó esta llamada",
        "este número",
    ),
    "fi": Lines(
        "Hei, olen tekoälyavustaja ja soitan yrityksen {org} puolesta.",
        "Kiitos, että soitit yritykselle {org}. Olen tekoälyavustaja.",
        "Olen yrityksen {org} tekoälyavustaja.",
        "Hei, olen tekoälyavustaja.",
        "Kiitos soitostasi. Olen tekoälyavustaja.",
        "Olen tekoälyavustaja.",
        "tämän puhelun pyytäjä",
        "tämä numero",
    ),
    "fr": Lines(
        "Bonjour, je suis une intelligence artificielle et j'appelle de la part de {org}.",
        "Merci d'avoir appelé {org}. Je suis une intelligence artificielle.",
        "Je suis une intelligence artificielle au service de {org}.",
        "Bonjour, je suis une intelligence artificielle.",
        "Merci de votre appel. Je suis une intelligence artificielle.",
        "Je suis une intelligence artificielle.",
        "la personne qui a demandé cet appel",
        "ce numéro",
    ),
    "gu": Lines(
        "નમસ્તે, હું એક AI સહાયક છું. આ કૉલ {org} તરફથી છે.",
        "નમસ્તે, {org}ને કૉલ કરવા બદલ આભાર. હું એક AI સહાયક છું.",
        "હું {org} માટે એક AI સહાયક છું.",
        "નમસ્તે, હું એક AI સહાયક છું.",
        "કૉલ કરવા બદલ આભાર. હું એક AI સહાયક છું.",
        "હું એક AI સહાયક છું.",
        "જેમણે આ કૉલની વિનંતી કરી છે",
        "આ નંબર",
    ),
    "he": Lines(
        "שלום, כאן בינה מלאכותית מטעם {org}.",
        "תודה שהתקשרתם ל-{org}. אני בינה מלאכותית.",
        "אני בינה מלאכותית של {org}.",
        "שלום, כאן בינה מלאכותית.",
        "תודה שהתקשרתם. אני בינה מלאכותית.",
        "אני בינה מלאכותית.",
        "מי שביקש את השיחה הזו",
        "המספר הזה",
    ),
    "hi": Lines(
        "नमस्ते, मैं एक AI सहायक हूँ। यह कॉल {org} की ओर से है।",
        "नमस्ते, {org} को कॉल करने के लिए धन्यवाद। मैं एक AI सहायक हूँ।",
        "मैं {org} का AI सहायक हूँ।",
        "नमस्ते, मैं एक AI सहायक हूँ।",
        "कॉल करने के लिए धन्यवाद। मैं एक AI सहायक हूँ।",
        "मैं एक AI सहायक हूँ।",
        "जिन्होंने यह कॉल करने का अनुरोध किया",
        "यह नंबर",
    ),
    "hr": Lines(
        "Dobar dan, ovdje AI asistent, zovem u ime tvrtke {org}.",
        "Hvala na pozivu, ovdje {org}. Ja sam AI asistent.",
        "Ja sam AI asistent tvrtke {org}.",
        "Dobar dan, ovdje AI asistent.",
        "Hvala na pozivu. Ja sam AI asistent.",
        "Ja sam AI asistent.",
        "onaj tko je zatražio ovaj poziv",
        "ovaj broj",
    ),
    "hu": Lines(
        "Jó napot, mesterséges intelligencia vagyok, {org} nevében telefonálok.",
        "Köszönjük a hívását, itt {org}. Mesterséges intelligencia vagyok.",
        "Mesterséges intelligencia vagyok, {org} nevében beszélek.",
        "Jó napot, mesterséges intelligencia vagyok.",
        "Köszönjük a hívását. Mesterséges intelligencia vagyok.",
        "Mesterséges intelligencia vagyok.",
        "aki ezt a hívást kérte",
        "ez a szám",
    ),
    "id": Lines(
        "Halo, saya asisten AI yang menelepon dari {org}.",
        "Terima kasih telah menghubungi {org}. Saya asisten AI.",
        "Saya asisten AI dari {org}.",
        "Halo, saya asisten AI.",
        "Terima kasih telah menelepon. Saya asisten AI.",
        "Saya asisten AI.",
        "pihak yang meminta panggilan ini",
        "nomor ini",
    ),
    "it": Lines(
        "Salve, sono un'intelligenza artificiale e chiamo per conto di {org}.",
        "Grazie per aver chiamato {org}. Sono un'intelligenza artificiale.",
        "Sono un'intelligenza artificiale al servizio di {org}.",
        "Salve, sono un'intelligenza artificiale.",
        "Grazie per aver chiamato. Sono un'intelligenza artificiale.",
        "Sono un'intelligenza artificiale.",
        "chi ha richiesto questa chiamata",
        "questo numero",
    ),
    "ja": Lines(
        "こんにちは、{org}からお電話しているAIアシスタントです。",
        "お電話ありがとうございます。{org}のAIアシスタントです。",
        "私は{org}のAIアシスタントです。",
        "こんにちは、AIアシスタントです。",
        "お電話ありがとうございます。AIアシスタントです。",
        "AIアシスタントです。",
        "このお電話を依頼した方",
        "この番号",
    ),
    "kn": Lines(
        "ನಮಸ್ಕಾರ, ನಾನು {org} ಪರವಾಗಿ ಕರೆ ಮಾಡುತ್ತಿರುವ AI ಸಹಾಯಕ.",
        "ನಮಸ್ಕಾರ, {org}ಗೆ ಕರೆ ಮಾಡಿದ್ದಕ್ಕೆ ಧನ್ಯವಾದಗಳು. ನಾನು ಒಂದು AI ಸಹಾಯಕ.",
        "ನಾನು {org}ನ AI ಸಹಾಯಕ.",
        "ನಮಸ್ಕಾರ, ನಾನು ಒಂದು AI ಸಹಾಯಕ.",
        "ಕರೆ ಮಾಡಿದ್ದಕ್ಕೆ ಧನ್ಯವಾದಗಳು. ನಾನು ಒಂದು AI ಸಹಾಯಕ.",
        "ನಾನು ಒಂದು AI ಸಹಾಯಕ.",
        "ಈ ಕರೆಯನ್ನು ಕೋರಿದವರು",
        "ಈ ಸಂಖ್ಯೆ",
    ),
    "ko": Lines(
        "안녕하세요, {org}에서 전화드리는 AI 어시스턴트입니다.",
        "전화해 주셔서 감사합니다. {org}의 AI 어시스턴트입니다.",
        "저는 {org}의 AI 어시스턴트입니다.",
        "안녕하세요, AI 어시스턴트입니다.",
        "전화해 주셔서 감사합니다. AI 어시스턴트입니다.",
        "저는 AI 어시스턴트입니다.",
        "이 전화를 요청하신 분",
        "이 번호",
    ),
    "mr": Lines(
        "नमस्कार, मी एक AI सहाय्यक आहे. हा कॉल {org} कडून आहे.",
        "नमस्कार, {org} ला कॉल केल्याबद्दल धन्यवाद. मी एक AI सहाय्यक आहे.",
        "मी {org} चा AI सहाय्यक आहे.",
        "नमस्कार, मी एक AI सहाय्यक आहे.",
        "कॉल केल्याबद्दल धन्यवाद. मी एक AI सहाय्यक आहे.",
        "मी एक AI सहाय्यक आहे.",
        "ज्यांनी हा कॉल करण्याची विनंती केली",
        "हा नंबर",
    ),
    "ms": Lines(
        "Helo, saya pembantu AI yang menelefon dari {org}.",
        "Terima kasih kerana menghubungi {org}. Saya pembantu AI.",
        "Saya pembantu AI untuk {org}.",
        "Helo, saya pembantu AI.",
        "Terima kasih kerana menelefon. Saya pembantu AI.",
        "Saya pembantu AI.",
        "pihak yang meminta panggilan ini",
        "nombor ini",
    ),
    "nl": Lines(
        "Hallo, ik ben een AI-assistent en ik bel namens {org}.",
        "Bedankt dat u {org} belt. Ik ben een AI-assistent.",
        "Ik ben een AI-assistent van {org}.",
        "Hallo, ik ben een AI-assistent.",
        "Bedankt voor uw telefoontje. Ik ben een AI-assistent.",
        "Ik ben een AI-assistent.",
        "degene die dit gesprek heeft aangevraagd",
        "dit nummer",
    ),
    "no": Lines(
        "Hei, jeg er en KI-assistent som ringer fra {org}.",
        "Takk for at du ringer {org}. Jeg er en KI-assistent.",
        "Jeg er en KI-assistent for {org}.",
        "Hei, jeg er en KI-assistent.",
        "Takk for at du ringer. Jeg er en KI-assistent.",
        "Jeg er en KI-assistent.",
        "den som ba om denne samtalen",
        "dette nummeret",
    ),
    "pl": Lines(
        "Dzień dobry, tu sztuczna inteligencja, dzwonię w imieniu firmy {org}.",
        "Dziękujemy za telefon, tu {org}. Jestem sztuczną inteligencją.",
        "Jestem sztuczną inteligencją, działam w imieniu firmy {org}.",
        "Dzień dobry, tu sztuczna inteligencja.",
        "Dziękujemy za telefon. Jestem sztuczną inteligencją.",
        "Jestem sztuczną inteligencją.",
        "osoba, która poprosiła o to połączenie",
        "ten numer",
    ),
    "pt": Lines(
        "Olá, sou uma inteligência artificial ligando em nome de {org}.",
        "Agradecemos por ligar para {org}. Sou uma inteligência artificial.",
        "Sou uma inteligência artificial a serviço de {org}.",
        "Olá, sou uma inteligência artificial.",
        "Agradecemos sua ligação. Sou uma inteligência artificial.",
        "Sou uma inteligência artificial.",
        "quem solicitou esta chamada",
        "este número",
    ),
    "ro": Lines(
        "Bună ziua, sunt un asistent AI și sun din partea {org}.",
        "Vă mulțumim că ați sunat la {org}. Sunt un asistent AI.",
        "Sunt un asistent AI pentru {org}.",
        "Bună ziua, sunt un asistent AI.",
        "Vă mulțumim pentru apel. Sunt un asistent AI.",
        "Sunt un asistent AI.",
        "persoana care a solicitat acest apel",
        "acest număr",
    ),
    "ru": Lines(
        "Здравствуйте, это искусственный интеллект, звоню от имени компании {org}.",
        "Спасибо за звонок, это {org}. Я искусственный интеллект.",
        "Я искусственный интеллект компании {org}.",
        "Здравствуйте, это искусственный интеллект.",
        "Спасибо за звонок. Я искусственный интеллект.",
        "Я искусственный интеллект.",
        "тот, кто запросил этот звонок",
        "этот номер",
    ),
    "sk": Lines(
        "Dobrý deň, tu AI asistent, volám v mene spoločnosti {org}.",
        "Ďakujeme za zavolanie, tu {org}. Som AI asistent.",
        "Som AI asistent spoločnosti {org}.",
        "Dobrý deň, tu AI asistent.",
        "Ďakujeme za zavolanie. Som AI asistent.",
        "Som AI asistent.",
        "ten, kto o tento hovor požiadal",
        "toto číslo",
    ),
    "sv": Lines(
        "Hej, jag är en AI-assistent som ringer från {org}.",
        "Tack för att du ringer {org}. Jag är en AI-assistent.",
        "Jag är en AI-assistent för {org}.",
        "Hej, jag är en AI-assistent.",
        "Tack för att du ringer. Jag är en AI-assistent.",
        "Jag är en AI-assistent.",
        "den som begärde det här samtalet",
        "det här numret",
    ),
    "ta": Lines(
        "வணக்கம், நான் {org} சார்பாக அழைக்கும் AI உதவியாளர்.",
        "வணக்கம், {org}-ஐ அழைத்ததற்கு நன்றி. நான் ஒரு AI உதவியாளர்.",
        "நான் {org}-இன் AI உதவியாளர்.",
        "வணக்கம், நான் ஒரு AI உதவியாளர்.",
        "அழைத்ததற்கு நன்றி. நான் ஒரு AI உதவியாளர்.",
        "நான் ஒரு AI உதவியாளர்.",
        "இந்த அழைப்பைக் கோரியவர்",
        "இந்த எண்",
    ),
    "te": Lines(
        "నమస్కారం, నేను {org} తరఫున కాల్ చేస్తున్న AI అసిస్టెంట్‌ని.",
        "నమస్కారం, {org}కి కాల్ చేసినందుకు ధన్యవాదాలు. నేను ఒక AI అసిస్టెంట్‌ని.",
        "నేను {org} యొక్క AI అసిస్టెంట్‌ని.",
        "నమస్కారం, నేను ఒక AI అసిస్టెంట్‌ని.",
        "కాల్ చేసినందుకు ధన్యవాదాలు. నేను ఒక AI అసిస్టెంట్‌ని.",
        "నేను ఒక AI అసిస్టెంట్‌ని.",
        "ఈ కాల్‌ను కోరిన వారు",
        "ఈ నంబర్",
    ),
    "th": Lines(
        "สวัสดี นี่คือผู้ช่วย AI ที่โทรมาจาก {org}",
        "ขอบคุณที่โทรหา {org} นี่คือผู้ช่วย AI",
        "นี่คือผู้ช่วย AI ของ {org}",
        "สวัสดี นี่คือผู้ช่วย AI",
        "ขอบคุณที่โทรมา นี่คือผู้ช่วย AI",
        "นี่คือผู้ช่วย AI",
        "ผู้ที่ขอให้โทรสายนี้",
        "หมายเลขนี้",
    ),
    "tl": Lines(
        "Hello po, isa po akong AI assistant na tumatawag para sa {org}.",
        "Salamat po sa pagtawag sa {org}. Isa po akong AI assistant.",
        "Isa po akong AI assistant ng {org}.",
        "Hello po, isa po akong AI assistant.",
        "Salamat po sa pagtawag. Isa po akong AI assistant.",
        "Isa po akong AI assistant.",
        "ang humiling ng tawag na ito",
        "ang numerong ito",
    ),
    "tr": Lines(
        "Merhaba, {org} adına arayan bir yapay zekâ asistanıyım.",
        "Aradığınız için teşekkürler, burası {org}. Ben bir yapay zekâ asistanıyım.",
        "Ben {org} için çalışan bir yapay zekâ asistanıyım.",
        "Merhaba, bir yapay zekâ asistanıyım.",
        "Aradığınız için teşekkürler. Ben bir yapay zekâ asistanıyım.",
        "Bir yapay zekâ asistanıyım.",
        "bu aramayı talep eden kişi",
        "bu numara",
    ),
    "uk": Lines(
        "Добрий день, це штучний інтелект, телефоную від імені компанії {org}.",
        "Дякуємо за дзвінок, це {org}. Я штучний інтелект.",
        "Я штучний інтелект компанії {org}.",
        "Добрий день, це штучний інтелект.",
        "Дякуємо за дзвінок. Я штучний інтелект.",
        "Я штучний інтелект.",
        "той, хто попросив про цей дзвінок",
        "цей номер",
    ),
    "vi": Lines(
        "Xin chào, tôi là trợ lý AI gọi từ {org}.",
        "Cảm ơn quý khách đã gọi đến {org}. Tôi là trợ lý AI.",
        "Tôi là trợ lý AI của {org}.",
        "Xin chào, tôi là trợ lý AI.",
        "Cảm ơn quý khách đã gọi. Tôi là trợ lý AI.",
        "Tôi là trợ lý AI.",
        "người đã yêu cầu cuộc gọi này",
        "số này",
    ),
    "zh": Lines(
        "您好，我是代表{org}致电的AI助手。",
        "感谢致电{org}，我是AI助手。",
        "我是{org}的AI助手。",
        "您好，我是AI助手。",
        "感谢您的来电，我是AI助手。",
        "我是AI助手。",
        "请求此次通话的人",
        "此号码",
    ),
}

__all__ = [
    "AFTER_GREETING_LINE",
    "BUILT_IN_LINES",
    "DEFAULT_INBOUND_LINE",
    "DEFAULT_OUTBOUND_LINE",
    "LINE_TELLS_RECORDING",
    "Direction",
    "Lines",
    "after_greeting_text",
    "clean_ai_line",
    "custom_line_metadata",
    "disclosure_text",
    "has_speech_markup",
]

# Text the voicebot's speech filters cut or drop from a spoken line, so its
# words are never said: a line break (the voicebot cuts a turn at a line
# that opens JSON), a code mark (a fence and the word after it are cut), a
# strikethrough (dropped whole), a link (its target is dropped), and a tag
# in angle brackets, which voices such as Cartesia and ElevenLabs read as an
# instruction (a pause, a speed, a spelled or replaced word), not as words.
_SPEECH_MARKUP = re.compile(r"[\r\n`~<>]|\]\(")


# Characters a voice does not say and a reader does not see: format
# characters (zero-width joiners and spaces, direction marks, the soft
# hyphen) and the other default-ignorable ones (the combining grapheme
# joiner, variation selectors, Hangul fillers).
_IGNORABLE = regex.compile(r"[\p{Cf}\p{Default_Ignorable_Code_Point}]")


def clean_ai_line(v: Any) -> Any:
    """A custom AI line as Hail checks, stores and speaks it: one Unicode
    form (NFKC) and no characters that are not seen or said, so the text
    the check reads is the text the voice says. A line that is then empty
    or only spaces is not set (None). A value that is not text is left for
    the field's own type check."""
    if not isinstance(v, str):
        return v
    v = _IGNORABLE.sub("", unicodedata.normalize("NFKC", v))
    return v if v.strip() else None


def has_speech_markup(text: str) -> bool:
    """True when the voicebot would not speak ``text`` as written: markup
    its speech filters cut (:data:`_SPEECH_MARKUP`). The save check refuses
    such a custom AI line, and the voicebot trusts what the save check
    found about a line only when it has none."""
    return bool(_SPEECH_MARKUP.search(text))


# Call metadata key: the custom AI line (``ai_disclosure_line``) says the
# call is recorded, as the save check found. The voicebot then skips its own
# recording notice after that line.
LINE_TELLS_RECORDING = "ai_disclosure_line_tells_recording"


def custom_line_metadata(*owners: Any) -> dict[str, Any]:
    """The call metadata of the custom AI line: the first owner's line that
    is not blank (the agent, then the workspace call settings), with that
    owner's ``ai_disclosure_line_tells_recording``. A blank line counts as
    not set, so a blank agent line never hides the workspace line, and the
    flag always comes from the row whose line is spoken. ``None`` owners
    are skipped."""
    for owner in owners:
        line = getattr(owner, "ai_disclosure_line", None)
        if isinstance(line, str) and line.strip():
            return {
                "ai_disclosure_line": line,
                LINE_TELLS_RECORDING: bool(
                    getattr(owner, "ai_disclosure_line_tells_recording", False)
                ),
            }
    return {"ai_disclosure_line": None, LINE_TELLS_RECORDING: False}


def disclosure_text(
    direction: Direction,
    org_name: str | None,
    template: str | None = None,
    language: str | None = None,
) -> str:
    """The exact line to speak. A blank template means "use the default", and
    so does one whose spoken text would open with tool-call syntax (``[``,
    ``{`` or a backtick), or holds markup the voice would not say as written
    (:func:`has_speech_markup`, also from the filled-in workspace name): the
    voicebot would drop or cut it, and the call would open without its AI
    line. Only the default follows ``language``."""
    lines = by_language(BUILT_IN_LINES, language)
    name = _spoken_name(org_name)
    if name:
        default = lines.inbound if direction == "inbound" else lines.outbound
        default = default.replace("{org}", name)
    else:
        default = (
            lines.unnamed_inbound if direction == "inbound" else lines.unnamed_outbound
        )
    line = (template or "").strip()
    if not line:
        return default
    filler = lines.filler_inbound if direction == "inbound" else lines.filler_outbound
    spoken = line.replace("{org}", name or filler)
    if spoken.lstrip().startswith(_UNSPEAKABLE_OPENERS) or has_speech_markup(spoken):
        return default
    return spoken


def _spoken_name(org_name: str | None) -> str:
    """The workspace name as an AI line says it: "" (the line without a
    name) when the name holds markup the voice would not say as written
    (:func:`has_speech_markup`), so the name can never cut or hide the line."""
    name = (org_name or "").strip()
    return "" if has_speech_markup(name) else name


def after_greeting_text(org_name: str | None, language: str | None = None) -> str:
    """The short AI line spoken inside an inbound agent's own greeting."""
    lines = by_language(BUILT_IN_LINES, language)
    name = _spoken_name(org_name)
    if not name:
        return lines.unnamed_after_greeting
    return lines.after_greeting.replace("{org}", name)
