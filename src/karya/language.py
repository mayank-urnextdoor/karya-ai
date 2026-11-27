"""Per-contact language: English, Hindi (Devanagari) or Hinglish (Hindi in Latin script).

Conversational replies are written by the model, which the system prompt already tells
to answer in the customer's language. Deterministic, templated messages (reminders,
confirmations, nudges) have to choose a language themselves; this module is the one
place that decides it, for every pack.

Precedence used by :func:`language_for` (first hit wins):

1. **Owner preference** - an explicit choice stored with
   :func:`set_language_preference` (or ``remember_language(..., explicit=True)``), e.g.
   from the dashboard. Nothing automatic ever overwrites it.
2. **Detected** - the language of the contact's most recent inbound message that was
   long enough to tell. The engine records it on every inbound message (see
   :meth:`karya.engine.Engine.handle_event`), so it is available to scheduled and
   event-driven workflows too. Older databases without a recorded value fall back to
   scanning the contact's recent inbound messages.
3. **Hint** - a value the pack passes in from its own records, e.g. a ``language``
   column in the business's sheet. Packs often fill such columns automatically, so a
   hint ranks below what the customer actually writes.
4. **Profile default** - the first of ``business.languages`` (``en`` if none).

Detection is a small, deterministic heuristic (no model call): Devanagari script means
Hindi; enough common Hindi words written in Latin script means Hinglish; otherwise
English. Short or ambiguous messages ("ok", "2BHK?", "STOP") return ``None`` and leave
the remembered value unchanged.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from typing import TYPE_CHECKING, Literal

from karya.compliance import normalize
from karya.events import Contact, Event
from karya.storage import Database

if TYPE_CHECKING:
    from karya.profile import BusinessProfile
    from karya.tools import ToolContext

__all__ = [
    "LANGS",
    "Lang",
    "as_lang",
    "by_language",
    "detect_language",
    "detected_language",
    "event_language",
    "language_for",
    "language_preference",
    "pick",
    "record_inbound_language",
    "remember_language",
    "set_language_preference",
]

Lang = Literal["en", "hi", "hinglish"]
LANGS: tuple[Lang, ...] = ("en", "hi", "hinglish")

NAMESPACE = "language"
"""KV namespace holding ``owner:<contact key>`` and ``detected:<contact key>``."""

_DEVANAGARI = re.compile(r"[ऀ-ॿ]")

# Common Hindi words written in Latin script. Words that are also frequent in English
# ("to", "me", "do", "the", "is", "hi") are deliberately left out so that English
# messages are not misread.
_HINGLISH = frozenset(
    """
    aaj aap aapka aapki aapke aapko abhi accha acha achha agar apna apni aur baaki
    bahut baje bata batao bataiye bacha bachche beta beti bhai bhaiya bhej bheja bhejo
    bhejiye bhejna bhi bolo boliye chahiye chaiye de dedo dekhna dekhne dena dhanyavaad
    dhanyawad didi diya dijiye dijie dikhao dikhaiye din ghar gaya gayi h haan hafte hai
    hain hazaar hazar ho hoga hoge hogi hum humara hume humein jaldi jayega jayegi ji
    kab kaha kahan kaise kaisa kal kam kar karein karenge kariye karna karo karwana kaun
    kaunsa ke ki kijiye kiraya kiraye kitna kitne kitni ko koi konsa kuch kya kyon kyun
    lakh lekin lena liye logon madam mahine makaan mat matlab mein mera meri mere mil
    milega milegi milenge mujhe nahi nahin namaskar namaste nhi padhai paisa paise par
    parso pe raat raha rahe rahi rupaye saal sab sahab sakta sakte sakti samajh se sham
    shaam shukriya sirf subah tak tha thi theek thik thoda toh tum tumhara wahan wala
    wale wali wapas wo woh yahan ye yeh zaroor zyada jyada
    """.split()  # noqa: SIM905 - a word list reads better as text
)


# ---------------------------------------------------------------------------- detection
def detect_language(text: str) -> Lang | None:
    """Best guess of the language ``text`` is written in, or ``None`` if unsure."""
    if _DEVANAGARI.search(text):
        return "hi"
    words = normalize(text).split()
    if not words:
        return None
    hits = sum(1 for w in words if w in _HINGLISH)
    if hits >= 2 or (hits == 1 and len(words) <= 4):
        return "hinglish"
    if len(words) >= 3:
        return "en"
    return None


def event_language(event: Event | None) -> Lang | None:
    """Detected language of a customer message event (``None`` for other events)."""
    if event is None or event.type != "message":
        return None
    return detect_language(event.text)


def as_lang(value: object) -> Lang | None:
    """``value`` as a :data:`Lang` if it is one (case/space-insensitive), else ``None``."""
    text = str(value or "").strip().lower()
    for lang in LANGS:
        if text == lang:
            return lang
    return None


# ------------------------------------------------------------------------------ storage
def _db(source: ToolContext | Database) -> Database:
    return source if isinstance(source, Database) else source.db


def _key(contact: Contact | str) -> str:
    return contact if isinstance(contact, str) else contact.key


def remember_language(
    source: ToolContext | Database,
    contact: Contact | str,
    language: object,
    *,
    explicit: bool = False,
) -> Lang | None:
    """Store a language for ``contact`` (a :class:`Contact` or its ``key``).

    ``explicit=True`` records an owner preference, which outranks detection; otherwise
    the value is stored as the latest *detected* language. Invalid values are ignored
    (returns ``None``). Passing ``None`` with ``explicit=True`` clears the preference.
    """
    kv = _db(source).kv(NAMESPACE)
    slot = f"{'owner' if explicit else 'detected'}:{_key(contact)}"
    lang = as_lang(language)
    if lang is None:
        if explicit and language is None:
            kv.delete(slot)
        return None
    kv.set(slot, lang)
    return lang


def set_language_preference(
    source: ToolContext | Database, contact: Contact | str, language: Lang | None
) -> None:
    """Set (or clear, with ``None``) the owner's explicit language choice for a contact."""
    if language is not None and as_lang(language) is None:
        raise ValueError(f"unknown language {language!r}; use one of {LANGS}")
    remember_language(source, contact, language, explicit=True)


