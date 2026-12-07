"""Fixed lines the voicebot speaks without the LLM, in the call's language.

The time-limit goodbye, the goodbye when a per-call LLM endpoint keeps
failing, the line a connected phone system hears when its ownership check
passes, the line said once when a technical issue changes the agent's
voice, the phone check code call, and the call flow lines: the prompt a
forwarded call's target hears before pressing 1, and the recording notice.
Unknown or missing language:
English. Where a verb would mark the speaker's gender, the line uses a form
that does not.
"""

from __future__ import annotations

from typing import NamedTuple

from hailhq.core.languages import by_language

__all__ = ["SPOKEN_LINES", "SpokenLines", "say_caller", "spoken_lines"]


class SpokenLines(NamedTuple):
    soft_cap: str
    llm_failure: str
    pbx_check: str
    voice_switch: str
    # Formatted with ``code``: the digits spaced, so each is said alone.
    phone_check_code: str
    # Formatted with ``caller``: ``say_caller`` of the caller's number.
    answer_check_prompt: str
    # Said in place of ``caller`` when the number is hidden; in the form
    # the prompt's grammar needs there.
    hidden_caller: str
    recording_notice: str


# Keyed by ``hailhq.core.languages.SUPPORTED_LANGUAGES``.
SPOKEN_LINES: dict[str, SpokenLines] = {
    "en": SpokenLines(
        "Sorry, we've reached the time limit for this call. Thanks for talking, I'll let you go now. Goodbye.",
        "Sorry, I'm having trouble reaching the service that powers this call, so I have to end it here. Goodbye.",
        "Your phone system is now connected to Hail. Goodbye.",
        "Sorry, a technical issue changed my voice. It's still me, let's continue.",
        "Your Hail code is {code}. Again: {code}. Goodbye.",
        "Call from {caller}. Press 1 to take it.",
        "a hidden number",
        "This call is recorded.",
    ),
    "ar": SpokenLines(
        "عذرًا، لقد وصلنا إلى الحد الزمني لهذه المكالمة. شكرًا على وقتك، سأنهي المكالمة الآن. مع السلامة.",
        "عذرًا، أواجه مشكلة في الوصول إلى الخدمة التي تشغّل هذه المكالمة، لذا يجب أن أنهيها الآن. مع السلامة.",
        "تم الآن ربط نظام الهاتف بـ Hail. مع السلامة.",
        "عذرًا، تغيّر صوتي بسبب مشكلة تقنية. ما زلت أنا، لنكمل.",
        "رمز Hail هو {code}. مرة أخرى: {code}. مع السلامة.",
        "مكالمة من {caller}. للرد عليها، يُرجى الضغط على 1.",
        "رقم مخفي",
        "يتم تسجيل هذه المكالمة.",
    ),
    "bg": SpokenLines(
        "Съжалявам, достигнахме времевия лимит за този разговор. Благодаря за разговора, ще приключа сега. Довиждане.",
        "Съжалявам, имам проблем с връзката към услугата, която обслужва този разговор, затова трябва да го прекратя. Довиждане.",
        "Вашата телефонна система вече е свързана с Hail. Довиждане.",
        "Съжалявам, техническа неизправност промени гласа ми. Все още съм аз, да продължим.",
        "Вашият код за Hail е {code}. Още веднъж: {code}. Довиждане.",
        "Обаждане от {caller}. Натиснете 1, за да го приемете.",
        "скрит номер",
        "Този разговор се записва.",
    ),
    "bn": SpokenLines(
        "দুঃখিত, এই কলের সময়সীমা শেষ হয়ে গেছে। কথা বলার জন্য ধন্যবাদ, এখন কলটি শেষ করছি। বিদায়।",
        "দুঃখিত, এই কলটি যে পরিষেবা চালায় তার সাথে সংযোগ করতে সমস্যা হচ্ছে, তাই কলটি এখানেই শেষ করতে হচ্ছে। বিদায়।",
        "আপনার ফোন সিস্টেম এখন Hail-এর সাথে যুক্ত হয়েছে। বিদায়।",
        "দুঃখিত, একটি প্রযুক্তিগত সমস্যায় আমার কণ্ঠ বদলে গেছে। আমিই আছি, চলুন এগিয়ে যাই।",
        "আপনার Hail কোড হলো {code}। আবার: {code}। বিদায়।",
        "কল: {caller}। কলটি ধরতে 1 চাপুন।",
        "লুকানো নম্বর",
        "এই কলটি রেকর্ড করা হচ্ছে।",
    ),
    "cs": SpokenLines(
        "Omlouvám se, dosáhli jsme časového limitu tohoto hovoru. Děkuji za rozhovor, teď hovor ukončím. Na shledanou.",
        "Omlouvám se, nedaří se mi spojit se službou, která tento hovor zajišťuje, takže ho musím ukončit. Na shledanou.",
        "Váš telefonní systém je nyní připojený k Hail. Na shledanou.",
        "Omlouvám se, technická potíž změnila můj hlas. Pořád jsem to já, pokračujme.",
        "Váš kód pro Hail je {code}. Ještě jednou: {code}. Na shledanou.",
        "Hovor od {caller}. Pro přijetí stiskněte 1.",
        "skrytého čísla",
        "Tento hovor se nahrává.",
    ),
    "da": SpokenLines(
        "Beklager, vi har nået tidsgrænsen for dette opkald. Tak for snakken, jeg lader dig gå nu. Farvel.",
        "Beklager, jeg har problemer med at nå den tjeneste, der driver dette opkald, så jeg må afslutte det her. Farvel.",
        "Dit telefonsystem er nu forbundet til Hail. Farvel.",
        "Undskyld, et teknisk problem ændrede min stemme. Det er stadig mig, lad os fortsætte.",
        "Din Hail-kode er {code}. Igen: {code}. Farvel.",
        "Opkald fra {caller}. Tryk 1 for at tage det.",
        "et skjult nummer",
        "Dette opkald bliver optaget.",
    ),
    "de": SpokenLines(
        "Entschuldigung, wir haben das Zeitlimit für diesen Anruf erreicht. Danke für das Gespräch, ich beende den Anruf jetzt. Auf Wiederhören.",
        "Entschuldigung, ich kann den Dienst, der diesen Anruf betreibt, gerade nicht erreichen und muss den Anruf hier beenden. Auf Wiederhören.",
        "Ihre Telefonanlage ist jetzt mit Hail verbunden. Auf Wiederhören.",
        "Entschuldigung, ein technisches Problem hat meine Stimme geändert. Ich bin es noch, machen wir weiter.",
        "Ihr Hail-Code lautet {code}. Noch einmal: {code}. Auf Wiederhören.",
        "Anruf von {caller}. Drücken Sie 1, um den Anruf anzunehmen.",
        "einer unterdrückten Nummer",
        "Dieser Anruf wird aufgezeichnet.",
    ),
    "el": SpokenLines(
        "Λυπάμαι, φτάσαμε στο χρονικό όριο αυτής της κλήσης. Ευχαριστώ για τη συζήτηση, θα κλείσω τώρα. Αντίο.",
        "Λυπάμαι, δυσκολεύομαι να συνδεθώ με την υπηρεσία που λειτουργεί αυτή την κλήση, οπότε πρέπει να την τερματίσω. Αντίο.",
        "Το τηλεφωνικό σας σύστημα είναι πλέον συνδεδεμένο με το Hail. Αντίο.",
        "Συγγνώμη, ένα τεχνικό πρόβλημα άλλαξε τη φωνή μου. Είμαι ακόμα εγώ, ας συνεχίσουμε.",
        "Ο κωδικός σας για το Hail είναι {code}. Ξανά: {code}. Αντίο.",
        "Κλήση από {caller}. Πατήστε 1 για να την αποδεχτείτε.",
        "απόκρυψη αριθμού",
        "Αυτή η κλήση καταγράφεται.",
    ),
    "es": SpokenLines(
        "Lo siento, hemos llegado al límite de tiempo de esta llamada. Gracias por hablar conmigo, ya me despido. Adiós.",
        "Lo siento, tengo problemas para conectar con el servicio que hace funcionar esta llamada, así que tengo que terminarla aquí. Adiós.",
        "Su sistema telefónico ya está conectado a Hail. Adiós.",
        "Perdón, un problema técnico cambió mi voz. Sigo siendo yo, continuemos.",
        "Su código de Hail es {code}. Otra vez: {code}. Adiós.",
        "Llamada de {caller}. Pulse 1 para atenderla.",
        "un número oculto",
        "Esta llamada se está grabando.",
    ),
    "fi": SpokenLines(
        "Pahoittelen, tämän puhelun aikaraja on täynnä. Kiitos keskustelusta, lopetan puhelun nyt. Näkemiin.",
        "Pahoittelen, en saa yhteyttä palveluun, joka hoitaa tämän puhelun, joten minun täytyy lopettaa se tähän. Näkemiin.",
        "Puhelinjärjestelmä on nyt yhdistetty Hail-palveluun. Näkemiin.",
        "Anteeksi, tekninen ongelma muutti ääneni. Olen yhä sama, jatketaan.",
        "Hail-koodisi on {code}. Uudelleen: {code}. Näkemiin.",
        "Puhelu: {caller}. Vastaa painamalla 1.",
        "salainen numero",
        "Tämä puhelu tallennetaan.",
    ),
    "fr": SpokenLines(
        "Toutes mes excuses, nous avons atteint la durée maximale de cet appel. Merci pour cet échange, je vais raccrocher. Au revoir.",
        "Toutes mes excuses, je n'arrive pas à joindre le service qui fait fonctionner cet appel, je dois donc y mettre fin. Au revoir.",
        "Votre système téléphonique est maintenant connecté à Hail. Au revoir.",
        "Toutes mes excuses, un problème technique a changé ma voix. C'est toujours moi, continuons.",
        "Votre code Hail est {code}. Encore une fois : {code}. Au revoir.",
        "Appel de {caller}. Appuyez sur 1 pour le prendre.",
        "un numéro masqué",
        "Cet appel est enregistré.",
    ),
    "gu": SpokenLines(
        "માફ કરશો, આ કૉલની સમય મર્યાદા પૂરી થઈ ગઈ છે. વાત કરવા બદલ આભાર. હવે હું કૉલ પૂરો કરું છું. આવજો.",
        "માફ કરશો, આ કૉલ ચલાવતી સેવા સુધી પહોંચવામાં મુશ્કેલી છે, તેથી કૉલ અહીં પૂરો કરવો પડશે. આવજો.",
        "તમારી ફોન સિસ્ટમ હવે Hail સાથે જોડાઈ ગઈ છે. આવજો.",
        "માફ કરશો, ટેકનિકલ સમસ્યાને કારણે મારો અવાજ બદલાઈ ગયો. હું એ જ છું, ચાલો આગળ વધીએ.",
        "તમારો Hail કોડ {code} છે. ફરીથી: {code}. આવજો.",
        "કૉલ: {caller}. કૉલ લેવા માટે 1 દબાવો.",
        "છુપાયેલો નંબર",
        "આ કૉલ રેકોર્ડ થઈ રહ્યો છે.",
    ),
    "he": SpokenLines(
        "מצטערים, הגענו למגבלת הזמן של השיחה. תודה על השיחה, השיחה תסתיים עכשיו. להתראות.",
        "מצטערים, יש בעיה בחיבור לשירות שמפעיל את השיחה, ולכן השיחה תסתיים כאן. להתראות.",
        "מערכת הטלפון שלכם מחוברת עכשיו ל-Hail. להתראות.",
        "מצטערים, תקלה טכנית שינתה את הקול שלי. זה עדיין אני, נמשיך.",
        "קוד ה-Hail שלכם הוא {code}. שוב: {code}. להתראות.",
        "שיחה נכנסת: {caller}. כדי לענות, יש להקיש 1.",
        "מספר חסוי",
        "השיחה מוקלטת.",
    ),
    "hi": SpokenLines(
        "माफ़ कीजिए, इस कॉल की समय सीमा पूरी हो गई है। बात करने के लिए धन्यवाद। अब कॉल समाप्त की जा रही है। नमस्ते।",
        "माफ़ कीजिए, इस कॉल को चलाने वाली सेवा से संपर्क नहीं हो पा रहा है, इसलिए कॉल यहीं समाप्त करनी होगी। नमस्ते।",
        "आपका फ़ोन सिस्टम अब Hail से जुड़ गया है। नमस्ते।",
        "माफ़ कीजिए, एक तकनीकी समस्या से मेरी आवाज़ बदल गई। मैं वही हूँ, चलिए आगे बढ़ते हैं।",
        "आपका Hail कोड {code} है। फिर से: {code}। नमस्ते।",
        "कॉल: {caller}। कॉल लेने के लिए 1 दबाएँ।",
        "छिपा हुआ नंबर",
        "इस कॉल को रिकॉर्ड किया जा रहा है।",
    ),
    "hr": SpokenLines(
        "Žao mi je, dosegnuli smo vremensko ograničenje ovog poziva. Hvala na razgovoru, sada završavam poziv. Doviđenja.",
        "Žao mi je, ne mogu dobiti uslugu koja pokreće ovaj poziv, pa ga moram ovdje završiti. Doviđenja.",
        "Vaš telefonski sustav sada je povezan s uslugom Hail. Doviđenja.",
        "Oprostite, tehnički problem promijenio je moj glas. I dalje sam to ja, nastavimo.",
        "Vaš kod za Hail je {code}. Ponovno: {code}. Doviđenja.",
        "Poziv: {caller}. Za javljanje pritisnite 1.",
        "skriveni broj",
        "Ovaj poziv se snima.",
    ),
    "hu": SpokenLines(
        "Elnézést, elértük a hívás időkorlátját. Köszönöm a beszélgetést, most bontom a hívást. Viszonthallásra.",
        "Elnézést, nem érem el a hívást működtető szolgáltatást, ezért itt be kell fejeznem a hívást. Viszonthallásra.",
        "A telefonrendszere mostantól csatlakozik a Hail szolgáltatáshoz. Viszonthallásra.",
        "Elnézést, egy műszaki hiba megváltoztatta a hangomat. Továbbra is én vagyok, folytassuk.",
        "A Hail-kódja: {code}. Még egyszer: {code}. Viszonthallásra.",
        "Hívás: {caller}. A fogadáshoz nyomja meg az 1-est.",
        "rejtett szám",
        "Ez a hívás rögzítésre kerül.",
    ),
    "id": SpokenLines(
        "Maaf, kita sudah mencapai batas waktu panggilan ini. Terima kasih sudah berbicara, saya akhiri panggilan sekarang. Sampai jumpa.",
        "Maaf, saya kesulitan menghubungi layanan yang menjalankan panggilan ini, jadi saya harus mengakhirinya di sini. Sampai jumpa.",
        "Sistem telepon Anda sekarang sudah terhubung ke Hail. Sampai jumpa.",
        "Maaf, masalah teknis mengubah suara saya. Ini tetap saya, mari kita lanjutkan.",
        "Kode Hail Anda adalah {code}. Sekali lagi: {code}. Sampai jumpa.",
        "Panggilan dari {caller}. Tekan 1 untuk menerimanya.",
        "nomor tersembunyi",
        "Panggilan ini direkam.",
    ),
    "it": SpokenLines(
        "Mi scusi, abbiamo raggiunto il limite di tempo per questa chiamata. Grazie per la conversazione, ora chiudo. Arrivederci.",
        "Mi scusi, non riesco a raggiungere il servizio che gestisce questa chiamata, quindi devo chiuderla qui. Arrivederci.",
        "Il suo sistema telefonico ora è collegato a Hail. Arrivederci.",
        "Mi scusi, un problema tecnico ha cambiato la mia voce. Sono sempre io, continuiamo.",
        "Il suo codice Hail è {code}. Di nuovo: {code}. Arrivederci.",
        "Chiamata da {caller}. Prema 1 per rispondere.",
        "un numero nascosto",
        "Questa chiamata viene registrata.",
    ),
    "ja": SpokenLines(
        "申し訳ありません、この通話の制限時間に達しました。お話しいただきありがとうございました。これで失礼いたします。",
        "申し訳ありません、この通話を支えるサービスに接続できないため、ここで通話を終了いたします。失礼いたします。",
        "お使いの電話システムがHailに接続されました。失礼いたします。",
        "申し訳ありません、技術的な問題で声が変わりましたが、引き続き私が対応いたします。",
        "Hailのコードは{code}です。もう一度、{code}。失礼いたします。",
        "{caller}からの電話です。応答するには1を押してください。",
        "非通知の番号",
        "この通話は録音されています。",
    ),
    "kn": SpokenLines(
        "ಕ್ಷಮಿಸಿ, ಈ ಕರೆಯ ಸಮಯ ಮಿತಿ ಮುಗಿದಿದೆ. ಮಾತನಾಡಿದ್ದಕ್ಕೆ ಧನ್ಯವಾದಗಳು. ಈಗ ಕರೆಯನ್ನು ಮುಗಿಸುತ್ತಿದ್ದೇನೆ. ವಿದಾಯ.",
        "ಕ್ಷಮಿಸಿ, ಈ ಕರೆಯನ್ನು ನಡೆಸುವ ಸೇವೆಯನ್ನು ತಲುಪಲು ತೊಂದರೆಯಾಗುತ್ತಿದೆ, ಆದ್ದರಿಂದ ಕರೆಯನ್ನು ಇಲ್ಲಿಗೆ ಮುಗಿಸಬೇಕಾಗಿದೆ. ವಿದಾಯ.",
        "ನಿಮ್ಮ ಫೋನ್ ವ್ಯವಸ್ಥೆ ಈಗ Hail ಗೆ ಸಂಪರ್ಕಗೊಂಡಿದೆ. ವಿದಾಯ.",
        "ಕ್ಷಮಿಸಿ, ತಾಂತ್ರಿಕ ಸಮಸ್ಯೆಯಿಂದ ನನ್ನ ಧ್ವನಿ ಬದಲಾಗಿದೆ. ನಾನೇ ಇದ್ದೇನೆ, ಮುಂದುವರಿಯೋಣ.",
        "ನಿಮ್ಮ Hail ಕೋಡ್ {code}. ಮತ್ತೊಮ್ಮೆ: {code}. ವಿದಾಯ.",
        "ಕರೆ: {caller}. ಕರೆ ಸ್ವೀಕರಿಸಲು 1 ಒತ್ತಿ.",
        "ಮರೆಮಾಡಿದ ಸಂಖ್ಯೆ",
        "ಈ ಕರೆಯನ್ನು ರೆಕಾರ್ಡ್ ಮಾಡಲಾಗುತ್ತಿದೆ.",
    ),
    "ko": SpokenLines(
        "죄송합니다, 이 통화의 시간 제한에 도달했습니다. 통화해 주셔서 감사합니다. 이만 끊겠습니다. 안녕히 계세요.",
        "죄송합니다, 이 통화를 지원하는 서비스에 연결할 수 없어 여기서 통화를 종료해야 합니다. 안녕히 계세요.",
        "전화 시스템이 이제 Hail에 연결되었습니다. 안녕히 계세요.",
        "죄송합니다, 기술적인 문제로 목소리가 바뀌었지만 같은 상담원입니다. 계속하겠습니다.",
        "Hail 코드는 {code}입니다. 다시 한 번, {code}. 안녕히 계세요.",
        "{caller}에서 온 전화입니다. 받으시려면 1번을 누르세요.",
        "발신 번호 표시 제한",
        "이 통화는 녹음됩니다.",
    ),
    "mr": SpokenLines(
        "माफ करा, या कॉलची वेळ मर्यादा संपली आहे. बोलल्याबद्दल धन्यवाद. मी आता कॉल संपवत आहे. नमस्कार.",
        "माफ करा, हा कॉल चालवणाऱ्या सेवेशी संपर्क होत नाही, त्यामुळे कॉल इथेच संपवावा लागेल. नमस्कार.",
        "तुमची फोन सिस्टम आता Hail शी जोडली गेली आहे. नमस्कार.",
        "माफ करा, तांत्रिक अडचणीमुळे माझा आवाज बदलला. मीच आहे, पुढे चालू ठेवूया.",
        "तुमचा Hail कोड {code} आहे. पुन्हा: {code}. नमस्कार.",
        "कॉल: {caller}. कॉल घेण्यासाठी 1 दाबा.",
        "लपवलेला नंबर",
        "हा कॉल रेकॉर्ड केला जात आहे.",
    ),
    "ms": SpokenLines(
        "Maaf, kita sudah sampai had masa untuk panggilan ini. Terima kasih kerana bercakap, saya tamatkan panggilan sekarang. Selamat tinggal.",
        "Maaf, saya menghadapi masalah menghubungi perkhidmatan yang menjalankan panggilan ini, jadi saya perlu menamatkannya di sini. Selamat tinggal.",
        "Sistem telefon anda kini telah disambungkan ke Hail. Selamat tinggal.",
        "Maaf, masalah teknikal telah mengubah suara saya. Ini masih saya, mari kita teruskan.",
        "Kod Hail anda ialah {code}. Sekali lagi: {code}. Selamat tinggal.",
        "Panggilan daripada {caller}. Tekan 1 untuk menjawab.",
        "nombor tersembunyi",
        "Panggilan ini sedang dirakam.",
    ),
    "nl": SpokenLines(
        "Sorry, we hebben de tijdslimiet voor dit gesprek bereikt. Bedankt voor het gesprek, ik hang nu op. Tot ziens.",
        "Sorry, ik kan de dienst achter dit gesprek niet bereiken, dus ik moet het hier beëindigen. Tot ziens.",
        "Uw telefooncentrale is nu verbonden met Hail. Tot ziens.",
        "Sorry, door een technisch probleem is mijn stem veranderd. Ik ben het nog steeds, laten we verdergaan.",
        "Uw Hail-code is {code}. Nogmaals: {code}. Tot ziens.",
        "Oproep van {caller}. Druk op 1 om op te nemen.",
        "een verborgen nummer",
        "Dit gesprek wordt opgenomen.",
    ),
    "no": SpokenLines(
        "Beklager, vi har nådd tidsgrensen for denne samtalen. Takk for praten, jeg avslutter nå. Ha det.",
        "Beklager, jeg får ikke kontakt med tjenesten som driver denne samtalen, så jeg må avslutte her. Ha det.",
        "Telefonsystemet ditt er nå koblet til Hail. Ha det.",
        "Beklager, et teknisk problem endret stemmen min. Det er fortsatt meg, la oss fortsette.",
        "Hail-koden din er {code}. Igjen: {code}. Ha det.",
        "Anrop fra {caller}. Trykk 1 for å ta det.",
        "et skjult nummer",
        "Denne samtalen blir tatt opp.",
    ),
    "pl": SpokenLines(
        "Przepraszam, osiągnęliśmy limit czasu tej rozmowy. Dziękuję za rozmowę, teraz się rozłączam. Do widzenia.",
        "Przepraszam, nie mogę połączyć się z usługą obsługującą tę rozmowę, więc muszę ją tu zakończyć. Do widzenia.",
        "System telefoniczny jest teraz połączony z Hail. Do widzenia.",
        "Przepraszam, problem techniczny zmienił mój głos. To nadal ja, kontynuujmy.",
        "Kod do Hail to {code}. Jeszcze raz: {code}. Do widzenia.",
        "Połączenie od {caller}. Naciśnij 1, aby odebrać.",
        "numeru zastrzeżonego",
        "Ta rozmowa jest nagrywana.",
    ),
    "pt": SpokenLines(
        "Desculpe, chegamos ao limite de tempo desta ligação. Agradeço a conversa, vou encerrar agora. Tchau.",
        "Desculpe, estou com dificuldade para acessar o serviço que faz esta ligação funcionar, então preciso encerrá-la aqui. Tchau.",
        "Seu sistema telefônico agora está conectado ao Hail. Tchau.",
        "Desculpe, um problema técnico mudou minha voz. Ainda sou eu, vamos continuar.",
        "Seu código do Hail é {code}. De novo: {code}. Tchau.",
        "Chamada de {caller}. Pressione 1 para atender.",
        "um número oculto",
        "Esta chamada está sendo gravada.",
    ),
    "ro": SpokenLines(
        "Îmi pare rău, am atins limita de timp pentru acest apel. Mulțumesc pentru discuție, închid acum. La revedere.",
        "Îmi pare rău, nu reușesc să contactez serviciul care susține acest apel, așa că trebuie să-l închei aici. La revedere.",
        "Sistemul dumneavoastră telefonic este acum conectat la Hail. La revedere.",
        "Îmi pare rău, o problemă tehnică mi-a schimbat vocea. Sunt tot eu, să continuăm.",
        "Codul dumneavoastră Hail este {code}. Încă o dată: {code}. La revedere.",
        "Apel de la {caller}. Apăsați 1 pentru a răspunde.",
        "un număr ascuns",
        "Acest apel este înregistrat.",
    ),
    "ru": SpokenLines(
        "Извините, время этого звонка истекло. Спасибо за разговор, сейчас я завершу звонок. До свидания.",
        "Извините, не удаётся связаться с сервисом, который обслуживает этот звонок, поэтому мне нужно его завершить. До свидания.",
        "Ваша телефонная система теперь подключена к Hail. До свидания.",
        "Извините, из-за технической неполадки изменился мой голос. Это всё ещё я, продолжим.",
        "Ваш код Hail: {code}. Ещё раз: {code}. До свидания.",
        "Входящий звонок: {caller}. Чтобы ответить, нажмите 1.",
        "скрытый номер",
        "Этот разговор записывается.",
    ),
    "sk": SpokenLines(
        "Prepáčte, dosiahli sme časový limit tohto hovoru. Ďakujem za rozhovor, teraz hovor ukončím. Dovidenia.",
        "Prepáčte, nedarí sa mi spojiť so službou, ktorá zabezpečuje tento hovor, takže ho musím ukončiť. Dovidenia.",
        "Váš telefónny systém je teraz pripojený k Hail. Dovidenia.",
        "Prepáčte, technický problém zmenil môj hlas. Stále som to ja, pokračujme.",
        "Váš kód pre Hail je {code}. Ešte raz: {code}. Dovidenia.",
        "Hovor: {caller}. Ak ho chcete prijať, stlačte 1.",
        "skryté číslo",
        "Tento hovor sa nahráva.",
    ),
    "sv": SpokenLines(
        "Tyvärr har vi nått tidsgränsen för det här samtalet. Tack för pratstunden, jag avslutar nu. Hej då.",
        "Tyvärr får jag inte kontakt med tjänsten som driver det här samtalet, så jag måste avsluta här. Hej då.",
        "Ditt telefonsystem är nu anslutet till Hail. Hej då.",
        "Förlåt, ett tekniskt problem ändrade min röst. Det är fortfarande jag, vi fortsätter.",
        "Din Hail-kod är {code}. Igen: {code}. Hej då.",
        "Samtal från {caller}. Tryck 1 för att ta det.",
        "ett dolt nummer",
        "Det här samtalet spelas in.",
    ),
    "ta": SpokenLines(
        "மன்னிக்கவும், இந்த அழைப்பின் நேர வரம்பை எட்டிவிட்டோம். பேசியதற்கு நன்றி. இப்போது அழைப்பை முடிக்கிறேன். வணக்கம்.",
        "மன்னிக்கவும், இந்த அழைப்பை இயக்கும் சேவையை அணுக முடியவில்லை, எனவே அழைப்பை இங்கே முடிக்க வேண்டும். வணக்கம்.",
        "உங்கள் தொலைபேசி அமைப்பு இப்போது Hail உடன் இணைக்கப்பட்டுள்ளது. வணக்கம்.",
        "மன்னிக்கவும், ஒரு தொழில்நுட்பச் சிக்கலால் என் குரல் மாறிவிட்டது. நான்தான் பேசுகிறேன், தொடரலாம்.",
        "உங்கள் Hail குறியீடு {code}. மீண்டும்: {code}. வணக்கம்.",
        "அழைப்பு: {caller}. அழைப்பை ஏற்க 1-ஐ அழுத்தவும்.",
        "மறைக்கப்பட்ட எண்",
        "இந்த அழைப்பு பதிவு செய்யப்படுகிறது.",
    ),
    "te": SpokenLines(
        "క్షమించండి, ఈ కాల్ సమయ పరిమితి ముగిసింది. మాట్లాడినందుకు ధన్యవాదాలు. ఇప్పుడు కాల్‌ను ముగిస్తున్నాను. సెలవు.",
        "క్షమించండి, ఈ కాల్‌ను నడిపే సేవను చేరుకోవడంలో సమస్య ఉంది, కాబట్టి కాల్‌ను ఇక్కడే ముగించాలి. సెలవు.",
        "మీ ఫోన్ సిస్టమ్ ఇప్పుడు Hail కు కనెక్ట్ అయింది. సెలవు.",
        "క్షమించండి, సాంకేతిక సమస్య వల్ల నా గొంతు మారింది. నేనే మాట్లాడుతున్నాను, కొనసాగిద్దాం.",
        "మీ Hail కోడ్ {code}. మళ్ళీ: {code}. సెలవు.",
        "కాల్: {caller}. కాల్ తీసుకోవడానికి 1 నొక్కండి.",
        "దాచిన నంబర్",
        "ఈ కాల్ రికార్డ్ చేయబడుతోంది.",
    ),
    "th": SpokenLines(
        "ขออภัย การโทรนี้ถึงเวลาที่กำหนดแล้ว ขอบคุณที่สนทนา ขอวางสายก่อน สวัสดี",
        "ขออภัย ไม่สามารถเชื่อมต่อกับบริการที่ใช้ในการโทรนี้ได้ จึงต้องวางสายตรงนี้ สวัสดี",
        "ระบบโทรศัพท์ของคุณเชื่อมต่อกับ Hail แล้ว สวัสดี",
        "ขออภัย ปัญหาทางเทคนิคทำให้เสียงเปลี่ยนไป แต่ยังเป็นผู้ช่วยคนเดิม มาคุยกันต่อ",
        "รหัส Hail ของคุณคือ {code} อีกครั้ง {code} สวัสดี",
        "สายจาก {caller} กด 1 เพื่อรับสาย",
        "หมายเลขที่ซ่อนไว้",
        "การโทรนี้มีการบันทึกเสียง",
    ),
    "tl": SpokenLines(
        "Paumanhin, naabot na natin ang limitasyon sa oras ng tawag na ito. Salamat sa pakikipag-usap, tatapusin ko na ang tawag. Paalam.",
        "Paumanhin, nahihirapan akong maabot ang serbisyong nagpapatakbo ng tawag na ito, kaya kailangan ko na itong tapusin. Paalam.",
        "Nakakonekta na sa Hail ang iyong phone system. Paalam.",
        "Paumanhin, binago ng isang teknikal na problema ang boses ko. Ako pa rin ito, ituloy natin.",
        "Ang iyong Hail code ay {code}. Muli: {code}. Paalam.",
        "Tawag mula sa {caller}. Pindutin ang 1 para sagutin.",
        "isang nakatagong numero",
        "Nire-record ang tawag na ito.",
    ),
    "tr": SpokenLines(
        "Üzgünüm, bu görüşmenin süre sınırına ulaştık. Görüşme için teşekkürler, şimdi kapatıyorum. Hoşça kalın.",
        "Üzgünüm, bu görüşmeyi sağlayan hizmete ulaşamıyorum, bu yüzden görüşmeyi burada bitirmem gerekiyor. Hoşça kalın.",
        "Telefon sisteminiz artık Hail'e bağlı. Hoşça kalın.",
        "Özür dilerim, teknik bir sorun sesimi değiştirdi. Hâlâ benim, devam edelim.",
        "Hail kodunuz {code}. Tekrar: {code}. Hoşça kalın.",
        "Arama: {caller}. Yanıtlamak için 1'e basın.",
        "gizli numara",
        "Bu arama kaydediliyor.",
    ),
    "uk": SpokenLines(
        "Вибачте, час цього дзвінка вичерпано. Дякую за розмову, зараз я завершу дзвінок. До побачення.",
        "Вибачте, не вдається з'єднатися із сервісом, який обслуговує цей дзвінок, тому мушу його завершити. До побачення.",
        "Ваша телефонна система тепер підключена до Hail. До побачення.",
        "Вибачте, через технічну проблему змінився мій голос. Це все ще я, продовжимо.",
        "Ваш код Hail: {code}. Ще раз: {code}. До побачення.",
        "Вхідний дзвінок: {caller}. Щоб відповісти, натисніть 1.",
        "прихований номер",
        "Ця розмова записується.",
    ),
    "vi": SpokenLines(
        "Xin lỗi, cuộc gọi này đã đến giới hạn thời gian. Cảm ơn bạn đã trò chuyện, tôi xin phép kết thúc cuộc gọi. Tạm biệt.",
        "Xin lỗi, tôi không kết nối được với dịch vụ vận hành cuộc gọi này, nên phải kết thúc cuộc gọi tại đây. Tạm biệt.",
        "Hệ thống điện thoại của bạn đã được kết nối với Hail. Tạm biệt.",
        "Xin lỗi, một sự cố kỹ thuật đã làm thay đổi giọng của tôi. Vẫn là tôi đây, chúng ta tiếp tục nhé.",
        "Mã Hail của bạn là {code}. Nhắc lại: {code}. Tạm biệt.",
        "Cuộc gọi từ {caller}. Nhấn phím 1 để nhận cuộc gọi.",
        "một số ẩn",
        "Cuộc gọi này đang được ghi âm.",
    ),
    "zh": SpokenLines(
        "抱歉，本次通话已达到时间上限。感谢您的交谈，现在为您挂断。再见。",
        "抱歉，我无法连接到支持本次通话的服务，只能在此结束通话。再见。",
        "您的电话系统已连接到 Hail。再见。",
        "抱歉，因技术问题我的声音变了。还是我，我们继续吧。",
        "您的 Hail 验证码是 {code}。再说一遍：{code}。再见。",
        "来自{caller}的来电。按 1 接听。",
        "隐藏号码",
        "本次通话正在录音。",
    ),
}


def spoken_lines(language: str | None) -> SpokenLines:
    """The lines in ``language``, English when it is unknown."""
    return by_language(SPOKEN_LINES, language)


def say_caller(e164: str | None, lines: SpokenLines) -> str:
    """The caller's number as the prompt says it: each digit alone. A
    hidden, anonymous or extension caller is ``lines.hidden_caller``."""
    if not e164 or not e164.startswith("+") or not e164[1:].isdigit():
        return lines.hidden_caller
    return " ".join(e164[1:])
