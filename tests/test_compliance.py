from __future__ import annotations

import logging
from datetime import UTC, datetime

import pytest

from karya.compliance import (
    RedactingFilter,
    classify_consent,
    in_quiet_hours,
    next_allowed_send_time,
    redact,
)
from karya.profile import BusinessProfile, ComplianceSettings, QuietHours

SETTINGS = ComplianceSettings()
PROFILE = BusinessProfile(name="X")  # Asia/Kolkata (UTC+5:30)


@pytest.mark.parametrize(
    "text",
    ["STOP", "stop.", "Please STOP", "unsubscribe", "Band karo", "bhai band karo!", "mat bhejo"],
)
def test_opt_out_keywords(text: str) -> None:
    assert classify_consent(text, SETTINGS) == "opt_out"


@pytest.mark.parametrize("text", ["START", "shuru karo", "subscribe"])
def test_opt_in_keywords(text: str) -> None:
    assert classify_consent(text, SETTINGS) == "opt_in"


@pytest.mark.parametrize(
    "text",
    ["Can you stop by the shop tomorrow and check my order?", "stopwatch price?", "", "hello"],
)
def test_not_consent_commands(text: str) -> None:
    assert classify_consent(text, SETTINGS) is None


def test_short_message_containing_keyword_is_an_opt_out() -> None:
    # Deliberate bias: wrongly honouring an opt-out is cheap, wrongly ignoring one is not.
    assert classify_consent("ok stop now", SETTINGS) == "opt_out"


def test_quiet_hours_wraps_midnight() -> None:
    quiet = QuietHours(start="21:00", end="09:00")  # type: ignore[arg-type]
    assert quiet.contains(datetime(2026, 1, 1, 22, 0).time())
    assert quiet.contains(datetime(2026, 1, 1, 3, 0).time())
    assert not quiet.contains(datetime(2026, 1, 1, 9, 0).time())
    assert not quiet.contains(datetime(2026, 1, 1, 20, 59).time())


def test_quiet_hours_use_business_timezone() -> None:
    # 16:00 UTC is 21:30 IST -> quiet, even though it's afternoon in UTC
    moment = datetime(2026, 12, 7, 16, 0, tzinfo=UTC)
    assert in_quiet_hours(moment, PROFILE, SETTINGS)
    resume = next_allowed_send_time(moment, PROFILE, SETTINGS)
    assert PROFILE.local(resume).strftime("%Y-%m-%d %H:%M") == "2026-12-08 09:00"


def test_next_allowed_is_now_outside_quiet_hours() -> None:
    moment = datetime(2026, 12, 7, 6, 0, tzinfo=UTC)  # 11:30 IST
    assert next_allowed_send_time(moment, PROFILE, SETTINGS) == moment


def test_redact_masks_pii() -> None:
    text = "Call +91 98765 43210 or mail priya@example.com, aadhaar 1234 5678 9012, PAN ABCDE1234F"
    out = redact(text)
    assert "98765" not in out and "priya@" not in out
    assert "[phone ..10]" in out and "[email]" in out
    assert "[id-number]" in out and "[pan]" in out
    assert redact("Booked for 10:20 on 2026-12-08") == "Booked for 10:20 on 2026-12-08"


def test_redacting_filter_on_log_records() -> None:
    record = logging.LogRecord(
        "karya.x", logging.INFO, __file__, 1, "send to %s", ("+919876543210",), None
    )
    RedactingFilter().filter(record)
    assert record.getMessage() == "send to [phone ..10]"


def test_uvicorn_loggers_redact_pii(capsys: pytest.CaptureFixture[str]) -> None:
    import logging.config

    from karya.compliance import uvicorn_log_config

    logging.config.dictConfig(uvicorn_log_config())
    try:
        logging.getLogger("uvicorn.error").error("webhook from +91 98765 43210 failed")
        logging.getLogger("uvicorn.access").info(
            '%s - "%s %s HTTP/%s" %d',
            "127.0.0.1:5000",
            "GET",
            "/dashboard/conversations/whatsapp:phone:+919876543210",
            "1.1",
            200,
        )
        out = capsys.readouterr()
    finally:
        for name in ("uvicorn", "uvicorn.error", "uvicorn.access"):
            logging.getLogger(name).handlers.clear()
    assert "98765" not in out.err and "[phone ..10]" in out.err
    assert "9876543210" not in out.out and "/dashboard/conversations/" in out.out
    assert "200" in out.out  # the access line is still formatted normally
