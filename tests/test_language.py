"""Core per-contact language: detection, precedence, and the engine's inbound hook."""

from __future__ import annotations

import pytest

from conftest import CUSTOMER, EngineFactory, message
from karya.clock import FakeClock
from karya.events import Contact, Event
from karya.language import (
    as_lang,
    by_language,
    detect_language,
    detected_language,
    event_language,
    language_for,
    language_preference,
    pick,
    remember_language,
    set_language_preference,
)
from karya.llm.scripted import ScriptedProvider
from karya.profile import BusinessProfile
from karya.storage import Database


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        # cases collected from every pack's former language.py tests
        ("Mera ITR file ho gaya kya?", "hinglish"),
        ("मेरा रिटर्न फाइल हुआ?", "hi"),
        ("Is my return filed yet?", "en"),
        ("Meri fees kitni baaki hai?", "hinglish"),
        ("What are the batch timings?", "en"),
        ("Mera parcel kab aayega?", "hinglish"),
        ("Where is my parcel please", "en"),
        ("Kothrud mein 2BHK kiraye pe chahiye", "hinglish"),
        ("haan bata dena", "hinglish"),
        ("Can I visit the Wakad flat on Saturday?", "en"),
        ("Hi! Do you have a table for 4 tomorrow at 8 pm?", "en"),
        ("kal raat 8 baje table mil jayega?", "hinglish"),
        ("2 Paneer Tikka aur 1 Veg Manchurian parcel kar do", "hinglish"),
        ("कल रात के लिए टेबल चाहिए", "hi"),
        ("haan ji", "hinglish"),
        ("bhai aaj salon kitne baje tak khula hai?", "hinglish"),
        ("Hello madam, is the shop open today?", "en"),
        ("ok", None),
        ("STOP", None),
        ("2BHK?", None),
        ("", None),
    ],
)
def test_detect_language(text: str, expected: str | None) -> None:
    assert detect_language(text) == expected


def test_as_lang() -> None:
    assert as_lang(" Hinglish ") == "hinglish"
    assert as_lang("HI") == "hi"
    assert as_lang("fr") is None
    assert as_lang(None) is None


def test_precedence_owner_then_detected_then_hint_then_profile(db: Database) -> None:
    contact = Contact(phone="+919000000777")
    profile = BusinessProfile(name="Shop", languages=["hinglish", "en"])
    # nothing known: profile default (first configured language)
    assert language_for(db, contact, profile=profile) == "hinglish"
    assert language_for(db, contact) == "en"  # no profile at all
    # a pack hint (e.g. a sheet column) beats the profile default
    assert language_for(db, contact, hint="hi", profile=profile) == "hi"
    assert language_for(db, contact, hint="klingon", profile=profile) == "hinglish"
    # what the contact writes beats the hint
    remember_language(db, contact, "en")
    assert language_for(db, contact, hint="hi", profile=profile) == "en"
    # an explicit owner preference beats everything, and detection never overwrites it
    set_language_preference(db, contact, "hi")
    remember_language(db, contact, "hinglish")
    assert language_for(db, contact, hint="en", profile=profile) == "hi"
    assert language_preference(db, contact.key) == "hi"
    # clearing the preference falls back to detection again
    set_language_preference(db, contact, None)
    assert language_for(db, contact, profile=profile) == "hinglish"
    with pytest.raises(ValueError, match="unknown language"):
        set_language_preference(db, contact, "fr")  # type: ignore[arg-type]


def test_detected_falls_back_to_message_history(db: Database) -> None:
    record = db.contacts.upsert(CUSTOMER)
    db.messages.add("email:x", record.id, "in", "email", "Mujhe kal appointment chahiye")
    db.messages.add("email:x", record.id, "in", "email", "ok")  # too short, skipped
    assert detected_language(db, CUSTOMER) == "hinglish"
    assert detected_language(db, Contact(phone="+910000")) is None


async def test_engine_records_language_of_every_inbound_message(
    make_engine: EngineFactory, clock: FakeClock, provider: ScriptedProvider, db: Database
) -> None:
    engine = make_engine()
    provider.queue({"text": "ji"}, {"text": "ok"}, {"text": "sure"})
    await engine.handle_event(message("Mera order kab aayega bhaiya?", clock))
    assert detected_language(db, CUSTOMER) == "hinglish"
    # a short message does not overwrite what we learnt
    await engine.handle_event(message("ok", clock))
    assert detected_language(db, CUSTOMER) == "hinglish"
    # switching language is picked up
    await engine.handle_event(message("Could you share the timings please?", clock))
    assert detected_language(db, CUSTOMER) == "en"
    # tool contexts resolve it too, and the owner's choice wins
    set_language_preference(db, CUSTOMER, "hi")
    ctx = engine.tool_context(
        engine.workflows["testpack.faq"],
        contact=CUSTOMER,
        thread_id=None,
        channel="whatsapp",
        event=None,
        run_id=None,
    )
    assert language_for(ctx, CUSTOMER) == "hi"


def test_event_language(clock: FakeClock) -> None:
    assert event_language(message("kal milte hain ji", clock)) == "hinglish"
    assert event_language(Event(type="order.done", channel="system", text="hai kya")) is None
    assert event_language(None) is None


def test_pick_and_by_language() -> None:
    templates = {"en": "Hi {name}", "hi": "नमस्ते {name}", "hinglish": "Namaste {name}"}
    assert pick(templates, "hi", name="Asha") == "नमस्ते Asha"  # type: ignore[arg-type]
    assert pick({"en": "Hi"}, "hinglish") == "Hi"  # falls back to English
    assert pick({"en": "literal {braces}"}, "en") == "literal {braces}"  # no values, no format
    assert by_language("hinglish", en="a", hi="b", hinglish="c") == "c"
