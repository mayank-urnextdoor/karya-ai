"""Per-contact language for proactive messages (English, Hindi, Hinglish).

The core has no per-contact language hook, so this pack works it out itself, in this
order (first hit wins):

1. the contact's own recent inbound messages (detected, see :func:`detect_language`);
2. the last language cached in the pack's KV store (``lang:<contact key>``), written by
   :func:`remember_language` whenever a pack tool runs in a conversation;
3. the ``language`` column of the business's sheet row for that person (``en``, ``hi``
   or ``hinglish``), which the owner can fill in;
4. ``en``.

Conversational replies are written by the model, which the core already tells to answer
in the customer's language; this module only matters for templated proactive messages.
"""

from __future__ import annotations

import re
from typing import Literal

from karya.compliance import normalize
from karya.events import Contact
from karya.tools import ToolContext

Lang = Literal["en", "hi", "hinglish"]
LANGS: tuple[Lang, ...] = ("en", "hi", "hinglish")
CHANNELS = ("whatsapp", "sms", "simulator", "email")

_DEVANAGARI = re.compile(r"[\u0900-\u097F]")
# Romanised Hindi words that are not also common English words.
_HINGLISH = frozenset(
    """
    hai hain h kya kab kitna kitni kitne nahi nahin nhi kar karo kariye karna karenge
    dijiye chahiye mera meri mere mujhe hum humara aap aapka aapki aapke ji haan kal
    parso batao bataiye bata hoga hogi gaya gayi wala wali bhai bhaiya didi abhi kyun
    kaise kaun raha rahi rahe sakta sakti sakte milega milegi mil ka ki ke ko bhi toh
    tha thi kahan yahan wahan accha acha theek thik ghar paisa paise bhej bheja bhejo
    diya liye wapas jaldi aaj subah shaam raat baje kuch sab koi lekin aur matlab samajh
    padhai beta beti bacha bachche
    """.split()  # noqa: SIM905 - a word list reads better as text
)


def detect_language(text: str) -> Lang | None:
    """Best-effort guess; ``None`` when the text is too short to tell (e.g. "ok")."""
    if _DEVANAGARI.search(text):
        return "hi"
    words = normalize(text).split()
    if not words:
        return None
    hits = sum(1 for w in words if w in _HINGLISH)
    if hits >= 2 or (hits == 1 and len(words) <= 3):
        return "hinglish"
    if len(words) >= 3:
        return "en"
    return None


def _valid(value: object) -> Lang | None:
    text = str(value or "").strip().lower()
    for lang in LANGS:
        if text == lang:
            return lang
    return None


def remember_language(ctx: ToolContext) -> None:
    """Cache the language of the current inbound message for this contact."""
    event = ctx.event
    if event is None or event.type != "message" or ctx.contact is None:
        return
    lang = detect_language(event.text)
    if lang is not None:
        ctx.kv.set(f"lang:{ctx.contact.key}", lang)


def contact_language(ctx: ToolContext, contact: Contact, sheet_value: str = "") -> Lang:
    """The language to write a proactive message to ``contact`` in."""
    for channel in CHANNELS:
        history = ctx.db.messages.history(f"{channel}:{contact.key}", 20)
        for item in reversed(history):
            if item.direction != "in":
                continue
            lang = detect_language(item.text)
            if lang is not None:
                return lang
    cached = _valid(ctx.kv.get(f"lang:{contact.key}"))
    if cached is not None:
        return cached
    return _valid(sheet_value) or "en"


def pick(templates: dict[Lang, str], lang: Lang, **values: object) -> str:
    """Format the template for ``lang`` (falls back to English)."""
    return (templates.get(lang) or templates["en"]).format(**values)
