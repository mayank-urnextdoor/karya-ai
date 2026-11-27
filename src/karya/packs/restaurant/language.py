"""Per-contact reply language (English / Hindi / Hinglish) for templated messages.

The core gives LLM replies a "reply in the customer's language" rule, but deterministic
templates (order confirmations, reminders) need to pick a language themselves. The
language is resolved in this order:

1. what the contact actually writes: the last few inbound messages of their thread,
   detected with a small, deterministic heuristic (Devanagari -> Hindi, Latin text with
   common Hindi words -> Hinglish, otherwise English);
2. a stored preference (a ``language`` column the pack keeps next to the record, or that
   the owner filled in);
3. the business's first configured language.

Nothing here calls the model, so it is cheap, offline and testable.
"""

from __future__ import annotations

from typing import Literal

from karya.compliance import normalize
from karya.events import Contact
from karya.tools import ToolContext

__all__ = ["LANGUAGES", "Language", "contact_language", "detect_language", "pick"]

Language = Literal["en", "hi", "hinglish"]
LANGUAGES: tuple[Language, ...] = ("en", "hi", "hinglish")

# Common Hindi words written in Latin script. Deliberately excludes words that are also
# frequent in English ("to", "me", "is", "the" ...) so English text is not misread.
_HINDI_WORDS = frozenset(
    (
        "aaj",
        "aap",
        "aapka",
        "aapke",
        "aapko",
        "abhi",
        "accha",
        "acha",
        "agar",
        "aur",
        "bahut",
        "batao",
        "bataiye",
        "bhai",
        "bhaiya",
        "bhi",
        "chahiye",
        "chaiye",
        "dena",
        "de",
        "dijiye",
        "didi",
        "dhanyavaad",
        "dhanyawad",
        "haan",
        "hai",
        "hain",
        "ho",
        "hoga",
        "hum",
        "humein",
        "ji",
        "jaldi",
        "kab",
        "kaha",
        "kahan",
        "kal",
        "kar",
        "karo",
        "karna",
        "karwana",
        "kaun",
        "kaisa",
        "kaise",
        "ke",
        "ki",
        "kitna",
        "kitne",
        "kitni",
        "ko",
        "kuch",
        "kya",
        "kyun",
        "lena",
        "liye",
        "logon",
        "mein",
        "mera",
        "meri",
        "mere",
        "milega",
        "milegi",
        "mil",
        "mujhe",
        "nahi",
        "nahin",
        "namaste",
        "parso",
        "pe",
        "raat",
        "raha",
        "rahi",
        "sakta",
        "sakte",
        "sakti",
        "se",
        "shaam",
        "shukriya",
        "subah",
        "theek",
        "thik",
        "toh",
        "tha",
        "thi",
        "wala",
        "wale",
        "wali",
        "yeh",
        "woh",
        "zaroor",
    )
)


def detect_language(text: str) -> Language | None:
    """Best-effort language of one message, or ``None`` if it is too short to tell."""
    if any("ऀ" <= ch <= "ॿ" for ch in text):
        return "hi"
    words = normalize(text).split()
    if not words:
        return None
    hits = sum(1 for w in words if w in _HINDI_WORDS)
    if hits >= 2 or (hits == 1 and len(words) <= 4):
        return "hinglish"
    return "en" if len(words) >= 3 else None


def _from_history(ctx: ToolContext, contact: Contact) -> Language | None:
    channels = [c for c in (ctx.channel, "whatsapp") if c]
    for channel in dict.fromkeys(channels):
        history = ctx.db.messages.history(f"{channel}:{contact.key}", limit=12)
        votes: list[Language] = [
            lang
            for item in reversed(history)
            if item.direction == "in" and (lang := detect_language(item.text)) is not None
        ][:5]
        if votes:
            # most frequent of the last five; ties go to the most recent message
            return max(dict.fromkeys(votes), key=votes.count)
    return None


def contact_language(ctx: ToolContext, contact: Contact, stored: str | None = None) -> Language:
    """The language to use for a templated message to ``contact``."""
    detected = _from_history(ctx, contact)
    if detected is not None:
        return detected
    known = {lang: lang for lang in LANGUAGES}
    if stored is not None and stored in known:
        return known[stored]
    for lang in ctx.profile.languages:
        if lang in known:
            return known[lang]
    return "en"


def pick(lang: Language, *, en: str, hi: str, hinglish: str) -> str:
    """Choose the template for ``lang``."""
    return {"en": en, "hi": hi, "hinglish": hinglish}[lang]