def language_preference(source: ToolContext | Database, contact: Contact | str) -> Lang | None:
    """The owner's explicit choice for ``contact``, if any."""
    return as_lang(_db(source).kv(NAMESPACE).get(f"owner:{_key(contact)}"))


def record_inbound_language(db: Database, contact: Contact, text: str) -> Lang | None:
    """Detect the language of an inbound message and remember it (engine hook)."""
    lang = detect_language(text)
    if lang is not None:
        remember_language(db, contact, lang)
    return lang


def detected_language(
    source: ToolContext | Database, contact: Contact, *, scan_limit: int = 20
) -> Lang | None:
    """The last language detected from ``contact``'s own messages, if any.

    Uses the value recorded by the engine; when there is none (e.g. a database written
    by an older version) it scans the contact's recent inbound messages on any channel.
    """
    db = _db(source)
    stored = as_lang(db.kv(NAMESPACE).get(f"detected:{contact.key}"))
    if stored is not None:
        return stored
    record = db.contacts.by_key(contact.key)
    if record is None:
        return None
    rows = db.query(
        "SELECT text FROM messages WHERE contact_id = ? AND direction = 'in' "
        "ORDER BY id DESC LIMIT ?",
        (record.id, scan_limit),
    )
    for row in rows:
        lang = detect_language(str(row["text"]))
        if lang is not None:
            return lang
    return None


# ----------------------------------------------------------------------------- resolve
def language_for(
    source: ToolContext | Database,
    contact: Contact,
    *,
    hint: object = None,
    profile: BusinessProfile | None = None,
) -> Lang:
    """The language to write a templated message to ``contact`` in.

    ``source`` is a :class:`~karya.tools.ToolContext` (its profile supplies the default)
    or a :class:`~karya.storage.Database` (pass ``profile`` for the default). ``hint`` is
    an optional value from the pack's own records (see the module docstring for the
    full precedence).
    """
    explicit = language_preference(source, contact)
    if explicit is not None:
        return explicit
    detected = detected_language(source, contact)
    if detected is not None:
        return detected
    hinted = as_lang(hint)
    if hinted is not None:
        return hinted
    profile = profile or getattr(source, "profile", None)
    if profile is not None:
        for lang in profile.languages:
            valid = as_lang(lang)
            if valid is not None:
                return valid
    return "en"


# ---------------------------------------------------------------------------- templates
def pick(templates: Mapping[Lang, str], lang: Lang, **values: object) -> str:
    """The template for ``lang`` (falling back to ``en``), formatted with ``values``.

    ``str.format`` is applied only when ``values`` are given, so pre-formatted text with
    literal braces is returned unchanged.
    """
    text = templates.get(lang) or templates["en"]
    return text.format(**values) if values else text


def by_language(lang: Lang, *, en: str, hi: str, hinglish: str) -> str:
    """Choose between three already-formatted texts."""
    return {"en": en, "hi": hi, "hinglish": hinglish}[lang]
