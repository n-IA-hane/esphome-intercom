# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Short IVR phrases spoken by the globally selected Home Assistant TTS."""

import re

_DIGITS = {
    "en": ("zero one two three four five six seven eight nine".split(), "plus", "unknown caller"),
    "it": ("zero uno due tre quattro cinque sei sette otto nove".split(), "più", "numero sconosciuto"),
    "de": ("null eins zwei drei vier fünf sechs sieben acht neun".split(), "plus", "unbekannter Anrufer"),
    "pt": ("zero um dois três quatro cinco seis sete oito nove".split(), "mais", "chamador desconhecido"),
    "ar": ("صفر واحد اثنان ثلاثة أربعة خمسة ستة سبعة ثمانية تسعة".split(), "زائد", "متصل مجهول"),
}
_SINGLE_MESSAGE = {"en": "You have one message.", "it": "Hai un messaggio.",
                   "de": "Sie haben eine Nachricht.", "pt": "Você tem uma mensagem.",
                   "ar": "لديك رسالة واحدة."}
# Arabic counts use a dual form for 2 and the singular noun from 11 upward.
_COUNT_FORMS = {"ar": ((2, 2, "لديك رسالتان."),
                       # 3-10 are spelled out so TTS uses the feminine-noun number form.
                       (3, 3, "لديك ثلاث رسائل."), (4, 4, "لديك أربع رسائل."),
                       (5, 5, "لديك خمس رسائل."), (6, 6, "لديك ست رسائل."),
                       (7, 7, "لديك سبع رسائل."), (8, 8, "لديك ثماني رسائل."),
                       (9, 9, "لديك تسع رسائل."), (10, 10, "لديك عشر رسائل."),
                       (11, None, "لديك {count} رسالة."))}


def spoken_caller(language: str, caller: object) -> str:
    """Read phone numbers digit by digit; keep named callers unchanged."""
    value = str(caller or "").strip()
    digits, plus, unknown = _DIGITS[language]
    if not value:
        return unknown
    if re.fullmatch(r"\+?[0-9][0-9 ()-]*", value):
        return ", ".join(plus if char == "+" else digits[int(char)]
                         for char in value if char in "+0123456789")
    return value

_PHRASES = {
    "en": {
        "count": "You have {count} messages.", "empty": "You have no messages.",
        "message": "Message {number}, received from {caller}.",
        "choices": "Press 1 for the next message, 2 to delete, or 3 to repeat. Press 0 to select a message, then hash. Hash ends the call.",
        "deleted": "Message deleted.", "missing": "That message is no longer available.",
        "invalid": "Invalid selection.", "last": "There are no more messages.",
        "mailbox": "Enter the mailbox extension, followed by hash.",
        "pin": "Enter the mailbox PIN, followed by hash.", "denied": "Mailbox access denied.",
        "leave": "Please leave your message after the tone.",
    },
    "it": {
        "count": "Hai {count} messaggi.", "empty": "Non hai messaggi.",
        "message": "Messaggio {number}, ricevuto da {caller}.",
        "choices": "Premi 1 per il successivo, 2 per eliminare, 3 per riascoltare. Premi 0 per scegliere un messaggio e termina con cancelletto. Cancelletto chiude la chiamata.",
        "deleted": "Messaggio eliminato.", "missing": "Il messaggio non è più disponibile.",
        "invalid": "Selezione non valida.", "last": "Non ci sono altri messaggi.",
        "mailbox": "Digita l'interno della casella, seguito da cancelletto.",
        "pin": "Digita il PIN della casella, seguito da cancelletto.", "denied": "Accesso alla casella negato.",
        "leave": "Lascia il tuo messaggio dopo il segnale acustico.",
    },
    "de": {
        "count": "Sie haben {count} Nachrichten.", "empty": "Sie haben keine Nachrichten.",
        "message": "Nachricht {number}, empfangen von {caller}.",
        "choices": "Drücken Sie 1 für die nächste Nachricht, 2 zum Löschen oder 3 zum Wiederholen. Mit 0 wählen Sie eine Nachricht und bestätigen mit Raute. Raute beendet den Anruf.",
        "deleted": "Nachricht gelöscht.", "missing": "Diese Nachricht ist nicht mehr verfügbar.",
        "invalid": "Ungültige Auswahl.", "last": "Keine weiteren Nachrichten.",
        "mailbox": "Geben Sie die Nebenstelle ein und bestätigen Sie mit Raute.",
        "pin": "Geben Sie die PIN ein und bestätigen Sie mit Raute.", "denied": "Zugriff verweigert.",
        "leave": "Bitte hinterlassen Sie Ihre Nachricht nach dem Signalton.",
    },
    "pt": {
        "count": "Você tem {count} mensagens.", "empty": "Você não tem mensagens.",
        "message": "Mensagem {number}, recebida de {caller}.",
        "choices": "Pressione 1 para a próxima mensagem, 2 para excluir ou 3 para repetir. Pressione 0 para selecionar uma mensagem e termine com cardinal. Cardinal encerra a chamada.",
        "deleted": "Mensagem excluída.", "missing": "Esta mensagem não está mais disponível.",
        "invalid": "Seleção inválida.", "last": "Não há mais mensagens.",
        "mailbox": "Digite o ramal da caixa e termine com cardinal.",
        "pin": "Digite o PIN e termine com cardinal.", "denied": "Acesso negado.",
        "leave": "Deixe sua mensagem após o sinal.",
    },
    "ar": {
        "count": "لديك {count} رسائل.", "empty": "ليس لديك رسائل.",
        "message": "الرسالة رقم {number}، واردة من {caller}.",
        "choices": "للرسالة التالية اضغط 1، وللحذف اضغط 2، ولإعادة الاستماع اضغط 3. لاختيار رسالة، اضغط 0، ثم رقم الرسالة، ثم مفتاح المربع. لإنهاء المكالمة، اضغط مفتاح المربع وحده.",
        "deleted": "تم حذف الرسالة.", "missing": "هذه الرسالة لم تعد متاحة.",
        "invalid": "اختيار غير صالح.", "last": "لا توجد رسائل أخرى.",
        "mailbox": "أدخل الرقم الداخلي لصندوق البريد الصوتي، ثم اضغط مفتاح المربع.",
        "pin": "أدخل الرمز السري لصندوق البريد الصوتي، ثم اضغط مفتاح المربع.", "denied": "تم رفض الوصول إلى صندوق البريد الصوتي.",
        "leave": "يرجى ترك رسالتك بعد سماع النغمة.",
    },
}


def phrase(language: str, key: str, **values: object) -> str:
    language = language.replace("_", "-").split("-", 1)[0].lower()
    if key == "count" and values.get("count") == 1:
        return _SINGLE_MESSAGE[language]
    if key == "count":
        for low, high, text in _COUNT_FORMS.get(language, ()):
            count = int(values.get("count") or 0)
            if count >= low and (high is None or count <= high):
                return text.format(**values)
    if key == "message":
        values["caller"] = spoken_caller(language, values.get("caller"))
    return _PHRASES[language][key].format(**values)
