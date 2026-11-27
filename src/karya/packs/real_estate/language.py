"""Per-contact language for replies and proactive messages (English / Hindi / Hinglish).

The core prompt tells the model to answer in the customer's language, but deterministic
proactive handlers (reminders, nudges) write their own text, and the core keeps no
language preference per contact. This module fills that gap inside the pack:

1. an explicit preference stored with the customer's record (a ``language`` column the
   owner can edit in the sheet) wins;
2. otherwise the language last detected from the customer's own messages, remembered in
   the pack's KV store (``lang:<contact key>``) whenever a pack tool runs in a chat;
3. otherwise detection over the customer's recent inbound messages in the thread;
4. otherwise the business's first configured language.

Detection is a small heuristic: Devanagari script means Hindi; enough common Hindi
words written in Latin script means Hinglish; otherwise English. Short or ambiguous
messages ("ok", "2BHK?") return ``None`` and do not change the remembered value.
"""

from __future__ import annotations

import re
from typing import Literal

from karya.events import Contact
from karya.tools import ToolContext

Lang = Literal["en", "hi", "hinglish"]
LANGS: tuple[Lang, ...] = ("en", "hi", "hinglish")

_DEVANAGARI = re.compile(r"[\u0900-\u097F]")
_WORD = re.compile(r"[a-z]+")
# Common Hindi words in Latin script. Words that are also frequent in English ("do",
# "to", "me", "the") are left out so English messages are not misread.
_HINGLISH_WORDS = """
    hai hain ho hoga hogi hoge tha thi kya kyun kyon kab kahan kaha kaise kitna kitni
    kitne kaun kaunsa konsa nahi nahin mat haan han ji accha acha achha theek thik bhi
    mera meri mere mujhe hum humein hume aap aapka aapki aapke apna apni tum tumhara
    chahiye chaiye karna karo kariye kijiye karein karenge kar dena dedo de dijiye dijie
    batao bataiye bata bolo boliye bhejo bhej bhejiye bhejna dekhna dekhne dikhao dikhaiye
    sakta sakti sakte milega milegi milenge mil jayega jayegi raha rahi rahe wala wali
    wale yeh ye woh wo yahan wahan abhi kal parso aaj subah shaam sham raat din hafte
    mahine saal lekin aur par ka ki ke ko se mein tak liye wapas paise paisa rupaye
    hazaar hazar lakh kiraya kiraye ghar makaan zyada jyada kam thoda bahut sirf
    namaste namaskar dhanyavaad shukriya bhai bhaiya didi sahab madam
    """
_HINGLISH = frozenset(_HINGLISH_WORDS.split())


def detect_language(text: str) -> Lang | None:
    """Best guess of the language a message is written in, or ``None`` if unsure."""
    if _DEVANAGARI.search(text):
        return "hi"
    words = _WORD.findall(text.lower())
    if len(words) < 2:
        return None
    hits = sum(1 for w in words if w in _HINGLISH)
    if hits >= 2 or (hits == 1 and len(words) <= 4):
        return "hinglish"
    if len(words) >= 3:
        return "en"
    return None


def as_lang(value: object) -> Lang | None:
    text = str(value or "").strip().lower()
    return text if text in LANGS else None


def _kv_key(contact: Contact) -> str:
    return f"lang:{contact.key}"


def remember_language(ctx: ToolContext) -> Lang | None:
    """Detect the language of the message being handled and remember it for the contact.

    Call at the start of every customer-facing tool. A no-op outside a chat (scheduled
    runs, owner approvals) or when the message is too short to tell.
    """
    event, contact = ctx.event, ctx.contact
    if event is None or contact is None or event.type != "message":
        return None
    lang = detect_language(event.text)
    if lang is not None:
        ctx.kv.set(_kv_key(contact), lang)
    return lang


def contact_language(
    ctx: ToolContext, contact: Contact, *, stored: object = None, channel: str | None = None
) -> Lang:
    """Language to write to ``contact`` in (see the module docstring for the order)."""
    explicit = as_lang(stored)
    if explicit is not None:
        return explicit
    remembered = as_lang(ctx.kv.get(_kv_key(contact)))
    if remembered is not None:
        return remembered
    thread = f"{channel or ctx.profile.owner_channel}:{contact.key}"
    for message in reversed(ctx.db.messages.history(thread, limit=20)):
        if message.direction == "in":
            detected = detect_language(message.text)
            if detected is not None:
                return detected
    configured = [as_lang(lang) for lang in ctx.profile.languages]
    return next((lang for lang in configured if lang is not None), "en")
