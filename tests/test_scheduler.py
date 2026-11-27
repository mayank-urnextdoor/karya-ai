from __future__ import annotations

from datetime import UTC, datetime, timedelta

from conftest import CUSTOMER, EngineFactory, sent_texts
from karya.clock import FakeClock
from karya.connectors.base import ConnectorRegistry
from karya.scheduler import Scheduler
from karya.workflows import OnSchedule


def ist(day: int, hour: int, minute: int = 0) -> datetime:
    """December 2026 date/time in IST, as an aware UTC datetime."""
    return datetime(2026, 12, day, hour, minute, tzinfo=UTC) - timedelta(hours=5, minutes=30)


async def test_fires_once_at_local_time(
    make_engine: EngineFactory, clock: FakeClock, registry: ConnectorRegistry
) -> None:
    engine = make_engine()
    scheduler = Scheduler(engine, clock=clock)  # created at 10:00 IST
    assert await scheduler.tick() == []

    clock.set(ist(7, 17, 59))
    assert await scheduler.tick() == []

    clock.set(ist(7, 18, 0))  # 12:30 UTC
    fired = await scheduler.tick()
    assert [r.workflow for r in fired] == ["testpack.evening"]
    assert sent_texts(registry) == ["scheduled hello"]  # auto-approved send

    clock.set(ist(7, 18, 1))
    assert await scheduler.tick() == []  # no double fire


async def test_missed_runs_are_coalesced(make_engine: EngineFactory, clock: FakeClock) -> None:
    engine = make_engine()
    scheduler = Scheduler(engine, clock=clock)
    clock.set(ist(10, 19))  # three 18:00s missed (7th, 8th, 9th) + the 10th
    fired = await scheduler.tick()
    assert len(fired) == 1
    assert engine.db.audit.list_all(action_prefix="schedule.coalesced")[0].details == {"missed": 3}


async def test_last_fire_persists_across_restarts(
    make_engine: EngineFactory, clock: FakeClock
) -> None:
    engine = make_engine()
    clock.set(ist(7, 18))
    first = Scheduler(engine, clock=clock)
    clock.set(ist(7, 18, 0) + timedelta(seconds=1))
    first.started_at = ist(7, 17)
    assert len(await first.tick()) == 1
    restarted = Scheduler(engine, clock=clock)
    restarted.started_at = ist(7, 9)  # would re-fire if state were not persisted
    assert await restarted.tick() == []


async def test_handler_send_respects_opt_out(
    make_engine: EngineFactory, clock: FakeClock, registry: ConnectorRegistry
) -> None:
    engine = make_engine()
    contact = engine.db.contacts.upsert(CUSTOMER)
    engine.db.optouts.opt_out(contact.id)
    scheduler = Scheduler(engine, clock=clock)
    clock.set(ist(7, 18))
    await scheduler.tick()
    assert sent_texts(registry) == []
    assert engine.db.audit.list_all(action_prefix="message.blocked")


def test_next_fire_times(make_engine: EngineFactory, clock: FakeClock) -> None:
    scheduler = Scheduler(make_engine(), clock=clock)
    nxt = scheduler.next_fire_times()["testpack.evening"]
    assert f"{nxt:%Y-%m-%d %H:%M %z}" == "2026-12-07 18:00 +0530"


def test_cron_window_helper() -> None:
    trigger = OnSchedule("*/30 9-10 * * *")
    start = datetime(2026, 12, 7, 8, 0, tzinfo=UTC)
    times = trigger.fire_times(start, start + timedelta(hours=3))
    assert [f"{t:%H:%M}" for t in times] == ["09:00", "09:30", "10:00", "10:30"]
